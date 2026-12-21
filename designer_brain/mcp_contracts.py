# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Validated MCP values and the compact artwork reply shared by registration modules."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .design_version import DesignVersion
from .layout_feedback import ElementRole, LayoutRelation
from .production_contract import Digest as ProductionDigest
from .store import BrainStoreError

Identifier = Annotated[str, Field(min_length=1, max_length=200)]
SnapshotToken = Annotated[str, Field(min_length=68, max_length=68, pattern=r"^ws1:[0-9a-f]{64}$")]
ShortText = Annotated[str, Field(min_length=1, max_length=200)]
UserText = Annotated[str, Field(min_length=1, max_length=12000)]
WorkspaceResponseText = Annotated[
    str,
    Field(
        min_length=1,
        max_length=2000,
        description="Short host-reported explanation, at most 2000 Unicode code points; server validates nonempty text and trims surrounding whitespace. Not proof of creative completion.",
    ),
]
RevisionInstructionText = Annotated[
    str,
    Field(
        min_length=1,
        max_length=3100,
        description="Exact direct revision text, at most 3100 Unicode code points; do not truncate. The panel composer keeps its separate 2000-character limit.",
    ),
]
Revision = Annotated[int, Field(strict=True, ge=1)]
RequestKey = Annotated[str, Field(min_length=1, max_length=128)]
WorkspaceIdentifier = Annotated[
    str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
]


_SOURCE_ERROR_FIELDS = frozenset(
    {
        "project_id",
        "title",
        "kind",
        "reference_uri",
        "original_sha256",
        "selected_text",
        "request_key",
        "expected_revision",
        "source_date",
        "speaker_role",
        "exclude_from_personalization",
    }
)


def _safe_error_details(name, exc):
    """Expose allowlisted source and media diagnostics, never paths or raw inputs."""
    if isinstance(exc, BrainStoreError) and exc.code == "archive_capacity":
        value = exc.details.get("media_capacity")
        if type(value) is dict:
            numeric = (
                "account_used_bytes",
                "account_limit_bytes",
                "account_remaining_bytes",
                "required_bytes",
            )
            reasons = value.get("reasons")
            if (
                all(type(value.get(key)) is int and 0 <= value[key] < 2**63 for key in numeric)
                and type(reasons) is list
                and 1 <= len(reasons) <= 3
                and all(
                    type(reason) is str
                    and reason
                    in {"account_capacity", "service_capacity", "disk_headroom", "disk_headroom_unknown"}
                    for reason in reasons
                )
            ):
                return {
                    "media_capacity": {
                        **{key: value[key] for key in numeric},
                        "reasons": reasons,
                        "fits_now": False,
                        "reservation_created": False,
                        "existing_media_preserved": True,
                        "retry_unchanged_upload": False,
                    }
                }
        return {}
    if name != "register_project_source" or not isinstance(exc, BrainStoreError):
        return {}
    details = exc.details
    if type(details) is not dict:
        return {}
    safe = {}
    field = details.get("field")
    if exc.code == "validation_error" and type(field) is str and field in _SOURCE_ERROR_FIELDS:
        safe["field"] = field
    if exc.code == "revision_conflict":
        for key in ("expected_revision", "current_revision"):
            value = details.get(key)
            if type(value) is int and 1 <= value < 2**63:
                safe[key] = value
    return safe


class ProjectSourceAsset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: Identifier
    artifact_sha256: ProductionDigest
    role: Literal["brand_logo", "visual_reference"]


class DisplayPreviewPlanPage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    page_index: Annotated[int, Field(strict=True, ge=1, le=100)]
    byte_size: Annotated[int, Field(strict=True, ge=1, le=1_000_000)]


class MemoryScopeAuthorization(BaseModel):
    """Exact designer-note evidence for reported brand-wide applicability."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    id: Identifier
    revision: Revision
    text_sha256: ProductionDigest
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    quote: Annotated[str, Field(strict=True, min_length=1, max_length=4000)]


class ExistingOutputReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: WorkspaceIdentifier
    sha256: ProductionDigest


class LiveViewTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: WorkspaceIdentifier
    selected_artifact_id: WorkspaceIdentifier
    artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    observed_project_revision: Revision


class LiveViewBinding(LiveViewTarget):
    selected_artifact_id: WorkspaceIdentifier | None
    artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None
    navigation_generation: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)]


class ToolReply(BaseModel):
    ok: bool
    data: dict | list | None = None
    error: dict | None = None


def _workspace_model_summary(body, bundle):
    """Keep render narration small; complete UI state stays in private metadata."""
    workspace = body["data"]
    selected_id = workspace["selected_artifact_id"]
    selected = next((item for item in workspace["artifacts"] if item["id"] == selected_id), None)
    preview_available = bool(
        selected_id
        and bundle
        and any(
            version.get("artifact_id") == selected_id
            and isinstance(version.get("preview"), dict)
            and version["preview"].get("data_url")
            for version in bundle.get("versions", ())
        )
    )
    names = {}
    for key, value in (
        ("project_name", workspace["project"]["title"]),
        ("selected_artifact_name", selected["name"] if selected else None),
    ):
        clipped = value is not None and len(value) > 48
        names[key] = value[:47] + "…" if clipped else value
        names[key + "_truncated"] = clipped
    return {
        "ok": body["ok"],
        "data": {
            "view": "design-workspace-summary",
            "project_id": workspace["project"]["id"],
            "selected_artifact_id": selected_id,
            "observed_project_revision": workspace["project"]["revision"],
            "artifact_sha256": selected["sha256"] if selected else None,
            "snapshot_token": workspace["snapshot_token"],
            **(
                {"presentation_id": workspace["pending_presentation"]["presentation_id"]}
                if workspace.get("pending_presentation")
                else {}
            ),
            **names,
            "selected_preview_available": preview_available,
            "delivery_state": "render_requested",
            "display_observed": False,
        },
        "error": body["error"],
    }


class PanelFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    name: Annotated[str, Field(min_length=1, max_length=200)]
    resourceUri: Annotated[str, Field(min_length=1, max_length=2000)]


class HostFile(BaseModel):
    """Official fileParams contract: only URL/id required, all four strings."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    download_url: Annotated[str, Field(min_length=1, max_length=4096, repr=False)]
    file_id: Identifier
    # Non-nullable schema strings with optional defaults match Scan Tools.
    mime_type: Annotated[str, Field(max_length=100)] = None
    file_name: Annotated[str, Field(max_length=500)] = None


class ThreadArtworkPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    sha256: Annotated[
        str,
        Field(
            pattern=r"^[0-9a-f]{64}$",
            description="SHA-256 of the actual decoded preview bytes, not the data URL text.",
        ),
    ]
    data_url: Annotated[
        str,
        Field(
            max_length=66000,
            pattern=r"^data:image/(png|jpeg);base64,([A-Za-z0-9+/]+={0,2})$",
            description="Complete base64 of actual PNG/JPEG bytes, at most 48 KiB decoded. No remote/Library URL, whitespace, ellipsis or placeholder. Do not invent bytes; if unavailable, show the supported preview/original link instead.",
        ),
    ]
    derived: Annotated[
        bool,
        Field(
            description="True for an actual smaller preview derived from this artifact; false requires preview hash equal to the registered original hash."
        ),
    ]


class ThreadArtworkVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    artifact_id: Identifier
    sha256: Annotated[
        str, Field(pattern=r"^[0-9a-f]{64}$", description="Exact registered original artifact SHA-256.")
    ]
    name: ShortText
    uri: Annotated[
        str,
        Field(
            min_length=1,
            max_length=2000,
            description="Exact URI returned by get_artifact; this tool never fetches it.",
        ),
    ]
    version: Annotated[
        int,
        Field(strict=True, ge=1, description="Positive display version number for this registered artifact."),
    ]
    preview: ThreadArtworkPreview
    design_version: DesignVersion | None = None


class ThreadArtwork(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    kind: Literal["idemind.design-panel"]
    schema_version: Literal[1]
    project_id: Identifier
    brand_id: Identifier
    title: Annotated[str, Field(min_length=1, max_length=500)]
    observed_project_revision: Annotated[
        int,
        Field(
            strict=True,
            ge=1,
            description="Actual observed project revision, no newer than get_project returns.",
        ),
    ]
    selected_artifact_id: Annotated[
        str,
        Field(min_length=1, max_length=200, description="Must identify one of the versions in this bundle."),
    ]
    selected_page_number: Annotated[
        int,
        Field(
            strict=True,
            ge=1,
            le=1,
            description="This transport supports one view per version; omit or use 1.",
        ),
    ] = 1
    versions: Annotated[list[ThreadArtworkVersion], Field(min_length=1, max_length=8)]


class TraceBriefRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["project_initial", "project_source"]
    source_id: Identifier | None = None


class ProjectBriefRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["project_initial", "project_source"]
    source_id: Identifier | None = None
    source_revision: Revision | None = None


class TraceMemoryRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["memory", "designer_memory"]
    id: Identifier
    revision: Revision


class FeedbackLayoutRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: ElementRole
    anchor: ElementRole
    relation: LayoutRelation


class LayoutRelationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback_id: Identifier
    text_sha256: ProductionDigest
    quote: UserText


class FeedbackViewRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    preview_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    page_number: Annotated[int, Field(strict=True, ge=1, le=100)]
    page_count: Annotated[int, Field(strict=True, ge=1, le=100)]


class TraceObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    axis: Literal["composition", "typography", "color_contrast", "asset_preservation", "delivery"]
    basis: Literal["model_visual", "local_file_check", "user_statement"]
    text: Annotated[str, Field(min_length=1, max_length=1000)]
    evidence_artifact_ids: Annotated[list[Identifier], Field(max_length=8)]


class TraceFormat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: Annotated[int, Field(strict=True, ge=1, le=100000)]
    height: Annotated[int, Field(strict=True, ge=1, le=100000)]
    unit: Literal["px", "mm", "in"]


class TraceUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calls: Annotated[int, Field(strict=True, ge=0, le=1000000)] | None = None
    rounds: Annotated[int, Field(strict=True, ge=0, le=1000000)] | None = None
    seconds: Annotated[int, Field(strict=True, ge=0, le=1000000)] | None = None


class TraceConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: Annotated[str, Field(max_length=200)] | None = None
    tool_versions: dict[str, str] | None = None
    creation_skill_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")] | None = None
    format: TraceFormat | None = None
    budget: TraceUsage | None = None
    observed_usage: TraceUsage | None = None


class SharedInputAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: Identifier
    text_sha256: ProductionDigest
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    quote: UserText


class TraceSharedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: Identifier
    source_project_id: Identifier
    sha256: ProductionDigest
    role: Literal["brand_asset", "design_reference"]
    authority: SharedInputAuthority


class TraceDecisionRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback_id: Identifier
    text_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    quote: UserText


class LearningQuoteRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    revision: Revision
    text_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    quote: UserText


class LearningTraceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    revision: Revision
    snapshot_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class LearningContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approach: Annotated[str, Field(min_length=1, max_length=2000)]
    applies_when: Annotated[str, Field(min_length=1, max_length=1000)]
    rationale: Annotated[str, Field(min_length=1, max_length=2000)]
    rationale_basis: Literal["explicit_user", "model_inference"]
    rationale_ref_index: Annotated[int, Field(strict=True, ge=0, le=11)] | None = None
    confidence: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    steps: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=1000)]], Field(min_length=1, max_length=8)
    ]
    counterevidence: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=1000)]], Field(max_length=8)
    ]


class LearningUseRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    version: Revision
    content_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    decision: Literal["applied", "skipped", "conflicted"]
    reason: Annotated[str, Field(min_length=1, max_length=1000)]


class LearningEvaluationRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    case_id: Identifier
    arm: Literal["baseline", "candidate"]


class ReferenceOption(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_id: Identifier
    source_id: Identifier | None = None


class ReferenceDiscovery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_domains: Annotated[
        list[Annotated[str, Field(min_length=4, max_length=253)]], Field(min_length=1, max_length=12)
    ]


class LearningCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    project_id: Identifier
    split: Literal["seen", "held_out", "scope_guard"]
    input_trace_ref: LearningTraceRef
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    reference_pool: (
        Annotated[
            list[ReferenceOption],
            Field(
                min_length=2,
                max_length=12,
                description="For reference research only, freeze accessible reference images from this input trace and their optional design-note sources. All other assets, brief, memory, sources and budget stay fixed.",
            ),
        ]
        | None
    ) = None

    reference_discovery: (
        Annotated[
            ReferenceDiscovery,
            Field(
                description="For independent searches, freeze the same allowed public domains for both arms. Each searches within the same recorded budget. Use separately from a fixed reference_pool."
            ),
        ]
        | None
    ) = None


class DraftTransferTargets(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minimum_acceptable_fraction: Annotated[float, Field(ge=0.75, le=1, allow_inf_nan=False)] | None = None
    minimum_acceptable_units: Annotated[int, Field(strict=True, ge=2, le=20)] | None = None
    minimum_improved_units: Annotated[int, Field(strict=True, ge=1, le=20)] | None = None


class LearningScore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    success: Annotated[bool, Field(strict=True)]
    score: Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]


class ReferenceSearchRun(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queries: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=160)]], Field(min_length=1, max_length=12)
    ]
    inspected_artifact_ids: Annotated[list[Identifier], Field(min_length=1, max_length=12)]


class ReferenceComparison(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseline: ReferenceSearchRun
    candidate: ReferenceSearchRun
    reference_choice: Literal["A", "B", "tie", "both_weak"]
    draft_choice: Literal["A", "B", "tie", "both_weak"]
    blinded_review: Annotated[
        bool,
        Field(
            strict=True,
            description="Report true only for an observed comparison with arm identity concealed during judgment.",
        ),
    ]


class LearningCaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    baseline_trace_ref: LearningTraceRef
    candidate_trace_ref: LearningTraceRef
    assessment_ref: LearningQuoteRef
    baseline: LearningScore
    candidate: LearningScore
    reference_comparison: ReferenceComparison | None = None


class ReportedLearningReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: Annotated[bool, Field(strict=True)]
    reviewer: ShortText
    reason: UserText
