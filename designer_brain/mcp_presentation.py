# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Open saved work and capture first personal outputs."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from .account import run_blocking
from .mcp_contracts import (
    ExistingOutputReference,
    HostFile,
    Identifier,
    Revision,
    ToolReply,
    WorkspaceIdentifier,
)
from .mcp_diagnostics import report_failure
from .panel import WORKSPACE_URI
from .store import BrainStoreError


def register_presentation(
    *,
    account_verifier,
    auth,
    budget,
    call,
    db_path,
    expose,
    registry,
    server,
    workspace_error,
    workspace_result,
):
    def present_workspace(project_id, selected_artifact_id, presentation_id, open_panel):
        # Default presentation is scope-only. An explicit chat Open request may
        # load the same independently authorized snapshot with its private bytes.
        card = call(
            "get_workspace_card",
            dict(
                project_id=project_id,
                selected_artifact_id=selected_artifact_id,
                presentation_id=presentation_id,
            ),
        )
        if isinstance(card, CallToolResult) or not open_panel:
            return card
        target = card.data
        return workspace_result(
            target["project_id"],
            target["selected_artifact_id"],
            presentation_id=target["presentation_id"],
            preserve_empty_selection=target["selected_artifact_id"] is None,
            explicit_open=True,
        )

    workspace_meta = {
        "ui": {"resourceUri": WORKSPACE_URI, "visibility": ["model", "app"]},
        "openai/outputTemplate": WORKSPACE_URI,
        "openai/ui": {"entrypoints": [{"type": "thread"}]},
    }
    if auth:
        workspace_meta["securitySchemes"] = [{"type": "oauth2", "scopes": ["design:read"]}]

    @server.tool(
        name="render_design_workspace",
        title="Display a saved design session",
        structured_output=True,
        meta={key: value for key, value in workspace_meta.items() if key != "openai/ui"},
        annotations=ToolAnnotations(
            readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="Return the selected design session for a compatible client. Only confirm display when the host reports it. For a new inline preview, initial opening or requested reopen, use show_design_workspace. Render a compact real result or model-composed decision after successful verified ingest/compose. For each new visual reply, use this conversation's fresh expanded active_workspace with update_workspace_view to refresh that same panel and leave a compact receipt in the new reply. If no expanded panel is open, show_design_workspace leaves a lightweight compact card; only its explicit Open button or a user-requested chat open via open_panel=true loads the panel. Do not call get_design_workspace solely to populate an unopened card. A distinct user-requested job may open its own authorized initial panel; cross-job update is available when reusing the current surface is intended. A queued update is not observed delivery. Actual artwork and versions are bound server-side; expanded/fullscreen provides the spacious split workspace. Use for initial/inline/mobile presentation, explicit reopen or fallback. For a matching canonical request, let its own visible instance refresh after exact request-linked registration and verified ingest. That self-refresh preserves active_continuation and does not replace the separate new-reply card requirement; do not remount a healthy expanded panel. A marker/prepared record alone is not permission; failed/invalidated/mismatched context is not reusable. An actually received request may still be uncertain while ACK is recorded. Tool notifications do not observe all image production. No fake completion, sample assets, file-picker requirement or new LLM session. A context-only response is not a populated visual workspace.",
    )
    def render_design_workspace(
        project_id: Identifier,
        selected_artifact_id: Identifier | None = None,
        presentation_id: WorkspaceIdentifier | None = None,
        open_panel: Annotated[
            bool,
            Field(strict=True),
            Field(
                description="False by default: return only a compact card. Set true only for the user's explicit request to open the panel, including a typed chat request. This loads the exact scoped workspace and private previews; it is display intent, not creative execution or production authority."
            ),
        ] = False,
    ) -> ToolReply:
        return present_workspace(project_id, selected_artifact_id, presentation_id, open_panel)

    @server.tool(
        name="show_design_workspace",
        title="Show saved design workspace",
        structured_output=True,
        meta=workspace_meta,
        annotations=ToolAnnotations(
            readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="Return the saved artwork card for the host to display. A successful response does not confirm that the user can see it. This displays an existing record, never fulfills new generation by itself; dependency lookup alone does not require this call. By default no previews, original bytes, version lists or drafts are loaded. For an explicit request to open the panel (for example, panelde aç), pass open_panel=true with the exact selected project/artifact; this returns the already-scoped full workspace for display without another opening read. The flag is display intent, not proof of human authority; never set it merely because a new image was generated. For a simple saved-artwork lookup already identified by list_artworks, this tool revalidates the scope and selected snapshot itself; do not read the full workspace again solely as an opening preflight. Read get_design_workspace when inspection or revision context is actually needed. Success means rendering was requested; display_observed=false means the server has not observed the host view, not that opening failed or never occurred. Use fresh active_workspace context as separate display evidence. For each new visual reply, use this conversation's fresh expanded active_workspace with update_workspace_view to refresh that same panel and leave a compact receipt in the new reply. If no expanded panel is open, show_design_workspace leaves a lightweight compact card; only its explicit Open button or a user-requested chat open via open_panel=true loads the panel. Do not call get_design_workspace solely to populate an unopened card. A distinct user-requested job may open its own authorized initial panel; cross-job update is available when reusing the current surface is intended. A queued update is not observed delivery. Actual artwork and versions are bound server-side; expanded/fullscreen provides the spacious split workspace. Use for initial/inline/mobile presentation, explicit reopen or fallback. For a matching canonical request, let its own visible instance refresh after exact request-linked registration and verified ingest. That self-refresh preserves active_continuation and does not replace the separate new-reply card requirement; do not remount a healthy expanded panel. A marker/prepared record alone is not permission; failed/invalidated/mismatched context is not reusable. An actually received request may still be uncertain while ACK is recorded. Tool notifications do not observe all image production. No fake completion, sample assets, file-picker requirement or new LLM session. A context-only response is not a populated visual workspace.",
    )
    def show_design_workspace(
        project_id: Identifier,
        selected_artifact_id: Identifier | None = None,
        presentation_id: WorkspaceIdentifier | None = None,
        open_panel: Annotated[
            bool,
            Field(strict=True),
            Field(
                description="False by default: return only a compact card. Set true only for the user's explicit request to open the panel, including a typed chat request. This loads the exact scoped workspace and private previews; it is display intent, not creative execution or production authority."
            ),
        ] = False,
    ) -> ToolReply:
        return present_workspace(project_id, selected_artifact_id, presentation_id, open_panel)

    @expose(
        "prepare_creative_workspace",
        title="Prepare design outputs",
        idempotent=True,
        extra_meta={"openai/fileParams": ["source_file"]},
        description="For a new personal visual, use the host's authorized image tool first. After its first real PNG/JPEG is accessible, call this tool once with entry_scope=new_personal, title, brief, stable request_key, positive output_count, applicable exclude_from_personalization and the actual first source_file. Creates the personal project and stores the first preview atomically. Verify first_output.delivery.durable_display_preview. Never re-register that file. For further files use register_artifact with file_measured_v1, retention_mode=preview_only and the corresponding pending_output_bindings item. No project on failed generation. Never use source assets as new outputs. Only for an explicit project-only setup request unrelated to visual generation, pass purpose=project_setup and output_count=0. This tool neither generates images nor opens a panel. For existing jobs retain entry_scope=existing_project, exact project_id and selected_artifact_id where applicable, omit title/brief and source_file. Never substitute personal scope for missing or denied branded work. Keep existing job and revision identity. Use positive output_count for new rounds, zero to browse. Retry only the same request key and payload. Resume with exact project_id and presentation_id. Slots are paged 20 at a time, capacity 100. To group registered results on the same project pass their exact existing_output_refs and fresh observed_project_revision. This never re-registers or recaptures outputs. A canonical revision_request_id binds one result and its exact selected base. No generation callback, original archival, provider choice, file-access grant or approval is created.",
    )
    async def prepare_creative_workspace(
        request_key: WorkspaceIdentifier | None = None,
        project_id: WorkspaceIdentifier | None = None,
        title: Annotated[str, Field(strict=True, min_length=1, max_length=240)] | None = None,
        brief: Annotated[str, Field(strict=True, min_length=1, max_length=32000)] | None = None,
        selected_artifact_id: WorkspaceIdentifier | None = None,
        output_count: Annotated[int, Field(strict=True, ge=0, le=100)] = 0,
        revision_request_id: WorkspaceIdentifier | None = None,
        presentation_id: WorkspaceIdentifier | None = None,
        entry_scope: Literal["existing_project", "new_personal"] = "existing_project",
        source_file: Annotated[
            HostFile,
            Field(
                description="First real generated PNG/JPEG via ChatGPT fileParams. Required for a new personal visual. The first output and preview are saved together with the project. Omit on existing jobs."
            ),
        ] = None,
        purpose: Annotated[
            Literal["outputs", "project_setup"],
            Field(
                description="Use project_setup only for an explicit request to create a project without producing images, with output_count=0."
            ),
        ] = "outputs",
        existing_output_refs: Annotated[
            list[ExistingOutputReference],
            Field(
                min_length=1,
                max_length=100,
                description="Ordered exact existing outputs to show together. Requires an existing project, matching output_count and fresh observed_project_revision. Creates only an immutable display group; does not recapture files, register duplicate artifacts or change working/final selection. Omit when preparing new capture slots.",
            ),
        ]
        | None = None,
        observed_project_revision: Annotated[
            Revision | None,
            Field(
                description="Fresh project revision required only when grouping existing_output_refs; a changed revision refuses the write or replay."
            ),
        ] = None,
        exclude_from_personalization: Annotated[
            bool,
            Field(strict=True),
            Field(
                description="Negative-only exclusion; preserves task use but prevents personalization. Never clears inherited exclusions."
            ),
        ] = False,
    ) -> ToolReply:
        arguments = dict(
            request_key=request_key,
            project_id=project_id,
            title=title,
            brief=brief,
            selected_artifact_id=selected_artifact_id,
            output_count=output_count,
            revision_request_id=revision_request_id,
            presentation_id=presentation_id,
            entry_scope=entry_scope,
            exclude_from_personalization=exclude_from_personalization,
        )
        if existing_output_refs is not None:
            arguments["existing_output_refs"] = [reference.model_dump() for reference in existing_output_refs]
        if observed_project_revision is not None:
            arguments["observed_project_revision"] = observed_project_revision
        if purpose == "project_setup" and (
            entry_scope != "new_personal" or output_count != 0 or source_file is not None
        ):
            return workspace_error(
                BrainStoreError(
                    "validation_error", "Project-only setup requires a new personal project without outputs"
                )
            )
        if source_file is not None:
            if entry_scope != "new_personal" or not output_count:
                return workspace_error(
                    BrainStoreError("validation_error", "First-file capture requires a new personal visual")
                )
            try:
                from .received_boundary import register_received_file

                entry = await register_received_file(
                    db_path,
                    auth,
                    account_verifier,
                    registry,
                    budget,
                    get_access_token(),
                    {"retention_mode": "preview_only"},
                    source_file.model_dump(exclude_unset=True),
                    personal_workspace=arguments,
                )
                reply = ToolReply(ok=True, data=entry)
            except BrainStoreError as exc:
                return workspace_error(exc)
            except Exception as exc:
                incident = report_failure("prepare_creative_workspace", exc)
                return workspace_error(
                    BrainStoreError(
                        "host_file_unavailable",
                        "First output could not be confirmed. Reconcile or retry only the same request and file.",
                    ),
                    incident=incident,
                )
        else:
            if entry_scope == "new_personal" and purpose != "project_setup":
                arguments["_personal_replay_only"] = True
            reply = await run_blocking(call, "prepare_creative_workspace", arguments)
        if isinstance(reply, CallToolResult):
            return reply
        entry = reply.data
        if entry.get("presentation_id") is not None:
            observed = await run_blocking(
                call,
                "get_creative_presentation",
                {
                    "project_id": entry["project_id"],
                    "presentation_id": entry["presentation_id"],
                    "request_nonce": "prepare-output-bindings",
                },
            )
            if isinstance(observed, CallToolResult):
                if "first_output" in entry:
                    # Capture already committed. Preserve it when only the slot read failed.
                    reply.data["pending_output_bindings_error"] = "refresh_presentation"
                    return reply
                return observed
            slots = observed.data["slots"]
            if slots and all(slot["registration_key"] is None for slot in slots):
                reply.data["existing_output_bindings"] = {
                    "offset": observed.data["offset"],
                    "next_offset": observed.data["next_offset"],
                    "items": [
                        {
                            "slot_id": slot["id"],
                            "index": slot["index"],
                            "artifact_id": slot["artifact_id"],
                            "status": slot["status"],
                        }
                        for slot in slots
                    ],
                    "purpose": "existing_registered_outputs_only_not_capture_authority",
                }
            else:
                reply.data["pending_output_bindings"] = {
                    "offset": observed.data["offset"],
                    "next_offset": observed.data["next_offset"],
                    "items": [
                        {
                            "slot_id": slot["id"],
                            "index": slot["index"],
                            "registration_key": slot["registration_key"],
                        }
                        for slot in slots
                        if slot["status"] == "awaiting_capture"
                    ],
                    "purpose": "correlation_only_not_generation_or_file_access",
                }
        return reply
