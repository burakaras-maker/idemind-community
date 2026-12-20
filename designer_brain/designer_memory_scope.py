# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Read-only applicability for newly captured project-derived personal preferences.

Legacy project-derived records keep their rows/history but require scope
evidence for cross-project use. Personal-note preferences remain personal. Mixed/old readers ignore this contract: release HOLD until
all serving readers enforce it. Note spans are evidence, not authenticated intent.
"""
import json
from .memory_scope import checked_authority, _validate_stored_authority, _sha, MAX_BYTES

EVENT = "designer_memory_scope_recorded_v1"
FORMAT = "idemind.designer-memory-scope.v1"


def prepare_authority(store, source_kind, value):
    from .store import BrainStoreError
    if source_kind == "designer_note":
        if value is not None:
            raise BrainStoreError("validation_error", "Personal-note preferences already have personal scope")
        return None
    return checked_authority(store, value) if value is not None else None


def save_scope(store, memory, authority):
    if memory["source_kind"] == "designer_note":
        return
    payload = {"format": FORMAT, "memory_id": memory["id"],
               "source_project_id": memory["source_project_id"],
               "source_brand_id": memory["source_brand_id"],
               "statement_sha256": _sha(memory["statement"]), "authority": authority}
    store._event("designer_memory", memory["id"], 1, EVENT, payload, memory["source_project_id"])


def applicability(store, memory):
    common = {"semantic_scope_verified": False, "human_review_verified": False,
              "asset_reuse_authorized": False}
    if memory["source_kind"] == "designer_note":
        return {**common, "state": "personal_note", "effective_scope": "personal"}
    rows = store._db.execute(
        "SELECT revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
        "FROM brain_events WHERE tenant_id=? AND entity_type='designer_memory' AND entity_id=? "
        "AND event_type=? ORDER BY event_id DESC LIMIT 2",
        (MAX_BYTES, store.tenant_id, memory["id"], EVENT)).fetchall()
    if not rows:
        return {**common, "state": "legacy_project_scope_unverified", "effective_scope": "project",
                "effective_project_id": memory["source_project_id"]}
    restricted = {**common, "state": "project_derived", "effective_scope": "project",
                  "effective_project_id": memory["source_project_id"]}
    from .store import BrainStoreError, _json
    try:
        if len(rows) != 1 or rows[0]["revision"] != 1:
            raise ValueError
        value = json.loads(rows[0]["payload_json"])
        if (type(value) is not dict or set(value) != {"format", "memory_id", "source_project_id", "source_brand_id", "statement_sha256", "authority"}
                or value["format"] != FORMAT or value["memory_id"] != memory["id"]
                or value["source_project_id"] != memory["source_project_id"]
                or value["source_brand_id"] != memory["source_brand_id"]
                or value["statement_sha256"] != _sha(memory["statement"])
                or _json(value) != rows[0]["payload_json"]):
            raise ValueError
        if value["authority"] is None:
            return restricted
        _validate_stored_authority(store, value["authority"])
    except (ValueError, TypeError, KeyError, BrainStoreError):
        return {**restricted, "state": "scope_evidence_unavailable"}
    return {**common, "state": "explicit_personal_scope_evidence", "effective_scope": "personal",
            "authority_note_id": value["authority"]["id"],
            "authority_revision": value["authority"]["revision"],
            "authority_basis": "exact_caller_selected_note; interpretation_not_verified"}


def eligible(store, memory, project_id):
    state = applicability(store, memory)
    return state["effective_scope"] == "personal" or (project_id is not None
        and state.get("effective_project_id") == project_id)


def sql_eligible(store, memory_id, project_id):
    memory = store._get("brain_designer_memories", "designer_memory", memory_id)
    return int(eligible(store, memory, project_id))
