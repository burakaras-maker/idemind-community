# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Render the exact artwork supplied by the host."""

from __future__ import annotations

import json
from typing import Annotated

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from .mcp_contracts import HostFile, Identifier, PanelFile, ThreadArtwork, ToolReply
from .mcp_diagnostics import report_failure
from .panel import tool_meta
from .store import BrainStoreError


def register_artwork(*, auth, call, db_path, local_user, registry, server):
    @server.tool(
        name="show_artwork_preview",
        title="Show artwork preview",
        structured_output=True,
        description="Displays an artwork preview in the conversation. Accepts one of source_file, "
        "a desktop host file, or inline artwork. A saved PNG or JPEG requires the host file mapping, "
        "project_id and artifact_id for SHA-256 verification (one view, up to 16 MiB and 20 MP). "
        "Inline artwork requires registered references and actual bytes (192 KiB total, 48 KiB per preview). "
        "A project ID alone returns context without a visual preview. Does not generate or edit artwork.",
        annotations=ToolAnnotations(
            readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True
        ),
        meta=tool_meta(auth),
    )
    def open_design_panel(
        project_id: Identifier | None = None,
        file: Annotated[
            PanelFile | None,
            Field(description="Supporting desktop host file mode; omit when supplying artwork."),
        ] = None,
        artwork: Annotated[
            ThreadArtwork | None,
            Field(
                description="Thread mode requires project_id; omit file. Entire bundle at most 192 KiB. Supply complete actual preview bytes, never a remote URL or fabricated base64."
            ),
        ] = None,
        source_file: Annotated[
            HostFile,
            Field(
                description="Actual saved PNG/JPEG supplied by the host's official fileParams mapping; omit file/artwork. Never paste or guess a signed URL."
            ),
        ] = None,
        artifact_id: Annotated[
            Identifier | None,
            Field(
                description="Required with source_file: exact existing get_artifact ID in this project; original downloaded bytes must match its registered SHA-256."
            ),
        ] = None,
    ) -> ToolReply:
        # Even an empty entrypoint checks the same account/access-hold boundary as reads.
        reply = (
            call("get_project", {"project_id": project_id})
            if project_id
            else call("list_brands", {"limit": 100, "offset": 0})
        )
        if isinstance(reply, CallToolResult):
            return reply

        def panel_error(exc, *, incident=None):
            error = {"code": exc.code, "message": str(exc)}
            if incident:
                error["incident"] = incident
            if getattr(exc, "origin", None):
                error.update(origin=exc.origin, network_attempted=False)
                if project_id is not None and artifact_id is not None:
                    error["recovery"] = {
                        "tool": "get_artifact_delivery",
                        "arguments": {"project_id": project_id, "artifact_id": artifact_id},
                        "purpose": "recover_existing_preview_without_fetching_or_regenerating",
                        "authorizes_execution": False,
                    }
            body = ToolReply(ok=False, error=error).model_dump()
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=json.dumps(body))],
                structuredContent=body,
            )

        host_preview = source_file is not None
        received_panel = {}
        if host_preview:
            try:
                if file is not None or artwork is not None or project_id is None or artifact_id is None:
                    raise BrainStoreError(
                        "validation_error",
                        "Host source file needs project/artifact IDs and cannot be combined with another delivery mode",
                    )
                # Authorize reference ownership before any URL inspection/network.
                artifact_reply = call("get_artifact", {"artifact_id": artifact_id})
                if isinstance(artifact_reply, CallToolResult):
                    return artifact_reply
                artifact = artifact_reply.data
                from .received_files import FILE_MEASUREMENT

                received_panel = {key: artifact[key] for key in FILE_MEASUREMENT if key in artifact}
                if artifact["project_id"] != project_id or artifact["brand_id"] != reply.data["brand_id"]:
                    raise BrainStoreError("validation_error", "Artifact differs from the authorized project")
                if artifact.get("source_assurance", {}).get("state") in {"reference_only", "unavailable"}:
                    raise BrainStoreError(
                        "artwork_source_unavailable", "This reference is not available as production artwork"
                    )
                if artifact.get("source_assurance", {}).get(
                    "state"
                ) == "visual_match_reported" and not artifact.get("recovered_preview_binding"):
                    raise BrainStoreError(
                        "artwork_source_unavailable",
                        "The recovered source needs its authorized verified ingest before panel display; this read does not save or substitute pixels",
                    )
                from .artwork_source import require_source_file_identity

                require_source_file_identity(artifact, source_file.file_id)
                from .host_files import (
                    MAX_HOST_BUNDLE_BYTES,
                    MAX_HOST_PREVIEW_BYTES,
                    prepare_host_image,
                )

                prepared = prepare_host_image(source_file.model_dump(exclude_unset=True), artifact["sha256"])
                if (
                    artifact.get("source_assurance", {}).get("state") == "visual_match_reported"
                    and prepared["preview"]["sha256"] != artifact["recovered_preview_binding"]["sha256"]
                ):
                    raise BrainStoreError(
                        "artwork_source_unavailable",
                        "The actual source preview differs from its saved binding; refresh the exact source through authorized ingest",
                    )
                from contextlib import nullcontext

                from .artwork import checked_thread_artwork
                from .auth import tenant_for
                from .store import BrainStore

                tenant = tenant_for("local", local_user) if local_user else get_access_token().subject
                # Release admission during bounded network/decode; recheck holds,
                # project existence/revision and exact immutable identity after it.
                with registry.admission() if registry else nullcontext():
                    if registry and registry.is_held(tenant):
                        raise BrainStoreError(
                            "access_paused", "Open your Idemind account to manage paused access"
                        )
                    with BrainStore(db_path, tenant) as store:
                        current = store._project(project_id)
                        if (
                            current["revision"] != reply.data["revision"]
                            or store.get_artifact(artifact_id) != artifact
                        ):
                            raise BrainStoreError(
                                "revision_conflict",
                                "Project changed while preparing the preview; reread its current state",
                            )
                        ordinal = store._db.execute(
                            "SELECT COUNT(*) FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND project_revision<=?",
                            (tenant, project_id, artifact["project_revision"]),
                        ).fetchone()[0]
                        artwork = {
                            "kind": "idemind.design-panel",
                            "schema_version": 1,
                            "project_id": project_id,
                            "brand_id": artifact["brand_id"],
                            "title": reply.data["title"],
                            "observed_project_revision": current["revision"],
                            "selected_artifact_id": artifact_id,
                            "versions": [
                                {
                                    "artifact_id": artifact_id,
                                    "sha256": artifact["sha256"],
                                    "uri": artifact["uri"],
                                    "name": artifact["name"],
                                    "version": ordinal,
                                    "preview": prepared["preview"],
                                }
                            ],
                        }
                        artwork = checked_thread_artwork(
                            store,
                            project_id,
                            artwork,
                            max_thread_bytes=MAX_HOST_BUNDLE_BYTES,
                            max_preview_bytes=MAX_HOST_PREVIEW_BYTES,
                            _verified_source_preview=True,
                        )
            except BrainStoreError as exc:
                return panel_error(exc)
            except Exception as exc:
                incident = report_failure("show_artwork_preview", exc)
                return panel_error(
                    BrainStoreError(
                        "host_file_unavailable", "Host file preview could not be prepared safely"
                    ),
                    incident=incident,
                )
        elif artifact_id is not None:
            return panel_error(
                BrainStoreError("validation_error", "artifact_id is used only with an official source_file")
            )
        if artwork is not None and not host_preview:
            if file is not None or project_id is None:
                body = ToolReply(
                    ok=False,
                    error={
                        "code": "validation_error",
                        "message": "Thread artwork needs one project and cannot be combined with a host file",
                    },
                ).model_dump()
                return CallToolResult(
                    isError=True,
                    content=[TextContent(type="text", text=json.dumps(body))],
                    structuredContent=body,
                )
            try:
                artwork = artwork.model_dump(exclude_unset=True)
                from .artwork import checked_thread_artwork

                # Authorization/access holds were checked above; dispatch-bound
                # principal is recovered from the same trusted auth context.
                from .auth import tenant_for

                tenant = tenant_for("local", local_user) if local_user else get_access_token().subject
                from contextlib import nullcontext

                from .store import BrainStore

                with registry.admission() if registry else nullcontext():
                    if registry and registry.is_held(tenant):
                        raise BrainStoreError(
                            "access_paused", "Open your Idemind account to manage paused access"
                        )
                    with BrainStore(db_path, tenant) as store:
                        artwork = checked_thread_artwork(store, project_id, artwork)
            except BrainStoreError as exc:
                body = ToolReply(ok=False, error={"code": exc.code, "message": str(exc)}).model_dump()
                return CallToolResult(
                    isError=True,
                    content=[TextContent(type="text", text=json.dumps(body))],
                    structuredContent=body,
                )
        if project_id:
            try:
                from contextlib import nullcontext

                from .auth import tenant_for
                from .lineage import _provenance__snapshot
                from .store import BrainStore

                tenant = tenant_for("local", local_user) if local_user else get_access_token().subject
                # Reuse the initial scoped authorization/budget gate, then recheck
                # admission/holds and materialize both current views together.
                with registry.admission() if registry else nullcontext():
                    if registry and registry.is_held(tenant):
                        raise BrainStoreError(
                            "access_paused", "Open your Idemind account to manage paused access"
                        )
                    with BrainStore(db_path, tenant, validate_workspace=False) as store:
                        with _provenance__snapshot(store):
                            reply.data = store.get_project(project_id)
                            context = ToolReply(
                                ok=True,
                                data=store.get_context(
                                    brand_id=reply.data["brand_id"], project_id=project_id
                                ),
                            )
                            if (
                                artwork is not None
                                and artwork.get("observed_project_revision") != reply.data["revision"]
                            ):
                                raise BrainStoreError(
                                    "revision_conflict",
                                    "Project changed while preparing the preview; reread its current state",
                                )
            except BrainStoreError as exc:
                return panel_error(exc)
            except Exception as exc:
                incident = report_failure("show_artwork_preview", exc)
                return panel_error(
                    BrainStoreError(
                        "service_unavailable",
                        "The operation could not complete. Retry this read when the service is available.",
                    ),
                    incident=incident,
                )
        else:
            context = call("get_design_context", {})
            if isinstance(context, CallToolResult):
                return context
        body = ToolReply(
            ok=True,
            data={
                "view": "design-panel",
                "project": reply.data if project_id else None,
                "brands": reply.data if not project_id else [],
                "context": context.data,
                "delivery": {
                    "state": "prepared_for_host",
                    "native_open_verified": False,
                    "preview_state": "thread_artwork_prepared"
                    if artwork
                    else "host_file_pending"
                    if file
                    else "file_access_required",
                    "transport": "official_file_params_private_metadata"
                    if host_preview
                    else "authenticated_tool_result"
                    if artwork
                    else "host_file"
                    if file
                    else None,
                    "rendered_verified": False,
                    "original_bytes_verified": host_preview if not received_panel else None,
                    **received_panel,
                },
                "artwork": None if host_preview else artwork,
                "file": file.model_dump() if file else None,
            },
        )
        if host_preview:
            summary = body.model_dump()
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(summary))],
                structuredContent=summary,
                _meta={"idemind/artwork": artwork},
            )
        return body
