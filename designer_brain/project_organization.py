# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tenant-scoped job categories and exact reusable source references.

Organization records describe filing and caller-selected references only. They
never approve a brand mark, establish generator/editor access, move original
bytes, or merge projects. Existing projects remain unclassified until recorded.
"""
from __future__ import annotations

import json
import unicodedata

OPERATION = "set_project_organization_v1"
EVENT = "project_organization_set"
FORMAT = "idemind.project-organization.v1"
MAX_RECORD_BYTES = 16_384
MAX_CATEGORIES = 4
MAX_SOURCE_ASSETS = 20
ROLES = frozenset({"brand_logo", "visual_reference"})


def _error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


def _categories(value):
    if type(value) is not list or len(value) > MAX_CATEGORIES:
        raise _error("validation_error", "Use at most four category names")
    result = []
    for segment in value:
        if (type(segment) is not str or not 0 < len(segment) <= 80
                or segment != segment.strip() or segment in {".", ".."}
                or any(unicodedata.category(char).startswith("C") for char in segment)
                or "/" in segment or "\\" in segment):
            raise _error("validation_error", "Use short category names without paths or controls")
        result.append(segment)
    return result


def _sources(value):
    from .store import _identifier, _sha256
    if type(value) is not list or len(value) > MAX_SOURCE_ASSETS:
        raise _error("validation_error", "Use at most twenty exact source references")
    result, seen = [], set()
    for item in value:
        if type(item) is not dict or set(item) != {"artifact_id", "artifact_sha256", "role"}:
            raise _error("validation_error", "Use an exact artifact/hash and supported source role")
        artifact_id = _identifier(item["artifact_id"], "artifact_id")
        sha256 = _sha256(item["artifact_sha256"], "artifact_sha256")
        role = item["role"]
        if type(role) is not str or role not in ROLES or (artifact_id, role) in seen:
            raise _error("validation_error", "Source roles must be supported and unique")
        seen.add((artifact_id, role))
        result.append({"artifact_id": artifact_id, "artifact_sha256": sha256, "role": role})
    return sorted(result, key=lambda item: (item["role"], item["artifact_id"]))


class ProjectOrganizationMixin:
    def _organization_source(self, project, item):
        from .artwork_source import require_artwork_source
        artifact = self._get("brain_artifacts", "artifact", item["artifact_id"])
        if artifact["brand_id"] != project["brand_id"] or artifact["sha256"] != item["artifact_sha256"]:
            raise _error("evidence_mismatch", "Source reference must match this brand and exact saved version")
        self._project(artifact["project_id"], project["brand_id"])
        self._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
        require_artwork_source(self, artifact)
        return artifact

    def _project_organization(self, project_id, *, include_sources=True):
        from .store import _json
        project = self._project(project_id)
        self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
        brand = self._brand(project["brand_id"])
        self._provenance_require("brand_identity", brand["id"], allow_qa=True, purpose="task")
        row = self._db.execute(
            "SELECT revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
            "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='project' "
            "AND entity_id=? AND event_type=? ORDER BY event_id DESC LIMIT 1",
            (MAX_RECORD_BYTES, self._tenant_id, project_id, project_id, EVENT)).fetchone()
        empty = {"state": "unclassified", "category_path": [], "source_assets": [],
                 "brand_id": project["brand_id"], "brand_name": self._brand_dict(brand)["name"], "project_id": project_id,
                 "organization_revision": None, "approval_established": False,
                 "source_access_verified": False}
        if row is None:
            return empty
        try:
            payload = json.loads(row["payload_json"])
            if (type(payload) is not dict
                    or set(payload) != {"format", "project_id", "brand_id", "category_path", "source_assets"}
                    or payload["format"] != FORMAT or payload["project_id"] != project_id
                    or payload["brand_id"] != project["brand_id"]
                    or _categories(payload["category_path"]) != payload["category_path"]
                    or _sources(payload["source_assets"]) != payload["source_assets"]
                    or _json(payload) != row["payload_json"]
                    or not 1 <= row["revision"] <= project["revision"]):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise _error("organization_invalid", "Saved job organization failed its exact scope check") from None
        if not include_sources:
            return {**empty, "state": "recorded", "category_path": payload["category_path"],
                    "source_asset_count": len(payload["source_assets"]), "organization_revision": row["revision"]}
        sources = []
        for item in payload["source_assets"]:
            try:
                artifact = self._organization_source(project, item)
                source = {**item, "project_id": artifact["project_id"], "name": artifact["name"],
                          "state": "linked", "source_access_verified": False, "approval_established": False}
            except ValueError:
                # A withdrawn source does not erase filing or revive an older link.
                source = {**item, "state": "unavailable", "source_access_verified": False,
                          "approval_established": False}
            sources.append(source)
        return {**empty, "state": "recorded", "category_path": payload["category_path"],
                "source_assets": sources, "organization_revision": row["revision"]}

    def _project_organization_summary(self, project_id):
        """Bounded filing labels only; never resolve every linked source in lists."""
        from .store import BrainStoreError
        try:
            value = self._project_organization(project_id, include_sources=False)
            return {key: item for key, item in value.items() if key != "source_assets"}
        except BrainStoreError as exc:
            if not exc.code.startswith("provenance_"):
                raise
            return {"state": "unavailable", "project_id": project_id, "category_path": [],
                    "brand_name": None, "source_access_verified": False, "approval_established": False}

    def get_project_organization(self, project_id):
        # Readers use one coherent SQLite snapshot; never a repair or write.
        started = not self._db.in_transaction
        if started:
            self._db.execute("BEGIN")
        try:
            result = self._project_organization(project_id)
            if started:
                self._db.execute("COMMIT")
            return result
        except BaseException:
            if started:
                self._db.execute("ROLLBACK")
            raise

    def set_project_organization(self, project_id, category_path, source_assets,
                                 expected_revision, request_key):
        from .store import _identifier, _revision, _json
        project_id = _identifier(project_id, "project_id")
        expected_revision = _revision(expected_revision)
        payload = {"format": FORMAT, "project_id": project_id,
                   "category_path": _categories(category_path), "source_assets": _sources(source_assets)}
        request_payload = {**payload, "expected_revision": expected_revision}
        with self._write():
            project = self._project(project_id)
            self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            # Fresh access is checked even when reconciling a previous request.
            for item in payload["source_assets"]:
                self._organization_source(project, item)
            cached, payload_hash = self._cached(OPERATION, request_key, request_payload)
            if cached is not None:
                return {**cached, "replay": True}
            self._check_revision(project, expected_revision)
            payload["brand_id"] = project["brand_id"]
            if len(_json(payload).encode("utf-8")) > MAX_RECORD_BYTES:
                raise _error("validation_error", "Job organization exceeds its bounded record size")
            revision = self._advance_project(project, EVENT, payload)
            result = {"project_id": project_id, "brand_id": project["brand_id"],
                      "organization_revision": revision, "replay": False,
                      "approval_established": False, "source_access_verified": False}
            self._remember(OPERATION, request_key, payload_hash, result)
            return result
