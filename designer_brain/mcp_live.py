# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Live workspace binding, change delivery and receipt validation."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from .mcp_contracts import (
    LiveViewBinding,
    LiveViewTarget,
    ToolReply,
    WorkspaceIdentifier,
)


def register_live(*, auth, call, local_user, panel_domain, registry, server):
    from .live_workspace import LiveWorkspaceError, LiveWorkspaceViews
    from .reply_card import (
        REPLY_CARD_MIME,
        REPLY_CARD_URI,
        compact_reply_data,
        reply_card_html,
        reply_card_resource_meta,
        reply_card_tool_meta,
    )

    live_views = LiveWorkspaceViews()
    live_meta = {"ui": {"visibility": ["app"]}}
    if auth:
        live_meta["securitySchemes"] = [{"type": "oauth2", "scopes": ["design:read"]}]
    update_meta = {**live_meta, **reply_card_tool_meta()}

    @server.resource(
        REPLY_CARD_URI,
        name="Idemind compact panel-update receipt",
        mime_type=REPLY_CARD_MIME,
        meta=reply_card_resource_meta(panel_domain),
    )
    def panel_update_reply_resource() -> str:
        return reply_card_html()

    def authorized_view(binding, *, exact_revision=False, labels=None):
        project = call("get_project", {"project_id": binding.project_id})
        if isinstance(project, CallToolResult):
            return project
        if (
            binding.observed_project_revision > project.data["revision"]
            or exact_revision
            and binding.observed_project_revision != project.data["revision"]
        ):
            raise LiveWorkspaceError(
                "live_view_conflict", "Read the current project revision before updating this view"
            )
        artifact_label = None
        if binding.selected_artifact_id is None or binding.artifact_sha256 is None:
            if binding.selected_artifact_id is not None or binding.artifact_sha256 is not None:
                raise LiveWorkspaceError("live_view_conflict", "Empty view identity fields differ")
        else:
            artifact = call("get_artifact", {"artifact_id": binding.selected_artifact_id})
            if isinstance(artifact, CallToolResult):
                return artifact
            if (
                artifact.data["project_id"] != binding.project_id
                or artifact.data["sha256"] != binding.artifact_sha256
            ):
                raise LiveWorkspaceError("live_view_conflict", "The exact artwork binding differs")
            artifact_label = artifact.data.get("name")
        if labels is not None:
            labels.update(project_label=project.data.get("title"), artifact_label=artifact_label)
        if local_user:
            from .auth import tenant_for

            return tenant_for("local", local_user)
        return get_access_token().subject

    def live_operation(tenant, operation):
        if registry is None:
            return operation()
        with registry.admission():
            if registry.is_held(tenant):
                raise LiveWorkspaceError("access_paused", "Open your Idemind account to manage paused access")
            return operation()

    def live_failure(error):
        return ToolReply(
            ok=False,
            error={"code": error.code, "message": error.message, "render_required": error.render_required},
        )

    @server.tool(
        name="sync_workspace_view",
        title="Keep the visible design panel current",
        structured_output=True,
        meta=live_meta,
        annotations=ToolAnnotations(
            readOnlyHint=False, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="App-only transient presence and exact queued-view read for this authenticated account. No artwork, selection approval, file or editor is changed. Hidden/unmounted panels stop. The opaque instance is correlation, never conversation identity or permission.",
    )
    def sync_workspace_view(
        widget_instance_id: WorkspaceIdentifier,
        binding: LiveViewBinding,
        display_mode: Literal["inline", "fullscreen"],
        visible: Annotated[bool, Field(strict=True)],
    ) -> ToolReply:
        try:
            tenant = authorized_view(binding)
            if isinstance(tenant, CallToolResult):
                return tenant
            return ToolReply(
                ok=True,
                data=live_operation(
                    tenant,
                    lambda: live_views.report(
                        tenant,
                        widget_instance_id,
                        binding=binding.model_dump(),
                        display_mode=display_mode,
                        visible=visible,
                    ),
                ),
            )
        except LiveWorkspaceError as exc:
            return live_failure(exc)

    @server.tool(
        name="update_workspace_view",
        title="Update the already open design panel",
        structured_output=True,
        meta=update_meta,
        annotations=ToolAnnotations(
            readOnlyHint=False, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="Update this conversation's fresh healthy expanded panel and leave a compact receipt card in the new reply. For a new visual reply with only an inline card and no expanded panel, use show_design_workspace so the exact result appears at the bottom of the conversation. A distinct user-requested job may open its own authorized initial panel; use cross-job update only when reusing the current surface is intended. Independently authorize the source and target project/artifact/hash in this account. Pass the advertised expected source binding and widget instance, fresh target project revision and one stable request_key. Revision numbers are comparable only within one project. Pending is not observed display; only the original widget can validate and acknowledge its refresh. The compact card observes that exact receipt without owning presence or renewing the source lease. No edit, working/final selection or approval is implied. Navigation, draft and pending conflicts preserve the existing view; only render_required=true permits an unavailable-view fallback. Never guess an instance or reuse another conversation's binding.",
    )
    def update_workspace_view(
        widget_instance_id: WorkspaceIdentifier,
        expected_binding: LiveViewBinding,
        target: LiveViewTarget,
        request_key: WorkspaceIdentifier,
    ) -> ToolReply:
        try:
            labels = {}
            tenant = authorized_view(target, exact_revision=True, labels=labels)
            if isinstance(tenant, CallToolResult):
                return tenant
            source = authorized_view(expected_binding)
            if isinstance(source, CallToolResult):
                return source
            if source != tenant:
                raise LiveWorkspaceError(
                    "live_view_conflict", "Source and target must belong to the same authenticated account"
                )
            receipt = live_operation(
                tenant,
                lambda: live_views.queue_update(
                    tenant,
                    widget_instance_id,
                    expected_binding=expected_binding.model_dump(),
                    target=target.model_dump(),
                    request_key=request_key,
                ),
            )
            return ToolReply(ok=True, data=compact_reply_data(receipt, **labels))
        except LiveWorkspaceError as exc:
            return live_failure(exc)

    @server.tool(
        name="get_workspace_update_receipt",
        title="Read this exact panel-update outcome",
        structured_output=True,
        meta=live_meta,
        annotations=ToolAnnotations(
            readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="App-only bounded read of one existing exact update receipt. Reauthorizes source and target in the connected account. Does not queue, acknowledge, renew presence, select work, or establish human visibility.",
    )
    def get_workspace_update_receipt(
        widget_instance_id: WorkspaceIdentifier,
        command_id: WorkspaceIdentifier,
        request_key: WorkspaceIdentifier,
        expected_binding: LiveViewBinding,
        target: LiveViewTarget,
    ) -> ToolReply:
        try:
            tenant = authorized_view(target)
            if isinstance(tenant, CallToolResult):
                return tenant
            source = authorized_view(expected_binding)
            if isinstance(source, CallToolResult):
                return source
            if source != tenant:
                raise LiveWorkspaceError(
                    "live_view_conflict", "Source and target must belong to the same authenticated account"
                )
            return ToolReply(
                ok=True,
                data=live_operation(
                    tenant,
                    lambda: live_views.read_update(
                        tenant,
                        widget_instance_id,
                        command_id=command_id,
                        request_key=request_key,
                        expected_binding=expected_binding.model_dump(),
                        target=target.model_dump(),
                    ),
                ),
            )
        except LiveWorkspaceError as exc:
            return live_failure(exc)

    @server.tool(
        name="ack_workspace_view",
        title="Confirm the displayed design",
        structured_output=True,
        meta=live_meta,
        annotations=ToolAnnotations(
            readOnlyHint=False, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        description="App-only acknowledgement after this exact queued target was actually validated and applied. Rejected navigation/draft changes never become display success. No creative approval or production authority.",
    )
    def ack_workspace_view(
        widget_instance_id: WorkspaceIdentifier,
        binding: LiveViewBinding,
        command_id: WorkspaceIdentifier,
        navigation_generation: Annotated[int, Field(strict=True, ge=0, le=9007199254740991)],
        accepted: Annotated[bool, Field(strict=True)],
    ) -> ToolReply:
        try:
            tenant = authorized_view(binding, exact_revision=accepted)
            if isinstance(tenant, CallToolResult):
                return tenant
            return ToolReply(
                ok=True,
                data=live_operation(
                    tenant,
                    lambda: live_views.ack(
                        tenant,
                        widget_instance_id,
                        command_id=command_id,
                        navigation_generation=navigation_generation,
                        accepted=accepted,
                        applied_binding=binding.model_dump() if accepted else None,
                    ),
                ),
            )
        except LiveWorkspaceError as exc:
            return live_failure(exc)
