# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Select and read saved workspace versions."""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Annotated

from mcp.types import CallToolResult, TextContent
from pydantic import Field

from .mcp_contracts import (
    Identifier,
    Revision,
    SnapshotToken,
    ToolReply,
    WorkspaceIdentifier,
)
from .store import BrainStore, BrainStoreError


def register_reader(*, call, db_path, expose, registry, workspace_error, workspace_result, workspace_tenant):
    @expose(
        "set_working_artifact",
        title="Choose this artifact as the working base",
        idempotent=True,
        description="Persist only the user's deliberate working-base choice for this project and exact artifact/hash. Never call because a result arrived, a preview was viewed, or a model prefers it. Read fresh project revision and working_selection.version (0 if absent) first; stale choice fails rather than overwriting a newer decision. This advances only selection version, not project revision, final approval, delivery or preference learning.",
    )
    def set_working_artifact(
        project_id: Identifier,
        artifact_id: Identifier,
        artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
        observed_project_revision: Revision,
        expected_selection_version: Annotated[int, Field(strict=True, ge=0, lt=9007199254740991)],
    ) -> ToolReply:
        return call(
            "set_working_artifact",
            {
                "project_id": project_id,
                "artifact_id": artifact_id,
                "artifact_sha256": artifact_sha256,
                "observed_project_revision": observed_project_revision,
                "expected_selection_version": expected_selection_version,
            },
        )

    @expose(
        "get_design_workspace",
        title="Read this design and its real revision flow",
        description="Browse older records with artifact_offset and history_coverage.next_artifact_offset, preserving selected_artifact_id. Metadata pages do not load every preview. Read fresh selected-artifact scope, project.revision, interactions, requests, parent/result links and preview availability before composing or continuing a revision. Preserve an explicitly selected older artifact. Use project.revision for observed_project_revision; a cited artifact context_ref uses that artifact record's historical project_revision and sha256. Refresh relevant get_design_context/get_project_source/get_feedback records separately; never guess reference revisions or hashes. Actual preview bytes stay private widget metadata. Expired/unavailable previews are explicit. For an explicit compact-card open with an empty selection, preserve_empty_selection=true prevents falling back to another artifact. Optional presentation_id preserves the exact previously declared presentation during a full read; it is reauthorized within this project and never inferred. Optional known_snapshot is the exact token from a prior full response for this selected scope; after fresh authorization and validity checks, a matching token returns only a scoped design-workspace-unchanged marker. Keep previously rendered content only when that scope still matches; errors revoke the hint. Omit the token when full bytes are needed. No automatic production subscription.",
    )
    def get_design_workspace(
        project_id: Identifier,
        selected_artifact_id: Identifier | None = None,
        known_snapshot: SnapshotToken | None = None,
        artifact_offset: Annotated[int, Field(strict=True, ge=0, lt=2**63)] = 0,
        presentation_id: WorkspaceIdentifier | None = None,
        preserve_empty_selection: Annotated[bool, Field(strict=True)] = False,
    ) -> ToolReply:
        return workspace_result(
            project_id,
            selected_artifact_id,
            known_snapshot,
            artifact_offset,
            presentation_id=presentation_id,
            preserve_empty_selection=preserve_empty_selection,
        )

    @expose(
        "get_creative_presentation",
        title="Read this workspace's exact requested outputs",
        description="Read-only paged observation of a server-owned presentation. Echoes the caller nonce; use one serialized observation channel per mounted view and reject stale view/access/navigation epochs. IDs and keys are correlation, never authority. Revalidates current scope, provenance, original identity and preview expiry; no generation event, provider call or original-file discovery. Use returned per-slot registration keys only for the corresponding actual authorized outputs. Page size 20; next_offset preserves all requested slots.",
    )
    def get_creative_presentation(
        project_id: WorkspaceIdentifier,
        presentation_id: WorkspaceIdentifier,
        request_nonce: WorkspaceIdentifier,
        offset: Annotated[int, Field(strict=True, ge=0, le=100)] = 0,
    ) -> ToolReply:
        arguments = dict(
            project_id=project_id, presentation_id=presentation_id, request_nonce=request_nonce, offset=offset
        )
        reply = call("get_creative_presentation", arguments)
        if isinstance(reply, CallToolResult):
            return reply
        try:
            tenant = workspace_tenant()
            with registry.admission() if registry else nullcontext():
                if registry and registry.is_held(tenant):
                    raise BrainStoreError("access_paused", "Account access was paused")
                with BrainStore(db_path, tenant, validate_workspace=False) as store:
                    with store._write():
                        reply.data = store.get_creative_presentation(**arguments)
                        bundle = store._creative_presentation_bundle(reply.data)
            body = reply.model_dump()
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(body))],
                structuredContent=body,
                _meta={"idemind/presentationArtwork": bundle} if bundle else {},
            )
        except BrainStoreError as exc:
            return workspace_error(exc)

    @expose(
        "list_creative_presentations",
        title="List this project's existing output rounds",
        description="Read exact server-owned presentation IDs in this project, 20 per page. Resume an existing ID rather than allocating a duplicate round after context loss. Multiple rounds remain separate; never choose newest as an inferred user selection. Available means the binding is currently valid, not that generation or preview is complete; read its outputs with a fresh nonce.",
    )
    def list_creative_presentations(
        project_id: WorkspaceIdentifier, offset: Annotated[int, Field(strict=True, ge=0, le=4096)] = 0
    ) -> ToolReply:
        return call("list_creative_presentations", dict(project_id=project_id, offset=offset))
