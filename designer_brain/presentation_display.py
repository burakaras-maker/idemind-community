# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit presentation labels, separate from ancestry, approval and file names.

A display group belongs to its exact immutable presentation. Its V label never
renames the correlated selected original or creates a working-phase transition.
"""
from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

FORMAT = "idemind.presentation-display.v1"
EVENT = "presentation_display_set"
PROJECT_EVENT = "presentation_display_changed"
OPERATION = "set_presentation_display_v1"
MAX_RECORD_BYTES = 65536


class PresentationOutputLabel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slot_index: Annotated[int, Field(strict=True, ge=0, le=99)]
    artifact_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
    artifact_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    output_label: Annotated[str, Field(strict=True, min_length=1, max_length=80)]


def _error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


def _label(value):
    if (type(value) is not str or not 0 < len(value) <= 80 or value != value.strip()
            or any(unicodedata.category(char).startswith("C") for char in value)):
        raise _error("validation_error", "Use a short display label without controls")
    return value


def _outputs(value):
    if type(value) is not list or len(value) > 100:
        raise _error("validation_error", "Use at most one hundred exact output labels")
    result, seen = [], set()
    for item in value:
        try:
            checked = PresentationOutputLabel.model_validate(item).model_dump()
        except (ValueError, TypeError):
            raise _error("validation_error", "Use an exact presentation slot, artifact/hash and output label") from None
        _label(checked["output_label"])
        if checked["slot_index"] in seen:
            raise _error("validation_error", "A presentation slot can have only one output label")
        seen.add(checked["slot_index"])
        result.append(checked)
    return sorted(result, key=lambda item: item["slot_index"])


class PresentationDisplayMixin:
    def _presentation_display_outputs(self, record, outputs):
        """Resolve registered slots directly, without reading files or previews."""
        for item in outputs:
            if item["slot_index"] >= record["output_count"]:
                raise _error("evidence_mismatch", "Display label is outside this presentation")
            bindings = record.get("existing_output_bindings")
            if bindings is None:
                key = self._presentation_slot_key(record, item["slot_index"])
                row = self._db.execute("SELECT response_json FROM brain_idempotency WHERE tenant_id=? "
                    "AND operation='add_artifact' AND request_key=?", (self._tenant_id, key)).fetchone()
            try:
                if bindings is None:
                    locator = json.loads(row["response_json"]) if row is not None else None
                else:
                    binding = bindings[item["slot_index"]]
                    locator = {"id": binding["artifact_id"], "sha256": binding["sha256"],
                               "project_id": record["project_id"], "project_revision": binding["project_revision"]}
                if (type(locator) is not dict or locator.get("id") != item["artifact_id"]
                        or locator.get("sha256") != item["artifact_sha256"]
                        or locator.get("project_id") != record["project_id"]):
                    raise ValueError
            except (ValueError, TypeError, KeyError, IndexError):
                raise _error("evidence_mismatch", "Output label differs from its exact registered presentation slot") from None
            _, artifact = self._panel_artifact_scope(record["project_id"], item["artifact_id"], item["artifact_sha256"])
            if artifact["project_revision"] != locator.get("project_revision"):
                raise _error("evidence_mismatch", "Output registration revision differs")
            delivery = self._artifact_delivery(record["project_id"], artifact["id"], artifact["sha256"])
            if (bindings is None or record["revision_request_id"] is not None) and delivery["scope"]["revision_request_id"] != record["revision_request_id"]:
                raise _error("evidence_mismatch", "Output label differs from its canonical request")

    def _presentation_display(self, record, offset=None):
        from .store import _json, BrainStoreError
        from .creative_workspace import fingerprint
        if offset is not None and (type(offset) is not int or offset < 0 or offset > 100 or offset % 20):
            raise _error("validation_error", "Use an exact presentation label page")
        project = self._project(record["project_id"])
        row = self._db.execute("SELECT revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
            "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='presentation' "
            "AND entity_id=? AND event_type=? ORDER BY event_id DESC LIMIT 1",
            (MAX_RECORD_BYTES, self._tenant_id, record["project_id"], record["id"], EVENT)).fetchone()
        if row is None:
            return None
        identity = {"tenant_id": self._tenant_id, "project_id": record["project_id"],
                    "presentation_id": record["id"], "presentation_binding_sha256": fingerprint(record)}
        try:
            payload = json.loads(row["payload_json"])
            if (type(payload) is not dict or set(payload) != {"format", "identity", "version_label", "outputs"}
                    or payload["format"] != FORMAT or payload["identity"] != identity
                    or _label(payload["version_label"]) != payload["version_label"]
                    or _outputs(payload["outputs"]) != payload["outputs"]
                    or _json(payload) != row["payload_json"]
                    or not 1 <= row["revision"] <= project["revision"]):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise _error("presentation_display_invalid", "Saved presentation labels failed their exact binding check") from None
        page_outputs = [] if offset is None else [item for item in payload["outputs"]
                                                  if offset <= item["slot_index"] < offset + 20]
        result = {"schema_version": 1, "state": "recorded", "metadata_revision": row["revision"],
                  "namespace": {"kind": "presentation", "id": record["id"]},
                  "presentation_binding_sha256": fingerprint(record),
                  "version_label": payload["version_label"], "outputs": page_outputs,
                  "label_coverage": {"offset": offset, "page_size": 20, "total_labels": len(payload["outputs"]),
                                     "kind": "summary" if offset is None else "presentation_page"},
                  "basis": "caller_declared", "semantic_verified": False, "authorizes_execution": False}
        try:
            # State belongs to the complete stored declaration. Validate every
            # bounded binding even when this read returns a summary or one page;
            # a withdrawn child must not leave a recorded version header behind.
            self._presentation_display_outputs(record, payload["outputs"])
        except BrainStoreError as exc:
            if exc.code not in {"not_found", "evidence_mismatch", "context_invalidated", "provenance_unproven", "provenance_ineligible", "provenance_excluded"}:
                raise
            # Withdrawn/mismatched labels do not revive a previous declaration.
            return {key: value for key, value in {**result, "state": "unavailable"}.items()
                    if key not in {"version_label", "outputs"}}
        return result

    def set_presentation_display(self, project_id, presentation_id, presentation_binding_sha256,
                                 version_label, outputs, expected_revision, request_key):
        from .store import _revision, _sha256, _json
        from .creative_workspace import checked_id, fingerprint
        project_id = checked_id(project_id)
        presentation_id = checked_id(presentation_id)
        binding = _sha256(presentation_binding_sha256, "presentation_binding_sha256")
        expected_revision = _revision(expected_revision)
        version_label = _label(version_label)
        outputs = _outputs(outputs)
        payload = {"format": FORMAT, "identity": {"tenant_id": self._tenant_id,
                   "project_id": project_id, "presentation_id": presentation_id,
                   "presentation_binding_sha256": binding}, "version_label": version_label, "outputs": outputs}
        if len(_json(payload).encode()) > MAX_RECORD_BYTES:
            raise _error("validation_error", "Presentation display metadata exceeds its bounded record")
        with self._write():
            record = self._presentation_record(project_id, presentation_id)
            if binding != fingerprint(record):
                raise _error("evidence_mismatch", "Display declaration differs from the exact presentation binding")
            self._presentation_display_outputs(record, outputs)
            self._presentation_display(record)  # Refuse to overwrite malformed latest metadata.
            project = self._project(project_id)
            cached, payload_hash = self._cached(OPERATION, request_key, {**payload, "expected_revision": expected_revision})
            if cached is not None:
                return {**cached, "replay": True}
            self._check_revision(project, expected_revision)
            revision = self._advance_project(project, PROJECT_EVENT, {"presentation_id": presentation_id,
                "presentation_binding_sha256": binding, "metadata_sha256": hashlib.sha256(_json(payload).encode()).hexdigest()})
            self._event("presentation", presentation_id, revision, EVENT, payload, project_id)
            result = {"project_id": project_id, "presentation_id": presentation_id,
                      "presentation_binding_sha256": binding, "metadata_revision": revision,
                      "namespace": {"kind": "presentation", "id": presentation_id}, "replay": False,
                      "semantic_verified": False, "authorizes_execution": False}
            self._remember(OPERATION, request_key, payload_hash, result)
            return result
