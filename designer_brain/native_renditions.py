# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Measured image renditions bound to caller-declared native originals.

The native bytes never reach this operation. Immutable events and request
receipts record that distinction; they are not original-file access evidence.
"""
from .selected_previews import live_condition, effective_expiry
import hashlib
import json
import time
from pathlib import PurePosixPath
from urllib.parse import urlsplit

OPERATION = "ingest_artifact_rendition_v1"
EVENT = "native_rendition_saved"
ORIGINAL_EVENT = "original_preview_verified_after_rendition"
TTL_SECONDS = 365 * 24 * 60 * 60
TENANT_LIMIT = 128
NATIVE_SUFFIXES = frozenset({".psd", ".psb", ".ai", ".indd", ".idml", ".pdf",
                           ".svg", ".pptx", ".docx", ".afdesign", ".afphoto"})


def _error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


class NativeRenditionMixin:
    def _rendition_payload(self, project_id, artifact_id, artifact_sha256,
                           expected_revision, request_key, source_label,
                           mime_type=None, exclude_from_personalization=False):
        from .store import _identifier, _revision, _sha256
        from .host_files import checked_host_file_id
        project_id = _identifier(project_id, "project_id")
        artifact_id = _identifier(artifact_id, "artifact_id")
        artifact_sha256 = _sha256(artifact_sha256, "artifact_sha256")
        _identifier(request_key, "request_key")
        expected_revision = _revision(expected_revision)
        source_label = checked_host_file_id(source_label)
        if mime_type not in (None, "image/png", "image/jpeg"):
            raise _error("validation_error", "A native rendition must be an actual PNG/JPEG")
        with self._received_file_context(exclude_from_personalization):
            _, source_artifact = self._workspace_artifact(project_id, artifact_id, artifact_sha256)
            from .artwork_source import require_artwork_source
            require_artwork_source(self, source_artifact)
            self._provenance_require("artifact", artifact_id, allow_qa=True, purpose="task")
            capture_reasons = set((self._capture_state or {}).get("reasons", []))
            original_reasons = set(self._provenance_decision("artifact",artifact_id)["exclusion_reasons"])
            if not capture_reasons <= original_reasons:
                # The cache inherits the original's provenance. Do not attach
                # excluded pixels to an eligible original or silently exclude
                # the user's existing artifact to make that attachment fit.
                raise _error("provenance_excluded", "Rendition capture exclusions differ from the original; the original remains unchanged")
            artifact = self._get("brain_artifacts", "artifact", artifact_id)
            suffixes = {PurePosixPath(artifact["name"].lower()).suffix,
                        PurePosixPath(urlsplit(artifact["uri"]).path.lower()).suffix}
            if not suffixes & NATIVE_SUFFIXES or self._received_file_semantics(artifact) is not None:
                raise _error("validation_error", "Use an existing registered native/editable original; PNG/JPEG originals use ingest_artifact_preview")
            producer = self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?",
                                       (self._tenant_id, artifact_id)).fetchone()
            if producer:
                self._workspace_lineage(project_id, request_id=producer["id"])
            return {"project_id": project_id, "artifact_id": artifact_id,
                    "artifact_sha256": artifact_sha256, "expected_revision": expected_revision,
                    "source_label_sha256": hashlib.sha256(source_label.encode()).hexdigest(),
                    "mime_type": mime_type, "exclude_from_personalization": exclude_from_personalization,
                    "provenance_domain": self._provenance_domain(), "tenant_id": self._tenant_id}

    def _rendition_replay(self, payload, request_key):
        with self._received_file_context(payload["exclude_from_personalization"]):
            return self._rendition_replay_scoped(payload, request_key)

    def _rendition_replay_scoped(self, payload, request_key):
        if payload["tenant_id"] != self._tenant_id or payload["provenance_domain"] != self._provenance_domain():
            raise _error("evidence_mismatch", "Rendition account/capture context differs")
        self._workspace_artifact(payload["project_id"], payload["artifact_id"], payload["artifact_sha256"])
        self._provenance_require("artifact", payload["artifact_id"], allow_qa=True, purpose="task")
        cached, _ = self._cached(OPERATION, request_key, payload)
        if cached is None:
            if self._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND event_type=? AND json_extract(payload_json,'$.request_key')=? LIMIT 1",
                                (self._tenant_id,EVENT,request_key)).fetchone():
                raise _error("native_rendition_evidence_invalid", "An existing rendition receipt is unavailable; do not capture it again")
            return None
        if type(cached) is not dict or cached.get("identity") != {
                "tenant_id": self._tenant_id, "project_id": payload["project_id"],
                "artifact_id": payload["artifact_id"], "artifact_sha256": payload["artifact_sha256"]}:
            raise _error("native_rendition_evidence_invalid", "Rendition receipt differs from its exact original")
        event = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND entity_type='artifact' AND entity_id=? AND event_type=? AND json_extract(payload_json,'$.request_key')=? ORDER BY event_id LIMIT 2",
                                 (self._tenant_id, payload["artifact_id"], EVENT, request_key)).fetchall()
        if len(event) != 1 or json.loads(event[0]["payload_json"]) != cached:
            raise _error("native_rendition_evidence_invalid", "Rendition receipt and immutable evidence differ")
        return self._rendition_result(cached, replay=True)

    def _rendition_result(self, receipt, *, replay):
        identity = receipt["identity"]
        _, artifact = self._workspace_artifact(identity["project_id"],identity["artifact_id"],identity["artifact_sha256"])
        archived = self._archived_file(artifact,"rendition")
        return {"artifact_id": identity["artifact_id"], "artifact_sha256": identity["artifact_sha256"],
                "preview_binding": "caller_declared_native_rendition",
                "original_bytes_verified": False, "source_bytes_measured": True,
                "native_source_access": "unverified", "visual_fidelity": "unknown",
                "rendition_sha256": receipt["rendition_sha256"], "preview_sha256": receipt["preview_sha256"],
                "expires_at": None if archived else receipt["expires_at"], "replay": replay,
                "retention": "until_account_deletion" if archived else "cache_ttl",
                "new_transport_verified": not replay, "rendered_verified": False,
                "original_file_context_state": "unavailable",
                "delivery": self._artifact_delivery(identity["project_id"], identity["artifact_id"], identity["artifact_sha256"])}

    def _commit_artifact_rendition(self, payload, request_key, prepared):
        from .workspace import PREVIEW_LIMIT
        from .store import _sha256
        if type(prepared) is not dict or set(prepared) - {"original_base64", "original_mime_type"} not in ({"original_sha256", "preview"}, {"original_sha256", "preview", "raster_dimensions"}):
            raise _error("validation_error", "Rendition worker result is invalid")
        measured = _sha256(prepared["original_sha256"], "rendition_sha256")
        if "raster_dimensions" in prepared:
            from .raster_evidence import validate_measurement
            try:
                validate_measurement(prepared["raster_dimensions"], measured)
            except (ValueError, KeyError, TypeError):
                raise _error("validation_error", "Rendition raster measurement is invalid") from None
        with self._received_file_context(payload["exclude_from_personalization"]), self._write():
            if payload["tenant_id"] != self._tenant_id or payload["provenance_domain"] != self._provenance_domain():
                raise _error("evidence_mismatch", "Rendition account/capture context differs")
            replay = self._rendition_replay(payload, request_key)
            if replay is not None:
                return replay
            self._check_revision(self._project(payload["project_id"]), payload["expected_revision"])
            now = time.time()
            # Refuse capacity instead of silently removing working/final previews.
            current = self._db.execute("SELECT 1 FROM brain_workspace_previews WHERE tenant_id=? AND artifact_id=? AND " + live_condition() + "",
                                       (self._tenant_id, payload["artifact_id"], now)).fetchone()
            if current is None and "original_base64" not in prepared:
                count = self._db.execute("SELECT COUNT(*),COUNT(CASE WHEN project_id=? THEN 1 END) FROM brain_workspace_previews WHERE tenant_id=? AND " + live_condition() + "",
                                         (payload["project_id"], self._tenant_id, now)).fetchone()
                if count[0] >= TENANT_LIMIT or count[1] >= PREVIEW_LIMIT:
                    raise _error("resource_limit", "Saved preview capacity reached; existing previews remain intact")
            identity = {key: payload[key] for key in ("tenant_id", "project_id", "artifact_id", "artifact_sha256")}
            receipt = {"format": "idemind.native-rendition.v1", "identity": identity,
                       "request_key": request_key, "rendition_sha256": measured,
                       "preview_sha256": prepared["preview"]["sha256"],
                       "created_at": now, "expires_at": now + TTL_SECONDS}
            _, payload_hash = self._cached(OPERATION, request_key, payload)
            self._remember(OPERATION, request_key, payload_hash, receipt)
            self._event("artifact", payload["artifact_id"], 1, EVENT, receipt, payload["project_id"])
            if "original_base64" in prepared:
                self._archive_prepared_file(payload["project_id"], payload["artifact_id"], prepared, role="rendition")
            else:
                self._save_verified_preview(payload["project_id"], payload["artifact_id"], payload["artifact_sha256"],
                                            payload["expected_revision"], prepared["preview"], _rendition=receipt,
                                            raster_dimensions=prepared.get("raster_dimensions"))
            return self._rendition_result(receipt, replay=False)

    def _native_rendition_for_preview(self, artifact, preview):
        """Match the current cache row, not an earlier rendition of this artifact."""
        if preview is None:
            return None
        events = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND entity_type='artifact' AND entity_id=? AND event_type=? AND json_extract(payload_json,'$.created_at')=? ORDER BY event_id LIMIT 2",
                                  (self._tenant_id, artifact["id"], EVENT, preview["created_at"])).fetchall()
        if not events:
            if self._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND entity_type='artifact' AND entity_id=? AND event_type=? LIMIT 1",
                                (self._tenant_id, artifact["id"], EVENT)).fetchone():
                # A later actual-original ingest has its own exact evidence.
                # Missing/mutated rendition timestamps must not become an
                # inferred original-verification claim.
                originals = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND entity_type='artifact' AND entity_id=? AND event_type=? AND json_extract(payload_json,'$.created_at')=? ORDER BY event_id LIMIT 2",
                                             (self._tenant_id, artifact["id"], ORIGINAL_EVENT, preview["created_at"])).fetchall()
                wanted = {"artifact_sha256": artifact["sha256"], "preview_sha256": preview["preview_sha256"],
                          "created_at": preview["created_at"], "expires_at": preview["expires_at"]}
                if len(originals) != 1 or json.loads(originals[0]["payload_json"]) != wanted:
                    raise _error("native_rendition_evidence_invalid", "Current preview has no matching verification evidence")
            return None
        try:
            if len(events) != 1:
                raise ValueError
            record = json.loads(events[0]["payload_json"])
            identity = {"tenant_id": self._tenant_id, "project_id": artifact["project_id"],
                        "artifact_id": artifact["id"], "artifact_sha256": artifact["sha256"]}
            if (record["format"] != "idemind.native-rendition.v1" or record["identity"] != identity
                    or record["preview_sha256"] != preview["preview_sha256"]
                    or record["expires_at"] != preview["expires_at"]):
                raise ValueError
            cached = self._db.execute("SELECT response_json FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",
                                      (self._tenant_id, OPERATION, record["request_key"])).fetchone()
            if cached is None or json.loads(cached["response_json"]) != record:
                raise ValueError
            return record
        except (KeyError, ValueError, TypeError):
            raise _error("native_rendition_evidence_invalid", "Current rendition provenance is inconsistent") from None
