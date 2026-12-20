# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Private, bounded, unsent composer text. Never design history or model context.

Empty rows deliberately retain optimistic versions. Removing a row on clear would
let an old expected_version=0 request resurrect text after an explicit discard.
Only active text counts toward the capacity; tombstones are one per immutable
artifact identity, never one per edit. Tenant deletion removes both.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

MAX_CHARACTERS = 2000
PROJECT_LIMIT = 32
TENANT_LIMIT = 128
RETENTION = "until_explicit_clear_or_account_deletion"
TABLES = ("revision_drafts",)
SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_revision_drafts(
 tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 base_sha256 TEXT NOT NULL,text TEXT NOT NULL,version INTEGER NOT NULL,
 updated_at REAL NOT NULL,submitted_request_id TEXT,
 PRIMARY KEY(tenant_id,project_id,artifact_id,base_sha256),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id),
 FOREIGN KEY(tenant_id,submitted_request_id) REFERENCES brain_workspace_requests(tenant_id,id),
 CHECK(length(base_sha256)=64),CHECK(length(text)<=2000),
 CHECK(version>=1 AND version<9007199254740991));
CREATE INDEX IF NOT EXISTS brain_revision_drafts_active
 ON brain_revision_drafts(tenant_id,project_id,updated_at) WHERE text<>'';
"""


def _version(value):
    from .store import BrainStoreError
    if type(value) is not int or not 0 <= value < 9007199254740990:
        raise BrainStoreError("validation_error", "expected_version must be a nonnegative safe integer")
    return value


def _draft_text(value):
    from .store import BrainStoreError, _reject_reference_credentials
    # Preserve exactly what the user typed, including whitespace. Empty text uses
    # the explicit clear operation. No silent truncation, normalization or redaction.
    if (not isinstance(value, str) or not value or len(value) > MAX_CHARACTERS
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", value)):
        raise BrainStoreError("validation_error", "Draft text must contain 1 to 2000 characters without unsupported controls")
    # Do not persist recognizable credentials or signed links in the new storage
    # path. This is conservative validation, not a claim to detect every secret.
    if re.search(r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/-]{8,}|(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|password)\s*[:=]\s*\S+|sk-(?:proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", value):
        raise BrainStoreError("draft_sensitive_content", "Remove credentials from this draft before saving; the local text has not been changed")
    for url in re.findall(r"https?://[^\s<>\"']+", value, re.I):
        try:
            parsed = urlsplit(url)
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("credential-bearing URL")
            _reject_reference_credentials(parsed, "draft")
        except (ValueError, UnicodeError):
            raise BrainStoreError("draft_sensitive_content", "Remove credential-bearing or signed links before saving; the local text has not been changed") from None
    return value


class RevisionDraftsMixin:
    def _draft_access(self):
        """Also guard trusted direct dispatch; HTTP admission remains authoritative."""
        from .store import BrainStoreError
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_access_holds'").fetchone():
            row = self._db.execute("SELECT status FROM brain_access_holds WHERE tenant_id=?", (self._tenant_id,)).fetchone()
            if row and row["status"] != "active":
                raise BrainStoreError("access_paused", "Open your Idemind account to manage paused access")

    def _draft_scope(self, project_id, artifact_id, base_sha256):
        from .store import _identifier, _sha256
        self._draft_access()
        project_id = _identifier(project_id, "project_id")
        artifact_id = _identifier(artifact_id, "artifact_id")
        base_sha256 = _sha256(base_sha256, "base_sha256")
        self._workspace_artifact(project_id, artifact_id, base_sha256)
        return self._tenant_id, project_id, artifact_id, base_sha256

    def _draft_row(self, scope):
        return self._db.execute("SELECT * FROM brain_revision_drafts WHERE tenant_id=? AND project_id=? AND artifact_id=? AND base_sha256=?", scope).fetchone()

    def _draft_view(self, scope, row):
        return {"type": "revision-draft", "project_id": scope[1], "artifact_id": scope[2],
                "base_sha256": scope[3], "version": row["version"] if row else 0,
                "exists": bool(row and row["text"]), "text": row["text"] if row else "",
                "updated_at": row["updated_at"] if row else None,
                "submitted_request_id": row["submitted_request_id"] if row else None,
                "retention": RETENTION, "max_characters": MAX_CHARACTERS}

    def read_revision_draft(self, project_id, artifact_id, base_sha256):
        # A read transaction binds scope checks and text/version in one snapshot.
        from .store import _read_snapshot
        @_read_snapshot
        def read(store):
            scope = store._draft_scope(project_id, artifact_id, base_sha256)
            return store._draft_view(scope, store._draft_row(scope))
        return read(self)

    def list_revision_drafts(self, project_id):
        """Explicit bounded inventory only; bodies require a scoped private read."""
        from .store import _identifier, _read_snapshot
        @_read_snapshot
        def read(store):
            store._draft_access()
            ident = _identifier(project_id, "project_id")
            store._project(ident)
            rows = store._db.execute("SELECT * FROM brain_revision_drafts WHERE tenant_id=? AND project_id=? AND text<>'' ORDER BY updated_at DESC,artifact_id LIMIT ?", (store._tenant_id, ident, PROJECT_LIMIT)).fetchall()
            drafts = []
            for row in rows:
                scope = store._draft_scope(ident, row["artifact_id"], row["base_sha256"])
                view = store._draft_view(scope, row)
                view.pop("text")
                drafts.append(view)
            return {"type": "revision-draft-list", "project_id": ident, "drafts": drafts,
                    "limits": {"project": PROJECT_LIMIT, "tenant": TENANT_LIMIT}, "retention": RETENTION}
        return read(self)

    def _change_revision_draft(self, project_id, artifact_id, base_sha256, value, expected_version):
        from .store import BrainStoreError
        expected_version = _version(expected_version)
        with self._write():
            scope = self._draft_scope(project_id, artifact_id, base_sha256)
            row = self._draft_row(scope)
            if (row["version"] if row else 0) != expected_version:
                raise BrainStoreError("draft_conflict", "This draft changed in another window. Keep local text and read the saved version before deciding which to keep")
            if value and not (row and row["text"]):
                counts = self._db.execute("SELECT COUNT(*) AS total,SUM(project_id=?) AS project FROM brain_revision_drafts WHERE tenant_id=? AND text<>''", (scope[1], self._tenant_id)).fetchone()
                if counts["total"] >= TENANT_LIMIT or (counts["project"] or 0) >= PROJECT_LIMIT:
                    raise BrainStoreError("draft_limit", "Saved draft limit reached. Keep local text; explicitly discard an unneeded saved draft to make room")
            version, now = expected_version + 1, time.time()
            self._db.execute("INSERT INTO brain_revision_drafts VALUES(?,?,?,?,?,?,?,NULL) ON CONFLICT(tenant_id,project_id,artifact_id,base_sha256) DO UPDATE SET text=excluded.text,version=excluded.version,updated_at=excluded.updated_at,submitted_request_id=NULL", (*scope, value, version, now))
            return self._draft_view(scope, self._draft_row(scope))

    def upsert_revision_draft(self, project_id, artifact_id, base_sha256, text, expected_version):
        return self._change_revision_draft(project_id, artifact_id, base_sha256, _draft_text(text), expected_version)

    def clear_revision_draft(self, project_id, artifact_id, base_sha256, expected_version):
        return self._change_revision_draft(project_id, artifact_id, base_sha256, "", expected_version)

    def _submit_revision_draft(self, project_id, artifact_id, base_sha256, instruction, expected_version, request_id):
        """Inside create_revision_request's transaction, consume exactly one draft.

        Persist a request link with the tombstone so a create ACK loss or crash
        before handoff cannot reinterpret the submitted text as a new request.
        """
        from .store import BrainStoreError
        scope = self._draft_scope(project_id, artifact_id, base_sha256)
        expected_version = _version(expected_version)
        row = self._draft_row(scope)
        if not row or row["version"] != expected_version or row["text"] != instruction or not row["text"]:
            raise BrainStoreError("draft_conflict", "The saved draft differs from this submission. Keep local text and reconcile the saved version before submitting")
        self._change_revision_draft(project_id, artifact_id, base_sha256, "", expected_version)
        self._provenance_capture("revision_draft", artifact_id + ":" + base_sha256, revision=expected_version + 1)
        self._db.execute("UPDATE brain_revision_drafts SET submitted_request_id=? WHERE tenant_id=? AND project_id=? AND artifact_id=? AND base_sha256=?", (request_id, *scope))
