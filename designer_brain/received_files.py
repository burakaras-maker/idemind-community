# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Optional received-byte registration. Logical identities are never file locators.

Private store seams accept only the bounded worker's verified result. Public
authorization and request-local credential rechecks stay in the MCP boundary.
No source URL, token, original bytes or filename is stored here.
"""
from contextlib import contextmanager
import hashlib
import json
import re
from uuid import uuid4

FILE_OPERATION = "register_artifact_file_v1"
FILE_EVENT = "received_file_registered"
FILE_MEASUREMENT = {
    "reference_kind": "server_received_identity",
    "measurement_basis": "downloaded_original_buffer",
    "independent_digest_comparison": "not_performed",
    "external_original_reference_state": "unproven",
    "original_file_context_state": "unavailable",
    "reference_resolves_to_file": False,
}


class ReceivedFileMixin:
    @contextmanager
    def _received_file_context(self, excluded):
        old_state = self._capture_state
        state = self._provenance_context("add_artifact", excluded)
        if old_state and old_state["reasons"]:
            state["reasons"] = sorted(set(state["reasons"]) | set(old_state["reasons"]))
            state["domain"] = old_state["domain"] + (":caller_excluded" if excluded and "caller_excluded" not in old_state["reasons"] else "")
            state["authority_ref"] = old_state["authority_ref"]
        self._capture_state = state
        try:
            yield
        finally:
            self._capture_state = old_state

    def _received_file_payload(self, project_id, name, source_label, request_key,
                               expected_revision, mime_type=None, revision_request_id=None,
                               design_change=None, exclude_from_personalization=False, source_review=None, creative_relation=None, retention_mode=None):
        from .store import _identifier, _text, _revision, BrainStoreError
        from .host_files import checked_host_file_id
        if retention_mode not in (None,"archive_original","preview_only"):
            raise BrainStoreError("validation_error", "Choose a supported received-file retention mode")
        if retention_mode == "preview_only":
            from .display_preview_policy import require_display_preview_write
            require_display_preview_write()
        project_id = _identifier(project_id, "project_id")
        name = _text(name, "name", 200, trim=True)
        request_key = _text(_identifier(request_key, "request_key"), "request_key", 128)
        expected_revision = _revision(expected_revision)
        source_label = checked_host_file_id(source_label)
        source_label_digest = hashlib.sha256(source_label.encode()).hexdigest()
        if source_review is not None:
            from .artwork_source import checked_source_review, ArtworkSourceReview
            try:
                source_review = ArtworkSourceReview.model_validate(source_review).model_dump()
            except (ValueError, TypeError):
                raise BrainStoreError("validation_error", "Invalid artwork source review") from None
            source_review = checked_source_review(source_review,
                source_review["selected_source"]["content_sha256"], source_label_sha256=source_label_digest)
        if mime_type is not None and mime_type not in ("image/png", "image/jpeg"):
            raise BrainStoreError("validation_error", "File mode requires PNG/JPEG")
        if revision_request_id is not None:
            revision_request_id = _identifier(revision_request_id, "request_id")
        if design_change is not None:
            from .design_version import DesignChange
            try:
                design_change = DesignChange.model_validate(design_change).model_dump()
            except (TypeError, ValueError):
                raise BrainStoreError("validation_error", "Invalid design change assessment") from None
        if creative_relation is not None:
            from .creative_relations import checked_creative_relation
            creative_relation = checked_creative_relation(self, project_id, creative_relation)
        with self._received_file_context(exclude_from_personalization):
            self._project(project_id)
            self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            if request_key.startswith("wp:"):
                parts = request_key.split(":")
                if len(parts) != 3 or re.fullmatch(r"0|[1-9][0-9]{0,4}", parts[2]) is None:
                    raise BrainStoreError("validation_error", "Workspace slot key differs")
                record = self._presentation_record(project_id, parts[1])
                if record["creation_domain"] != self._provenance_domain():
                    raise BrainStoreError("provenance_excluded", "Workspace capture exclusion differs")
                if int(parts[2]) >= record["output_count"] or record["revision_request_id"] != revision_request_id:
                    raise BrainStoreError("evidence_mismatch", "Workspace output slot differs")
            base = None
            if revision_request_id is not None:
                request = self._workspace_request(revision_request_id, project_id)
                self._workspace_lineage(project_id, request_id=revision_request_id)
                self._provenance_require("revision_request", revision_request_id, allow_qa=True, purpose="task")
                base = {"artifact_id": request["artifact_id"], "sha256": request["artifact_sha256"]}
            elif design_change is not None:
                base = design_change.get("base")
            if creative_relation is not None:
                if base is not None and base != creative_relation["base"]:
                    raise BrainStoreError("evidence_mismatch", "Creative relation base differs from the exact file request base")
                base = creative_relation["base"]
            if base is not None:
                self._workspace_artifact(project_id, base["artifact_id"], base["sha256"])
                self._provenance_require("artifact", base["artifact_id"], allow_qa=True, purpose="task")
            return {
                "mode": "file_measured_v1", "tenant_id": self._tenant_id,
                "project_id": project_id, "name": name, "expected_revision": expected_revision,
                "source_label_sha256": hashlib.sha256(source_label.encode()).hexdigest(),
                "mime_type": mime_type, "revision_request_id": revision_request_id,
                "base": base, "design_change": design_change,
                "exclude_from_personalization": exclude_from_personalization,
                "provenance_domain": self._provenance_domain(),
                **({"source_review": source_review} if source_review is not None else {}),
                **({"creative_relation": creative_relation} if creative_relation is not None else {}),
                **({"retention_mode": "preview_only"} if retention_mode == "preview_only" else {}),
            }

    def _check_received_payload(self, payload):
        from .store import BrainStoreError
        keys = {"mode", "tenant_id", "project_id", "name", "expected_revision", "source_label_sha256",
                "mime_type", "revision_request_id", "base", "design_change",
                "exclude_from_personalization", "provenance_domain"}
        if (type(payload) is not dict or not keys <= set(payload) <= keys | {"source_review", "creative_relation", "retention_mode"} or payload["mode"] != "file_measured_v1"
                or payload["tenant_id"] != self._tenant_id):
            raise BrainStoreError("validation_error", "Invalid received-file request scope")
        if "retention_mode" in payload and payload["retention_mode"] != "preview_only":
            raise BrainStoreError("validation_error", "Received-file retention is not canonical")
        if payload.get("creative_relation") is not None:
            from .creative_relations import CreativeRelation
            try:
                relation = CreativeRelation.model_validate(payload["creative_relation"]).model_dump()
                if relation["base"] != payload["base"]:
                    raise ValueError
            except (ValueError, TypeError):
                raise BrainStoreError("validation_error", "Received creative relation base differs") from None
        # Recompute the scoped provenance and base on every read/commit. No
        # caller-provided context can weaken a stored exclusion or dependency.
        with self._received_file_context(payload["exclude_from_personalization"]):
            if self._provenance_domain() != payload["provenance_domain"]:
                raise BrainStoreError("idempotency_conflict", "Capture context changed")
            self._project(payload["project_id"])
            self._provenance_require("project_initial", payload["project_id"], allow_qa=True, purpose="task")
            if payload["revision_request_id"] is not None:
                request = self._workspace_request(payload["revision_request_id"], payload["project_id"])
                self._workspace_lineage(payload["project_id"], request_id=request["id"])
                base = {"artifact_id": request["artifact_id"], "sha256": request["artifact_sha256"]}
                if base != payload["base"]:
                    raise BrainStoreError("evidence_mismatch", "Exact revision base changed")
            if payload["base"] is not None:
                self._workspace_artifact(payload["project_id"], **{
                    "artifact_id": payload["base"]["artifact_id"], "sha256": payload["base"]["sha256"]})
                self._provenance_require("artifact", payload["base"]["artifact_id"], allow_qa=True, purpose="task")

    def _received_file_semantics(self, artifact):
        """Classify by mutually agreeing committed evidence, never URI syntax."""
        from .store import BrainStoreError
        artifact_id = artifact["id"]
        events = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? "
            "AND entity_type='artifact' AND entity_id=? AND event_type=? ORDER BY event_id LIMIT 2",
            (self._tenant_id, artifact["project_id"], artifact_id, FILE_EVENT)).fetchall()
        wrappers = self._db.execute("SELECT request_key,response_json FROM brain_idempotency WHERE tenant_id=? "
            "AND operation=? AND CASE WHEN json_valid(response_json) THEN json_extract(response_json,'$.identity.artifact_id') END=? LIMIT 2",
            (self._tenant_id, FILE_OPERATION, artifact_id)).fetchall()
        creation = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? "
            "AND entity_type='artifact' AND entity_id=? AND event_type='artifact_version_created' ORDER BY event_id LIMIT 1",
            (self._tenant_id, artifact["project_id"], artifact_id)).fetchone()
        try:
            created = json.loads(creation["payload_json"]) if creation else {}
            if type(created) is not dict:raise ValueError
        except (ValueError, TypeError):
            raise BrainStoreError("received_file_evidence_invalid", "Artifact creation evidence is invalid") from None
        marked = any(key in created for key in FILE_MEASUREMENT)
        pending = getattr(self, "_received_file_pending", None)
        constructing = bool(pending and self._db.in_transaction and
            pending == {"project_id": artifact["project_id"], "uri": artifact["uri"], "sha256": artifact["sha256"]})
        if not events and not wrappers:
            if constructing:return dict(FILE_MEASUREMENT)
            if not marked:return None
        try:
            if not marked or any(created.get(key) != value or type(created.get(key)) is not type(value) for key, value in FILE_MEASUREMENT.items()):
                raise ValueError
            if len(events) != 1 or len(wrappers) != 1:
                raise ValueError
            event = json.loads(events[0]["payload_json"])
            wrapper = json.loads(wrappers[0]["response_json"])
            identity = {"tenant_id": self._tenant_id, "project_id": artifact["project_id"],
                        "artifact_id": artifact_id, "sha256": artifact["sha256"], "uri": artifact["uri"]}
            key = wrappers[0]["request_key"]
            canonical = lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if (canonical(event) != canonical({"format": "idemind.received-file.v1", "identity": identity,
                          "request_key": key, "measurement": FILE_MEASUREMENT})
                    or canonical(wrapper) != canonical({"format": "idemind.received-file.v1", "identity": identity,
                                   "measurement": FILE_MEASUREMENT})):
                raise ValueError
            ordinary = self._db.execute("SELECT response_json FROM brain_idempotency WHERE tenant_id=? "
                "AND operation='add_artifact' AND request_key=?", (self._tenant_id, key)).fetchone()
            if ordinary is None:
                raise ValueError
            ordinary = json.loads(ordinary["response_json"])
            if type(ordinary) is not dict or any(ordinary.get(key) != value or type(ordinary.get(key)) is not type(value) for key, value in FILE_MEASUREMENT.items()):
                raise ValueError
            if any(ordinary.get(k) != artifact[k] for k in ("id", "project_id", "sha256", "uri")):
                raise ValueError
            if creation is None:
                raise ValueError
            if any(created.get(k) != artifact[k] for k in ("id", "project_id", "sha256", "uri")):
                raise ValueError
            return dict(FILE_MEASUREMENT)
        except (TypeError, ValueError, KeyError):
            raise BrainStoreError("received_file_evidence_invalid", "Received-file identity evidence is incomplete or inconsistent") from None

    def _received_file_replay(self, payload, request_key):
        from .store import BrainStoreError
        self._check_received_payload(payload)
        with self._received_file_context(payload["exclude_from_personalization"]):
            try:
                cached, _ = self._cached(FILE_OPERATION, request_key, payload)
                if cached is not None and type(cached) is not dict:raise ValueError
            except BrainStoreError:
                raise
            except (ValueError, TypeError, AttributeError):
                raise BrainStoreError("received_file_evidence_invalid", "Received-file receipt is invalid") from None
            ordinary = self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation='add_artifact' "
                "AND request_key=?", (self._tenant_id, request_key)).fetchone()
            if cached is None:
                if ordinary:
                    raise BrainStoreError("idempotency_conflict", "This key belongs to another registration mode")
                # An orphan identity event cannot be replayed as a fresh capture.
                if self._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND event_type=? "
                    "AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.request_key') END=? LIMIT 1", (self._tenant_id, FILE_EVENT, request_key)).fetchone():
                    raise BrainStoreError("received_file_evidence_invalid", "Registration receipt is unavailable")
                # Known base constraints precede source fetch only for fresh
                # requests. Historical initial/no-base receipts remain replayable.
                change = payload["design_change"]
                if change is not None:
                    if (payload["revision_request_id"] is not None and change["base"] is not None
                            and change["base"] != payload["base"]):
                        raise BrainStoreError("evidence_mismatch", "design_change base differs from the exact revision request")
                    if payload["base"] is None and self._db.execute(
                            "SELECT 1 FROM brain_artifacts WHERE tenant_id=? AND project_id=? LIMIT 1",
                            (self._tenant_id, payload["project_id"])).fetchone():
                        raise BrainStoreError("validation_error", "A later change assessment requires its exact base artifact and hash", field="design_change.base")
                return None
            identity = cached.get("identity", {})
            if type(identity) is not dict:
                raise BrainStoreError("received_file_evidence_invalid", "Received-file identity is invalid")
            project, artifact = self._workspace_artifact(payload["project_id"], identity.get("artifact_id"))
            self._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
            if self._received_file_semantics(artifact) != FILE_MEASUREMENT:
                raise BrainStoreError("received_file_evidence_invalid", "Received-file identity is unproven")
            capture = None
            if payload.get("retention_mode") == "preview_only" and (payload.get("source_review") or {}).get("role") != "reference_screenshot":
                display,key=self._received_display_binding(artifact,payload,request_key)
                capture = self._display_preview_replay(display,key)
                if capture is None:
                    raise BrainStoreError("display_preview_corrupt", "Received preview-only receipt has no permanent display page")
            result = self._artifact_dict(artifact)
            result["provenance"] = self._provenance_decision("artifact", artifact["id"])
            return {**result, **_sync_result(capture), **({"retention_mode":"preview_only"} if payload.get("retention_mode")=="preview_only" else {}), "revision_request_id": payload["revision_request_id"], "replay": True, "new_transport_verified": False,
                    "delivery": self._artifact_delivery(project["id"], artifact["id"], artifact["sha256"], payload["revision_request_id"])}

    def _commit_received_file(self, payload, request_key, prepared):
        from .store import BrainStoreError
        if type(payload) is dict and payload.get("creative_relation") is not None:
            from .display_preview_policy import require_creative_relation_write
            require_creative_relation_write()
        self._check_received_payload(payload)
        preview_only=payload.get("retention_mode")=="preview_only"
        if preview_only:
            from .display_preview_policy import require_display_preview_write
            require_display_preview_write()
            if type(prepared) is not dict or set(prepared)!={"original_sha256","preview","raster_dimensions"}:
                raise BrainStoreError("validation_error", "Preview-only preparation must not include retained original bytes")
        if (type(prepared) is not dict or set(prepared) - {"original_base64", "original_mime_type"} not in ({"original_sha256", "preview"}, {"original_sha256", "preview", "raster_dimensions"})
                or type(prepared["original_sha256"]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", prepared["original_sha256"]) is None):
            raise BrainStoreError("validation_error", "Received-file worker result is invalid")
        from .artwork_source import checked_source_review
        source_review = checked_source_review(payload.get("source_review"), prepared["original_sha256"],
            source_label_sha256=payload["source_label_sha256"])
        if "raster_dimensions" in prepared:
            from .raster_evidence import validate_measurement
            try:
                validate_measurement(prepared["raster_dimensions"], prepared["original_sha256"])
            except (ValueError, KeyError, TypeError):
                raise BrainStoreError("validation_error", "Received-file raster measurement is invalid") from None
        with self._received_file_context(payload["exclude_from_personalization"]), self._write():
            replay = self._received_file_replay(payload, request_key)
            if replay is not None:
                return replay
            self._check_revision(self._project(payload["project_id"]), payload["expected_revision"])
            logical_uri = "asset:idemind/received/" + uuid4().hex
            capture = None
            old_pending = getattr(self, "_received_file_pending", None)
            self._received_file_pending = {"project_id": payload["project_id"], "uri": logical_uri,
                                           "sha256": prepared["original_sha256"]}
            try:
                artifact = self.add_artifact(payload["project_id"], payload["name"], logical_uri,
                    prepared["original_sha256"], request_key, payload["expected_revision"],
                    revision_request_id=payload["revision_request_id"], design_change=payload["design_change"],
                    source_review=source_review,
                    **({"creative_relation": payload["creative_relation"]} if "creative_relation" in payload else {}),
                    exclude_from_personalization=payload["exclude_from_personalization"])
                # This preview is derived from exactly the worker-measured buffer.
                # No host source label is persisted as an original/editor reference.
                if source_review is None or source_review["role"] != "reference_screenshot":
                    if preview_only:
                        from .raster_evidence import save_raster_evidence
                        actual=self._get("brain_artifacts","artifact",artifact["id"])
                        save_raster_evidence(self,actual,prepared["raster_dimensions"])
                        display,key=self._received_display_binding(actual,payload,request_key)
                        capture = self._commit_display_preview(display,key,prepared["preview"])
                    elif "original_base64" in prepared:
                        self._archive_prepared_file(payload["project_id"], artifact["id"], prepared)
                    else:
                        self._save_verified_preview(payload["project_id"], artifact["id"], artifact["sha256"],
                            artifact["project_revision"], prepared["preview"], original_file_id=None,
                            raster_dimensions=prepared.get("raster_dimensions"))
            finally:
                self._received_file_pending = old_pending
            identity = {"tenant_id": self._tenant_id, "project_id": artifact["project_id"],
                        "artifact_id": artifact["id"], "sha256": artifact["sha256"], "uri": artifact["uri"]}
            receipt = {"format": "idemind.received-file.v1", "identity": identity, "measurement": FILE_MEASUREMENT}
            _, payload_hash = self._cached(FILE_OPERATION, request_key, payload)
            self._remember(FILE_OPERATION, request_key, payload_hash, receipt)
            self._event("artifact", artifact["id"], 1, FILE_EVENT,
                        {**receipt, "request_key": request_key}, artifact["project_id"])
            result = self._artifact_dict(self._get("brain_artifacts", "artifact", artifact["id"]))
            result["provenance"] = self._provenance_decision("artifact", artifact["id"])
            return {**result, **_sync_result(capture), **({"retention_mode":"preview_only"} if preview_only else {}), "revision_request_id": payload["revision_request_id"], "replay": False, "new_transport_verified": True,
                    "delivery": self._artifact_delivery(artifact["project_id"], artifact["id"], artifact["sha256"], payload["revision_request_id"])}

def _sync_result(capture):
    """Preserve the page verification receipt on initial capture and retries."""
    if not capture or "preview_sync" not in capture:
        return {}
    return {"preview_sync": capture["preview_sync"], "display_preview_coverage": capture["coverage"]}
