# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Request-local credential and bounded import lifecycle for optional file mode."""
import asyncio
import math
import time

from .account import run_blocking
from .auth import VerifiedCredentialContext
from .store import BrainStore, BrainStoreError

_active_received_calls = set()


async def _settled_blocking(function, *args, **kwargs):
    """A direct cancellation cannot release import capacity before its thread."""
    task = asyncio.create_task(run_blocking(function, *args, **kwargs))
    interrupted = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            interrupted = interrupted or exc
            # Repeated request cancellation remains deferred until the bounded
            # synchronous worker/transaction has settled and reaped children.
            continue
    if interrupted is not None:
        raise interrupted
    return result


async def _verify_original(verifier, original, config):
    method = getattr(verifier, "verify_token_context", None)
    if not callable(method) or original is None or not original.token or not original.subject:
        raise BrainStoreError("credential_context_unavailable", "File mode requires a trusted original credential context")
    result = await method(original.token)
    if not isinstance(result, tuple) or len(result) != 2:
        raise BrainStoreError("authentication_required", "Original credential could not be reverified")
    access, context = result
    if (type(context) is not VerifiedCredentialContext or context.verifier is not verifier
            or context.token != original.token or access.token != original.token
            or context.tenant_id != original.subject or access.subject != original.subject
            or context.resource != config.audience or access.resource != config.audience
            or context.issuer != config.issuer
            or context.scopes != frozenset(original.scopes)
            or frozenset(access.scopes) != context.scopes
            or not {"design:read", "design:write"} <= context.scopes):
        raise BrainStoreError("credential_context_unavailable", "Trusted credential context differs from original admission")
    return context


def _commit_credential_gate(context, registry):
    # Runs only synchronously under registry.admission. Verified timing is never
    # read from tool args, a decoded unsigned token or arbitrary AccessToken extras.
    now = time.time()
    if (not math.isfinite(context.expires_at) or not math.isfinite(context.issued_at)
            or now >= context.expires_at or context.issued_at > now
            or context.expires_at <= context.issued_at
            or not {"design:read", "design:write"} <= context.scopes):
        raise BrainStoreError("authentication_required", "Original credential is no longer valid")
    if registry.is_revoked(context.tenant_id, context.issued_at):
        raise BrainStoreError("authentication_required", "Original credential is no longer valid")
    if registry.is_held(context.tenant_id):
        raise BrainStoreError("access_paused", "Account access is unavailable")


def _personal_first_output(store, workspace, source, prepared=None):
    """Read a bound first output, or atomically create one after file measurement."""
    from .display_preview_policy import require_display_preview_write
    from .host_files import checked_host_file_id
    from .lineage import validate_dispatch_context
    from .store import _text

    validate_dispatch_context(store.tenant_id, "prepare_creative_workspace")
    require_display_preview_write()
    if (workspace.get("entry_scope") != "new_personal" or not workspace.get("output_count")
            or any(workspace.get(field) is not None for field in (
                "project_id", "presentation_id", "selected_artifact_id", "revision_request_id",
                "existing_output_refs", "observed_project_revision"))):
        raise BrainStoreError("validation_error", "The first output requires a new personal visual with a positive output_count")
    source_id = checked_host_file_id(source["file_id"], download_url=source["download_url"])
    if source.get("mime_type") not in (None, "image/png", "image/jpeg"):
        raise BrainStoreError("validation_error", "The first output must be a PNG or JPEG")
    name = _text(source.get("file_name") or workspace.get("title"), "name", 200, trim=True)
    if name in (source_id, source["download_url"]):
        raise BrainStoreError("invalid_host_file", "The output name must not be a private file reference")

    with store._write():
        try:
            entry = store.prepare_creative_workspace(**workspace, _personal_replay_only=prepared is None)
        except BrainStoreError as exc:
            if prepared is None and exc.code == "first_output_required":
                return None
            raise
        project_id = entry["project_id"]
        record = store._presentation_record(project_id, entry["presentation_id"])
        key = store._presentation_slot_key(record, 0)
        # The first artifact is bound to the initial project revision. Keep
        # this immutable on replay, even after later slots have been filled.
        payload = store._received_file_payload(
            project_id=project_id, name=name, source_label=source_id, request_key=key,
            expected_revision=1, mime_type=source.get("mime_type"), retention_mode="preview_only",
            exclude_from_personalization=workspace.get("exclude_from_personalization", False))
        if prepared is None:
            result = store._received_file_replay(payload, key)
            if result is None:
                store._check_revision(store._project(project_id), payload["expected_revision"])
                return None
        else:
            result = store._commit_received_file(payload, key, prepared)
        return {**entry, "first_output": result}


import threading
_waiters = threading.BoundedSemaphore(3)


async def _admit_preview(slot):
    """Wait briefly outside SQLite. Do not hand a cancelled task a worker slot."""
    if slot.acquire(blocking=False):
        return True
    if not _waiters.acquire(blocking=False):
        return False
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            await asyncio.sleep(0.1)
            if slot.acquire(blocking=False):
                return True
        return False
    finally:
        _waiters.release()


async def _register_received_file(db_path, config, verifier, registry, budget, original, arguments, source, *, rendition=False, personal_workspace=None):
    from .host_files import _IMPORT_SLOT, measure_admitted_host_image, HostFileError
    if config is None or registry is None:
        raise BrainStoreError("credential_context_unavailable", "File mode requires authenticated verified-credential admission")
    context = await _verify_original(verifier, original, config)

    def inspect_request(charge_budget):
        with registry.admission():
            _commit_credential_gate(context, registry)
            if charge_budget and not budget.allow(context.tenant_id):
                raise BrainStoreError("rate_limited", "Too many design operations; retry shortly with the same key")
            with BrainStore(db_path, context.tenant_id) as store:
                if personal_workspace is not None:
                    if rendition or arguments != {"retention_mode": "preview_only"}:
                        raise BrainStoreError("validation_error", "Personal output registration is preview-only")
                    return None, _personal_first_output(store, personal_workspace, source)
                payload = (store._rendition_payload if rendition else store._received_file_payload)(**arguments)
                replay = (store._rendition_replay if rendition else store._received_file_replay)(payload, arguments["request_key"])
                if replay is None:
                    store._check_revision(store._project(payload["project_id"]), payload["expected_revision"])
                return payload, replay

    payload, replay = await _settled_blocking(inspect_request, True)
    if replay is not None:
        return replay
    preview = not rendition and arguments.get("retention_mode") == "preview_only"
    admitted = await _admit_preview(_IMPORT_SLOT) if preview else _IMPORT_SLOT.acquire(blocking=False)
    if not admitted:
        raise HostFileError("host_file_busy", "Host file preparation is busy; retry shortly")
    try:
        # No SQLite write transaction while fetching. Keep this
        # service-process import capacity until commit/rollback and cleanup end.
        payload, replay = await _settled_blocking(inspect_request, False)
        if replay is not None:
            return replay
        if not rendition and arguments.get("retention_mode") == "preview_only":
            from .display_previews import measure_admitted_display_image
            prepared = await _settled_blocking(measure_admitted_display_image, source)
        else:
            prepared = await _settled_blocking(measure_admitted_host_image, source)
        current = await _verify_original(verifier, original, config)
        if current != context:
            raise BrainStoreError("authentication_required", "Original credential context changed")

        def commit():
            with registry.admission():
                _commit_credential_gate(context, registry)
                with BrainStore(db_path, context.tenant_id) as store:
                    if personal_workspace is not None:
                        return _personal_first_output(store, personal_workspace, source, prepared)
                    # Reconstruct known inputs under the current provenance/base
                    # before the one atomic store commit. No token swap/refresh.
                    fresh = (store._rendition_payload if rendition else store._received_file_payload)(**arguments)
                    if fresh != payload:
                        raise BrainStoreError("evidence_mismatch", "Received-file request context changed")
                    return (store._commit_artifact_rendition if rendition else store._commit_received_file)(payload, arguments["request_key"], prepared)
        return await _settled_blocking(commit)
    finally:
        _IMPORT_SLOT.release()


async def register_received_file(*args, **kwargs):
    # Connection loss is uncertain completion. A separate live task owns the
    # slot across started worker/commit cleanup even if its caller disappears.
    # This is one in-process request, not a durable job/lease/queue framework.
    task = asyncio.create_task(_register_received_file(*args, **kwargs))
    _active_received_calls.add(task)
    def finished(done):
        _active_received_calls.discard(done)
        if not done.cancelled():done.exception()
    task.add_done_callback(finished)
    return await asyncio.shield(task)
