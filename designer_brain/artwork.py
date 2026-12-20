# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded passive thread-panel transport; never fetch a URI or publish a file."""
from .selected_previews import live_condition, effective_expiry
import base64
import binascii
import hashlib
import json
import re

import struct

MAX_PREVIEW_SIDE = 20_000
MAX_PREVIEW_PIXELS = 20_000_000
MAX_BUNDLE_PREVIEW_PIXELS = 40_000_000
MAX_IMAGE_PARTS = 4096


def preview_dimensions(data, mime):
    """Reject oversized/animated/ambiguous PNG/JPEG before any image decode.

    Caller first bounds encoded bytes. This checks container shape and declared
    dimensions only; compressed pixels still require the normal safe decoder.
    """
    def require(condition):
        if not condition:
            raise ValueError("Unsupported or unsafe passive image structure")

    def dimensions(width, height):
        require(0 < width <= MAX_PREVIEW_SIDE and 0 < height <= MAX_PREVIEW_SIDE
                and width * height <= MAX_PREVIEW_PIXELS)
        return width, height

    if mime == "image/png":
        require(data.startswith(b"\x89PNG\r\n\x1a\n"))
        offset, parts, size, color = 8, 0, None, None
        saw_idat = ended_idat = saw_palette = False
        idat_bytes = 0
        while offset < len(data):
            parts += 1
            require(parts <= MAX_IMAGE_PARTS and len(data) - offset >= 12)
            length = int.from_bytes(data[offset:offset + 4], "big")
            kind = data[offset + 4:offset + 8]
            end = offset + 12 + length
            require(end <= len(data) and len(kind) == 4 and all(65 <= c <= 90 or 97 <= c <= 122 for c in kind)
                    and 65 <= kind[2] <= 90)
            body = data[offset + 8:offset + 8 + length]
            require(kind not in (b"acTL", b"fcTL", b"fdAT", b"iCCP", b"zTXt", b"iTXt"))
            if parts == 1:
                require(kind == b"IHDR" and length == 13)
                width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", body)
                size = dimensions(width, height)
                require(depth in {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}.get(color, ())
                        and compression == 0 and filtering == 0 and interlace in (0, 1))
            elif kind == b"IHDR":
                require(False)
            elif kind == b"PLTE":
                require(not saw_palette and not saw_idat and 0 < length <= 768 and length % 3 == 0 and color not in (0, 4))
                saw_palette = True
            elif kind == b"IDAT":
                require(not ended_idat and (color != 3 or saw_palette))
                saw_idat = True
                idat_bytes += length
            elif kind == b"IEND":
                require(length == 0 and end == len(data) and saw_idat and idat_bytes > 0)
                return size
            else:
                # Unknown critical chunks can change decoding semantics.
                require(kind[0] >= 97)
            if saw_idat and kind != b"IDAT":
                ended_idat = True
            offset = end
        require(False)
    elif mime == "image/jpeg":
        require(data.startswith(b"\xff\xd8"))
        offset, parts, size, component_ids, saw_scan = 2, 0, None, set(), False
        while offset < len(data):
            parts += 1
            require(parts <= MAX_IMAGE_PARTS and data[offset] == 255)
            while offset < len(data) and data[offset] == 255:
                offset += 1
            require(offset < len(data))
            marker = data[offset]
            offset += 1
            if marker == 0xD9:
                require(size is not None and saw_scan and offset == len(data))
                return size
            require(marker in (0xC0, 0xC1, 0xC2, 0xC4, 0xCC, 0xDA, 0xDB, 0xDD, 0xFE)
                    or 0xE0 <= marker <= 0xEF)
            require(offset + 2 <= len(data))
            length = int.from_bytes(data[offset:offset + 2], "big")
            end = offset + length
            require(length >= 2 and end <= len(data))
            body = data[offset + 2:end]
            if marker in (0xC0, 0xC1, 0xC2):
                require(size is None and len(body) >= 6)
                precision, height, width, components = struct.unpack(">BHHB", body[:6])
                require(precision == 8 and components in (1, 3, 4) and length == 8 + 3 * components)
                component_ids = set(body[6::3])
                require(len(component_ids) == components)
                size = dimensions(width, height)
            elif marker == 0xE2:
                require(not body.startswith(b"MPF\x00"))
            elif marker == 0xDD:
                require(length == 4)
            elif marker == 0xDA:
                require(size is not None and len(body) >= 4)
                components = body[0]
                require(1 <= components <= len(component_ids) and length == 6 + 2 * components)
                selectors = set(body[1:1 + 2 * components:2])
                require(len(selectors) == components and selectors <= component_ids)
                saw_scan = True
                offset = end
                # Scan compressed bytes only to locate the next real marker;
                # stuffed FF00 bytes and restart markers are not segment starts.
                while offset < len(data):
                    if data[offset] != 255:
                        offset += 1
                        continue
                    marker_start = offset
                    while offset < len(data) and data[offset] == 255:
                        offset += 1
                    require(offset < len(data))
                    if data[offset] == 0 or 0xD0 <= data[offset] <= 0xD7:
                        offset += 1
                        continue
                    offset = marker_start
                    break
                continue
            offset = end
        require(False)
    else:
        require(False)

MAX_THREAD_BYTES = 192 * 1024
MAX_PREVIEW_BYTES = 48 * 1024


def checked_thread_artwork(store, project_id, bundle, *, max_thread_bytes=MAX_THREAD_BYTES, max_preview_bytes=MAX_PREVIEW_BYTES, allow_unpreviewed_selection=False, _verified_source_preview=False):
    from .store import BrainStoreError, _reference_uri
    def require(condition, message):
        if not condition:
            raise BrainStoreError("validation_error", message)
    try:
        raw = json.dumps(bundle, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeError):
        raise BrainStoreError("validation_error", "Artwork must be valid bounded JSON") from None
    require(len(raw) <= max_thread_bytes, "Thread artwork exceeds its passive transport budget")
    require(isinstance(bundle, dict), "Artwork must be a prepared panel bundle")
    fields = {"kind", "schema_version", "project_id", "brand_id", "title", "observed_project_revision",
              "selected_artifact_id", "selected_page_number", "versions"}
    require(set(bundle) <= fields, "Thread artwork contains unsupported fields")
    project = store._project(project_id)
    require(bundle.get("kind") == "idemind.design-panel" and bundle.get("schema_version") == 1,
            "Unsupported panel bundle")
    require(bundle.get("project_id") == project_id and bundle.get("brand_id") == project["brand_id"],
            "Artwork scope differs from the authorized project")
    require(type(bundle.get("observed_project_revision")) is int and
            1 <= bundle["observed_project_revision"] <= project["revision"], "Artwork project revision is stale or invalid")
    require(isinstance(bundle.get("title"), str) and 1 <= len(bundle["title"]) <= 500, "Artwork title is invalid")
    require(isinstance(bundle.get("versions"), list) and 1 <= len(bundle["versions"]) <= 8, "Artwork needs 1-8 actual registered versions")
    ids, preview_hashes, total_pixels = set(), set(), 0
    result = json.loads(raw)
    for version in result["versions"]:
        version_fields = {"artifact_id", "sha256", "name", "uri", "version", "preview"}
        from .received_files import FILE_MEASUREMENT
        require(isinstance(version, dict) and version_fields <= set(version) <= version_fields | {"design_version"} | set(FILE_MEASUREMENT),
                "Thread transport currently supports bounded single-view artwork")
        artifact = store.get_artifact(version["artifact_id"])
        from .artwork_source import require_artwork_source
        require_artwork_source(store, artifact)
        require(artifact["project_id"] == project_id and artifact["brand_id"] == project["brand_id"] and
                artifact["sha256"] == version["sha256"] and artifact["uri"] == version["uri"],
                "Artwork reference/hash differs from the registered version")
        for key, value in FILE_MEASUREMENT.items():
            if key in version:
                require(key in artifact and version[key] == artifact[key], "Artwork received-byte semantics differ from authoritative registration")
            if key in artifact:version[key] = artifact[key]
        if version.get("design_version") is not None:
            from .design_version import DesignVersion
            try:
                checked = DesignVersion.model_validate(version["design_version"]).model_dump()
            except (ValueError, TypeError):
                raise BrainStoreError("validation_error", "Artwork meaningful-version metadata is invalid") from None
            require(checked == artifact.get("design_version"), "Artwork meaningful-version metadata differs from the registered artifact")
        else:
            version.pop("design_version", None)
        # Labels come from the stored artifact record after identity checks,
        # including when a valid old client omits this optional display field.
        if "design_version" in artifact:
            version["design_version"] = artifact["design_version"]
        _reference_uri(version["uri"])
        require(version["artifact_id"] not in ids and type(version["version"]) is int and version["version"] > 0,
                "Artwork version identity is invalid or duplicated")
        ids.add(version["artifact_id"])
        require(isinstance(version["name"], str) and 1 <= len(version["name"]) <= 200, "Artwork name is invalid")
        preview = version["preview"]
        require(isinstance(preview, dict) and set(preview) == {"sha256", "data_url", "derived"} and type(preview["derived"]) is bool,
                "Preview must declare its bytes/hash and derivation")
        require(isinstance(preview["data_url"], str) and len(preview["data_url"]) <= 4 * ((max_preview_bytes + 2) // 3) + 32, "Preview exceeds its passive image budget")
        match = re.fullmatch(r"data:image/(png|jpeg);base64,([A-Za-z0-9+/]+={0,2})", preview["data_url"])
        require(match is not None, "Only inline passive PNG/JPEG previews are supported; remote URLs are not fetched")
        try:
            pixels = base64.b64decode(match[2], validate=True)
        except binascii.Error:
            raise BrainStoreError("validation_error", "Invalid preview encoding") from None
        require(len(pixels) <= max_preview_bytes and (pixels.startswith(b"\x89PNG\r\n\x1a\n") if match[1] == "png" else
                pixels.startswith(b"\xff\xd8\xff") and pixels.endswith(b"\xff\xd9")), "Preview MIME/signature/size differs")
        require(hashlib.sha256(pixels).hexdigest() == preview["sha256"], "Preview bytes differ from their reported hash")
        if artifact.get("source_review", {}).get("role") == "recovered_artwork" and preview["sha256"] != artifact["sha256"] and not _verified_source_preview:
            # A caller's derived=True only describes intent; it cannot bind
            # arbitrary pixels to reviewed source bytes. Only the actual host
            # preparation/save paths set the private flag. Public inline input
            # must use exact original bytes or the exact saved live preview.
            import time
            saved = store._db.execute("SELECT data_url FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=? AND preview_sha256=? AND " + live_condition() + "",
                (store._tenant_id, project_id, artifact["id"], artifact["sha256"], preview["sha256"], time.time())).fetchone()
            archived = store._archived_preview(artifact)
            if archived is None:
                display = store._saved_display_preview(artifact)
                archived = display["preview"] if display else None
            require((saved is not None and saved["data_url"] == preview["data_url"]) or
                    (archived is not None and archived == preview), "Recovered artwork preview is not bound to the exact verified source")
        try:
            width, height = preview_dimensions(pixels, "image/" + match[1])
        except ValueError:
            raise BrainStoreError("validation_error", "Preview exceeds its passive image structure or pixel budget") from None
        if preview["sha256"] not in preview_hashes:
            preview_hashes.add(preview["sha256"])
            total_pixels += width * height
            require(total_pixels <= MAX_BUNDLE_PREVIEW_PIXELS, "Artwork exceeds its aggregate passive pixel budget")
        require(preview["derived"] or preview["sha256"] == artifact["sha256"], "Original artwork bytes must match the artifact hash")
    require(bundle.get("selected_page_number", 1) == 1, "Only a single selected view is supported")
    if bundle.get("selected_artifact_id") not in ids:
        # Only the saved-workspace projection opts in. External input panels
        # retain the strict default; no other preview represents this selection.
        require(allow_unpreviewed_selection is True, "Selected artwork must be in the prepared single-view bundle")
        selected = store.get_artifact(bundle.get("selected_artifact_id"))
        require(selected["project_id"] == project_id and selected["brand_id"] == project["brand_id"],
                "Selected artwork differs from the authorized project")
    require(len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= max_thread_bytes,
            "Thread artwork with authoritative labels exceeds its passive transport budget")
    return result
