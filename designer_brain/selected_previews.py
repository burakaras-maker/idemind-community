# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Retain exact selected lightweight pixels inside existing preview quotas.

An immutable receipt pins a live cache row to one explicit working/final choice.
Reads never create/renew receipts. Releasing the choice releases protection;
ordinary expiry then applies. No original bytes, file archive or new table.
"""
import time

EVENT = "selected_preview_retained"
DISPLAY_EXPIRY = 253402300799.0  # finite UI representation: while this choice remains active
TENANT_LIMIT = 128


def pin_condition(alias="brain_workspace_previews"):
    if alias not in {"brain_workspace_previews", "p"}:
        raise ValueError("Unknown internal preview alias")
    p = alias
    doc = "CASE WHEN json_valid(e.payload_json) THEN e.payload_json ELSE '{}' END"
    def field(name):
        return f"json_extract({doc},'$.{name}')"
    def kind(name):
        return f"json_type({doc},'$.{name}')"
    return f"""EXISTS (SELECT 1 FROM brain_events e
      WHERE e.tenant_id={p}.tenant_id AND e.project_id={p}.project_id
      AND e.entity_type='artifact' AND e.entity_id={p}.artifact_id AND e.revision=1
      AND e.event_type='{EVENT}' AND {field('format')}='idemind.selected-preview.v1'
      AND {kind('format')}='text' AND {kind('role')}='text'
      AND {kind('artifact_sha256')}='text' AND {kind('preview_sha256')}='text'
      AND {kind('cache_created_at')} IN ('integer','real') AND {kind('cache_expires_at')} IN ('integer','real')
      AND {field('artifact_sha256')}={p}.artifact_sha256
      AND {field('preview_sha256')}={p}.preview_sha256
      AND {field('cache_created_at')}={p}.created_at AND {field('cache_expires_at')}={p}.expires_at
      AND (({field('role')}='working' AND {kind('selection_version')}='integer' AND EXISTS (
        SELECT 1 FROM brain_working_selections w WHERE w.tenant_id={p}.tenant_id
        AND w.project_id={p}.project_id AND w.artifact_id={p}.artifact_id
        AND w.artifact_sha256={p}.artifact_sha256 AND w.status='active'
        AND w.version={field('selection_version')}))
      OR ({field('role')}='final' AND {kind('selection_trace_id')}='text' AND EXISTS (
        SELECT 1 FROM brain_design_traces t WHERE t.tenant_id={p}.tenant_id
        AND t.project_id={p}.project_id AND t.id={field('selection_trace_id')}
        AND t.artifact_id={p}.artifact_id AND t.status='recorded' AND t.selection_outcome='final_selected'
        AND t.created_project_revision=(SELECT MAX(last.created_project_revision)
          FROM brain_design_traces last WHERE last.tenant_id=t.tenant_id AND last.project_id=t.project_id
          AND last.selection_outcome IN ('final_selected','reopened'))))))"""


def live_condition(alias="brain_workspace_previews"):
    return f"({alias}.expires_at>? OR {pin_condition(alias)})"


def effective_expiry(db, preview):
    pinned = db.execute("SELECT 1 FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=? AND " + pin_condition(),
        (preview["tenant_id"], preview["project_id"], preview["artifact_id"], preview["artifact_sha256"])).fetchone()
    return DISPLAY_EXPIRY if pinned else preview["expires_at"]


def capture_live_preview(store, project_id, artifact_id):
    """Internal transaction-local witness before a selection pointer changes."""
    if not store._db.in_transaction:
        raise RuntimeError("Preview selection witnesses require an active write transaction")
    preview = store._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND " + live_condition(),
        (store._tenant_id, project_id, artifact_id, time.time())).fetchone()
    if preview is None or store._artifact_delivery(project_id, artifact_id, preview['artifact_sha256'])['preview']['state'] != 'hash_verified':
        return None
    return dict(preview)


def retain_selected_preview(store, project_id, artifact_id, *, prior_live=None):
    """Called only inside existing selection/capture writes, on actual live pixels."""
    if not store._db.in_transaction:
        raise RuntimeError("Preview retention requires an active write transaction")
    from .store import BrainStoreError
    from .workspace import PREVIEW_LIMIT
    preview = store._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=?",
        (store._tenant_id, project_id, artifact_id)).fetchone()
    if preview is None:
        return
    # Only the exact already-verified row witnessed in this same transaction can
    # bridge a pointer change. Expired unselected rows cannot acquire a pin.
    if prior_live != dict(preview) and capture_live_preview(store, project_id, artifact_id) is None:
        return
    counts = store._db.execute("SELECT COUNT(*),COUNT(CASE WHEN project_id=? THEN 1 END) FROM brain_workspace_previews WHERE tenant_id=? AND " + live_condition(),
        (project_id, store._tenant_id, time.time())).fetchone()
    currently_live = store._db.execute("SELECT 1 FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND " + live_condition(),
        (store._tenant_id, project_id, artifact_id, time.time())).fetchone()
    added = 0 if currently_live else 1
    if counts[0] + added > TENANT_LIMIT or counts[1] + added > PREVIEW_LIMIT:
        raise BrainStoreError("resource_limit", "Selected-preview capacity reached; existing choices and pixels remain intact")
    roles = []
    working = store._working_selection(project_id)
    if working and working["status"] == "active" and working["artifact_id"] == artifact_id and working["artifact_sha256"] == preview["artifact_sha256"]:
        roles.append({"role": "working", "selection_version": working["version"]})
    final = store._db.execute("SELECT * FROM brain_design_traces WHERE tenant_id=? AND project_id=? AND selection_outcome IN ('final_selected','reopened') ORDER BY created_project_revision DESC LIMIT 1",
        (store._tenant_id, project_id)).fetchone()
    if final and final["status"] == "recorded" and final["selection_outcome"] == "final_selected" and final["artifact_id"] == artifact_id:
        roles.append({"role": "final", "selection_trace_id": final["id"]})
    for role in roles:
        receipt = {"format": "idemind.selected-preview.v1", "artifact_sha256": preview["artifact_sha256"],
                   "preview_sha256": preview["preview_sha256"], "cache_created_at": preview["created_at"],
                   "cache_expires_at": preview["expires_at"], **role}
        from .store import _json
        if store._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_id=? AND event_type=? AND payload_json=? LIMIT 1",
            (store._tenant_id, project_id, artifact_id, EVENT, _json(receipt))).fetchone() is None:
            store._event("artifact", artifact_id, 1, EVENT, receipt, project_id)
