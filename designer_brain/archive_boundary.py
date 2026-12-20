# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Capture an existing exact original under the original verified credential."""
from .received_boundary import _verify_original, _commit_credential_gate, _settled_blocking
from .store import BrainStore, BrainStoreError


async def archive_original(db_path, config, verifier, registry, budget, original,
                           project_id, artifact_id, source):
    from .host_files import _IMPORT_SLOT, prepare_admitted_original, checked_host_file_id, HostFileError
    if config is None or registry is None:
        raise BrainStoreError("credential_context_unavailable", "Permanent capture requires authenticated original-credential admission")
    context = await _verify_original(verifier, original, config)

    def inspect(charge=False):
        with registry.admission():
            _commit_credential_gate(context, registry)
            if charge and not budget.allow(context.tenant_id):
                raise BrainStoreError("rate_limited", "Too many operations; retry shortly")
            with BrainStore(db_path, context.tenant_id) as store:
                target = store.verify_preview_target(project_id, artifact_id)
                from .artwork_source import require_source_file_identity
                require_source_file_identity(target["artifact"], source["file_id"])
                _, artifact = store._workspace_artifact(project_id, artifact_id)
                saved = store._archived_file(artifact)
                return target, store._archive_receipt(saved) if saved else None

    target, replay = await _settled_blocking(inspect, True)
    if replay is not None:
        return replay
    if not _IMPORT_SLOT.acquire(blocking=False):
        raise HostFileError("host_file_busy", "Original capture is busy; retry shortly")
    try:
        prepared = await _settled_blocking(prepare_admitted_original, source, target["artifact"]["sha256"])
        try: retained_id = checked_host_file_id(source["file_id"],download_url=source.get("download_url"))
        except HostFileError: retained_id = None
        if await _verify_original(verifier, original, config) != context:
            raise BrainStoreError("authentication_required", "Original credential context changed")

        def commit():
            with registry.admission():
                _commit_credential_gate(context, registry)
                with BrainStore(db_path, context.tenant_id) as store:
                    with store._write():
                        store._check_revision(store._project(project_id), target["observed_project_revision"])
                        return store._archive_prepared_file(project_id, artifact_id, prepared, original_file_id=retained_id)
        return await _settled_blocking(commit)
    finally:
        _IMPORT_SLOT.release()
