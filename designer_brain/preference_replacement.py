# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit pair replacement, never inferred conflict resolution or human proof.

The content-minimal receipt is an operation link, not evidence ancestry. Actual
state changes still run through the existing wrapped review/forget operations.
"""
from __future__ import annotations

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from .preference_scope import PreferenceScope


class ReplacementMeaning(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    statement: Annotated[str, Field(min_length=1, max_length=4000)]
    category: Literal["visual_preference", "decision_principle", "workflow"]
    applies_when: Annotated[str, Field(min_length=1, max_length=1000)]
    preference_scope: PreferenceScope | None


class PreferenceReplacementDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    action: Literal["replace"]
    old: ReplacementMeaning
    new: ReplacementMeaning


def replace_preference(store, old_memory_id, new_memory_id, old_expected_revision,
                       new_expected_revision, decision, request_key):
    from .store import BrainStoreError, _identifier, _revision, _text

    old_memory_id = _identifier(old_memory_id, "old_memory_id")
    new_memory_id = _identifier(new_memory_id, "new_memory_id")
    if old_memory_id == new_memory_id:
        raise BrainStoreError("validation_error", "Replacement needs two distinct personal memory IDs")
    old_expected_revision = _revision(old_expected_revision)
    new_expected_revision = _revision(new_expected_revision)
    try:
        if not isinstance(decision, dict):
            raise ValueError("Decision must be an object")
        decision = PreferenceReplacementDecision.model_validate(decision).model_dump()
    except (ValidationError, ValueError, TypeError):
        raise BrainStoreError("validation_error", "An explicit replace decision must include exact old and new meaning, applicability and typed scope", field="decision") from None
    raw_key = _identifier(_text(request_key, "request_key", 128), "request_key")
    try:
        key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    except UnicodeError:
        raise BrainStoreError("validation_error", "request_key must contain valid Unicode", field="request_key") from None
    operation = "replace_designer_memory"
    payload = {"version": 1, "old_memory_id": old_memory_id, "new_memory_id": new_memory_id,
               "old_expected_revision": old_expected_revision, "new_expected_revision": new_expected_revision,
               "decision": decision}
    with store._write():
        cached, payload_hash = store._cached(operation, key, payload)
        if cached is not None and cached.get("receipt_kind") != "designer_memory_replacement":
            # Source erasure replaces linked receipts with the existing source
            # tombstone. Never interpret that tombstone as approval or restore it.
            raise BrainStoreError("source_deleted", "Evidence for this replacement receipt was deleted")
        old = store._get("brain_designer_memories", "designer_memory", old_memory_id)
        new = store._get("brain_designer_memories", "designer_memory", new_memory_id)
        for row in (old, new):
            store._provenance_require("designer_memory", row["id"])
        if cached is None:
            store._check_revision(old, old_expected_revision)
            store._check_revision(new, new_expected_revision)
            if old["status"] != "active" or new["status"] != "candidate":
                raise BrainStoreError("invalid_state", "Replacement requires an active old preference and an inactive new candidate")
            for label, row in (("old", old), ("new", new)):
                meaning = {k: row[k] for k in ("statement", "category", "applies_when")}
                meaning["preference_scope"] = store._preference_scope(row["id"])
                if decision[label] != meaning:
                    raise BrainStoreError("evidence_mismatch", "Replacement decision differs from the exact proposed meaning, applicability or scope", field="decision." + label)
            # Nested wrappers enforce provenance, QA refusal, revision checks,
            # workspace invalidation and source-linked audit as before. A later
            # failure rolls back all transition/provenance/receipt writes.
            forgotten = store.forget_designer_memory(old_memory_id, old_expected_revision)
            approved = store.review_designer_memory(new_memory_id, "approve", new_expected_revision)
            cached = {"receipt_kind": "designer_memory_replacement", "version": 1,
                      "old": {"id": old_memory_id, "revision": forgotten["revision"]},
                      "new": {"id": new_memory_id, "revision": approved["revision"]},
                      "decision_source": "explicit_api_call", "human_review_verified": False,
                      "scope_human_intent_verified": False}
            store._event("designer_memory_replacement", new_memory_id, approved["revision"],
                         "designer_memory_replaced", cached)
            event_id = store._db.execute("SELECT last_insert_rowid()").fetchone()[0]
            store._remember(operation, key, payload_hash, cached)
            # The link/cache contain no statement/quote/source hash. Still bind
            # both sides to normal source cleanup so either erasure tombstones
            # this historical operation without creating a new evidence edge.
            for row in (old, new):
                for source_id, event_table, request_table in (
                    (row["source_id"], "brain_source_event_refs", "brain_source_request_refs"),
                    (row["source_designer_note_id"], "brain_designer_note_event_refs", "brain_designer_note_request_refs"),
                ):
                    if source_id is not None:
                        store._db.execute(f"INSERT OR IGNORE INTO {event_table} VALUES(?,?,?)", (store.tenant_id, source_id, event_id))
                        store._db.execute(f"INSERT OR IGNORE INTO {request_table} VALUES(?,?,?,?)", (store.tenant_id, source_id, operation, key))
            replayed = False
        else:
            replayed = True
        current = {}
        for label, ident in (("old", old_memory_id), ("new", new_memory_id)):
            row = store._get("brain_designer_memories", "designer_memory", ident)
            current[label] = {"id": ident, "status": row["status"], "revision": row["revision"]}
        return {"receipt": cached, "replayed": replayed, "applied_now": not replayed,
                "receipt_is_current_authorization": False, "current": current,
                "decision_source": "explicit_api_call", "human_review_verified": False,
                "scope_human_intent_verified": False}
