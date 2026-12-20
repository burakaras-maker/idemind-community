# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded, in-memory viewing PDFs from one complete saved preview set.

The caller must freshly authorize the exact project/artifact/hash and verify
that every supplied preview belongs to that version. This module performs no
file/network/database access and never reads, creates or substitutes an original
or print master. Pixel dimensions determine aspect only, not physical print size.
JPEG streams are embedded unchanged; PNG transparency uses an un-matted SMask.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import re
from collections.abc import Sequence
import warnings
import zlib

from PIL import Image, ImageCms

MAX_PAGES = 100
MAX_PAGE_BYTES = 1_000_000
MAX_PAGE_PIXELS = 20_000_000
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_ICC_BYTES = 128 * 1024


class PreviewDocumentError(ValueError):
    """A bounded, safe failure code; no partial PDF is returned."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PreviewPage:
    page_number: int
    data: bytes
    mime_type: str
    sha256: str


@dataclass(frozen=True)
class PreviewPdf:
    data: bytes
    sha256: str
    page_count: int
    project_id: str
    artifact_id: str
    artifact_sha256: str
    mime_type: str = "application/pdf"

    @property
    def byte_size(self) -> int:
        return len(self.data)


def _fail(code: str, message: str):
    raise PreviewDocumentError(code, message)


def _hash(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _pdf_text(value: str) -> bytes:
    return b"<" + (b"\xfe\xff" + value.encode("utf-16-be")).hex().encode("ascii") + b">"


class _Objects:
    def __init__(self):
        self.items: list[bytes | None] = [None, None, None]
        self.size = 0

    def add(self, value: bytes) -> int:
        self.size += len(value)
        if self.size > MAX_TOTAL_BYTES:
            _fail("output_budget_exceeded", "The complete viewing PDF exceeds its size limit.")
        self.items.append(value)
        return len(self.items)

    def stream(self, attributes: bytes, data: bytes) -> int:
        return self.add(b"<< " + attributes + b" /Length " + str(len(data)).encode() + b" >>\nstream\n" + data + b"\nendstream")

    def finish(self) -> bytes:
        result = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        def append(value):
            if len(result) + len(value) > MAX_TOTAL_BYTES:
                _fail("output_budget_exceeded", "The complete viewing PDF exceeds its size limit.")
            result.extend(value)
        for index, body in enumerate(self.items, 1):
            assert body is not None
            offsets.append(len(result))
            append(str(index).encode() + b" 0 obj\n" + body + b"\nendobj\n")
        xref = len(result)
        append(b"xref\n0 " + str(len(offsets)).encode() + b"\n0000000000 65535 f \n")
        for offset in offsets[1:]:
            append(f"{offset:010d} 00000 n \n".encode())
        append(b"trailer\n<< /Size " + str(len(offsets)).encode() + b" /Root 1 0 R /Info 3 0 R >>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n")
        return bytes(result)


def _deflate(data: bytes) -> bytes:
    encoder = zlib.compressobj()
    result = bytearray()
    for start in range(0, len(data), 1024 * 1024):
        result.extend(encoder.compress(data[start:start + 1024 * 1024]))
        if len(result) > MAX_TOTAL_BYTES:
            _fail("output_budget_exceeded", "The complete viewing PDF exceeds its size limit.")
    result.extend(encoder.flush())
    if len(result) > MAX_TOTAL_BYTES:
        _fail("output_budget_exceeded", "The complete viewing PDF exceeds its size limit.")
    return bytes(result)


def _colorspace(image, components, objects):
    alternate = b"/DeviceRGB" if components == 3 else b"/DeviceGray"
    icc = image.info.get("icc_profile")
    if not icc:
        return alternate
    if type(icc) is not bytes or not 128 <= len(icc) <= MAX_ICC_BYTES:
        _fail("color_profile_unsupported", "The preview color profile is unsupported.")
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        if profile.profile.xcolor_space.strip() != ("RGB" if components == 3 else "GRAY"):
            _fail("color_profile_unsupported", "The preview color profile does not match its pixels.")
    except PreviewDocumentError:
        raise
    except Exception as exc:
        raise PreviewDocumentError("color_profile_unsupported", "The preview color profile is invalid.") from exc
    ref = objects.stream(b"/N " + str(components).encode() + b" /Alternate " + alternate + b" /Filter /FlateDecode", _deflate(icc))
    return b"[/ICCBased " + str(ref).encode() + b" 0 R]"


def _image(page: PreviewPage, objects: _Objects):
    expected_format = {"image/jpeg": "JPEG", "image/png": "PNG"}.get(page.mime_type)
    if expected_format is None:
        _fail("unsupported_image", "Only saved JPEG or PNG page previews are supported.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(page.data), formats=[expected_format]) as image:
                width, height = image.size
                if width < 1 or height < 1 or width * height > MAX_PAGE_PIXELS:
                    _fail("image_dimensions_exceeded", "A preview exceeds the decoded pixel limit.")
                if getattr(image, "n_frames", 1) != 1:
                    _fail("unsupported_image", "An animated preview cannot represent one document page.")
                if image.getexif().get(274, 1) != 1:
                    _fail("orientation_unsupported", "Use a page preview with its orientation already applied.")
                if image.mode not in {"RGB", "RGBA", "L", "LA", "P", "1"}:
                    _fail("unsupported_image", "The preview pixel mode requires a verified render first.")
                image.load()
                if expected_format == "JPEG":
                    if image.mode not in {"RGB", "L"}:
                        _fail("unsupported_image", "The JPEG pixel mode is unsupported.")
                    components = 3 if image.mode == "RGB" else 1
                    color = _colorspace(image, components, objects)
                    payload, filter_name, mask = page.data, b"/DCTDecode", None
                else:
                    if image.mode == "P":
                        decoded = image.convert("RGBA" if "transparency" in image.info else "RGB")
                    elif image.mode == "1":
                        decoded = image.convert("L")
                    else:
                        decoded = image.copy()
                    try:
                        components = 1 if decoded.mode in {"L", "LA"} else 3
                        color = _colorspace(image, components, objects)
                        mask = None
                        if decoded.mode in {"RGBA", "LA"}:
                            alpha = decoded.getchannel("A")
                            try:
                                mask = objects.stream(b"/Type /XObject /Subtype /Image /Width " + str(width).encode() + b" /Height " + str(height).encode() + b" /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode", _deflate(alpha.tobytes()))
                            finally:
                                alpha.close()
                            plain = decoded.convert("RGB" if components == 3 else "L")
                        else:
                            plain = decoded
                        try:
                            payload = _deflate(plain.tobytes())
                        finally:
                            if plain is not decoded:
                                plain.close()
                        filter_name = b"/FlateDecode"
                    finally:
                        decoded.close()
                attrs = b"/Type /XObject /Subtype /Image /Width " + str(width).encode() + b" /Height " + str(height).encode() + b" /ColorSpace " + color + b" /BitsPerComponent 8 /Filter " + filter_name
                if mask is not None:
                    attrs += b" /SMask " + str(mask).encode() + b" 0 R"
                return objects.stream(attrs, payload), width, height
    except PreviewDocumentError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise PreviewDocumentError("image_dimensions_exceeded", "A preview exceeds the decoded pixel limit.") from exc
    except Exception as exc:
        raise PreviewDocumentError("image_invalid", "A saved page preview cannot be decoded.") from exc


def build_preview_pdf(*, project_id: str, artifact_id: str, artifact_sha256: str,
                      page_count: int, pages: Sequence[PreviewPage]) -> PreviewPdf:
    """Return a complete, transient display PDF or raise PreviewDocumentError.

    Every physical page 1..page_count must be present exactly once. Input order is
    normalized to physical page order. The result carries exact-version metadata;
    it never implies original-byte access, print fidelity or source approval.
    """
    if any(type(value) is not str or not 1 <= len(value) <= 200 or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
           for value in (project_id, artifact_id)) or not _hash(artifact_sha256):
        _fail("invalid_scope", "Use one exact registered artifact identity.")
    if type(page_count) is not int or not 1 <= page_count <= MAX_PAGES:
        _fail("invalid_page_count", "A complete viewing PDF supports 1-100 pages.")
    if not isinstance(pages, Sequence) or isinstance(pages, (bytes, str)) or len(pages) != page_count:
        _fail("incomplete_pages", "Every saved page is required for the complete viewing PDF.")
    numbers = set()
    total = 0
    for page in pages:
        if not isinstance(page, PreviewPage) or type(page.page_number) is not int or not 1 <= page.page_number <= page_count:
            _fail("invalid_page", "Use one valid saved preview for each physical page.")
        if page.page_number in numbers:
            _fail("duplicate_page", "Each physical page must occur exactly once.")
        numbers.add(page.page_number)
        if type(page.mime_type) is not str or page.mime_type not in {"image/jpeg", "image/png"}:
            _fail("unsupported_image", "Only saved JPEG or PNG page previews are supported.")
        if type(page.data) is not bytes or not 0 < len(page.data) <= MAX_PAGE_BYTES:
            _fail("page_too_large", "A saved page exceeds the preview byte limit.")
        total += len(page.data)
        if total > MAX_TOTAL_BYTES:
            _fail("input_budget_exceeded", "The complete preview set exceeds its size limit.")
        if not _hash(page.sha256) or hashlib.sha256(page.data).hexdigest() != page.sha256:
            _fail("page_hash_mismatch", "A saved page does not match its recorded hash.")
    if numbers != set(range(1, page_count + 1)):
        _fail("incomplete_pages", "Every saved page is required for the complete viewing PDF.")
    objects = _Objects()
    page_refs = []
    for page in sorted(pages, key=lambda p: p.page_number):
        image_ref, width, height = _image(page, objects)
        scale = min(1, 1600 / max(width, height))
        w, h = f"{width * scale:.6f}".encode(), f"{height * scale:.6f}".encode()
        content = objects.stream(b"", b"q\n" + w + b" 0 0 " + h + b" 0 0 cm\n/Preview Do\nQ\n")
        page_refs.append(objects.add(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 " + w + b" " + h + b"] /Resources << /XObject << /Preview " + str(image_ref).encode() + b" 0 R >> >> /Contents " + str(content).encode() + b" 0 R >>"))
    objects.items[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects.items[1] = b"<< /Type /Pages /Count " + str(page_count).encode() + b" /Kids [" + b" ".join(str(ref).encode() + b" 0 R" for ref in page_refs) + b"] >>"
    objects.items[2] = b"<< /Title " + _pdf_text("Idemind viewing copy") + b" /Producer " + _pdf_text("Idemind preview document") + b" /IdemindRole " + _pdf_text("display_preview_only") + b" /IdemindProject " + _pdf_text(project_id) + b" /IdemindArtifact " + _pdf_text(artifact_id) + b" /IdemindArtifactSHA256 " + _pdf_text(artifact_sha256) + b" /IdemindCoverage " + _pdf_text("complete_saved_preview_set") + b" >>"
    data = objects.finish()
    return PreviewPdf(data=data, sha256=hashlib.sha256(data).hexdigest(), page_count=page_count,
                      project_id=project_id, artifact_id=artifact_id, artifact_sha256=artifact_sha256)
