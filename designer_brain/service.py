# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""One authorization/dispatch boundary shared by MCP and the local development CLI."""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path

from .store import BrainStore, BrainStoreError
from .features import LEARNING_OPERATIONS, learning_enabled


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    scopes: frozenset[str]


# tool -> store method, required scope
OPERATIONS = {
    "list_brands": ("list_brands", "design:read"),
    "create_brand": ("create_brand", "design:write"),
    "resolve_brand": ("resolve_brand", "design:read"),
    "start_project": ("start_project", "design:write"),
    "list_projects": ("list_projects", "design:read"),
    "get_process_metrics": ("get_process_metrics", "design:read"),
    "get_project": ("get_project", "design:read"),
    "get_project_organization": ("get_project_organization", "design:read"),
    "set_project_organization": ("set_project_organization", "design:write"),
    "set_artifact_panel_state": ("set_artifact_panel_state", "design:write"),
    "list_archived_artifacts": ("list_archived_artifacts", "design:read"),
    "set_presentation_display": ("set_presentation_display", "design:write"),
    "record_artifact_document_display": ("record_artifact_document_display", "design:write"),
    "select_project_brief": ("select_project_brief", "design:write"),
    "get_artifact": ("get_artifact", "design:read"),
    "list_artworks": ("list_artworks", "design:read"),
    "get_artwork_file": ("get_artwork_file", "design:read"),
    "archive_artifact_file": ("verify_preview_target", "design:write"),
    "classify_artifact_reference": ("classify_artifact_reference", "design:write"),
    "get_artifact_delivery": ("get_artifact_delivery", "design:read"),
    "get_feedback": ("get_feedback", "design:read"),
    "get_design_context": ("get_context", "design:read"),
    "get_production_contract": ("get_production_contract", "design:read"),
    "register_artifact": ("add_artifact", "design:write"),
    "compose_design_interaction": ("compose_design_interaction", "design:write"),
    "list_revision_drafts": ("list_revision_drafts", "design:read"),
    "read_revision_draft": ("read_revision_draft", "design:read"),
    "upsert_revision_draft": ("upsert_revision_draft", "design:write"),
    "clear_revision_draft": ("clear_revision_draft", "design:write"),
    "create_revision_request": ("create_revision_request", "design:write"),
    "get_revision_request": ("get_revision_request", "design:read"),
    "create_production_request": ("create_production_request", "design:write"),
    "get_production_request": ("get_production_request", "design:read"),
    "begin_revision_handoff": ("begin_revision_handoff", "design:write"),
    "record_revision_handoff": ("record_revision_handoff", "design:write"),
    "record_workspace_response": ("record_workspace_response", "design:write"),
    "get_workspace_card": ("get_workspace_card", "design:read"),
    "get_design_workspace": ("get_design_workspace", "design:read"),
    "prepare_creative_workspace": ("prepare_creative_workspace", "design:write"),
    "get_creative_presentation": ("get_creative_presentation", "design:read"),
    "list_creative_presentations": ("list_creative_presentations", "design:read"),
    "set_working_artifact": ("set_working_artifact", "design:write"),
    "ingest_artifact_preview": ("verify_preview_target", "design:write"),
    "ingest_artifact_rendition": ("verify_preview_target", "design:write"),
    "ingest_artifact_display_preview": ("verify_preview_target", "design:write"),
    "get_artifact_preview_page": ("get_artifact_preview_page", "design:read"),
    "get_artifact_preview_manifest": ("get_artifact_preview_manifest", "design:read"),
    "get_artifact_preview_document": ("get_artifact_preview_document", "design:read"),
    "annotate_historical_feedback": ("annotate_historical_feedback", "design:memory"),
    "record_feedback": ("record_feedback", "design:write"),
    "record_design_trace": ("record_design_trace", "design:write"),
    "get_design_trace": ("get_design_trace", "design:read"),
    "list_design_traces": ("list_design_traces", "design:read"),
    "propose_memory": ("propose_memory", "design:write"),
    "review_memory": ("review_memory", "design:memory"),
    "forget_memory": ("forget_memory", "design:memory"),
    "register_project_source": ("register_project_source", "design:write"),
    "get_project_source": ("get_project_source", "design:read"),
    "propose_source_memory": ("propose_source_memory", "design:write"),
    "delete_project_source": ("delete_project_source", "design:memory"),
    "register_designer_note": ("register_designer_note", "design:write"),
    "get_designer_note": ("get_designer_note", "design:read"),
    "delete_designer_note": ("delete_designer_note", "design:memory"),
    "propose_designer_memory": ("propose_designer_memory", "design:write"),
    "list_designer_memories": ("list_designer_memories", "design:read"),
    "get_designer_memory": ("get_designer_memory", "design:read"),
    "review_designer_memory": ("review_designer_memory", "design:memory"),
    "forget_designer_memory": ("forget_designer_memory", "design:memory"),
    "replace_designer_memory": ("replace_designer_memory", "design:memory"),
    "propose_learning_candidate": ("propose_learning_candidate", "design:write"),
    "get_learning_candidate": ("get_learning_candidate", "design:read"),
    "plan_learning_evaluation": ("plan_learning_evaluation", "design:write"),
    "get_learning_evaluation": ("get_learning_evaluation", "design:read"),
    "evaluate_learning_candidate": ("evaluate_learning_candidate", "design:write"),
    "review_learning_candidate": ("review_learning_candidate", "design:memory"),
    "rollback_learning_candidate": ("rollback_learning_candidate", "design:memory"),
}


# These reads return no workspace content, or validate their bounded output roots
# in get_design_workspace. Writes, learning, exports and maintenance retain the
# constructor's default full validation. This is not a schema/auth fast path.
BOUNDED_WORKSPACE_READS = frozenset({
    "list_brands", "resolve_brand", "list_projects", "get_project", "get_workspace_card", "get_process_metrics",
    "list_revision_drafts", "read_revision_draft",
    "get_artifact", "get_artifact_delivery", "get_revision_request", "get_production_request", "get_feedback", "get_design_context", "get_project_source",
    "get_designer_note", "list_designer_memories", "get_designer_memory",
    "get_design_trace", "list_design_traces", "get_design_workspace", "get_creative_presentation", "list_creative_presentations",
})


class ServiceError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def dispatch(db_path: Path, principal: Principal, tool: str, arguments: dict):
    if tool not in OPERATIONS:
        raise ServiceError("unknown_tool", "Unknown design operation")
    method_name, scope = OPERATIONS[tool]
    if not principal.tenant_id or scope not in principal.scopes or "design:read" not in principal.scopes:
        raise ServiceError("insufficient_scope", "This operation needs an additional account permission")
    if not isinstance(arguments, dict):
        raise ServiceError("validation_error", "Tool arguments must be an object")
    if tool in LEARNING_OPERATIONS and not learning_enabled():
        raise ServiceError("feature_disabled", "Learning is temporarily unavailable; existing design work remains available")
    from .lineage import validate_dispatch_context
    validate_dispatch_context(principal.tenant_id, method_name)
    # Do not silently ignore unknown arguments, especially tenant/account overrides.
    try:
        inspect.signature(getattr(BrainStore, method_name)).bind(None, **arguments)
    except TypeError:
        raise ServiceError("validation_error", "Arguments do not match this operation") from None
    store = BrainStore(db_path, principal.tenant_id,
                       validate_workspace=tool not in BOUNDED_WORKSPACE_READS)
    try:
        if tool != "get_design_context" or not arguments.get("project_id") or "design:memory" not in principal.scopes:
            return getattr(store, method_name)(**arguments)

        from .continuity import decision_evidence, handoff, visible_item
        from .lineage import _provenance__snapshot
        from .studio.library import context

        # Read the chosen version and cited decision from one design database snapshot.
        # Studio's separate review store cannot change that choice or grant permission.
        with _provenance__snapshot(store):
            result = store.get_context(**arguments)
            evidence = decision_evidence(store, result)
        project_id = arguments["project_id"]
        extra = context(db_path, principal.tenant_id, project_id,
                        lambda item: visible_item(store, project_id, item))
        if extra:
            result["studio"] = extra
        result["continuity"] = handoff(result, evidence=evidence)
        return result
    finally:
        store.close()
