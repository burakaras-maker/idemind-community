# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded exact-original image content; no upload, file ID or editor claim."""
from __future__ import annotations

import base64
import hashlib
import io
import re
import threading
import warnings

from .store import BrainStoreError

# Internal budgets, not advertised host/model input limits. Never resize to fit.
MAX_IMAGE_CONTEXT_BYTES = 4 * 1024 * 1024
MAX_IMAGE_CONTEXT_PIXELS = 20_000_000
_CONTEXT_SLOT = threading.BoundedSemaphore(1)


def original_image_context(file, artifact_id):
    """Validate an already authorized archive read and retain its exact bytes.

    Callers must use the existing authenticated get_artwork_file reader first.
    This helper does not resolve identities, fetch data or grant source access.
    """
    def refuse(code, message):
        raise BrainStoreError(code, message)

    if (type(file) is not dict or file.get("state") != "stored"
            or file.get("artifact_id") != artifact_id or file.get("role") != "original"):
        refuse("artwork_image_context_original_required", "Image context requires the exact archived original, never a rendition or preview")
    digest = file.get("artifact_sha256")
    if (type(digest) is not str or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or file.get("content_sha256") != digest):
        refuse("artwork_image_context_invalid", "Archived original identity is invalid; no image context was returned")
    mime = file.get("mime_type")
    if mime not in ("image/png", "image/jpeg"):
        refuse("artwork_image_context_unsupported", "Image context supports only original PNG/JPEG; no preview or other file was substituted")
    size, encoded = file.get("byte_size"), file.get("content_base64")
    if type(size) is int and size > MAX_IMAGE_CONTEXT_BYTES:
        refuse("artwork_image_context_too_large", "Original exceeds the internal 4 MiB image-context budget; use an existing authorized original-file route, never a resized substitute")
    if (type(size) is not int or size < 1 or type(encoded) is not str
            or len(encoded) != 4 * ((size + 2) // 3)):
        refuse("artwork_image_context_invalid", "Archived original byte count is invalid; no image context was returned")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        refuse("artwork_image_context_invalid", "Archived original encoding is invalid; no image context was returned")
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        refuse("artwork_image_context_invalid", "Archived original bytes differ from the selected identity; no image context was returned")
    if not _CONTEXT_SLOT.acquire(blocking=False):
        refuse("artwork_image_context_busy", "Another original image is being checked; no image context was returned")
    try:
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG"]) as image:
                if (image.format != {"image/png": "PNG", "image/jpeg": "JPEG"}[mime]
                        or image.width < 1 or image.height < 1
                        or image.width * image.height > MAX_IMAGE_CONTEXT_PIXELS
                        or getattr(image, "n_frames", 1) != 1):
                    raise ValueError
                image.load()
    except Exception:
        # Decoder errors can contain source details. Never relay or log them.
        refuse("artwork_image_context_invalid", "Original is not a supported bounded static PNG/JPEG; no image context was returned")
    finally:
        _CONTEXT_SLOT.release()
    receipt = {key: file[key] for key in ("state", "artifact_id", "artifact_sha256",
        "role", "content_sha256", "mime_type", "byte_size")}
    receipt["image_context"] = {"state": "included", "source": "archived_original",
        "original_bytes_unchanged": True, "host_file_id_created": False,
        "model_image_input_verified": False, "native_imagegen_input_verified": False}
    return receipt, {"type": "image", "mimeType": mime, "data": encoded}
