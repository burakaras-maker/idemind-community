# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Verified-credential lifecycle for durable lightweight display previews.

The source is a PNG/JPEG display copy, never proof of native-original bytes.
All admission and original-credential checks reuse the existing file boundary.
"""
import asyncio

from .host_files import _IMPORT_SLOT, HostFileError
from .received_boundary import _verify_original, _commit_credential_gate, _settled_blocking
from .store import BrainStore, BrainStoreError
from .display_previews import prepare_display_preview
from .display_preview_policy import require_display_preview_write

_active_display_calls = set()


async def _capture_display_preview(db_path, config, verifier, registry, budget,
                                   original, arguments, source, local_tenant=None):
    require_display_preview_write()
    if config is None or registry is None:
        raise BrainStoreError("credential_context_unavailable", "Display capture requires authenticated verified-credential admission")
    context = await _verify_original(verifier, original, config)
    if local_tenant is not None and local_tenant != context.tenant_id:
        raise BrainStoreError("credential_context_unavailable", "Display capture account differs from verified admission")

    def inspect_request(charge_budget):
        require_display_preview_write()
        with registry.admission():
            _commit_credential_gate(context, registry)
            if charge_budget and not budget.allow(context.tenant_id):
                raise BrainStoreError("rate_limited", "Too many design operations; retry shortly with the same key")
            with BrainStore(db_path, context.tenant_id) as store:
                payload = store._display_preview_payload(**arguments)
                replay = store._display_preview_replay(payload, arguments["request_key"])
                if replay is None:
                    store._check_revision(store._project(payload["identity"]["project_id"]), payload["expected_revision"])
                return payload, replay

    payload, replay = await _settled_blocking(inspect_request, True)
    if replay is not None:
        return replay
    from .received_boundary import _admit_preview
    if not await _admit_preview(_IMPORT_SLOT):
        raise HostFileError("host_file_busy", "Host file preparation is busy; retry shortly")
    try:
        # No database transaction while fetching/decoding.
        # Keep import capacity until the bounded worker and commit have settled.
        payload, replay = await _settled_blocking(inspect_request, False)
        if replay is not None:
            return replay
        prepared = await _settled_blocking(prepare_display_preview, source)
        current = await _verify_original(verifier, original, config)
        if current != context:
            raise BrainStoreError("authentication_required", "Original credential context changed")

        def commit():
            with registry.admission():
                _commit_credential_gate(context, registry)
                with BrainStore(db_path, context.tenant_id) as store:
                    fresh = store._display_preview_payload(**arguments)
                    if fresh != payload:
                        raise BrainStoreError("evidence_mismatch", "Display-preview request context changed")
                    return store._commit_display_preview(payload, arguments["request_key"], prepared)
        return await _settled_blocking(commit)
    finally:
        _IMPORT_SLOT.release()


async def capture_display_preview(*args, **kwargs):
    # A disconnected HTTP caller cannot cancel a bounded worker and release its
    # slot before completion; reconcile a retry through the durable request key.
    task = asyncio.create_task(_capture_display_preview(*args, **kwargs))
    _active_display_calls.add(task)
    def finished(done):
        _active_display_calls.discard(done)
        if not done.cancelled():
            done.exception()
    task.add_done_callback(finished)
    return await asyncio.shield(task)
