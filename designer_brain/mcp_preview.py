# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Capture original, display and rendition bytes under distinct contracts."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Annotated

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.types import CallToolResult
from pydantic import Field

from .mcp_contracts import HostFile, Identifier, RequestKey, Revision, ToolReply
from .mcp_diagnostics import report_failure
from .production_contract import Digest as ProductionDigest
from .store import BrainStore, BrainStoreError


def register_preview(
    *, account_verifier, auth, budget, call, db_path, expose, registry, workspace_error, workspace_tenant
):
    @expose(
        "ingest_artifact_preview",
        title="Archive source image and preview",
        extra_meta={"openai/fileParams": ["source_file"]},
        description="This legacy original-byte archival route requires current explicit authorization to store original bytes, including an actual reusable small source asset. Normal output retention uses register_artifact file_measured_v1 with retention_mode=preview_only or ingest_artifact_display_preview for an existing exact hash; never fall back to this heavier route when preview-only capture is disabled. After register_artifact, pass its real saved PNG/JPEG via official source_file. Server verifies original hash and derives a bounded preview, retained for this project for seven days/up to eight versions; exact working/final previews remain while selected within the existing eight/project and 128/account preview limits. The verified exact original and derived preview are now kept permanently within explicit storage capacity; no download URL is persisted. Legacy seven-day/eight-version limits apply only to the rolling cache, not the archive. This write-authorized ingest can fetch the three verified shared exact origins, the write-ingest-only exact origins https://oaisdmntprukwest.blob.core.windows.net and https://oaisdmntprnortheu.blob.core.windows.net, and reviewed single-label sdmntpr hostnames under oaiusercontent.com; read-only source-file panels keep only their existing three exact origins. HTTPS, safe public DNS, pinned-IP TLS, no redirects, original hash and image budgets remain mandatory. The exact bounded host file reference is retained unchanged for this tenant, project, artifact and hash independently of preview expiry or cache eviction, including path/URI-shaped tokens. References excluded by control-character or secret-safety checks leave original_file_context_state unavailable while a safely verified preview can still succeed; do not guess IDs or repeatedly retry that successful ingest. A retained reference does not prove host resolution or enable or guarantee an image editor. If host_file_origin_unverified occurs, preserve the real file and exact registered identity, read get_artifact_delivery for an already saved preview, and report only the unverified origin; do not regenerate, fabricate references or repeatedly retry an unchanged denied origin. For an actually received authorized request with fresh matching scope and active_continuation from the current visible inline or fullscreen instance, let that instance refresh its own linked result; do not remount with render_design_workspace. The marker alone is not authority. For each new visual reply, use this conversation's fresh expanded active_workspace with update_workspace_view to refresh that same panel and leave a compact receipt in the new reply. If no expanded panel is open, show_design_workspace leaves a lightweight compact card; only its explicit Open button or a user-requested chat open via open_panel=true loads the panel. Do not call get_design_workspace solely to populate an unopened card. A distinct user-requested job may open its own authorized initial panel; cross-job update is available when reusing the current surface is intended. Otherwise render the actual artifact only for initial/inline/reopen/fallback presentation; no file chooser or local-helper assumption. Hash verification is not visual fidelity.",
    )
    async def ingest_artifact_preview(
        project_id: Identifier, artifact_id: Identifier, source_file: HostFile
    ) -> ToolReply:
        target = call("ingest_artifact_preview", {"project_id": project_id, "artifact_id": artifact_id})
        if isinstance(target, CallToolResult):
            return target
        try:
            if auth:
                from .archive_boundary import archive_original

                await archive_original(
                    db_path,
                    auth,
                    account_verifier,
                    registry,
                    budget,
                    get_access_token(),
                    project_id,
                    artifact_id,
                    source_file.model_dump(exclude_unset=True),
                )
                checkpoint = call(
                    "get_artifact_delivery", {"project_id": project_id, "artifact_id": artifact_id}
                )
                if isinstance(checkpoint, CallToolResult) or not checkpoint.ok:
                    return checkpoint
                return ToolReply(
                    ok=True,
                    data={
                        "artifact_id": artifact_id,
                        "archive_state": "stored",
                        "preview_sha256": checkpoint.data["preview"]["sha256"],
                        "expires_at": None,
                        "original_file_context_state": "reference_retained"
                        if checkpoint.data["original_reference"]["state"]
                        == "reference_retained_access_unverified"
                        else "unavailable",
                        "delivery": checkpoint.data,
                    },
                )
            from .artwork_source import require_source_file_identity
            from .host_files import (
                WRITE_INGEST_HOST_FILES,
                HostFileError,
                checked_host_file_id,
                prepare_host_image,
            )

            require_source_file_identity(target.data["artifact"], source_file.file_id)
            prepared = prepare_host_image(
                source_file.model_dump(exclude_unset=True),
                target.data["artifact"]["sha256"],
                operation=WRITE_INGEST_HOST_FILES,
                retain=True,
            )
            # Preview verification is independent of optional imageIds eligibility.
            try:
                original_file_id = checked_host_file_id(
                    source_file.file_id, download_url=source_file.download_url
                )
            except HostFileError:
                original_file_id = None
            tenant = workspace_tenant()
            with registry.admission() if registry else nullcontext():
                if registry and registry.is_held(tenant):
                    raise BrainStoreError("access_paused", "Account access was paused")
                with BrainStore(db_path, tenant) as store:
                    with store._write():
                        if "original_base64" in prepared:
                            store._check_revision(
                                store._project(project_id), target.data["observed_project_revision"]
                            )
                            store._archive_prepared_file(
                                project_id, artifact_id, prepared, original_file_id=original_file_id
                            )
                            receipt = {
                                "artifact_id": artifact_id,
                                "archive_state": "stored",
                                "delivery": store._artifact_delivery(project_id, artifact_id),
                            }
                        else:
                            receipt = store._save_verified_preview(
                                project_id,
                                artifact_id,
                                target.data["artifact"]["sha256"],
                                target.data["observed_project_revision"],
                                prepared["preview"],
                                original_file_id=original_file_id,
                                raster_dimensions=prepared.get("raster_dimensions"),
                            )
            return ToolReply(ok=True, data=receipt)
        except BrainStoreError as exc:
            return workspace_error(exc, (project_id, artifact_id))
        except Exception as exc:
            incident = report_failure("ingest_artifact_preview", exc)
            return workspace_error(
                BrainStoreError("host_file_unavailable", "Actual design file could not be prepared safely"),
                incident=incident,
            )

    @expose(
        "ingest_artifact_display_preview",
        title="Keep only a lightweight display preview",
        idempotent=True,
        extra_meta={"openai/fileParams": ["source_file"]},
        description="When preview storage is available, save a size-limited PNG or JPEG preview without metadata for this registered version using the host-provided source_file. If saving is unavailable, existing previews can still be read. Does not store or verify the registered original/native bytes, original layers or full received image. The source-to-artifact/page binding and optional declared_page_count are caller-declared; validate the actual source and requested version. page_index is 1..100, omitted count means incomplete/unknown coverage. Each exact page is immutable; use the same request_key/arguments after uncertain completion, never replace an older page or another version. Account/service quotas include legacy archived media and refuse without eviction. Requires verified original HTTP design:read+design:write credential, current revision, stable key and current transfer permission. A display preview never becomes an editable source. Read exact delivery and manifest/page coverage after actual capture. For each new visual reply, use this conversation's fresh expanded active_workspace with update_workspace_view to refresh that same panel and leave a compact receipt in the new reply. If no expanded panel is open, show_design_workspace leaves a lightweight compact card; only its explicit Open button or a user-requested chat open via open_panel=true loads the panel. Do not call get_design_workspace solely to populate an unopened card. A distinct user-requested job may open its own authorized initial panel; cross-job update is available when reusing the current surface is intended. Pending is not observed display. No editor, generation, working/final selection or approval is created.",
    )
    async def ingest_artifact_display_preview(
        project_id: Identifier,
        artifact_id: Identifier,
        artifact_sha256: ProductionDigest,
        expected_revision: Revision,
        request_key: RequestKey,
        source_file: HostFile,
        page_index: Annotated[int, Field(strict=True, ge=1, le=100)] = 1,
        declared_page_count: Annotated[int, Field(strict=True, ge=1, le=100)] | None = None,
    ) -> ToolReply:
        try:
            from .display_preview_policy import require_display_preview_write

            require_display_preview_write()
            target = call(
                "ingest_artifact_display_preview", dict(project_id=project_id, artifact_id=artifact_id)
            )
            if isinstance(target, CallToolResult) or not target.ok:
                return target
            from .display_preview_boundary import capture_display_preview

            result = await capture_display_preview(
                db_path,
                auth,
                account_verifier,
                registry,
                budget,
                get_access_token() if auth else None,
                dict(
                    project_id=project_id,
                    artifact_id=artifact_id,
                    artifact_sha256=artifact_sha256,
                    expected_revision=expected_revision,
                    request_key=request_key,
                    source_label=source_file.file_id,
                    mime_type=source_file.mime_type,
                    page_index=page_index,
                    declared_page_count=declared_page_count,
                ),
                source_file.model_dump(exclude_unset=True),
            )
            return ToolReply(ok=True, data=result)
        except BrainStoreError as exc:
            return workspace_error(exc, (project_id, artifact_id))
        except Exception as exc:
            incident = report_failure("ingest_artifact_display_preview", exc)
            return workspace_error(
                BrainStoreError("host_file_unavailable", "Display preview could not be prepared safely"),
                incident=incident,
            )

    @expose(
        "ingest_artifact_rendition",
        title="Save a native design's actual preview",
        idempotent=True,
        extra_meta={"openai/fileParams": ["source_file"]},
        description="This legacy rendition-byte archival route requires explicit current permission to store the rendition bytes; normal lightweight retention uses ingest_artifact_display_preview. For an already registered PSD/PSB/AI/INDD/IDML/PDF/SVG/PPTX/DOCX/Affinity original, pass its actual authorized PNG/JPEG rendition via official source_file, the exact native artifact/hash, current expected_revision and stable request_key. The server measures only the received image and stores bounded preview pixels; the native-source binding is caller-declared and original_bytes_verified=false. Does not fetch, verify, replace or grant editor access to native bytes; never register the rendition as a new original just to display it. Same-key replay recovers the receipt without fetching again or extending expiry. Requires the original verified HTTP write credential. Retained up to 365 days, eight previews per project and 128 live previews per account at admission; capacity rejects without removing existing working/final previews. Reads never extend retention. The actual received rendition bytes are now retained permanently as a separately labeled rendition; this does not archive the native original. No signed URL storage or raw base64 arguments. Keep the same artifact/presentation/revision. Refresh a matching visible inline/fullscreen workspace; render only for initial display, explicit reopen or unavailable-instance fallback. Unknown origins fail before DNS; retain the same real file and report the gap, never regenerate to recover transport.",
    )
    async def ingest_artifact_rendition(
        project_id: Identifier,
        artifact_id: Identifier,
        artifact_sha256: ProductionDigest,
        expected_revision: Revision,
        request_key: RequestKey,
        source_file: HostFile,
        exclude_from_personalization: Annotated[bool, Field(strict=True)] = False,
    ) -> ToolReply:
        try:
            from .received_boundary import register_received_file

            result = await register_received_file(
                db_path,
                auth,
                account_verifier,
                registry,
                budget,
                get_access_token() if auth else None,
                {
                    "project_id": project_id,
                    "artifact_id": artifact_id,
                    "artifact_sha256": artifact_sha256,
                    "expected_revision": expected_revision,
                    "request_key": request_key,
                    "source_label": source_file.file_id,
                    "mime_type": source_file.mime_type,
                    "exclude_from_personalization": exclude_from_personalization,
                },
                source_file.model_dump(exclude_unset=True),
                rendition=True,
            )
            return ToolReply(ok=True, data=result)
        except BrainStoreError as exc:
            return workspace_error(exc, (project_id, artifact_id))
        except Exception as exc:
            incident = report_failure("ingest_artifact_rendition", exc)
            return workspace_error(
                BrainStoreError(
                    "host_file_unavailable", "Actual design rendition could not be prepared safely"
                ),
                incident=incident,
            )
