# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded on-disk observation for explicit diagnostics, never attestation.

No imports of measured modules, environment lookup, network, or user records.
The source anchor is supplied by internal code, not by a public tool argument.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat

# Fixed relative allowlist. Symbolic output labels deliberately omit paths.
_FILES = (
    ('capture_store', ('designer_brain', 'store.py')),
    ('capture_workspace', ('designer_brain', 'workspace.py')),
    ('capture_host_files', ('designer_brain', 'host_files.py')),
    ('capture_creative_workspace', ('designer_brain', 'creative_workspace.py')),
    ('workspace_javascript', ('designer_brain', 'static', 'design-panel', 'workspace.js')),
)
_MAX_BYTES = 4 * 1024 * 1024


def _unavailable():
    return {'status': 'unavailable', 'sha256': None, 'bytes': None}


def _read_fixed(root_fd, parts):
    """Descriptor-relative traversal refuses symlinks in every allowlisted part."""
    descriptors = []
    try:
        directory = root_fd
        for part in parts[:-1]:
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=directory)
            descriptors.append(directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=directory)
        descriptors.append(fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_BYTES:
            return _unavailable()
        digest = hashlib.sha256()
        count = 0
        while True:
            chunk = os.read(fd, min(65536, _MAX_BYTES + 1 - count))
            if not chunk:
                break
            count += len(chunk)
            if count > _MAX_BYTES:
                return _unavailable()
            digest.update(chunk)
        after = os.fstat(fd)
        # Detect ordinary concurrent rewrites. Not a hostile-filesystem proof.
        stable = (before.st_dev, before.st_ino, before.st_size,
                  before.st_mtime_ns, before.st_ctime_ns) == (
                  after.st_dev, after.st_ino, after.st_size,
                  after.st_mtime_ns, after.st_ctime_ns)
        if not stable or count != after.st_size:
            return _unavailable()
        return {'status': 'measured', 'sha256': digest.hexdigest(), 'bytes': count}
    except (OSError, ValueError, TypeError):
        return _unavailable()
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def observe_source_files(source_anchor):
    """Observe a fixed five-file subset; all other identity dimensions stay unknown.

    The anchor and Python metadata are not trusted provenance. Individual reads
    are bounded, but this is not an atomic snapshot or runtime/build attestation.
    Fail closed on unsupported descriptor traversal, missing files, symlinks,
    oversize/nonregular input, and ordinary changes during a read. Never echo
    input paths or exceptions in the response.
    """
    report = {
        'schema_version': 1,
        'basis': 'selected_on_disk_bytes_at_read_time',
        'scope': 'four_capture_modules_and_workspace_javascript_only',
        'observation_status': 'unavailable',
        'files': {label: _unavailable() for label, _ in _FILES},
        'loaded_code_identity': 'unknown',
        'registered_ui_resource_identity': 'unknown',
        'delivered_ui_resource_identity': 'unknown',
        'deployment_attestation': 'unknown',
        'source_commit': None,
        'active_release': None,
        'rollback_target': None,
        'rollback_owner': None,
        'host_pixels_verified': False,
        'atomic_snapshot': False,
    }
    if (not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY')
            or os.open not in os.supports_dir_fd):
        return report
    root_fd = None
    try:
        # Do not resolve symlinks silently. Walk the absolute anchor descriptor-
        # relatively too, so parent-directory links cannot redirect the read.
        anchor = Path(source_anchor)
        if not anchor.is_absolute() or '..' in anchor.parts:
            return report
        root_fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        for part in anchor.parts[1:]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                              dir_fd=root_fd)
            os.close(root_fd)
            root_fd = next_fd
        for label, parts in _FILES:
            report['files'][label] = _read_fixed(root_fd, parts)
        measured = sum(item['status'] == 'measured' for item in report['files'].values())
        report['observation_status'] = 'complete' if measured == len(_FILES) else (
            'partial' if measured else 'unavailable')
    except (OSError, ValueError, TypeError):
        pass
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return report
