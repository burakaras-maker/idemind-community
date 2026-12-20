# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Exact decoded-raster geometry; no file access, approval or readiness claim.

The bounded image worker measures the received image before preview resizing.
An original and a native file's rendition have separate evidence subjects.
Receipts use existing storage and never alter legacy file/rendition receipts.
"""
import hashlib
import json
import re
import sqlite3

POLICY = "pillow_exif_transpose_v1"
OPERATION = "artifact_raster_dimensions_v1"
EVENTS = {"original": "original_raster_dimensions_measured",
          "native_rendition": "rendition_raster_dimensions_measured"}
MAX_PIXELS = 20_000_000
_SHA = re.compile(r"[0-9a-f]{64}")


def validate_measurement(value, expected_sha256):
    """Validate private worker evidence, never caller-reported output geometry."""
    keys = {"schema_version", "basis", "source_sha256", "encoded", "display", "measurement_policy"}
    if (type(value) is not dict or set(value) != keys
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or value["basis"] != "decoded_source_bytes" or value["measurement_policy"] != POLICY
            or type(value["source_sha256"]) is not str or _SHA.fullmatch(value["source_sha256"]) is None
            or value["source_sha256"] != expected_sha256):
        raise ValueError("Invalid raster measurement")
    for size in (value["encoded"], value["display"]):
        if (type(size) is not dict or set(size) != {"width", "height"}
                or any(type(size[key]) is not int or not 1 <= size[key] <= MAX_PIXELS for key in size)
                or size["width"] * size["height"] > MAX_PIXELS):
            raise ValueError("Invalid raster dimensions")
    encoded, display = value["encoded"], value["display"]
    if (display["width"], display["height"]) not in {
            (encoded["width"], encoded["height"]), (encoded["height"], encoded["width"])}:
        raise ValueError("EXIF orientation cannot resize pixels")
    return {**value, "encoded": dict(encoded), "display": dict(display)}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _identity(store, artifact):
    return {"tenant_id": store._tenant_id, "project_id": artifact["project_id"],
            "artifact_id": artifact["id"], "artifact_sha256": artifact["sha256"]}


def _key(identity, subject, source_sha256):
    return _digest({"identity": identity, "subject": subject,
                    "source_sha256": source_sha256, "measurement_policy": POLICY})


def _invalid():
    from .store import BrainStoreError
    return BrainStoreError("raster_dimensions_evidence_invalid", "Measured raster evidence differs from its exact source")


def _read(store, artifact, subject, source_sha256):
    identity = _identity(store, artifact)
    key = _key(identity, subject, source_sha256)
    try:
        cached = store._db.execute(
            "SELECT payload_hash,response_json FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",
            (store._tenant_id, OPERATION, key)).fetchone()
        events = store._db.execute(
            "SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' "
            "AND entity_id=? AND event_type=? AND json_extract(payload_json,'$.request_key')=? ORDER BY event_id LIMIT 2",
            (store._tenant_id, artifact["project_id"], artifact["id"], EVENTS[subject], key)).fetchall()
        if cached is None and not events:
            return None
        if cached is None or len(events) != 1:
            raise ValueError
        receipt, event = json.loads(cached["response_json"]), json.loads(events[0]["payload_json"])
        if (type(receipt) is not dict or set(receipt) != {"format", "identity", "subject", "measurement", "request_key"}
                or receipt["format"] != "idemind.raster-dimensions.v1" or receipt["identity"] != identity
                or receipt["subject"] != subject or receipt["request_key"] != key
                or _canonical(event) != _canonical(receipt) or cached["payload_hash"] != _digest(receipt)):
            raise ValueError
        return validate_measurement(receipt["measurement"], source_sha256)
    except (ValueError, KeyError, TypeError, sqlite3.DatabaseError):
        raise _invalid() from None


def save_raster_evidence(store, artifact, measurement, *, subject="original"):
    """Internal ingest-only seam; its caller owns source verification and commit."""
    from .store import BrainStoreError
    if not store._db.in_transaction or subject not in EVENTS:
        raise BrainStoreError("validation_error", "Raster measurement requires the scoped ingest transaction")
    # Recheck the exact tenant/project/hash instead of accepting an arbitrary row.
    _, artifact = store._workspace_artifact(artifact["project_id"], artifact["id"], artifact["sha256"])
    try:
        source_sha256 = artifact["sha256"] if subject == "original" else measurement["source_sha256"]
        measurement = validate_measurement(measurement, source_sha256)
    except (ValueError, KeyError, TypeError):
        raise BrainStoreError("validation_error", "Invalid measured raster evidence") from None
    existing = _read(store, artifact, subject, source_sha256)
    if existing is not None:
        if existing != measurement:
            raise _invalid()
        return
    identity = _identity(store, artifact)
    key = _key(identity, subject, source_sha256)
    receipt = {"format": "idemind.raster-dimensions.v1", "identity": identity,
               "subject": subject, "measurement": measurement, "request_key": key}
    store._remember(OPERATION, key, _digest(receipt), receipt)
    store._event("artifact", artifact["id"], 1, EVENTS[subject], receipt, artifact["project_id"])


def read_raster_evidence(store, artifact, *, rendition_sha256=None):
    # Geometry is durable evidence for immutable source bytes, independent of an
    # expired/missing display cache. A rendition never establishes native size.
    _, artifact = store._workspace_artifact(artifact["project_id"], artifact["id"], artifact["sha256"])
    def view(subject, source_sha256):
        measured = _read(store, artifact, subject, source_sha256) if source_sha256 else None
        return {"state": "measured", **measured} if measured else {"state": "unknown", "reason": "not_measured"}
    return {"schema_version": 1, "original": view("original", artifact["sha256"]),
            "rendition": view("native_rendition", rendition_sha256)}


def compare_required_pixels(required, measurement, *, artifact=None, target_role="none"):
    """Compare this caller's current pixel requirement; it is not brief proof."""
    status = "not_requested" if required is None else "unknown"
    if required is not None and measurement.get("state") == "measured":
        status = "matched" if required == measurement["display"] else "mismatched"
    return {"status": status, "required": required,
            "requirement_source": "caller_reported_current_operation" if required is not None else None,
            "comparison_basis": "exif_oriented_pixels", "target_role": target_role,
            "artifact": artifact, "measured": measurement,
            "authorizes_execution": False, "creative_fidelity": "unknown", "print_readiness": "unknown"}
