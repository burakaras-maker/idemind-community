# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Headless MCP interface. Production HTTP always requires an external OAuth issuer."""

from __future__ import annotations

import json
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__, mcp_routing
from .account import AuthRegistry, RequestBudget, run_blocking
from .auth import SCOPES, AuthConfig, JWTVerifier, MCPAccessVerifier
from .features import LEARNING_OPERATIONS, learning_enabled
from .mcp_artwork import register_artwork
from .mcp_assets import register_assets
from .mcp_contracts import DisplayPreviewPlanPage as DisplayPreviewPlanPage
from .mcp_contracts import DraftTransferTargets as DraftTransferTargets
from .mcp_contracts import ExistingOutputReference as ExistingOutputReference
from .mcp_contracts import FeedbackLayoutRelation as FeedbackLayoutRelation
from .mcp_contracts import FeedbackViewRef as FeedbackViewRef
from .mcp_contracts import HostFile as HostFile
from .mcp_contracts import Identifier as Identifier
from .mcp_contracts import LayoutRelationEvidence as LayoutRelationEvidence
from .mcp_contracts import LearningCase as LearningCase
from .mcp_contracts import LearningCaseResult as LearningCaseResult
from .mcp_contracts import LearningContent as LearningContent
from .mcp_contracts import LearningEvaluationRef as LearningEvaluationRef
from .mcp_contracts import LearningQuoteRef as LearningQuoteRef
from .mcp_contracts import LearningScore as LearningScore
from .mcp_contracts import LearningTraceRef as LearningTraceRef
from .mcp_contracts import LearningUseRef as LearningUseRef
from .mcp_contracts import LiveViewBinding as LiveViewBinding
from .mcp_contracts import LiveViewTarget as LiveViewTarget
from .mcp_contracts import MemoryScopeAuthorization as MemoryScopeAuthorization
from .mcp_contracts import PanelFile as PanelFile
from .mcp_contracts import ProjectBriefRef as ProjectBriefRef
from .mcp_contracts import ProjectSourceAsset as ProjectSourceAsset
from .mcp_contracts import ReferenceComparison as ReferenceComparison
from .mcp_contracts import ReferenceDiscovery as ReferenceDiscovery
from .mcp_contracts import ReferenceOption as ReferenceOption
from .mcp_contracts import ReferenceSearchRun as ReferenceSearchRun
from .mcp_contracts import ReportedLearningReview as ReportedLearningReview
from .mcp_contracts import RequestKey as RequestKey
from .mcp_contracts import Revision as Revision
from .mcp_contracts import RevisionInstructionText as RevisionInstructionText
from .mcp_contracts import SharedInputAuthority as SharedInputAuthority
from .mcp_contracts import ShortText as ShortText
from .mcp_contracts import SnapshotToken as SnapshotToken
from .mcp_contracts import ThreadArtwork as ThreadArtwork
from .mcp_contracts import ThreadArtworkPreview as ThreadArtworkPreview
from .mcp_contracts import ThreadArtworkVersion as ThreadArtworkVersion
from .mcp_contracts import ToolReply as ToolReply
from .mcp_contracts import TraceBriefRef as TraceBriefRef
from .mcp_contracts import TraceConfiguration as TraceConfiguration
from .mcp_contracts import TraceDecisionRef as TraceDecisionRef
from .mcp_contracts import TraceFormat as TraceFormat
from .mcp_contracts import TraceMemoryRef as TraceMemoryRef
from .mcp_contracts import TraceObservation as TraceObservation
from .mcp_contracts import TraceSharedInput as TraceSharedInput
from .mcp_contracts import TraceUsage as TraceUsage
from .mcp_contracts import UserText as UserText
from .mcp_contracts import WorkspaceIdentifier as WorkspaceIdentifier
from .mcp_contracts import WorkspaceResponseText as WorkspaceResponseText
from .mcp_contracts import _safe_error_details, _workspace_model_summary
from .mcp_diagnostics import report_failure
from .mcp_live import register_live
from .mcp_memory import register_memory
from .mcp_panels import register_panels
from .mcp_presentation import register_presentation
from .mcp_preview import register_preview
from .mcp_projects import register_projects
from .mcp_reader import register_reader
from .mcp_revision import register_revision
from .mcp_views import register_views
from .service import OPERATIONS, Principal, ServiceError, dispatch
from .store import SCHEMA_VERSION, BrainStoreError


def _worker_tool(function):
    @wraps(function)
    async def run(*args, **kwargs):
        return await run_blocking(function, *args, **kwargs)

    return run


# Public OAuth client identifiers. These select host presentation only, never access.
_CLAUDE_WEB_CLIENTS = frozenset(
    {
        "tpc_6zAiz7Pd1TLk791Lq55WmF",
        "https://claude.ai/oauth/mcp-oauth-client-metadata",
    }
)


class DesignMCP(FastMCP):
    tool_profile = "standard"

    def _panel_origin_for_request(self):
        # MCP Apps uses a per-connector sandbox on Claude. Use the configured
        # endpoint (including /mcp), never a request header or a tenant value.
        token = get_access_token()
        if not self.settings.auth or token is None or token.client_id not in _CLAUDE_WEB_CLIENTS:
            return None
        from hashlib import sha256

        endpoint = str(self.settings.auth.resource_server_url)
        return sha256(endpoint.encode("utf-8")).hexdigest()[:32] + ".claudemcpcontent.com"

    @staticmethod
    def _host_ui(meta, domain):
        return {**meta, "ui": {**meta["ui"], "domain": domain}}

    async def list_resources(self):
        from .panel import PANEL_MIME

        entries = await super().list_resources()
        domain = self._panel_origin_for_request()
        if not domain:
            return entries
        return [
            r.model_copy(update={"meta": self._host_ui(r.meta, domain)})
            if r.mimeType == PANEL_MIME and isinstance((r.meta or {}).get("ui"), dict)
            else r
            for r in entries
        ]

    async def read_resource(self, uri):
        from dataclasses import replace

        from .panel import PANEL_MIME

        entries = await super().read_resource(uri)
        domain = self._panel_origin_for_request()
        if not domain:
            return entries
        # Never change shared metadata. Old, already-saved URI keys keep their exact bytes.
        return [
            replace(r, meta=self._host_ui(r.meta, domain))
            if r.mime_type == PANEL_MIME and isinstance((r.meta or {}).get("ui"), dict)
            else r
            for r in entries
        ]

    async def call_tool(self, name, arguments):
        # Clients with the earlier tool list use the same validated handler.
        if name == "open_design_panel":
            name = "show_artwork_preview"
        return await super().call_tool(name, arguments)

    async def list_tools(self):
        tools = await super().list_tools()
        # OpenAI reads this top-level extension; retain _meta for compatible older hosts.
        for tool in tools:
            if tool.meta and "securitySchemes" in tool.meta:
                tool.securitySchemes = tool.meta["securitySchemes"]
        return mcp_routing.discovery(tools, self.tool_profile)


def create_server(
    db_path: Path,
    *,
    auth: AuthConfig | None = None,
    local_user: str | None = None,
    host="127.0.0.1",
    port=8780,
    verifier=None,
) -> FastMCP:
    if bool(auth) == bool(local_user):
        raise ValueError("Choose exactly one: authenticated HTTP or explicit local stdio account")
    # Operator media budgets are part of DESIGNER_* release configuration.
    # Refuse invalid settings before creating account state or accepting calls.
    from .media_policy import media_limits

    media_limits()
    profile = mcp_routing.discovery_profile()
    rsi_enabled = learning_enabled()
    settings = {}
    registry = AuthRegistry(db_path) if auth else None
    account_verifier = (verifier or JWTVerifier(auth, revocation_check=registry.is_revoked)) if auth else None
    if auth:
        host_name = urlsplit(auth.audience).netloc
        settings.update(
            auth=AuthSettings(
                issuer_url=auth.issuer,
                resource_server_url=auth.audience,
                required_scopes=["design:read"],
                validate_token_resource=True,
            ),
            token_verifier=MCPAccessVerifier(account_verifier, registry.is_held),
            transport_security=TransportSecuritySettings(allowed_hosts=[host_name], allowed_origins=[]),
        )
    guide = mcp_routing.GUIDE
    if profile == "legacy":
        from .mcp_legacy import GUIDE as guide
    server = DesignMCP(
        "Idemind",
        host=host,
        port=port,
        stateless_http=True,
        json_response=True,
        max_request_body_size=262144,
        **settings,
        instructions=guide,
    )
    from .spending import traffic

    budget = RequestBudget()

    def call(name, arguments):
        try:
            if local_user:
                from .auth import tenant_for

                principal = Principal(tenant_for("local", local_user), frozenset(SCOPES))
            else:
                token = get_access_token()
                if not token or not token.subject:
                    raise ServiceError("authentication_required", "Connect your Idemind account")
                principal = Principal(token.subject, frozenset(token.scopes))
            if registry is not None:

                def admitted(recheck=False):
                    if not recheck and (
                        not budget.allow(principal.tenant_id)
                        or not traffic.allow("operations", principal.tenant_id, db=db_path)
                    ):
                        raise ServiceError(
                            "rate_limited",
                            "Too many design operations; retry after one minute with the same request key",
                        )
                    if registry.is_held(principal.tenant_id):
                        raise ServiceError(
                            "access_paused", "Open your Idemind account to manage paused access"
                        )
                    return ToolReply(ok=True, data=dispatch(db_path, principal, name, arguments))

                if name == "get_artifact_preview_page":
                    from time import time

                    from .storage import guarded_preview

                    def valid():
                        expires = getattr(token, "expires_at", None)
                        return expires is None or expires > time()

                    return guarded_preview(registry, admitted, actor=principal.tenant_id, valid=valid)
                with registry.admission():
                    return admitted()
            return ToolReply(ok=True, data=dispatch(db_path, principal, name, arguments))
        except (BrainStoreError, ServiceError) as exc:
            error = {"code": exc.code, "message": str(exc)}
            details = _safe_error_details(name, exc)
            if details:
                error["details"] = details
            # Scope reauthorization is surfaced using the host's supported account-linking mechanism.
            meta = None
            if auth and exc.code in {"authentication_required", "insufficient_scope"}:
                from mcp.server.auth.routes import build_resource_metadata_url

                scope = OPERATIONS[name][1]
                challenge = (
                    f'Bearer resource_metadata="{build_resource_metadata_url(auth.audience)}", '
                    f'scope="design:read {scope}", error="insufficient_scope", '
                    'error_description="Reconnect with the required design permission"'
                )
                meta = {"mcp/www_authenticate": [challenge]}
            body = ToolReply(ok=False, error=error).model_dump()
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=json.dumps(body))],
                structuredContent=body,
                _meta=meta,
            )
        except Exception as exc:
            # Never return paths, SQL, source snippets or tokens in operational errors.
            incident = report_failure(name, exc)
            retry = (
                "Retry this read when the service is available."
                if OPERATIONS[name][1] == "design:read"
                else "Retry the exact same arguments and request key; then read current state."
                if "request_key" in arguments
                else "Read the current record before retrying a write; its outcome is unknown."
            )
            body = ToolReply(
                ok=False,
                error={
                    "code": "service_unavailable",
                    "incident": incident,
                    "message": "The operation could not complete. " + retry,
                },
            ).model_dump()
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=json.dumps(body))],
                structuredContent=body,
            )

    def expose(name, *, title, description, destructive=False, idempotent=False, extra_meta=None):
        if name in LEARNING_OPERATIONS and not rsi_enabled:
            return lambda function: function
        from .panel import APP_TOOLS

        read_only = OPERATIONS[name][1] == "design:read"
        scopes = ["design:read"] if read_only else ["design:read", OPERATIONS[name][1]]
        meta = {"ui": {"visibility": ["model", "app"] if name in APP_TOOLS else ["model"]}}
        meta.update(extra_meta or {})
        if auth:
            meta["securitySchemes"] = [{"type": "oauth2", "scopes": scopes}]
        return server.tool(
            name=name,
            title=title,
            description=description,
            structured_output=True,
            annotations=ToolAnnotations(
                readOnlyHint=read_only,
                openWorldHint=False,
                destructiveHint=destructive,
                idempotentHint=read_only or idempotent,
            ),
            meta=meta,
        )

    def _capture_call(exclude_from_personalization, operation, arguments):
        return call(operation, {**arguments, "exclude_from_personalization": exclude_from_personalization})

    from contextlib import nullcontext

    from .auth import tenant_for
    from .store import BrainStore

    def workspace_tenant():
        return tenant_for("local", local_user) if local_user else get_access_token().subject

    def workspace_error(exc, preview_scope=None, *, incident=None):
        details = {"code": exc.code, "message": str(exc)}
        if incident:
            details["incident"] = incident
        if exc.code in ("host_file_busy", "host_file_unavailable", "media_unavailable") or getattr(
            exc, "origin", None
        ):
            details["preview_retry"] = (
                "For preview capture only, retry once with the same output, request key and scope. "
                "For a missing or rejected source use only a fresh host-issued file reference for that output. "
                "Never construct URLs or regenerate. Without a verified receipt report the preview as unsaved."
            )
        safe = _safe_error_details("workspace", exc)
        if safe:
            details["details"] = safe
        if getattr(exc, "origin", None):
            details.update(origin=exc.origin, network_attempted=False)
            if preview_scope is not None:
                details["recovery"] = {
                    "tool": "get_artifact_delivery",
                    "arguments": {"project_id": preview_scope[0], "artifact_id": preview_scope[1]},
                    "purpose": "recover_existing_preview_without_fetching_or_regenerating",
                    "authorizes_execution": False,
                }
        body = ToolReply(ok=False, error=details).model_dump()
        return CallToolResult(
            isError=True, content=[TextContent(type="text", text=json.dumps(body))], structuredContent=body
        )

    register_projects(_capture_call=_capture_call, call=call, expose=expose, workspace_error=workspace_error)

    register_assets(
        _capture_call=_capture_call,
        account_verifier=account_verifier,
        auth=auth,
        budget=budget,
        call=call,
        db_path=db_path,
        expose=expose,
        registry=registry,
        workspace_error=workspace_error,
    )

    register_memory(_capture_call=_capture_call, call=call, expose=expose)

    panel_domain = f"{urlsplit(auth.audience).scheme}://{urlsplit(auth.audience).netloc}" if auth else None
    register_panels(panel_domain=panel_domain, server=server)

    register_artwork(
        auth=auth, call=call, db_path=db_path, local_user=local_user, registry=registry, server=server
    )

    register_revision(_capture_call=_capture_call, call=call, expose=expose)

    register_preview(
        account_verifier=account_verifier,
        auth=auth,
        budget=budget,
        call=call,
        db_path=db_path,
        expose=expose,
        registry=registry,
        workspace_error=workspace_error,
        workspace_tenant=workspace_tenant,
    )

    def workspace_result(
        project_id,
        selected_artifact_id,
        known_snapshot=None,
        artifact_offset=0,
        presentation_id=None,
        preserve_empty_selection=False,
        model_summary=False,
        explicit_open=False,
    ):
        # Keep the existing authorization/budget gate; build the workspace only
        # once below, under admission, with its previews in one authoritative snapshot.
        reply = call("get_project", {"project_id": project_id})
        if isinstance(reply, CallToolResult):
            return reply
        try:
            tenant = workspace_tenant()
            with registry.admission() if registry else nullcontext():
                if registry and registry.is_held(tenant):
                    raise BrainStoreError("access_paused", "Account access was paused")
                with BrainStore(db_path, tenant, validate_workspace=False) as store:
                    with store._write():
                        presentation_entry = None
                        if presentation_id is not None:
                            observed = store.get_creative_presentation(
                                project_id, presentation_id, "render-bootstrap"
                            )
                            presentation_entry = {
                                key: observed[key]
                                for key in (
                                    "project_id",
                                    "presentation_id",
                                    "binding_sha256",
                                    "round_number",
                                    "created_at",
                                    "exclude_from_personalization",
                                    "production_personalization_eligible",
                                    "selected_original",
                                    "output_count",
                                    "page_size",
                                    "scope_kind",
                                    "generation_state",
                                    "authorizes_execution",
                                )
                            }
                            # The explicit opening preserves its bound original, including
                            # an empty selection. Initial outputs arrive via one fresh RPC channel.
                            if "selected_reference_semantics" in observed:
                                presentation_entry["selected_reference_semantics"] = observed[
                                    "selected_reference_semantics"
                                ]
                            if "existing_outputs" in observed:
                                presentation_entry["existing_outputs"] = observed["existing_outputs"]
                            if selected_artifact_id is None and not preserve_empty_selection:
                                selected_artifact_id = store._presentation_viewed_artifact(presentation_entry)
                        reply.data = store.get_design_workspace(
                            project_id, selected_artifact_id, artifact_offset=artifact_offset
                        )
                        if presentation_entry is not None:
                            reply.data["pending_presentation"] = presentation_entry
                            if "existing_outputs" in observed:
                                reply.data["existing_output_bindings"] = {
                                    "offset": observed["offset"],
                                    "next_offset": observed["next_offset"],
                                    "items": [
                                        {
                                            "slot_id": slot["id"],
                                            "index": slot["index"],
                                            "artifact_id": slot["artifact_id"],
                                            "status": slot["status"],
                                        }
                                        for slot in observed["slots"]
                                    ],
                                    "purpose": "existing_registered_outputs_only_not_capture_authority",
                                }
                            else:
                                reply.data["pending_output_bindings"] = {
                                    "offset": observed["offset"],
                                    "next_offset": observed["next_offset"],
                                    "items": [
                                        {
                                            "slot_id": slot["id"],
                                            "index": slot["index"],
                                            "registration_key": slot["registration_key"],
                                        }
                                        for slot in observed["slots"]
                                    ],
                                    "purpose": "correlation_only_not_generation_or_file_access",
                                }
                            if selected_artifact_id is None:
                                reply.data.update(
                                    selected_artifact_id=None,
                                    interaction=None,
                                    delivery=None,
                                    delivery_error=None,
                                )
                        if preserve_empty_selection and selected_artifact_id is None:
                            reply.data.update(
                                selected_artifact_id=None,
                                interaction=None,
                                delivery=None,
                                delivery_error=None,
                            )
                        snapshot_token = store._workspace_snapshot_token(reply.data)
                        if known_snapshot == snapshot_token:
                            reply.data = {
                                "view": "design-workspace-unchanged",
                                "project_id": project_id,
                                "selected_artifact_id": reply.data["selected_artifact_id"],
                                "observed_project_revision": reply.data["project"]["revision"],
                                "snapshot_token": snapshot_token,
                                "unchanged": True,
                            }
                            body = reply.model_dump()
                            return CallToolResult(
                                content=[TextContent(type="text", text=json.dumps(body))],
                                structuredContent=body,
                            )
                        # Compute the token before bundle construction. Expiry during a
                        # full build can cause an extra refresh, never a false unchanged.
                        reply.data["snapshot_token"] = snapshot_token
                        bundle = (
                            store._workspace_bundle(project_id, reply.data["selected_artifact_id"])
                            if reply.data["selected_artifact_id"]
                            else None
                        )
                        original_files = store._workspace_original_files(
                            project_id, reply.data["selected_artifact_id"], bundle
                        )
            if explicit_open:
                reply.data.update(panel_state="expanded", panel_open_requested=True)
            body = reply.model_dump()
            metadata = {
                "idemind/originalFiles": original_files,
                **({"idemind/artwork": bundle} if bundle else {}),
            }
            if model_summary:
                metadata["idemind/workspace"] = body
                body = _workspace_model_summary(body, bundle)
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(body))],
                structuredContent=body,
                _meta=metadata,
            )
        except BrainStoreError as exc:
            return workspace_error(exc)

    @expose(
        "create_production_request",
        title="Start production for this design",
        idempotent=True,
        extra_meta={"ui": {"visibility": ["app"]}},
        description="Called only by the user's deliberate visible Production button. Records the exact displayed project/artifact/hash/revision and a stable request key, returning its existing canonical handoff request. No editor/file work runs here. App-only visibility is not human-click proof. Preserve the returned request ID and use begin_revision_handoff, ui/message and record_revision_handoff; never manufacture a role-user workflow prompt. Reconcile uncertainty without resending.",
    )
    def create_production_request(
        project_id: WorkspaceIdentifier,
        artifact_id: WorkspaceIdentifier,
        artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
        observed_project_revision: Revision,
        request_key: WorkspaceIdentifier,
        interface_locale: Literal["en", "tr"] = "tr",
    ) -> ToolReply:
        return call(
            "create_production_request",
            dict(
                project_id=project_id,
                artifact_id=artifact_id,
                artifact_sha256=artifact_sha256,
                observed_project_revision=observed_project_revision,
                request_key=request_key,
                interface_locale=interface_locale,
            ),
        )

    @expose(
        "get_production_request",
        title="Verify the Production request",
        description="Resolve the actual canonical request received from the visible Production button, with its exact project/artifact/hash and current project revision. Only a fresh editable_stage_request_present allows entering Idemind's editable working-file workflow under the actual user's authority. Ordinary revisions, model prose and design approval cannot qualify. No human-click proof, editor access, file grant or host-wide tool restriction is claimed. Native visual exploration/refinement stays before this stage.",
    )
    def get_production_request(
        request_id: WorkspaceIdentifier,
        project_id: WorkspaceIdentifier,
        artifact_id: WorkspaceIdentifier,
        artifact_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")],
        observed_project_revision: Revision | None = None,
    ) -> ToolReply:
        return call(
            "get_production_request",
            dict(
                request_id=request_id,
                project_id=project_id,
                artifact_id=artifact_id,
                artifact_sha256=artifact_sha256,
                observed_project_revision=observed_project_revision,
            ),
        )

    register_live(
        auth=auth,
        call=call,
        local_user=local_user,
        panel_domain=panel_domain,
        registry=registry,
        server=server,
    )

    register_reader(
        call=call,
        db_path=db_path,
        expose=expose,
        registry=registry,
        workspace_error=workspace_error,
        workspace_result=workspace_result,
        workspace_tenant=workspace_tenant,
    )

    register_views(panel_domain=panel_domain, server=server)

    register_presentation(
        account_verifier=account_verifier,
        auth=auth,
        budget=budget,
        call=call,
        db_path=db_path,
        expose=expose,
        registry=registry,
        server=server,
        workspace_error=workspace_error,
        workspace_result=workspace_result,
    )

    from .reference_cards import LookupFailed
    from .reference_cards import install as install_references

    def reference_owner(*, recheck=False):
        if local_user:
            return tenant_for("local", local_user)
        token = get_access_token()
        if not token or not token.subject or "design:read" not in token.scopes:
            raise LookupFailed("authentication_required")
        with registry.admission():
            if registry.is_held(token.subject):
                raise LookupFailed("access_paused")
            if not recheck and (
                not budget.allow(token.subject) or not traffic.allow("operations", token.subject, db=db_path)
            ):
                raise LookupFailed("rate_limited")
        return token.subject

    install_references(server, reference_owner, panel_domain, auth)
    mcp_routing.configure_profile(server, profile)

    # Forbid implicit extra context fields in every tool's published schema.
    for tool in server._tool_manager.list_tools():
        tool.parameters["additionalProperties"] = False
        tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
        tool.fn_metadata.arg_model.model_config["hide_input_in_errors"] = True
        tool.fn_metadata.arg_model.model_rebuild(force=True)
        if not tool.is_async:
            # Preserve original schemas/annotations and synchronous nested helpers.
            tool.fn = _worker_tool(tool.fn)
            tool.is_async = True
    return server


def http_app(
    server: FastMCP, auth: AuthConfig, db_path: Path | None = None, *, web_config=None, domain_challenge=None
):
    """Authenticated application with public, minimal health/discovery routes."""
    if not server.settings.auth or not server._token_verifier:
        raise ValueError("Local-account servers cannot be exposed over HTTP")
    if str(server.settings.auth.resource_server_url) != auth.audience:
        raise ValueError("HTTP resource and authentication configuration must match")
    if db_path is not None:
        from .store import BrainStore

        if (Path(db_path).resolve().parent / "OFFLINE-ONLY.txt").exists():
            raise RuntimeError("Recovery set must stay offline pending reconciliation")
        # Initialize/migrate before accepting traffic; creates no tenant records.
        with BrainStore(db_path, "_service_initialization_"):
            pass
    app = server.streamable_http_app()
    if db_path is not None:
        from .studio.meter import Egress

        app.add_middleware(Egress, db=db_path)
    if db_path is not None:
        from contextlib import asynccontextmanager

        from .preview_retention import PreviewMaintenance

        original_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def with_preview_retention(application):
            with PreviewMaintenance(db_path):
                async with original_lifespan(application) as state:
                    yield state

        app.router.lifespan_context = with_preview_retention
    from mcp.server.auth.routes import build_resource_metadata_url

    path = urlsplit(str(build_resource_metadata_url(auth.audience))).path

    async def metadata(request):
        return JSONResponse(
            {"resource": auth.audience, "authorization_servers": [auth.issuer], "scopes_supported": SCOPES}
        )

    def health(request):
        if db_path is not None:
            import sqlite3
            from contextlib import closing

            try:
                with closing(
                    sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as probe:
                    if probe.execute("SELECT version FROM brain_schema_info").fetchall() != [
                        (SCHEMA_VERSION,)
                    ]:
                        raise ValueError("Unsupported schema")
            except (sqlite3.Error, OSError, ValueError):
                return JSONResponse(
                    {"status": "unavailable"}, status_code=503, headers={"Cache-Control": "no-store"}
                )
        return JSONResponse(
            {"status": "ok", "service": "designer-brain", "version": __version__},
            headers={"Cache-Control": "no-store"},
        )

    app.routes.insert(0, Route(path, metadata, methods=["GET"]))
    app.routes.append(Route("/healthz", _worker_tool(health), methods=["GET"]))
    if domain_challenge is not None:
        if (
            not isinstance(domain_challenge, str)
            or not 1 <= len(domain_challenge) <= 4096
            or any(c.isspace() for c in domain_challenge)
        ):
            raise ValueError("Domain challenge must be the exact single token supplied by the portal")
        from starlette.responses import PlainTextResponse

        async def challenge(request):
            return PlainTextResponse(
                domain_challenge, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
            )

        app.routes.append(Route("/.well-known/openai-apps-challenge", challenge, methods=["GET"]))
    if web_config is not None:
        if db_path is None:
            raise ValueError("Account web interface requires a product database")
        from .web import AccountWeb

        account_web = AccountWeb(db_path, auth, web_config, server._token_verifier.account_verifier)
        app.state.account_web = account_web
        app.routes.extend(account_web.routes())
    if db_path is not None:
        from .store import BrainStore

        registry = AuthRegistry(db_path)
        account_budget = RequestBudget(limit=10)

        async def account(request):
            token = get_access_token()
            if not token or not token.subject:
                return JSONResponse(
                    {"error": "authentication_required"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": f'Bearer resource_metadata="{build_resource_metadata_url(auth.audience)}"'
                    },
                )
            if not {"design:read", "design:memory"}.issubset(token.scopes):
                return JSONResponse({"error": "insufficient_scope"}, status_code=403)
            if not account_budget.allow(token.subject):
                return JSONResponse({"error": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})
            if request.method == "DELETE":
                if request.headers.get("X-Designer-Confirm") != "delete-my-design-memory":
                    return JSONResponse({"error": "explicit_confirmation_required"}, status_code=400)
            try:
                if request.method == "DELETE":
                    result = await run_blocking(registry.delete_tenant, token.subject)
                    return JSONResponse(result, headers={"Cache-Control": "no-store"})
                result = await run_blocking(registry.export_tenant, token.subject)
            except BrainStoreError as exc:
                code = (
                    exc.code
                    if exc.code
                    in {
                        "media_erasure_pending",
                        "media_export_unavailable",
                        "export_requires_file_paging",
                        "access_paused",
                        "access_deleted",
                    }
                    else "account_unavailable"
                )
                return JSONResponse(
                    {"error": code},
                    status_code=403
                    if code == "access_deleted"
                    else 409
                    if code in {"export_requires_file_paging", "access_paused"}
                    else 503,
                    headers={"Cache-Control": "no-store"},
                )
            return await run_blocking(
                JSONResponse,
                result,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="designer-brain-export.json"',
                },
            )

        async def disconnect(request):
            token = get_access_token()
            if not token or not token.subject or "design:read" not in token.scopes:
                return JSONResponse({"error": "authentication_required"}, status_code=401)
            state = await run_blocking(registry.hold, token.subject, "paused")
            return JSONResponse(
                {"disconnected": True, "mcp_access": state}, headers={"Cache-Control": "no-store"}
            )

        app.routes.append(Route("/v1/account", account, methods=["GET", "DELETE"]))
        app.routes.append(Route("/v1/account/disconnect", disconnect, methods=["POST"]))
    return app
