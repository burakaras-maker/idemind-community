# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Private drafts, explicit feedback and revision handoff."""

from __future__ import annotations

import json
from typing import Annotated, Literal

from mcp.types import CallToolResult, TextContent
from pydantic import Field, StrictFloat, StrictStr

from .mcp_contracts import (
    Identifier,
    RequestKey,
    Revision,
    RevisionInstructionText,
    ToolReply,
    WorkspaceResponseText,
)
from .workspace_models import COMPOSITION_DESCRIPTION, InteractionDocument


def register_revision(*, _capture_call, call, expose):
    def draft_result(name, arguments):
        # Do not expose unsent text through model-facing content, structuredContent
        # or generic workspace snapshots. Only the requesting app receives it.
        reply = call(name, arguments)
        if isinstance(reply, CallToolResult):
            return reply
        private = reply.data
        summary = {key: value for key, value in private.items() if key != "text"}
        body = ToolReply(ok=True, data=summary).model_dump()
        metadata = {"idemind/revisionDraft": private} if "text" in private else None
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(body))], structuredContent=body, _meta=metadata
        )

    @expose(
        "list_revision_drafts",
        title="List this project's saved unsent drafts",
        extra_meta={"ui": {"visibility": ["app"]}},
        description="App-only bounded inventory of saved unsent revision drafts for the authenticated account/project. Summaries omit draft text. Read a selected draft explicitly; listing does not authorize submission, feedback, learning or approval. No expiry or silent eviction; text remains until explicit clear or account deletion. Up to 32 active drafts per project and 128 per account.",
    )
    def list_revision_drafts(project_id: Identifier) -> ToolReply:
        return draft_result("list_revision_drafts", {"project_id": project_id})

    @expose(
        "read_revision_draft",
        title="Restore this design's private unsent draft",
        extra_meta={"ui": {"visibility": ["app"]}},
        description="App-only read of exact project/artifact/base hash scope under the authenticated account. Draft text is private widget metadata only, never model context or user approval. Missing text returns exists=false with version=0, or the retained clear tombstone version. A submitted_request_id on a tombstone means request creation committed: reconcile that exact request; prepared/failed may resume only deliberately, uncertain/transferred must not be cloned or auto-resent. Preserve local edits while reading; do not silently replace them. Use this version for a deliberate save/clear. An explicitly selected older artifact remains its own scope.",
    )
    def read_revision_draft(
        project_id: Identifier,
        artifact_id: Identifier,
        base_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
    ) -> ToolReply:
        return draft_result(
            "read_revision_draft",
            dict(project_id=project_id, artifact_id=artifact_id, base_sha256=base_sha256),
        )

    @expose(
        "upsert_revision_draft",
        title="Save private unsent composer text",
        destructive=True,
        extra_meta={"ui": {"visibility": ["app"]}},
        description="App-only explicit private draft save, not a revision request, feedback, learning or design approval. Persist 1-2000 characters exactly at authenticated account/project/artifact/base hash. Requires observed nonnegative expected_version (0 for never saved). Each save advances it. Conflicts, errors or unknown outcomes must preserve local text; read current state before a deliberate retry, never automatically overwrite another window. Reject recognizable credentials/signed links; never redact silently. No expiry/eviction. Capacity errors require an explicit user discard of another draft.",
    )
    def upsert_revision_draft(
        project_id: Identifier,
        artifact_id: Identifier,
        base_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
        text: Annotated[str, Field(strict=True, min_length=1, max_length=2000)],
        expected_version: Annotated[int, Field(strict=True, ge=0, lt=9007199254740990)],
        exclude_from_personalization: Annotated[
            bool,
            Field(
                strict=True,
                description="Negative-only capture exclusion. False never clears QA or inherited exclusions and never verifies human origin.",
            ),
        ] = False,
    ) -> ToolReply:
        return draft_result(
            "upsert_revision_draft",
            dict(
                project_id=project_id,
                artifact_id=artifact_id,
                base_sha256=base_sha256,
                text=text,
                expected_version=expected_version,
                exclude_from_personalization=exclude_from_personalization,
            ),
        )

    @expose(
        "clear_revision_draft",
        title="Clear this design's saved unsent text",
        destructive=True,
        extra_meta={"ui": {"visibility": ["app"]}},
        description="App-only clear after explicit user discard/empty edit, or after confirmed actual submission of the same captured saved text. Requires exact scope and captured expected_version; a conflict must preserve newer text. No automatic clear on navigation, timeout or uncertain/failed submission. Empty rows retain a monotonically advancing tombstone version so delayed saves cannot resurrect discarded text. This does not clear feedback, requests, final selection or learning. Not a backup erasure guarantee.",
    )
    def clear_revision_draft(
        project_id: Identifier,
        artifact_id: Identifier,
        base_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
        expected_version: Annotated[int, Field(strict=True, ge=0, lt=9007199254740990)],
    ) -> ToolReply:
        return draft_result(
            "clear_revision_draft",
            dict(
                project_id=project_id,
                artifact_id=artifact_id,
                base_sha256=base_sha256,
                expected_version=expected_version,
            ),
        )

    @expose(
        "compose_design_interaction",
        title="Prepare a focused design decision",
        idempotent=True,
        description=COMPOSITION_DESCRIPTION,
    )
    def compose_design_interaction(
        document: InteractionDocument,
        request_key: RequestKey,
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
            "compose_design_interaction",
            {"document": document.model_dump(exclude_none=True), "request_key": request_key},
        )

    @expose(
        "create_revision_request",
        title="Bind a revision to the selected design",
        idempotent=True,
        description="For app composer submission, flush the exact private draft text first and pass its draft_version: request creation and draft consumption/link are atomic; retry the exact same request_key/arguments after unknown creation, never clone it. Omit draft_version for other authorized entrypoints. For a genuinely new unbound instruction, save one direct instruction OR resolve one stored interaction/action, bound to the explicitly selected artifact/hash and observed current project revision. Stable request_key. Returns a request, not a started edit. If an actually received canonical message already supplies request_id, read get_revision_request with that full ID, validate its exact scope and literal intent, and continue that existing request instead of creating another. Recover a linked result. Before Production, an actually supported native visual-generation/refinement route may use accessible exact-bound stored display pixels as a reference, preserving the canonical base/original hash and separate preview hash/derived role; verify actual reference delivery and tool support rather than inferring them from metadata. Editable/native working-file work still needs the exact canonical Production request and actual original/editor access. Register the authorized visual result with the same request ID. Delivery status is not creative completion. instruction is a display-derived summary for stored choices; optional intent binds the app-reported visible selection/literal input and scope. app_proposed_context is model-authored implementation context, not user approval, and cannot expand or contradict that selection. Caller flags do not prove a human click. Old selected versions remain explicit; never apply silently to latest.",
    )
    def create_revision_request(
        project_id: Identifier,
        base_artifact_id: Identifier,
        base_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
        observed_project_revision: Revision,
        request_key: RequestKey,
        instruction: RevisionInstructionText | None = None,
        interaction_id: Identifier | None = None,
        action_id: Identifier | None = None,
        value: StrictStr | StrictFloat | None = None,
        draft_version: Annotated[int, Field(strict=True, ge=0, lt=9007199254740990)] | None = None,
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
            "create_revision_request",
            dict(
                project_id=project_id,
                base_artifact_id=base_artifact_id,
                base_sha256=base_sha256,
                observed_project_revision=observed_project_revision,
                request_key=request_key,
                instruction=instruction,
                interaction_id=interaction_id,
                action_id=action_id,
                value=value,
                draft_version=draft_version,
            ),
        )

    @expose(
        "get_revision_request",
        title="Resolve an exact Idemind revision request",
        description="Resolve the full request ID from an actually received Idemind message before continuing. Read-only authenticated tenant and lineage checks recover the full literal intent, selected original ID/hash, app-reported selection, separate model-authored proposal, current project revision and any exact linked-result delivery, including requests outside recent workspace history. Optional project/base/hash must match. This exact message reference takes precedence over absent, stale or mismatched widget/model context; never infer the request from the latest selected design, truncated ID or hidden context. Compare received literal intent with the canonical request; do not expand it with a hidden proposal. No claim, edit, provider access or new authority is created. Recover a linked result instead of repeating generation. A supported native visual revision may use actual accessible exact-bound stored display pixels while preserving canonical base/original identity and separate preview hash/role; metadata alone grants no reference or generator access. Original/editor access and the canonical Production request remain required for editable/native working-file work. Apply current user permissions and register the same authorized result with this request ID.",
    )
    def get_revision_request(
        request_id: Identifier,
        project_id: Identifier | None = None,
        base_artifact_id: Identifier | None = None,
        base_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None,
    ) -> ToolReply:
        return call(
            "get_revision_request",
            dict(
                request_id=request_id,
                project_id=project_id,
                base_artifact_id=base_artifact_id,
                base_sha256=base_sha256,
            ),
        )

    @expose(
        "begin_revision_handoff",
        title="Claim one same-conversation handoff",
        idempotent=True,
        description="Claim message delivery, not edit execution. A receiving model must not call this to start an already received canonical revision: validate it with get_revision_request using the full message request ID, recover any linked result, or continue the authorized edit using the exact original and same request ID. claimed=false for an already transferred request means no new delivery claim, not that the edit ran or should be abandoned. These facts do not grant permission or prove editor access. Atomically claim a prepared request once. Send canonical message via ui/message only when claimed=true and pass its attempt_id when recording delivery. retry_failed=true is only for a deliberate user retry after known non-delivery; uncertainty/transferred never retry automatically. Duplicate claims return claimed=false. The canonical role=user message contains only display-derived selection/literal input and the full resolvable request ID, never hidden action instructions or fixed workflow prose. Keep optional app_proposed_context separate as model-authored tool data, never user approval; normal host permissions remain required. After existing lineage checks pass, eligible legacy rows lacking recoverable selection intent fail before a new claim with intent_unavailable; earlier scope/ancestry errors retain their existing behavior.",
    )
    def begin_revision_handoff(
        request_id: Identifier, retry_failed: Annotated[bool, Field(strict=True)] = False
    ) -> ToolReply:
        return call("begin_revision_handoff", {"request_id": request_id, "retry_failed": retry_failed})

    @expose(
        "record_revision_handoff",
        title="Record actual message delivery",
        idempotent=True,
        description="Pass the exact current claim's attempt_id. Record transferred only after a ui/message result without isError=true; failed for host rejection/known non-delivery, uncertain for timeout/unknown outcome. Stale attempt results cannot overwrite a later retry. No creative completion or memory claim.",
    )
    def record_revision_handoff(
        request_id: Identifier, outcome: Literal["transferred", "failed", "uncertain"], attempt_id: Identifier
    ) -> ToolReply:
        return call(
            "record_revision_handoff",
            {"request_id": request_id, "outcome": outcome, "attempt_id": attempt_id},
        )

    @expose(
        "record_workspace_response",
        title="Record an explicit host explanation",
        description="Save a short explanation actually supplied in this host conversation against its request. Labelled host-reported; never fabricate assistant history/progress or infer completion. Do not use for background streams.",
    )
    def record_workspace_response(
        request_id: Identifier,
        response: WorkspaceResponseText,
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
            "record_workspace_response",
            {"request_id": request_id, "response": response},
        )
