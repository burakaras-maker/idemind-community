# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Identity-bound, caller-reported source review; never a semantic classifier.

Hashes identify attachment handles separately from their actual file contents.
No attachment token, URL, filename heuristic or original-authenticity claim is
stored. Old registrations remain unassessed and keep their existing behavior.
"""
from __future__ import annotations
from .selected_previews import live_condition, effective_expiry

import json
import hashlib
import base64
import re
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class SourceFingerprint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    attachment_sha256: Digest
    content_sha256: Digest


class ArtworkSourceReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    role: Literal["reference_screenshot", "recovered_artwork"]
    source_kind: Literal["artwork", "gallery_screenshot", "chat_screenshot", "unknown"]
    selected_source: SourceFingerprint
    inspected_source: SourceFingerprint | None
    reference: SourceFingerprint | None = None
    inspected_reference: SourceFingerprint | None = None
    reference_kind: Literal["artwork", "gallery_screenshot", "chat_screenshot", "unknown"] = "unknown"
    visual_match: Literal["match", "mismatch", "unavailable"] = "unavailable"


def checked_source_review(value, candidate_sha256, *, source_label_sha256=None):
    """Validate reported inspection against exact identities, not their names.

Only file-measured registration independently binds the attachment fingerprint;
both routes retain caller-reported visual matching and unverified authenticity.
"""
    if value is None:
        return None
    from .store import BrainStoreError
    try:
        review = ArtworkSourceReview.model_validate(value).model_dump()
    except (TypeError, ValueError):
        raise BrainStoreError("validation_error", "Invalid bounded artwork source review", field="source_review") from None
    source = review["selected_source"]
    if (review["inspected_source"] != source or source["content_sha256"] != candidate_sha256
            or source_label_sha256 is not None and source["attachment_sha256"] != source_label_sha256):
        raise BrainStoreError("artwork_source_unavailable", "The selected and inspected attachment identities or bytes differ; retain the reference and recover the exact source")
    if review["role"] == "reference_screenshot":
        if review["source_kind"] not in {"gallery_screenshot", "chat_screenshot"}:
            raise BrainStoreError("artwork_source_unavailable", "A screenshot reference must remain a declared screenshot")
    elif (review["source_kind"] != "artwork" or review["visual_match"] != "match"
          or review["reference_kind"] == "unknown"
          or review["reference"] is None or review["reference"] != review["inspected_reference"]
          or review["reference_kind"] != "artwork" and (
              source["attachment_sha256"] == review["reference"]["attachment_sha256"]
              or source["content_sha256"] == review["reference"]["content_sha256"])):
        raise BrainStoreError("artwork_source_unavailable", "The actual artwork and selected reference need an exact reported pixel comparison; no substitute artwork is available")
    return review


def source_review_for_artifact(store, artifact):
    """Read only the original identity-bound creation event, without writes."""
    classification = store._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' AND entity_id=? AND event_type='artifact_reference_classified' ORDER BY event_id LIMIT 2",
        (store._tenant_id,artifact["project_id"],artifact["id"])).fetchall()
    if classification:
        try:
            if len(classification)!=1 or len(classification[0]["payload_json"].encode())>16384:raise ValueError
            record = json.loads(classification[0]["payload_json"])
            if (record.get("format")!="idemind.artifact-reference.v1" or record.get("project_id")!=artifact["project_id"]
                    or record.get("artifact_id")!=artifact["id"] or record.get("artifact_sha256")!=artifact["sha256"]
                    or record.get("source_kind") not in {"chat_screenshot","gallery_screenshot"}
                    or record.get("basis")!="caller_reported_observation"):raise ValueError
            return {"role":"reference_screenshot","source_kind":record["source_kind"],"reference_classification":record}
        except (ValueError,TypeError,KeyError):
            return {"invalid":True}
    event = store._db.execute(
        "SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? "
        "AND entity_type='artifact' AND entity_id=? AND revision=1 "
        "AND event_type='artifact_version_created' ORDER BY event_id LIMIT 1",
        (store._tenant_id, artifact["project_id"], artifact["id"])).fetchone()
    if event is None:
        return None
    try:
        if len(event["payload_json"].encode("utf-8")) > 16384:
            raise ValueError
        payload = json.loads(event["payload_json"])
        if type(payload) is not dict:
            raise ValueError
        if "source_review" not in payload:
            return None
        if payload["source_review"] is None:
            raise ValueError
        if any(payload.get(k) != artifact[k] for k in
               ("id", "brand_id", "project_id", "sha256", "uri", "name", "project_revision")):
            raise ValueError
        return checked_source_review(payload["source_review"], artifact["sha256"])
    except (ValueError, TypeError, KeyError):
        return {"invalid": True}


def source_assurance(review):
    state = ("unassessed" if review is None else "unavailable" if review.get("invalid")
             else "reference_only" if review["role"] == "reference_screenshot" else "visual_match_reported")
    return {"state": state, "role": review["role"] if review and "role" in review else "unknown",
            "visual_match_basis": "caller_reported_pixel_inspection" if state == "visual_match_reported" else "unavailable",
            "original_recovery_verified": False, "semantic_verified": False,
            "authorizes_execution": False}


def require_source_file_identity(artifact, file_id):
    """Bind a reviewed candidate to the actual official source-file handle."""
    review = artifact.get("source_review")
    if (artifact.get("source_assurance",{}).get("state") in {"reference_only","unavailable"}
            or review is not None and (not isinstance(review,dict) or review.get("role") == "reference_screenshot"
                or not isinstance(review.get("selected_source"),dict)
                or hashlib.sha256(file_id.encode("utf-8")).hexdigest() != review["selected_source"].get("attachment_sha256"))):
        from .store import BrainStoreError
        raise BrainStoreError("artwork_source_unavailable", "The actual source-file attachment differs from the inspected candidate")


def recovered_preview_binding(store, artifact):
    """Bounded read of the exact saved preview; no new app permission.

The desktop controller can compare this digest after its own byte validation.
No file token, URL, image bytes or expiry extension is returned or written.
"""
    if not artwork_presentation_allowed(store, artifact):
        return None
    try:
        # Canonical durable readers verify the tenant/artifact/source hash and
        # saved pixels. Do not call the workspace resolver here: its artwork
        # validation materializes this same artifact metadata recursively.
        preview = store._archived_preview(artifact)
        if preview is None:
            display = store._saved_display_preview(artifact)
            preview = display["preview"] if display else None
        durable = preview is not None
        if durable:
            data_url, digest, expires_at = preview["data_url"], preview["sha256"], None
        else:
            row = store._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=? AND " + live_condition() + "",
                (store._tenant_id, artifact["project_id"], artifact["id"], artifact["sha256"], time.time())).fetchone()
            if row is None:
                return None
            store._native_rendition_for_preview(artifact, row)
            data_url, digest, expires_at = row["data_url"], row["preview_sha256"], effective_expiry(store._db, row)
        if len(data_url) > 4 * ((1_000_000 + 2) // 3) + 32 or re.fullmatch(r"data:image/(png|jpeg);base64,[A-Za-z0-9+/]+={0,2}", data_url) is None:
            return None
        pixels = base64.b64decode(data_url.split(",", 1)[1], validate=True)
        if not 0 < len(pixels) <= 1_000_000 or hashlib.sha256(pixels).hexdigest() != digest:
            return None
        return {"sha256": digest, "expires_at": expires_at,
                **({"retention": "until_account_deletion"} if durable else {})}
    except (ValueError, TypeError, KeyError):
        return None


def artwork_presentation_allowed(store, artifact):
    return source_assurance(source_review_for_artifact(store, artifact))["state"] not in {"reference_only", "unavailable"}


def require_artwork_source(store, artifact):
    if not artwork_presentation_allowed(store, artifact):
        from .store import BrainStoreError
        raise BrainStoreError("artwork_source_unavailable", "This record is a screenshot reference or has unavailable source evidence; keep it as a reference, not production artwork")
