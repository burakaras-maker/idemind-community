# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit evidence for widening project-derived memory to brand scope.

No migration or history rewrite. Legacy brand records keep their recorded scope,
but are usable only in their originating project until separately reproposed with
current scope evidence. Exact note bytes establish a reference, not human intent.
"""
from __future__ import annotations

import hashlib
import json

EVENT = "memory_scope_authorized_v1"
FORMAT = "idemind.memory-scope.v1"
MAX_BYTES = 4096
REF_FIELDS = {"id", "revision", "text_sha256", "start", "end", "quote"}
STORED_FIELDS = (REF_FIELDS - {"quote"}) | {"quote_sha256"}


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fail(code, text):
    from .store import BrainStoreError
    raise BrainStoreError(code, text)


def checked_authority(store, value):
    """Validate a selected, current, ordinary designer-note span, inside a tx."""
    from .store import _identifier, _revision, _sha256, _text
    if type(value) is not dict or set(value) != REF_FIELDS:
        _fail("validation_error", "Brand scope needs an exact designer-note reference")
    ident = _identifier(value["id"], "id")
    revision = _revision(value["revision"])
    digest = _sha256(value["text_sha256"], "text_sha256")
    quote = _text(value["quote"], "quote", 4000, multiline=True)
    start, end = value["start"], value["end"]
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        _fail("validation_error", "Scope authority needs a nonempty Unicode code-point span")
    ref = dict(id=ident, revision=revision, text_sha256=digest, start=start, end=end,
               quote_sha256=_sha(quote))
    _validate_stored_authority(store, ref)
    return ref


def _validate_stored_authority(store, ref):
    from .store import _identifier, _revision, _sha256
    if type(ref) is not dict or set(ref) != STORED_FIELDS:
        _fail("scope_authority_invalid", "Saved scope evidence is invalid")
    _identifier(ref["id"], "id")
    _revision(ref["revision"])
    _sha256(ref["text_sha256"], "text_sha256")
    _sha256(ref["quote_sha256"], "quote_sha256")
    start, end = ref["start"], ref["end"]
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        _fail("scope_authority_invalid", "Saved scope evidence span is invalid")
    note = store._get("brain_designer_notes", "designer_note", ref["id"])
    if (note["status"] != "active" or note["revision"] != ref["revision"]
            or note["text_sha256"] != ref["text_sha256"]
            or end > len(note["selected_text"]) or end - start > 4000
            or _sha(note["selected_text"][start:end]) != ref["quote_sha256"]):
        _fail("scope_authority_invalid", "Scope evidence was withdrawn or differs from its exact note")
    # QA/excluded content cannot become ordinary authority by being copied into
    # an otherwise eligible memory. This is rechecked on every applicability use.
    store._provenance_require("designer_note", ref["id"], ref["revision"])


def save_authority(store, memory, ref):
    if ref is None:
        return
    payload = {"format": FORMAT, "memory_id": memory["id"], "brand_id": memory["brand_id"],
               "source_project_id": memory["source_project_id"],
               "statement_sha256": _sha(memory["statement"]), "authority": ref}
    # Hash/span metadata only. No note text survives note deletion in this event.
    store._event("memory", memory["id"], 1, EVENT, payload, memory["source_project_id"])


def applicability(store, memory):
    common = {"recorded_scope": "project" if memory["project_id"] else "brand",
              "semantic_scope_verified": False, "human_review_verified": False,
              "asset_reuse_authorized": False, "source_project_id": memory["source_project_id"]}
    if memory["project_id"] is not None:
        return {**common, "state": "project_scoped", "effective_scope": "project",
                "effective_project_id": memory["project_id"]}
    rows = store._db.execute(
        "SELECT revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
        "FROM brain_events WHERE tenant_id=? AND entity_type='memory' AND entity_id=? "
        "AND event_type=? ORDER BY event_id DESC LIMIT 2",
        (MAX_BYTES, store.tenant_id, memory["id"], EVENT)).fetchall()
    if not rows:
        return {**common, "state": "legacy_scope_unverified", "effective_scope": "project",
                "effective_project_id": memory["source_project_id"], "brand_scope_withheld": True}
    from .store import BrainStoreError, _json
    try:
        if len(rows) != 1 or rows[0]["revision"] != 1:
            raise ValueError
        value = json.loads(rows[0]["payload_json"])
        if (type(value) is not dict or set(value) != {"format", "memory_id", "brand_id", "source_project_id", "statement_sha256", "authority"}
                or value["format"] != FORMAT or value["memory_id"] != memory["id"]
                or value["brand_id"] != memory["brand_id"]
                or value["source_project_id"] != memory["source_project_id"]
                or value["statement_sha256"] != _sha(memory["statement"])
                or _json(value) != rows[0]["payload_json"]):
            raise ValueError
        _validate_stored_authority(store, value["authority"])
    except (ValueError, TypeError, KeyError, BrainStoreError):
        return {**common, "state": "scope_evidence_unavailable", "effective_scope": None,
                "effective_project_id": None, "brand_scope_withheld": True}
    return {**common, "state": "explicit_brand_scope_evidence", "effective_scope": "brand",
            "effective_project_id": None, "brand_scope_withheld": False,
            "authority_note_id": value["authority"]["id"], "authority_revision": value["authority"]["revision"],
            "authority_basis": "exact_caller_selected_note; interpretation_not_verified"}


def eligible(store, memory, project_id):
    state = applicability(store, memory)
    return (state["effective_scope"] == "brand" or project_id is not None
            and state["effective_scope"] == "project" and state["effective_project_id"] == project_id)


def prepare_authority(store, brand_id, project_id, value):
    if project_id is not None:
        if value is not None:
            _fail("validation_error", "Exact-project memory does not require wider scope authority")
        return None
    if value is None:
        _fail("scope_review_required", "Brand-wide memory needs a selected explicit owner scope statement; project feedback alone is insufficient")
    store._brand(brand_id)
    return checked_authority(store, value)
