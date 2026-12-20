# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Pure, bounded production assessment; never discovery, execution or permission.

Inputs describe one operation. Host reports are unverified even when fresh and
scope-matched. Registered identity, current preview bytes, original access,
visual fidelity and host delivery deliberately remain separate facts.
"""
from __future__ import annotations

import json
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Operation = Literal["image_generation", "creative_image_revision", "native_finishing_export"]
Provider = Literal["current_host_native", "adobe", "canva", "figma", "photoshop", "illustrator", "programmatic", "other"]
Digest = Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_-]+$")]
Revision = Annotated[int, Field(strict=True, ge=1, lt=2**63)]
MAX_INPUT_BYTES = 16384
OBSERVATION_MAX_AGE_SECONDS = 300


class BoundedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ArtifactRequirement(BoundedModel):
    artifact_id: Identifier
    sha256: Digest


class RequiredPixelDimensions(BoundedModel):
    # A request may exceed the current capture budget; retain the requirement
    # rather than silently replacing it with a supported size or aspect ratio.
    width: Annotated[int, Field(strict=True, ge=1, le=100000)]
    height: Annotated[int, Field(strict=True, ge=1, le=100000)]


class ProductionRequirements(BoundedModel):
    output_format: Literal["unspecified", "png", "jpeg", "svg", "pdf", "psd", "ai", "fig", "other"] = "unspecified"
    required_pixel_dimensions: RequiredPixelDimensions | None = None
    editable_required: bool = False
    # Caller report of a user request, never inferred from approval, an editor
    # preference, source structure, or the requested visual's intended use.
    work_file_request: Literal["not_requested", "explicit_user_request"] = "not_requested"
    preserve_exact_text: bool = True
    preserve_exact_logos: bool = True
    preserve_unrequested_regions: bool = True
    required_assets: Annotated[list[ArtifactRequirement], Field(max_length=8)] = Field(default_factory=list)
    finishing_provider: Provider | None = None
    # These are bounded host reports about this task, not stored preferences,
    # verified source inspection or authority to switch providers.
    task_kind: Literal["standalone_visual", "source_based_edit", "source_based_creation", "professional_production"] = "standalone_visual"
    source_structure: Literal["unknown", "raster", "editable_document", "vector", "layout", "structured_reference"] = "unknown"
    source_method: Provider | None = None
    source_roles: Annotated[list[Literal["design_reference", "production_asset", "working_original"]], Field(max_length=3)] = Field(default_factory=list)
    # Current task intent, not inferred merely from supplied inspiration. A
    # preserved template/asset can be reused for a visual without authoring a
    # new editable working file. This report does not prove source access/use.
    source_use: Literal["unspecified", "reference_only", "preserve_assets", "preserve_layout"] = "unspecified"
    # Task reports, not source inspection, engagement, actual reference use or creative QA.
    reference_intent: Literal["brief_led", "research_requested", "supplied_reference", "no_research", "not_applicable"] = "brief_led"
    inspiration_access: Literal["not_checked", "discovered", "inspected", "unavailable"] = "not_checked"
    # Only set from current user direction or an applicable scoped preference.
    reference_platform: Literal["pinterest", "behance", "other"] | None = None
    inspected_reference_platform: Literal["pinterest", "behance", "other", "supplied"] | None = None
    inspected_reference_role: Literal["design_reference", "product_example", "generated_scene"] | None = None
    reference_adaptation: Literal["mechanism", "close_structure"] = "mechanism"
    reference_engagement: Literal["preferred", "required", "not_required"] = "preferred"
    engagement_access: Literal["not_checked", "visible_metrics", "unavailable"] = "not_checked"
    visual_scope: Literal["full_composition", "asset_only"] = "full_composition"
    preview_scope: Literal["not_reviewed", "full_composition", "background_only"] = "not_reviewed"

    @model_validator(mode="after")
    def distinct_assets(self):
        if len(self.source_roles) != len(set(self.source_roles)):
            raise ValueError("Source roles must be distinct")
        ids = [asset.artifact_id for asset in self.required_assets]
        if len(ids) != len(set(ids)):
            raise ValueError("Required assets must be distinct")
        return self


class HostScope(BoundedModel):
    surface: Literal["chatgpt_web", "chatgpt_mobile", "chatgpt_desktop", "other"]
    # One-way non-secret scope fingerprints, never tokens, email, URLs or payloads.
    turn_fingerprint: Digest
    account_fingerprint: Digest
    exposure_fingerprint: Digest


class HostObservation(BoundedModel):
    scope: HostScope
    operation: Operation
    provider: Provider
    observed_at: Annotated[int, Field(strict=True, ge=0, le=4102444800)]
    evidence_kind: Literal["callable_tool_observed", "operation_reported_unavailable", "not_exposed_in_view", "connected_app_metadata", "historical_report", "not_checked"]
    result: Literal["available", "unavailable", "unknown"]

    @model_validator(mode="after")
    def consistent_result(self):
        expected = {"callable_tool_observed": "available", "operation_reported_unavailable": "unavailable",
                    "not_exposed_in_view": "unknown", "connected_app_metadata": "unknown", "not_checked": "unknown"}
        if self.evidence_kind in expected and self.result != expected[self.evidence_kind]:
            raise ValueError("Observation result contradicts its evidence kind")
        return self


class ChoiceReference(BoundedModel):
    kind: Literal["canonical_request", "project_source", "feedback"]
    id: Identifier
    revision: Revision
    sha256: Digest


class ProductionProviderChoice(BoundedModel):
    operation: Operation
    provider: Provider
    evidence_kind: Literal["current_user_statement", "canonical_request", "historical_reference", "not_provided"]
    turn_fingerprint: Digest | None = None
    reference: ChoiceReference | None = None

    @model_validator(mode="after")
    def consistent_reference(self):
        if self.evidence_kind == "current_user_statement":
            if self.reference is not None:
                raise ValueError("Current statement cannot claim a stored reference")
        elif self.evidence_kind == "canonical_request":
            if self.reference is None or self.reference.kind != "canonical_request" or self.turn_fingerprint is not None:
                raise ValueError("Canonical request choice needs its exact request reference")
        elif self.evidence_kind == "historical_reference":
            if self.reference is None or self.reference.kind == "canonical_request" or self.turn_fingerprint is not None:
                raise ValueError("Historical choice needs a scoped historical reference")
        elif self.reference is not None or self.turn_fingerprint is not None:
            raise ValueError("Missing evidence cannot carry a reference")
        return self


class ProductionContractInput(BoundedModel):
    operation: Operation
    project_id: Identifier | None = None
    revision_request_id: Identifier | None = None
    selected_artifact_id: Identifier | None = None
    base_sha256: Digest | None = None
    observed_project_revision: Revision | None = None
    requirements: ProductionRequirements = Field(default_factory=ProductionRequirements)
    provider_choice: ProductionProviderChoice | None = None
    current_host_scope: HostScope | None = None
    host_observation: HostObservation | None = None

    @model_validator(mode="after")
    def scoped_references(self):
        if self.project_id is None:
            if any(value is not None for value in
                    (self.revision_request_id, self.selected_artifact_id, self.base_sha256, self.observed_project_revision)) or self.requirements.required_assets or (self.provider_choice and self.provider_choice.reference):
                raise ValueError("Stored references and revisions require a confirmed project")
        if self.base_sha256 is not None and self.selected_artifact_id is None and self.revision_request_id is None:
            raise ValueError("Base hash requires an exact selected artifact or request")
        if self.operation == "image_generation" and any(value is not None for value in
                (self.revision_request_id, self.selected_artifact_id, self.base_sha256)):
            raise ValueError("Initial generation has no revision base; use required assets for references")
        if (self.operation == "native_finishing_export" and self.requirements.finishing_provider is not None
                and self.provider_choice is not None and self.provider_choice.operation == self.operation
                and self.provider_choice.provider != self.requirements.finishing_provider):
            raise ValueError("Same-phase finishing provider choices contradict the required finishing provider")
        return self


def parse_contract_input(arguments):
    """Shared strict validation for MCP and direct service calls; no raw error echo."""
    from .store import BrainStoreError
    try:
        if len(json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_INPUT_BYTES:
            raise ValueError("Oversize contract")
        return ProductionContractInput.model_validate(arguments)
    except (ValidationError, TypeError, ValueError, UnicodeError, OverflowError, RecursionError):
        raise BrainStoreError("validation_error", "Production contract needs bounded, operation-scoped inputs; no URLs, secrets or raw tool payloads") from None


def creative_entry_policy(inputs: ProductionContractInput):
    """Advisory task guidance; never inspect sources, research or generate images."""
    requirements = inputs.requirements
    new_visual = inputs.operation == "image_generation"
    visual_operation = inputs.operation in {"image_generation", "creative_image_revision"}
    visual_layout_reuse = requirements.source_use == "preserve_layout" and visual_operation
    required_asset_reference = requirements.source_use == "preserve_assets" and visual_operation
    # A preference for a source or a popularity requirement can constrain an
    # existing task. Incidental discovery alone never selects inspiration.
    scoped_reference = (requirements.reference_platform is not None
                        or requirements.reference_engagement == "required"
                        or requirements.source_use == "reference_only"
                        or requirements.reference_adaptation == "close_structure")
    if visual_operation and requirements.reference_intent == "research_requested":
        research_action = ("resolve_requested_research_before_dependent_composition"
                           if requirements.inspiration_access == "unavailable"
                           else "feed_inspected_reference_structure_into_generation_brief_and_supported_visual_input"
                           if requirements.inspiration_access == "inspected"
                           else "inspect_discovered_visual_and_original_source_before_composition"
                           if requirements.inspiration_access == "discovered"
                           else "research_requested_references_within_exact_source_and_locked_layout_scope")
    elif not new_visual:
        research_action = "preserve_exact_selected_source" if visual_operation else "follow_requested_source_production"
    elif requirements.reference_intent in {"no_research", "not_applicable"}:
        research_action = "follow_explicit_direction"
    elif requirements.reference_intent == "supplied_reference":
        research_action = ("resolve_required_reference_without_substitution"
                           if requirements.inspiration_access == "unavailable"
                           else "adapt_inspected_supplied_reference_to_current_brief"
                           if requirements.inspiration_access == "inspected"
                           else "inspect_supplied_visual_and_original_source")
    elif visual_layout_reuse:
        research_action = "preserve_required_layout_without_unrequested_reference_research"
    elif not scoped_reference:
        research_action = "compose_from_brief_without_reference_search"
    elif requirements.inspiration_access == "unavailable":
        research_action = "resolve_reference_gap_before_dependent_composition"
    elif requirements.inspiration_access == "inspected":
        research_action = "feed_inspected_reference_structure_into_generation_brief_and_supported_visual_input"
    elif requirements.inspiration_access == "discovered":
        research_action = "inspect_discovered_visual_and_original_source_before_composition"
    else:
        research_action = "resolve_scoped_reference_before_dependent_composition"

    engagement_requirement_applies = bool(visual_operation
        and requirements.reference_engagement == "required"
        and requirements.reference_intent not in {"no_research", "not_applicable"}
        and ((new_visual and not visual_layout_reuse)
             or requirements.reference_intent in {"research_requested", "supplied_reference"}))
    if (engagement_requirement_applies
            and (requirements.inspiration_access == "unavailable"
                 or (requirements.inspiration_access == "inspected"
                     and requirements.engagement_access != "visible_metrics"))):
        research_action = "resolve_required_engagement_evidence_before_dependent_composition"
    seeks_design = research_action not in {"compose_from_brief_without_reference_search",
        "follow_explicit_direction", "preserve_exact_selected_source",
        "follow_requested_source_production", "preserve_required_layout_without_unrequested_reference_research"}
    if seeks_design and requirements.inspiration_access == "inspected":
        if requirements.inspected_reference_role in {"product_example", "generated_scene"}:
            research_action = "inspect_creative_design_for_this_direction_before_composition"
        elif (requirements.reference_platform is not None and
                requirements.reference_platform != requirements.inspected_reference_platform):
            research_action = "resolve_requested_reference_platform_before_dependent_composition"

    if visual_layout_reuse:
        reference_action = "inspect_required_original_assets_and_template_before_dependent_changes"
    elif required_asset_reference:
        reference_action = "inspect_and_supply_actual_required_assets_through_supported_reference_input"
    else:
        reference_action = research_action

    complete_design = new_visual and requirements.visual_scope == "full_composition"
    return {
        "reference_action": reference_action,
        "research_is_universal_gate": False,
        "reference_platform": requirements.reference_platform,
        "inspected_reference_platform": requirements.inspected_reference_platform,
        "inspected_reference_role": requirements.inspected_reference_role,
        "reference_platform_basis": "caller_reported_current_direction_or_applicable_preference",
        "research_action": research_action,
        "research_explicitly_requested": bool(visual_operation and requirements.reference_intent == "research_requested"),
        "research_changes_locked_source_scope": False,
        "research_before_composition_by_default": False,
        "reference_checks_applicable": seeks_design,
        "reference_research_independent_of_required_assets": True,
        "reference_search_budget": {"initial_candidate_limit": 3, "selected_reference_limit": 1,
                                    "bounded_fallback_rounds": 1},
        "reference_adaptation": requirements.reference_adaptation,
        "reference_engagement_requirement": requirements.reference_engagement,
        "engagement_access_report": requirements.engagement_access,
        "verified_popularity_required": engagement_requirement_applies,
        "reference_feed": ["retain_selected_source_and_inspection_evidence",
                           "translate_hierarchy_composition_type_relationships_to_current_brief_brand_and_format",
                           "include_selected_mechanism_in_actual_generation_brief",
                           "bind_actual_visual_through_supported_reference_input_when_used",
                           "inspect_returned_composition_for_reference_structure_and_brand_fidelity"] if seeks_design else [],
        "research_execution_verified": False, "reference_feed_verified": False,
        "logo_selection_policy": {
            "current_explicit_variant_has_priority": True,
            "past_design_approval_is_brand_default_approval": False,
            "project_source_role_is_reuse_approval": False,
            "co_brand_campaign_event_and_anniversary_variants_require_matching_scope": True,
            "when_ambiguous": "resolve_current_brief_and_exact_variant_before_dependent_work",
        },
        "reference_checks": ["inspect_actual_visual_and_original_source",
                             "verify_visible_engagement_before_citing_it",
                             "popularity_is_not_suitability",
                             "adapt_mechanism_without_copying_source_assets_or_authorship",
                             "search_ranking_or_repinning_is_not_verified_engagement",
                             "retain_close_structural_adaptation_when_requested"] if seeks_design else [],
        "source_inspection_verified": False, "engagement_verified": False,
        "preview_action": ("reuse_exact_layout_change_only_requested_content"
                           if visual_layout_reuse
                           else "create_requested_visual_with_actual_required_asset_references" if required_asset_reference
                           else "complete_composition_before_visual_review"
                           if complete_design and requirements.preview_scope == "background_only"
                           else "inspect_existing_full_preview_and_continue_visual_review"
                           if complete_design and requirements.preview_scope == "full_composition"
                           else "create_and_show_full_composition" if complete_design
                           else "preserve_requested_visual_or_source_scope"),
        "full_composition_includes": ["intended_hierarchy", "content_placement", "type_and_image_relationship"],
        "preview_report": requirements.preview_scope, "visual_quality_verified": False,
        "preserve": ["required_copy_and_brand_assets", "actual_product_person_architecture",
                     "exact_selected_revision_source"],
        "missing_required_assets": "resolve_before_dependent_production_never_invent_lookalikes",
        "series_policy": ("preserve_supplied_layout_change_only_requested_content"
                          if requirements.source_use == "preserve_layout"
                          else "preserve_required_assets_vary_unconstrained_composition"
                          if requirements.source_use == "preserve_assets"
                          else "preserve_brand_constants_vary_compositions_without_fixed_template"),
        "source_use_report": requirements.source_use,
        "generation_scope": ("new_assets_only" if visual_layout_reuse and new_visual
                             else "requested_changes_only" if visual_layout_reuse
                             else "requested_visual_scope"),
        "source_reuse_verified": False,
        "style_defaults": [],
        "acceptance_goal": "fewer_wholesale_restarts_before_user_requests_only_small_changes",
        "measured_creative_improvement": None,
        "reports_verified": False, "authorizes_execution": False,
    }


def assess_production(inputs: ProductionContractInput, facts: dict, *, now: float):
    """Derive an assessment from already validated tenant-scoped store facts."""
    choice = inputs.provider_choice
    choice_state = "absent"
    choice_current = False
    if choice:
        if choice.operation != inputs.operation:
            choice_state = "different_operation"
        elif choice.evidence_kind == "current_user_statement":
            if choice.turn_fingerprint is None:
                # Do not require invented hashes or another user-confirmation
                # ritual just to represent a current explicit instruction.
                choice_current = True
                choice_state = "host_reported_current_choice_unscoped"
            else:
                choice_current = bool(inputs.current_host_scope and choice.turn_fingerprint == inputs.current_host_scope.turn_fingerprint)
                choice_state = "host_reported_current_choice" if choice_current else "unverified_scope"
        elif choice.evidence_kind == "canonical_request":
            choice_current = facts["choice_reference_verified"]
            choice_state = "reference_integrity_verified_interpretation_unverified" if choice_current else "unverified_reference"
        elif choice.evidence_kind == "historical_reference":
            choice_state = "historical_not_current_choice"
        else:
            choice_state = "unverified_reference"

    if choice_current:
        provider = choice.provider
        basis = "operation_specific_host_reported_choice"
    elif choice and choice.operation == inputs.operation:
        provider = None
        basis = "unresolved_explicit_choice"
    elif (inputs.operation == "creative_image_revision"
          and inputs.requirements.source_use == "preserve_layout"):
        # A derivative visual edit is not editable-file authoring. Use the
        # inspected source method without inventing a generation preference.
        provider = inputs.requirements.source_method
        basis = "source_preserving_visual_method_host_report" if provider else "inspect_source_structure_for_suitable_method"
    elif inputs.operation == "native_finishing_export":
        provider = inputs.requirements.finishing_provider
        basis = "reported_finishing_requirement" if provider else "finishing_tool_unspecified"
        if (provider is None and inputs.requirements.task_kind != "standalone_visual"
                and inputs.requirements.source_structure in {"editable_document", "vector", "layout", "structured_reference"}):
            provider = inputs.requirements.source_method
            basis = "source_informed_method_host_report" if provider else "inspect_source_structure_for_suitable_method"
    elif (inputs.operation == "creative_image_revision"
          and inputs.requirements.work_file_request == "explicit_user_request"
          and inputs.requirements.task_kind != "standalone_visual"
          and inputs.requirements.source_structure != "raster"):
        provider = inputs.requirements.source_method if inputs.requirements.source_structure != "unknown" else None
        basis = "source_informed_method_host_report" if provider else "inspect_source_structure_for_suitable_method"
    else:
        provider = "current_host_native"
        basis = "current_host_native_default"

    work_file_requested = inputs.requirements.work_file_request == "explicit_user_request"
    work_file_target = (inputs.requirements.editable_required
                        or inputs.requirements.output_format in {"psd", "ai", "fig", "svg"})
    # Defer only the proposed editable-production stage. A later work-file
    # requirement must never veto native image creation or visual revision.
    work_file_deferred = (inputs.operation == "native_finishing_export"
                          and work_file_target and not work_file_requested)
    if work_file_deferred:
        provider = None
        basis = "work_file_request_not_reported"

    observation = inputs.host_observation
    capability = {"state": "unknown", "reason": "not_observed", "server_verified": False,
                  "source": "host_reported", "observation": None, "scope_verified": False}
    if observation:
        capability["observation"] = observation.model_dump()
        age = now - observation.observed_at
        if not inputs.current_host_scope or observation.scope != inputs.current_host_scope:
            capability["reason"] = "scope_mismatch_or_missing"
        elif observation.operation != inputs.operation or observation.provider != provider:
            capability["reason"] = "operation_or_provider_mismatch"
        elif age < 0 or age > OBSERVATION_MAX_AGE_SECONDS:
            capability["reason"] = "future_or_stale_observation"
        elif observation.evidence_kind == "historical_report":
            capability["reason"] = "historical_not_current_capability"
        elif observation.evidence_kind in {"not_exposed_in_view", "connected_app_metadata", "not_checked"}:
            capability["reason"] = observation.evidence_kind
        else:
            capability.update(state="host_reported_" + observation.result, reason="fresh_matching_host_report")

    def prerequisite(kind, state, provenance):
        return {"kind": kind, "state": state, "provenance": provenance}

    base = facts["base_artifact"]
    result = facts["existing_result"]
    requirements = inputs.requirements.model_dump()
    from .raster_evidence import compare_required_pixels
    pixel_dimension_check = compare_required_pixels(requirements["required_pixel_dimensions"],
        facts.get("raster_measurement", {"state": "unknown", "reason": "not_measured"}),
        artifact=facts.get("dimension_artifact"), target_role=facts.get("dimension_target_role", "none"))
    prerequisites = [
        prerequisite("operation_route", "established" if provider else "missing", basis),
        prerequisite("current_brief", "established" if facts["current_brief"] and facts["current_brief"]["state"] == "selected" else "unknown", "scoped_store" if facts["project_id"] else "current_conversation_not_inspected"),
        prerequisite("original_identity", "established" if base or inputs.operation == "image_generation" else "unknown", "registered_identity" if base else "no_revision_base_required" if inputs.operation == "image_generation" else "exact_base_needed"),
        prerequisite("original_tool_access", "unknown", "retained_reference_is_not_editor_access"),
        prerequisite("required_assets", "established" if not requirements["required_assets"] or facts["assets_verified"] else "missing", "registered_identity_only"),
        prerequisite("exposed_operation", "unknown", "host_report_is_not_server_capability_verification"),
        prerequisite("format_editability", "unknown", "requires_actual_tool_and_output_inspection"),
        prerequisite("user_authorization", "unknown", "host_permissions_apply_no_approval_verified"),
        prerequisite("text_logo_region_fidelity", "unknown", "must_inspect_actual_output_against_brief_and_originals"),
        prerequisite("result_availability", "established" if result else "unknown", "same_request_registered_reference" if result else "no_production_invoked"),
    ]
    creative_entry = creative_entry_policy(inputs)
    # Recovery wins over suggestions to produce: never duplicate a canonical result.
    if result:
        next_check = "recover_same_request_result"
    elif work_file_deferred:
        next_check = "continue_visual_review_until_work_file_requested"
    elif not provider:
        next_check = ("inspect_actual_sources_and_reuse_suitable_workflow"
                      if basis == "inspect_source_structure_for_suitable_method"
                      else "clarify_operation_specific_provider_choice")
    elif inputs.operation != "image_generation" and not base:
        next_check = "resolve_exact_original"
    elif capability["state"] == "host_reported_unavailable":
        next_check = "request_user_choice_before_provider_substitution"
    # The provider is selected for the later operation. Surface the research,
    # inspection or input handoff first whenever the creative task calls for it.
    elif creative_entry["reference_checks_applicable"]:
        next_check = creative_entry["research_action"]
    elif (inputs.operation == "image_generation"
          and inputs.requirements.source_use == "preserve_layout"):
        next_check = ("verify_source_preview_method_and_access" if inputs.requirements.source_method
                      else "inspect_required_sources_and_choose_preserving_preview_method")
    elif (inputs.operation == "image_generation"
          and inputs.requirements.source_use == "preserve_assets"):
        next_check = "verify_required_asset_reference_handoff_and_actual_returned_asset"
    elif capability["state"] == "unknown":
        next_check = ("use_exposed_suitable_capability_directly"
                      if inputs.requirements.task_kind == "standalone_visual"
                      else "verify_source_appropriate_method_and_access")
    else:
        next_check = "verify_originals_format_and_host_authorization"
    return {
        "schema_version": 1, "operation": inputs.operation,
        "scope": {key: facts[key] for key in ("project_id", "brand_id", "observed_project_revision", "revision_request_id", "request_project_revision", "base_artifact", "current_brief")},
        "route_policy": {"required_provider_class": provider, "basis": basis,
                         "provider_choice_state": choice_state,
                         "reported_provider_choice": choice.model_dump() if choice else None,
                         "provider_choice_human_authorship_verified": False,
                         "provider_choice_currentness_verified": False,
                         "finishing_requirement": {"provider": requirements["finishing_provider"], "output_format": requirements["output_format"], "editable_required": requirements["editable_required"]},
                         "model_id": None, "model_selection": "latest_appropriate_available_in_current_host" if provider == "current_host_native" else "explicit_provider_capability_must_be_checked",
                         "silent_provider_substitution_allowed": False,
                         "task_kind": requirements["task_kind"],
                         "source_structure_report": requirements["source_structure"],
                         "source_method_report": requirements["source_method"],
                         "source_use_report": requirements["source_use"],
                         "source_preview_method_report": (requirements["source_method"]
                             if requirements["source_use"] == "preserve_layout" else None),
                         "source_inspection_verified": False,
                         "source_roles": requirements["source_roles"],
                         "source_rights_verified": False,
                         "reference_research_is_asset_license": False,
                         "assessment_required": False,
                         "catalog_search_required": False,
                         "working_file_setup_required": False,
                         "working_file_intent_is_approval": False},
        "work_file_stage": {"state": "explicitly_requested" if work_file_requested else "visual_review",
                            "request_source": "caller_reported_user_intent",
                            "user_request_verified": False,
                            "approval_implies_request": False,
                            "route_deferred": work_file_deferred,
                            "authorizes_execution": False},
        "requirements": requirements, "capability": capability, "prerequisites": prerequisites,
        "creative_entry": creative_entry,
        "pixel_dimension_check": pixel_dimension_check,
        "next_check": next_check, "existing_result": result, "delivery_evidence": facts["delivery_evidence"],
        "authorizes_execution": False, "existing_user_authority": "unchanged_host_must_apply", "production_invoked": False,
        "capability_claims_are_host_reported": True, "host_enforcement": False,
        "side_effects": {"assessor_writes": False, "provider_calls": False,
                         "storage_initialization": "existing_schema_validation_only_initialization_and_explicit_maintenance_separate"},
    }
