# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Read one explicit public Pin via the registered Pinterest oEmbed endpoint.

No search, redirects, persistent cache or account credentials. The response HTML
is checked for identity and never executed. Treat titles as untrusted UI text.
"""
from __future__ import annotations

import io
import json
import re
import time
from html.parser import HTMLParser

import httpx
from PIL import Image, ImageOps, ImageChops, ImageStat

_ORIGIN = "https://www.pinterest.com"
_PIN = re.compile(r"https://www\.pinterest\.com/pin/([1-9][0-9]{0,19})/")
_THUMB = re.compile(
    r"https://i\.pinimg\.com/236x/([a-f0-9]{2})/([a-f0-9]{2})/([a-f0-9]{2})/"
    r"\1\2\3[a-f0-9]{26}\.(?:jpg|jpeg|png|webp)"
)
_HEADERS = {
    "User-Agent": "Idemind-ReferenceSearch/1.0",
    "Accept-Encoding": "identity",
}


def _read(url: str, *, pin: str | None = None, detail: bool = False) -> bytes:
    limit = 32_768 if pin else (3_000_000 if detail else 600_000)
    allowed = {"application/json"} if pin else {"image/jpeg", "image/png", "image/webp"}
    deadline = time.monotonic() + 3.0
    try:
        # A single-use client prevents cookies from crossing requests.
        with httpx.stream(
            "GET", url, params={"url": pin} if pin else None, headers=_HEADERS,
            follow_redirects=False, trust_env=False, timeout=httpx.Timeout(2.0, connect=1.5),
        ) as response:
            if (response.status_code != 200
                    or response.headers.get("content-type", "").partition(";")[0].lower() not in allowed
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or int(response.headers.get("content-length", "0")) > limit):
                raise ValueError("Unexpected Pin response.")
            data = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline or len(data) + len(chunk) > limit:
                    raise ValueError("Pin response exceeded its budget.")
                data.extend(chunk)
            return bytes(data)
    except httpx.HTTPError as exc:
        raise ValueError("Pinterest unavailable.") from exc


class _PinFrame(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        sources = [value for key, value in attrs if key == "src"]
        if tag != "iframe" or len(sources) != 1:
            raise ValueError("Unexpected Pin embed.")
        self.sources.extend(sources)


def _thumbnail_url(url: str) -> str:
    if not isinstance(url, str) or not _THUMB.fullmatch(url):
        raise ValueError("Invalid Pinterest thumbnail URL.")
    return url


def resolve_pin(url: str) -> dict:
    """Validate one canonical Pin permalink and resolve its official preview."""
    match = _PIN.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise ValueError("A canonical public Pinterest Pin URL is required.")
    pin_id = match[1]
    try:
        info = json.loads(_read(f"{_ORIGIN}/oembed.json", pin=url))
        if (not isinstance(info, dict) or info.get("provider_name") != "Pinterest"
                or info.get("provider_url") != _ORIGIN or info.get("type") != "rich"
                or info.get("version") != "1.0" or not isinstance(info.get("html"), str)):
            raise ValueError("Unexpected Pinterest oEmbed provider.")
        frame = _PinFrame()
        frame.feed(info["html"])
        frame.close()
        if frame.sources != [f"https://assets.pinterest.com/ext/embed.html?id={pin_id}&src=oembed"]:
            raise ValueError("Pinterest Pin mismatch.")
        width, height = info["thumbnail_width"], info["thumbnail_height"]
        if (type(width) is not int or type(height) is not int
                or not 1 <= width <= 236 or not 1 <= height <= 2400):
            raise ValueError("Invalid Pin dimensions.")
        title = info.get("title") or ""
        if not isinstance(title, str):
            raise ValueError("Invalid Pin title.")
        title = re.sub(r"<[^>]*>", "", title[:512])
        title = " ".join("".join(c if c.isprintable() else " " for c in title).split())[:160]
        return {
            "id": pin_id, "title": title or "Pinterest", "source_url": url,
            "image_url": _thumbnail_url(info["thumbnail_url"]), "width": width, "height": height,
        }
    except (KeyError, TypeError, RecursionError, AssertionError) as exc:
        raise ValueError("Invalid Pinterest oEmbed response.") from exc


def fetch_thumbnail(image_url: str) -> bytes:
    """Decode a Pinterest oEmbed 236x preview without cropping or retaining metadata."""
    raw = _read(_thumbnail_url(image_url))
    try:
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as image:
            if (not 1 <= image.width <= 236 or not 1 <= image.height <= 2400
                    or getattr(image, "is_animated", False)):
                raise ValueError("Unexpected Pin thumbnail dimensions.")
            visual = ImageOps.exif_transpose(image).convert("RGBA")
            clean = Image.new("RGB", visual.size, "white")
            clean.paste(visual, mask=visual.getchannel("A"))
            buffer = io.BytesIO()
            clean.save(buffer, "JPEG", quality=92)
            return buffer.getvalue()
    except (Image.DecompressionBombError, OSError, SyntaxError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid Pinterest thumbnail.") from exc



def matches_detail(thumbnail: str, url: str) -> bool:
    """Only an observed public rendition of the exact oEmbed asset. Do not construct URLs."""
    _thumbnail_url(thumbnail)
    return (isinstance(url, str) and len(url) <= 140
            and re.fullmatch(r"https://i\.pinimg\.com/(?:474x|736x|1200x|originals)/"
                             + re.escape(thumbnail.split("/", 4)[4]), url) is not None)


def fetch_detail(thumbnail: str, url: str, preview: bytes) -> tuple[bytes, int, int]:
    """Bound response size and decoded area. Reject crops and other compositions."""
    if not matches_detail(thumbnail, url):
        raise ValueError("Not a matching Pinterest detail.")
    raw = _read(url, detail=True)
    try:
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as src, \
                Image.open(io.BytesIO(preview), formats=("JPEG",)) as small:
            if (src.width * src.height > 10_000_000 or max(src.size) > 6400
                    or getattr(src, "is_animated", False)):
                raise ValueError("Unsupported Pin detail.")
            src.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            visual = ImageOps.exif_transpose(src).convert("RGBA")
            clean = Image.new("RGB", visual.size, "white")
            clean.paste(visual, mask=visual.getchannel("A"))
            ratio = clean.width * small.height / (clean.height * small.width)
            if (clean.width < max(320, small.width * 1.4) or clean.height <= small.height
                    or abs(ratio - 1) > 0.025):
                raise ValueError("Detail is cropped or too small.")
            a = clean.resize((64, 64), Image.Resampling.LANCZOS)
            b = small.convert("RGB").resize(a.size, Image.Resampling.LANCZOS)
            if max(ImageStat.Stat(ImageChops.difference(a, b)).mean) > 10:
                raise ValueError("Detail does not match preview.")
            for quality in (92, 85, 77, 68):
                output = io.BytesIO()
                clean.save(output, "JPEG", quality=quality)
                if output.tell() <= 380_000:
                    return output.getvalue(), clean.width, clean.height
            raise ValueError("Pin detail exceeded its budget.")
    except (Image.DecompressionBombError, OSError, SyntaxError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid Pinterest detail.") from exc
