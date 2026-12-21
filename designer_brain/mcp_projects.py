# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Brand resolution and project records."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from .mcp_contracts import (
    Identifier,
    ProjectBriefRef,
    ProjectSourceAsset,
    RequestKey,
    Revision,
    ShortText,
    ToolReply,
    UserText,
    WorkspaceIdentifier,
)
from .presentation_display import PresentationOutputLabel
from .production_contract import Digest as ProductionDigest
from .store import BrainStoreError


def register_projects(*, _capture_call, call, expose, workspace_error):
    @expose(
        "list_brands",
        title="Find your brands",
        description="List the brands in the connected designer account.",
    )
    def list_brands(
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 100,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
    ) -> ToolReply:
        return call("list_brands", {"limit": limit, "offset": offset})

    @expose(
        "create_brand",
        title="Create a brand",
        description="Create a brand for an explicit new client. Use confirmed aliases only; do not merge similar names.",
    )
    def create_brand(name: ShortText, aliases: list[ShortText] | None = None) -> ToolReply:
        return call("create_brand", {"name": name, "aliases": aliases or []})

    @expose(
        "resolve_brand",
        title="Match a brand",
        description="Resolve an exact brand name or confirmed alias when stored scope is needed. A missing match is an unresolved registry identity, not proof that native creation is unavailable. Ask only when that identity or a required source materially changes the work; optional filing must not gate a sufficient new visual. Never invent a brand match or replace a missing existing project.",
    )
    def resolve_brand(query: ShortText) -> ToolReply:
        return call("resolve_brand", {"query": query})

    @expose(
        "start_project",
        title="Start a design project",
        idempotent=True,
        description="Save a user-provided design brief under an existing brand. Reuse request_key when retrying the same creation.",
    )
    def start_project(
        brand_id: Identifier,
        title: ShortText,
        brief: UserText,
        request_key: RequestKey,
        exclude_from_personalization: Annotated[
            bool,
            Field(
                strict=True,
                description="Negative-only capture exclusion. False never clears QA or inherited exclusions and never verifies human origin.",
            ),
        ] = False,
    ) -> ToolReply:
        if brand_id.startswith("personal_"):
            return workspace_error(
                BrainStoreError(
                    "first_output_required",
                    "For personal images, use prepare_creative_workspace only after the first actual image is available. "
                    "For an explicit project-only setup request use its project_setup purpose with zero outputs.",
                )
            )
        return _capture_call(
            exclude_from_personalization,
            "start_project",
            {"brand_id": brand_id, "title": title, "brief": brief, "request_key": request_key},
        )

    @expose(
        "get_process_metrics",
        title="View daily design activity",
        description="Read aggregate counts for the signed-in account's recorded design activity, corrections, and observed draft decisions. A calendar day without records does not establish that no work occurred. The tool returns no customer text or identifiers.",
    )
    def get_process_metrics(
        days: Annotated[int, Field(strict=True, ge=1, le=90)] = 14,
        timezone_name: Annotated[str, Field(min_length=1, max_length=100)] = "UTC",
    ) -> ToolReply:
        return call("get_process_metrics", {"days": days, "timezone_name": timezone_name})

    @expose(
        "list_projects",
        title="Find a brand's projects",
        description="Find projects belonging to one confirmed brand in your account, including their recorded category/brand-label organization summary. Source access and logo approval require separate checks.",
    )
    def list_projects(
        brand_id: Identifier,
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 100,
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
        query: Annotated[str, Field(max_length=200, strict=True)] = "",
    ) -> ToolReply:
        filters = {"brand_id": brand_id, "limit": limit, "offset": offset}
        if query.strip():
            filters["query"] = query.strip()
        return call("list_projects", filters)

    @expose(
        "get_project",
        title="Resume a design project",
        description="Read project state, artifact versions and recent feedback before continuing or revising a design.",
    )
    def get_project(project_id: Identifier) -> ToolReply:
        return call("get_project", {"project_id": project_id})

    @expose(
        "get_project_organization",
        title="Read this job's filing and linked sources",
        description="Read this account's recorded category labels and exact same-brand source-artifact references. Missing legacy organization stays unclassified. Linked logos/references do not establish current brand approval, original bytes or editor/provider access; verify actual source and current logo guidance before use. A withdrawn source remains unavailable without erasing filing or reviving an older link.",
    )
    def get_project_organization(project_id: Identifier) -> ToolReply:
        return call("get_project_organization", dict(project_id=project_id))

    @expose(
        "set_project_organization",
        title="File this job and link its actual sources",
        idempotent=True,
        description="Record authorized category labels and exact reusable source identities for an existing job. Category path is up to four short labels, not filesystem paths; source_assets is up to twenty exact artifact/hash references with brand_logo or visual_reference role from this same brand/account. Requires current project revision and stable request key; replaces the current metadata view while preserving history. Never moves/copies heavy files, merges jobs, approves a logo, grants source/editor access, or selects a working/final design. Empty lists explicitly clear current organization.",
    )
    def set_project_organization(
        project_id: Identifier,
        category_path: Annotated[
            list[Annotated[str, Field(strict=True, min_length=1, max_length=80)]],
            Field(strict=True, max_length=4),
        ],
        source_assets: Annotated[list[ProjectSourceAsset], Field(strict=True, max_length=20)],
        expected_revision: Revision,
        request_key: RequestKey,
    ) -> ToolReply:
        return call(
            "set_project_organization",
            dict(
                project_id=project_id,
                category_path=category_path,
                source_assets=[item.model_dump() for item in source_assets],
                expected_revision=expected_revision,
                request_key=request_key,
            ),
        )

    @expose(
        "set_artifact_panel_state",
        title="Archive or restore a review item",
        idempotent=True,
        description="Explicitly hide or restore this exact saved artifact in the review panel. Requires current project revision and stable request key. Reversible panel visibility only: never deletes or stores original files, changes design relationships, approves artwork, chooses a working base or starts Production. Missing legacy state stays visible; original-byte archival is separate.",
    )
    def set_artifact_panel_state(
        project_id: Identifier,
        artifact_id: Identifier,
        artifact_sha256: ProductionDigest,
        state: Literal["visible", "archived"],
        expected_revision: Revision,
        request_key: RequestKey,
    ) -> ToolReply:
        return call(
            "set_artifact_panel_state",
            dict(
                project_id=project_id,
                artifact_id=artifact_id,
                artifact_sha256=artifact_sha256,
                state=state,
                expected_revision=expected_revision,
                request_key=request_key,
            ),
        )

    @expose(
        "list_archived_artifacts",
        title="List archived review items",
        description="Read this project's explicitly archived review items independently of the normal workspace history window. Follow next_offset, including an empty partial page, with expected_revision equal to the first page's observed_project_revision; a revision conflict requires restarting at offset zero. The cursor counts bounded latest state records scanned, including restorations. Revalidates current account/project/artifact access. File retention, creative relationships and original names are unchanged.",
    )
    def list_archived_artifacts(
        project_id: Identifier,
        offset: Annotated[int, Field(strict=True, ge=0, le=100000)] = 0,
        expected_revision: Revision | None = None,
    ) -> ToolReply:
        return call(
            "list_archived_artifacts",
            dict(project_id=project_id, offset=offset, expected_revision=expected_revision),
        )

    @expose(
        "set_presentation_display",
        title="Label this exact output group",
        idempotent=True,
        description="Record explicitly authorized display labels for one exact immutable presentation and its registered output slots. Requires exact presentation binding, each slot's artifact/hash, current project revision and stable request key. Version labels are scoped to this presentation; they never rename original artifacts, infer ancestry from selected_original, approve a design, select a working base or create a new working phase. Empty output labels clear this declaration's per-output labels; missing labels remain generic output numbers.",
    )
    def set_presentation_display(
        project_id: Identifier,
        presentation_id: WorkspaceIdentifier,
        presentation_binding_sha256: ProductionDigest,
        version_label: Annotated[str, Field(strict=True, min_length=1, max_length=80)],
        outputs: Annotated[list[PresentationOutputLabel], Field(strict=True, max_length=100)],
        expected_revision: Revision,
        request_key: RequestKey,
    ) -> ToolReply:
        return call(
            "set_presentation_display",
            dict(
                project_id=project_id,
                presentation_id=presentation_id,
                presentation_binding_sha256=presentation_binding_sha256,
                version_label=version_label,
                outputs=[item.model_dump() for item in outputs],
                expected_revision=expected_revision,
                request_key=request_key,
            ),
        )

    @expose(
        "select_project_brief",
        title="Select the current project brief",
        idempotent=True,
        description="Record an explicitly authorized current brief choice, separately from registration. Use project_initial or a registered project_source of kind brief with returned source_revision and exact text_sha256. expected_revision is the latest project revision. Does not edit text, approve a design or synchronize local files. Retry the same request_key for the original receipt; read get_project.current_brief for current state. A deleted selected source invalidates the choice without reverting to an older brief.",
    )
    def select_project_brief(
        project_id: Identifier,
        brief_ref: ProjectBriefRef,
        text_sha256: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")],
        request_key: RequestKey,
        expected_revision: Revision,
        exclude_from_personalization: Annotated[
            bool,
            Field(
                strict=True,
                description="Negative-only capture exclusion. False never clears QA or inherited exclusions and never verifies human origin.",
            ),
        ] = False,
    ) -> ToolReply:
        return _capture_call(
            exclude_from_personalization,
            "select_project_brief",
            {
                "project_id": project_id,
                "brief_ref": brief_ref.model_dump(exclude_unset=True),
                "text_sha256": text_sha256,
                "request_key": request_key,
                "expected_revision": expected_revision,
            },
        )
