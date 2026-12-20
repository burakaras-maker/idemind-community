# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Image-bound admission for the preview-only writer rollout.

The writer image carries the source capability; preview writes still require
the exact operational service switch and remain disabled when it is absent.
The frozen reader bridge keeps its false literal regardless of that shared
switch. There is no request, local-account or constructor capability override.
"""
from __future__ import annotations

import os

_IMAGE_WRITER_CAPABLE = True
_WRITE_SWITCH_ENV = "IDEMIND_DISPLAY_PREVIEW_WRITES"


def display_preview_capture_capability():
    return {"available": _IMAGE_WRITER_CAPABLE is True and os.environ.get(_WRITE_SWITCH_ENV) == "1",
            "policy": "image_bound_and_service_switch", "preview_only": True,
            "original_bytes_stored": False}


def require_creative_relation_write():
    # New received-file relation fields are understood by the reader bridge but
    # cannot be emitted before its separately qualified writer successor.
    if _IMAGE_WRITER_CAPABLE is not True:
        from .store import BrainStoreError
        raise BrainStoreError("creative_relation_write_disabled",
            "This reader release cannot create new creative-relation records; existing relations remain readable.")


def require_display_preview_write():
    """Require both qualified image capability and the strict operational switch."""
    if _IMAGE_WRITER_CAPABLE is not True or os.environ.get(_WRITE_SWITCH_ENV) != "1":
        from .store import BrainStoreError
        raise BrainStoreError(
            "display_preview_write_disabled",
            "Display-preview capture is disabled for this release or service; saved display pages remain readable.",
        )
