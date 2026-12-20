# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Reported Production-button intent bound to the existing canonical handoff.

This stores a UI-stage request, never cryptographic proof of a human click,
creative approval, a file grant or permission to run another host's tools.
The existing request table, handoff claim and result linkage remain authoritative.
"""
from __future__ import annotations

import json

OPERATION = "production_button_v1"
FORMAT = "idemind.production-button.v1"
BUTTON_TEXT = {"tr": "Production’a aktar", "en": "Send to production"}
_FIELDS = {"format", "schema_version", "request_id", "project_id", "artifact_id",
           "artifact_sha256", "observed_project_revision", "interface_locale",
           "button_label", "intent_source", "human_confirmation_verified"}


def _binding(store, request_id):
    from .workspace import digest, error
    row = store._db.execute(
        "SELECT payload_hash,response_json FROM brain_idempotency "
        "WHERE tenant_id=? AND operation=? AND request_key=?",
        (store._tenant_id, OPERATION, request_id)).fetchone()
    if row is None:
        raise error("production_request_required", "Use the Production button for this exact version before editable-file work")
    try:
        if len(row["response_json"].encode("utf-8")) > 4096:
            raise ValueError("budget")
        body = json.loads(row["response_json"])
        if (not isinstance(body, dict) or set(body) != _FIELDS
                or body["format"] != FORMAT or body["schema_version"] != 1
                or body["request_id"] != request_id
                or body["interface_locale"] not in BUTTON_TEXT
                or body["button_label"] != BUTTON_TEXT[body["interface_locale"]]
                or body["intent_source"] != "app_reported_production_button"
                or body["human_confirmation_verified"] is not False
                or digest(body) != row["payload_hash"]):
            raise ValueError("binding")
        events = store._db.execute(
            "SELECT payload_json FROM brain_events WHERE tenant_id=? "
            "AND entity_type='revision_request' AND entity_id=? "
            "AND project_id=? AND event_type='production_button_requested'",
            (store._tenant_id, request_id, body["project_id"])).fetchall()
        if len(events) != 1 or json.loads(events[0]["payload_json"]) != {
                "format": FORMAT, "binding_sha256": digest(body)}:
            raise ValueError("event")
        return body
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError):
        raise error("production_binding_invalid", "The Production-button binding cannot be verified") from None


def create_request(store, project_id, artifact_id, artifact_sha256,
                   observed_project_revision, request_key, interface_locale="tr"):
    from .workspace import digest, error
    if not isinstance(interface_locale, str) or interface_locale not in BUTTON_TEXT:
        raise error("validation_error", "Production button locale must be tr or en")
    # A caller cannot inject an implementation prompt into the user-role message.
    # Only the exact visible button label is canonical intent; policy stays in skills.
    with store._write():
        project, artifact = store._workspace_artifact(project_id, artifact_id, artifact_sha256)
        from .artwork_source import require_artwork_source
        require_artwork_source(store, artifact)
        request = store.create_revision_request(
            project_id, artifact_id, artifact_sha256, observed_project_revision,
            request_key, instruction=BUTTON_TEXT[interface_locale])
        body = {"format": FORMAT, "schema_version": 1, "request_id": request["id"],
                "project_id": project_id, "artifact_id": artifact_id,
                "artifact_sha256": artifact_sha256,
                "observed_project_revision": observed_project_revision,
                "interface_locale": interface_locale, "button_label": BUTTON_TEXT[interface_locale],
                "intent_source": "app_reported_production_button",
                "human_confirmation_verified": False}
        existing = store._db.execute(
            "SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",
            (store._tenant_id, OPERATION, request["id"])).fetchone()
        if existing:
            if _binding(store, request["id"]) != body:
                raise error("idempotency_conflict", "The Production request was already bound differently")
        else:
            # First creation is fresh; ordinary safe retries preserve their original
            # observed revision and cannot create a second click or handoff claim.
            store._check_revision(project, observed_project_revision)
            store._remember(OPERATION, request["id"], digest(body), body)
            store._event("revision_request", request["id"], project["revision"],
                         "production_button_requested",
                         {"format": FORMAT, "binding_sha256": digest(body)}, project_id=project_id)
        return read_request(store, request["id"], project_id, artifact_id, artifact_sha256)


def read_request(store, request_id, project_id, artifact_id, artifact_sha256,
                 observed_project_revision=None):
    from .workspace import error
    body = _binding(store, request_id)
    if (body["project_id"], body["artifact_id"], body["artifact_sha256"]) != (
            project_id, artifact_id, artifact_sha256):
        raise error("evidence_mismatch", "Production request differs from this exact selected version")
    canonical = store._canonical_revision_request(request_id, project_id, artifact_id, artifact_sha256)
    request = canonical["request"]
    if (request["instruction"] != body["button_label"] or request["kind"] != "revision"
            or request["interaction_id"] is not None or request["action_id"] is not None
            or request["project_revision"] != body["observed_project_revision"]):
        raise error("production_binding_invalid", "Production intent differs from its canonical handoff")
    project = store._project(project_id)
    if observed_project_revision is not None:
        store._check_revision(project, observed_project_revision)
    fresh = project["revision"] == body["observed_project_revision"]
    handed_off = request["status"] in {"uncertain", "transferred", "artifact_registered"}
    stage = ("result_available" if canonical["result_delivery"] is not None else
             "context_changed" if not fresh else "production_requested" if handed_off else
             "awaiting_handoff")
    return {"kind": "idemind.production-request", "schema_version": 1,
            "binding": body, "request": request,
            "current_project_revision": project["revision"], "context_current": fresh,
            "handoff_claimed": handed_off, "stage": stage,
            "editable_stage_request_present": fresh and handed_off,
            "result_delivery": canonical["result_delivery"],
            "authorizes_execution": False, "creative_approval": "unknown",
            "existing_user_authority": "unchanged_host_must_apply",
            "host_tool_enforcement": "not_provided"}
