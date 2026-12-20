# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Reversible review-panel visibility, separate from original-byte archival.

These account-scoped events do not delete files, change creative relationships,
choose a working base or approve a design. Missing legacy state means visible.
"""
from __future__ import annotations

import hashlib
import json

FORMAT = "idemind.artifact-panel-state.v1"
EVENT = "artifact_panel_state_set"
PROJECT_EVENT = "artifact_panel_state_changed"
OPERATION = "set_artifact_panel_state_v1"
MAX_RECORD_BYTES = 4096
PAGE_SIZE = 20
MAX_SCAN = 200


def _error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


class ArtifactPanelStateMixin:
    def _panel_artifact_scope(self, project_id, artifact_id, artifact_sha256):
        project, artifact = self._workspace_artifact(project_id, artifact_id, artifact_sha256)
        self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
        self._provenance_require("brand_identity", project["brand_id"], allow_qa=True, purpose="task")
        self._provenance_require("artifact", artifact_id, allow_qa=True, purpose="task")
        return project, artifact

    def _artifact_panel_state(self, artifact):
        from .store import _json
        project = self._project(artifact["project_id"])
        row = self._db.execute(
            "SELECT revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
            "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' "
            "AND entity_id=? AND event_type=? ORDER BY event_id DESC LIMIT 1",
            (MAX_RECORD_BYTES, self._tenant_id, artifact["project_id"], artifact["id"], EVENT)).fetchone()
        if row is None:
            return {"state": "visible", "state_revision": None, "basis": "legacy_default",
                    "deletes_files": False, "authorizes_execution": False}
        identity = {"tenant_id": self._tenant_id, "project_id": artifact["project_id"],
                    "artifact_id": artifact["id"], "artifact_sha256": artifact["sha256"]}
        try:
            payload = json.loads(row["payload_json"])
            if (type(payload) is not dict or set(payload) != {"format", "identity", "state"}
                    or payload["format"] != FORMAT or payload["identity"] != identity
                    or type(payload["state"]) is not str or payload["state"] not in {"visible", "archived"}
                    or _json(payload) != row["payload_json"]
                    or not 1 <= row["revision"] <= project["revision"]):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise _error("panel_state_invalid", "Saved panel visibility failed its exact scope check") from None
        return {"state": payload["state"], "state_revision": row["revision"], "basis": "caller_declared",
                "deletes_files": False, "authorizes_execution": False}

    def set_artifact_panel_state(self, project_id, artifact_id, artifact_sha256, state,
                                 expected_revision, request_key):
        from .store import _identifier, _sha256, _revision, _json
        project_id = _identifier(project_id, "project_id")
        artifact_id = _identifier(artifact_id, "artifact_id")
        artifact_sha256 = _sha256(artifact_sha256, "artifact_sha256")
        expected_revision = _revision(expected_revision)
        if type(state) is not str or state not in {"visible", "archived"}:
            raise _error("validation_error", "Choose visible or archived panel state")
        payload = {"format": FORMAT, "identity": {"tenant_id": self._tenant_id,
                   "project_id": project_id, "artifact_id": artifact_id,
                   "artifact_sha256": artifact_sha256}, "state": state}
        if len(_json(payload).encode()) > MAX_RECORD_BYTES:
            raise _error("validation_error", "Panel state exceeds its bounded record size")
        with self._write():
            project, artifact = self._panel_artifact_scope(project_id, artifact_id, artifact_sha256)
            self._artifact_panel_state(artifact)  # Do not overwrite malformed latest state.
            cached, payload_hash = self._cached(OPERATION, request_key, {**payload, "expected_revision": expected_revision})
            if cached is not None:
                return {**cached, "replay": True}
            self._check_revision(project, expected_revision)
            revision = self._advance_project(project, PROJECT_EVENT, {"artifact_id": artifact_id,
                "artifact_sha256": artifact_sha256, "metadata_sha256": hashlib.sha256(_json(payload).encode()).hexdigest()})
            self._event("artifact", artifact_id, revision, EVENT, payload, project_id)
            result = {"project_id": project_id, "artifact_id": artifact_id,
                      "artifact_sha256": artifact_sha256, "state": state,
                      "state_revision": revision, "replay": False,
                      "deletes_files": False, "authorizes_execution": False}
            self._remember(OPERATION, request_key, payload_hash, result)
            return result

    def list_archived_artifacts(self, project_id, offset=0, expected_revision=None):
        """Page independently of normal workspace history without an unbounded scan.

        The cursor counts latest state records scanned, including restorations.
        An empty partial page is not an empty archive: follow next_offset.
        """
        from .store import _identifier, _revision, BrainStoreError
        project_id = _identifier(project_id, "project_id")
        if type(offset) is not int or not 0 <= offset <= 100000:
            raise _error("validation_error", "Use a bounded archive cursor")
        if expected_revision is not None:
            expected_revision = _revision(expected_revision)
        if offset and expected_revision is None:
            raise _error("validation_error", "Continue archive pages with the observed project revision")
        started = not self._db.in_transaction
        if started:
            self._db.execute("BEGIN")
        try:
            project = self._project(project_id)
            self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            self._provenance_require("brand_identity", project["brand_id"], allow_qa=True, purpose="task")
            if expected_revision is not None:
                self._check_revision(project, expected_revision)
            where = ("a.tenant_id=? AND a.project_id=? AND e.entity_type='artifact' AND e.event_type=? "
                     "AND e.event_id=(SELECT MAX(last.event_id) FROM brain_events last WHERE "
                     "last.tenant_id=a.tenant_id AND last.project_id=a.project_id AND last.entity_type='artifact' "
                     "AND last.entity_id=a.id AND last.event_type=?)")
            args = (self._tenant_id, project_id, EVENT, EVENT)
            rows = self._db.execute("SELECT a.* FROM brain_artifacts a JOIN brain_events e ON "
                "e.tenant_id=a.tenant_id AND e.project_id=a.project_id AND e.entity_id=a.id WHERE " + where +
                " ORDER BY e.event_id DESC LIMIT ? OFFSET ?", (*args, MAX_SCAN + 1, offset)).fetchall()
            items, scanned = [], 0
            for artifact in rows[:MAX_SCAN]:
                # The cursor counts stable state records, not current eligible
                # results. Revocation does not necessarily advance project
                # revision and must not shift already scanned offsets.
                scanned += 1
                try:
                    self._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
                except BrainStoreError as exc:
                    if exc.code not in {"provenance_unproven", "provenance_ineligible", "provenance_excluded"}:
                        raise
                    continue
                state = self._artifact_panel_state(artifact)
                if state["state"] == "archived":
                    items.append(self._artifact_dict(artifact))
                    if len(items) == PAGE_SIZE:
                        break
            more = len(rows) > scanned
            result = {"project_id": project_id, "observed_project_revision": project["revision"],
                      "items": items, "offset": offset, "next_offset": offset + scanned if more else None,
                      "page_size": PAGE_SIZE, "scanned_state_records": scanned,
                      "coverage": "partial" if more else "complete", "authorizes_execution": False}
            if started:
                self._db.execute("COMMIT")
            return result
        except BaseException:
            if started:
                self._db.execute("ROLLBACK")
            raise
