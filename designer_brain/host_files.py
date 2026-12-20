# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Host file input -> hash-verified passive preview; no durable URLs or originals.

Download policies are pinned in reviewed code. Read-only panels retain exact
origins; authorized preview ingestion additionally permits a narrow host family.
An unconfigured origin stops before DNS. File-param shape alone is not proof
that an arbitrary caller-supplied URL belongs to OpenAI.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
from types import SimpleNamespace

from .store import BrainStoreError, _reject_reference_credentials

# Exact origins reported by the host and explicitly approved for chosen panel images.
# This exact set remains the default for read-only source-file panels.
VERIFIED_DOWNLOAD_ORIGINS: frozenset[str] = frozenset({
    "https://oaisdmntprwestus.blob.core.windows.net",
    "https://oaisdmntprwestus3.blob.core.windows.net",
    "https://oaisdmntpreastus2.blob.core.windows.net",
})
# Proposed write-ingest-only exact origin; activation requires explicit security review.
# Never include this in the read-only panel origin set or infer trust from Azure suffixes.
_INGEST_ONLY_DOWNLOAD_ORIGINS: frozenset[str] = frozenset({
    "https://oaisdmntprukwest.blob.core.windows.net",
    "https://oaisdmntprnortheu.blob.core.windows.net",
})
# These internal immutable selectors are never accepted from MCP/file input or
# the environment. Only the write-authorized ingest callsite selects the family.
EXACT_ORIGINS_ONLY = "exact_origins_only"
WRITE_INGEST_HOST_FILES = "write_ingest_host_files"
# Approved subset of the official *.oaiusercontent.com network domain: one
# ASCII DNS label, nonempty suffix, alphanumeric ends, internal hyphens allowed.
# This is an application policy, not proof of a particular file's provenance.
_INGEST_HOST_PATTERN = r"sdmntpr[a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?\.oaiusercontent\.com"
MAX_ORIGINAL_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_ICC_BYTES = 1024 * 1024
PREVIEW_COLOR_POLICY = "srgb_v1"
MAX_HOST_PREVIEW_BYTES = 1_000_000  # existing panel core budget
MAX_HOST_BUNDLE_BYTES = 2 * 1024 * 1024
WORKER_SECONDS = 32
NETWORK_SECONDS = 15
MAX_WORKER_INPUT_BYTES = 16384

# One import at a time in this service process; callers fail promptly rather
# than accumulating a queue of downloads/decoders. This is not a global limit
# across additional service processes or replicas.
_IMPORT_SLOT = threading.BoundedSemaphore(1)
# Keep the absolute venv entrypoint (resolving its symlink can bypass its pinned
# dependencies). This never searches PATH or accepts a caller-supplied program.
_WORKER_PYTHON = os.path.abspath(sys.executable)
_WORKER_SOURCE = Path(__file__).resolve()
_WORKER_SOURCE_SHA256 = hashlib.sha256(_WORKER_SOURCE.read_bytes()).hexdigest()
_WORKER_ROOT = str(_WORKER_SOURCE.parent.parent)

# -I ignores Python environment overrides, user packages and the caller's cwd.
# Load the pinned source bytes directly, not an installed package or stale pyc.
# Dependencies still come from the trusted deployment and are not a sandbox.
_WORKER_BOOTSTRAP = """
import hashlib, importlib.util, pathlib, sys
source = pathlib.Path(sys.argv[1]).resolve(strict=True)
raw = source.read_bytes()
if hashlib.sha256(raw).hexdigest() != sys.argv[2]:
    raise RuntimeError("Host file worker source changed")
sys.path.insert(0, str(source.parent.parent))
import designer_brain
if pathlib.Path(designer_brain.__file__).resolve() != source.parent / "__init__.py":
    raise RuntimeError("Host file worker package differs")
spec = importlib.util.spec_from_file_location("designer_brain.host_files", source)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
exec(compile(raw, str(source), "exec"), module.__dict__)
if pathlib.Path(module.__file__).resolve() != source:
    raise RuntimeError("Host file worker source differs")
if len(sys.argv) not in (3, 4):
    raise RuntimeError("Host file worker invocation differs")
operation = sys.argv[3] if len(sys.argv) == 4 else module.EXACT_ORIGINS_ONLY
module._worker(operation=operation)
"""

# Treat child output as a protocol, not free-form text to relay to a caller.
_WORKER_ERRORS = {
    "host_file_origin_unverified": "Host file source has not been verified; no download was attempted",
    "host_file_network_blocked": "Host file resolved to an unsafe network address",
    "host_file_unavailable": "Host file preparation could not complete safely",
    "host_file_too_large": "Host file exceeds its bounded image budget",
    "artifact_bytes_differ": "Host file bytes differ from the registered original",
    "invalid_host_file": "Host file image could not be decoded safely",
    "unsupported_image_color": "Image color profile or sample depth is unsupported",
}


class HostFileError(BrainStoreError):
    def __init__(self, code, message, *, origin=None):
        super().__init__(code, message)
        self.origin = origin


def checked_host_file_id(value, *, download_url=None):
    """Keep an exact opaque host reference, not an invented identifier grammar.

    Path/URI appearance is not a reason to alter or discard a host token. Only
    the SDK receives it: it is never opened as a local path or fetched as a URL.
    Inspect HTTP-shaped values solely to avoid retaining obvious credentials.
    """
    if (not isinstance(value, str) or not 1 <= len(value) <= 200
            or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value)):
        raise HostFileError("invalid_host_file", "Host file reference must be bounded text without control characters")
    if download_url is not None and value == download_url:
        raise HostFileError("invalid_host_file", "A download URL cannot be retained as an original-file reference")
    # ASCII scheme matching mirrors JavaScript /i without folding long-s, etc.
    http = re.match(r"^[\s\ufeff]*[hH][tT][tT][pP][sS]?://", value)
    if http:
        tail = value[http.end():]
        secret = "@" in re.split(r"[/?#]", tail, maxsplit=1)[0]
        try:
            # Reuse the artifact-reference policy, including normalized keys,
            # nested encodings and fragment-router parameters. Parsing is for
            # validation only: the exact opaque host token is never rewritten.
            if secret:
                raise ValueError("Credential-bearing authority")
            before_fragment, _, fragment = tail.partition("#")
            _reject_reference_credentials(SimpleNamespace(
                query=before_fragment.partition("?")[2], fragment=fragment), "file_id")
        except (BrainStoreError, ValueError):
            raise HostFileError("invalid_host_file", "A credential-bearing URL cannot be retained as an original-file reference") from None
    return value


def _checked_download_operation(operation):
    if type(operation) is not str or operation not in (EXACT_ORIGINS_ONLY, WRITE_INGEST_HOST_FILES):
        raise HostFileError("invalid_host_file", "Host file operation is invalid")
    return operation


def checked_download_url(value, *, operation=EXACT_ORIGINS_ONLY):
    """Return only a validated URL split; never echo its path/query on error."""
    operation = _checked_download_operation(operation)
    if not isinstance(value, str) or not 1 <= len(value) <= 4096 or re.search(r"[\x00-\x20\x7f\\]", value):
        raise HostFileError("invalid_host_file", "Host file URL is invalid")
    try:
        parts = urlsplit(value)
        # Never turn a Unicode authority into an approved ASCII name via case
        # folding/IDNA normalization. Percent escapes also fail the DNS grammar.
        parts.netloc.encode("ascii")
        host, port = parts.hostname, parts.port
        if (parts.scheme != "https" or parts.username is not None or parts.password is not None
                or parts.fragment or port not in (None, 443) or not host
                or len(host) > 253 or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                or any(label.startswith("-") or label.endswith("-") or len(label) > 63 for label in host.split("."))):
            raise ValueError
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError
        # HTTP request target must be ASCII (an official signed URL is encoded).
        (parts.path + parts.query).encode("ascii")
    except (ValueError, UnicodeError):
        raise HostFileError("invalid_host_file", "Host file URL is invalid") from None
    origin = "https://" + host
    family_allowed = (operation == WRITE_INGEST_HOST_FILES
                      and (origin in _INGEST_ONLY_DOWNLOAD_ORIGINS
                           or re.fullmatch(_INGEST_HOST_PATTERN, host) is not None))
    if origin not in VERIFIED_DOWNLOAD_ORIGINS and not family_allowed:
        raise HostFileError("host_file_origin_unverified",
            "Host file source has not been verified; no download was attempted", origin=origin)
    return parts


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to the DNS-validated IP once; certificate/SNI still use host."""
    def __init__(self, host, address, timeout):
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self):
        family, socktype, proto, _, address = self._address
        raw = socket.socket(family, socktype, proto)
        raw.settimeout(self.timeout)
        try:
            raw.connect(address)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def download_host_file(source, *, operation=EXACT_ORIGINS_ONLY, file_only=False):
    if file_only and operation != WRITE_INGEST_HOST_FILES:
        raise HostFileError("invalid_host_file", "Original capture requires write admission")
    parts = checked_download_url(source["download_url"], operation=operation)
    started = time.monotonic()
    connection = None
    try:
        # The outer worker deadline also bounds an OS resolver that stalls.
        addresses = socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        ips = [ipaddress.ip_address(item[4][0]) for item in addresses]
        if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved
                          or getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
                          or getattr(ip, "teredo", None) for ip in ips):
            raise HostFileError("host_file_network_blocked", "Host file resolved to an unsafe network address")
        remaining = NETWORK_SECONDS - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError
        connection = _PinnedHTTPSConnection(parts.hostname, addresses[0], min(5, remaining))
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        # No proxy, credentials, cookies, redirects, or decompression.
        connection.request("GET", target, headers={"Accept": "*/*" if file_only else "image/png,image/jpeg", "Accept-Encoding": "identity"})
        response = connection.getresponse()
        if response.status != 200:
            raise HostFileError("host_file_unavailable", "Host file is unavailable or requires a fresh authorized reference")
        if response.getheader("Content-Encoding", "identity").lower() not in ("", "identity"):
            raise HostFileError("invalid_host_file", "Compressed host responses are unsupported")
        mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
        if (not file_only and mime not in ("image/png", "image/jpeg") or
                file_only and (not mime or len(mime) > 100) or source.get("mime_type") not in (None, mime)):
            raise HostFileError("invalid_host_file", "Host file MIME differs or is not PNG/JPEG")
        size = response.getheader("Content-Length")
        if size is not None and (not size.isdecimal() or not 0 < int(size) <= MAX_ORIGINAL_BYTES):
            raise HostFileError("host_file_too_large", "Host file exceeds its bounded image budget")
        data = bytearray()
        while True:
            remaining = NETWORK_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError
            if connection.sock:
                connection.sock.settimeout(min(5, remaining))
            chunk = response.read1(min(65536, MAX_ORIGINAL_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_ORIGINAL_BYTES:
                raise HostFileError("host_file_too_large", "Host file exceeds its bounded image budget")
        if not data or size is not None and len(data) != int(size):
            raise HostFileError("invalid_host_file", "Host file is empty or incomplete")
        return bytes(data), mime
    except HostFileError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise HostFileError("host_file_unavailable", "Host file download could not complete safely") from None
    finally:
        if connection:
            connection.close()


def preview_from_original(data, mime, expected_sha256):
    """Legacy preview-only shape; geometry is carried separately by the worker."""
    return _prepared_image_from_original(data, mime, expected_sha256)["preview"]


def _prepared_image_from_original(data, mime, expected_sha256):
    """Decode only exact registered bytes, then strip metadata in a new image."""
    if len(data) > MAX_ORIGINAL_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
        raise HostFileError("artifact_bytes_differ", "Host file bytes differ from the registered original")
    if not (data.startswith(b"\x89PNG\r\n\x1a\n") if mime == "image/png" else
            mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")):
        raise HostFileError("invalid_host_file", "Image signature differs from its MIME")
    try:
        from PIL import Image, ImageOps, ImageCms
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
            if image.width * image.height > MAX_PIXELS or getattr(image, "n_frames", 1) != 1:
                raise HostFileError("invalid_host_file", "Image exceeds the single-view pixel budget")
            image.load()
            encoded_dimensions = {"width": image.width, "height": image.height}
            profile = image.info.get("icc_profile")
            # Bound the decompressed profile before passing it to LittleCMS.
            if "icc_profile" in image.info and (not isinstance(profile, bytes) or
                    not 128 <= len(profile) <= MAX_ICC_BYTES or
                    int.from_bytes(profile[:4], "big") != len(profile) or profile[36:40] != b"acsp"):
                raise HostFileError("unsupported_image_color", "Invalid or oversized ICC profile")
            image = ImageOps.exif_transpose(image)
            raster_dimensions = {
                "schema_version": 1, "basis": "decoded_source_bytes",
                "source_sha256": expected_sha256, "encoded": encoded_dimensions,
                "display": {"width": image.width, "height": image.height},
                "measurement_policy": "pillow_exif_transpose_v1"}
            alpha = "A" in image.getbands() or "transparency" in image.info
            # Pillow otherwise clips 16-bit grayscale to white and silently
            # truncates multichannel 16-bit PNGs. Only this explicit range maps.
            if mime == "image/png" and data[24] == 16:
                if data[25] != 0 or profile is not None or alpha:
                    raise HostFileError("unsupported_image_color", "Unsupported 16-bit color interpretation")
                image = image.convert("I").point(lambda x: x / 257 + .5).convert("L")
            channel = image.convert("RGBA").getchannel("A") if alpha else None
            if profile is not None:
                try:
                    color = image if image.mode in ("RGB", "L", "CMYK") else image.convert("L" if image.mode in ("1", "LA") else "RGB")
                    image = ImageCms.profileToProfile(color, ImageCms.ImageCmsProfile(io.BytesIO(profile)),
                        ImageCms.createProfile("sRGB"), outputMode="RGB", renderingIntent=0)
                except Exception:
                    raise HostFileError("unsupported_image_color", "ICC conversion is unsupported") from None
            elif image.mode == "CMYK":
                raise HostFileError("unsupported_image_color", "CMYK input requires a supported ICC profile")
            else:
                srgb = (.3127, .3290, .64, .33, .3, .6, .15, .06)
                if image.info.get("gamma", .45455) != .45455 or image.info.get("chromaticity", srgb) != srgb:
                    raise HostFileError("unsupported_image_color", "Non-sRGB PNG color metadata requires an ICC profile")
                image = image.convert("RGB")  # Untagged RGB/gray are interpreted as sRGB.
            if channel is not None:
                image.putalpha(channel)
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            clean = Image.new("RGBA" if alpha else "RGB", image.size)
            clean.paste(image)
            preview_mime = "image/png" if alpha else "image/jpeg"
            for attempt in range(5):
                output = io.BytesIO()
                clean.save(output, format="PNG" if alpha else "JPEG", **({} if alpha else {"quality": 88}))
                pixels = output.getvalue()
                if len(pixels) <= MAX_HOST_PREVIEW_BYTES:
                    return {"preview": {"sha256": hashlib.sha256(pixels).hexdigest(), "derived": True,
                            "data_url": "data:" + preview_mime + ";base64," + base64.b64encode(pixels).decode("ascii")},
                            "raster_dimensions": raster_dimensions}
                clean.thumbnail((max(1, int(clean.width * .75)), max(1, int(clean.height * .75))), Image.Resampling.LANCZOS)
    except HostFileError:
        raise
    except Exception:
        raise HostFileError("invalid_host_file", "Host file image could not be decoded safely") from None
    raise HostFileError("host_file_too_large", "A bounded passive preview could not be prepared")


def _process(source, expected_sha256, *, operation=EXACT_ORIGINS_ONLY, measure=False, retain=False, file_only=False):
    if measure and (operation != WRITE_INGEST_HOST_FILES or expected_sha256 is not None):
        raise HostFileError("invalid_host_file", "Invalid received-file mode")
    if (retain or file_only) and operation != WRITE_INGEST_HOST_FILES or file_only and not retain:
        raise HostFileError("invalid_host_file", "Original capture requires write admission")
    data, mime = (download_host_file(source, operation=operation, file_only=True) if file_only else
                  download_host_file(source, operation=operation))
    digest = hashlib.sha256(data).hexdigest() if measure else expected_sha256
    if hashlib.sha256(data).hexdigest() != digest:
        raise HostFileError("artifact_bytes_differ", "Original hash differs from the selected version")
    result = {"original_sha256": digest}
    if not file_only or mime in ("image/png", "image/jpeg"):
        result.update(_prepared_image_from_original(data, mime, digest))
    if retain:
        result.update(original_base64=base64.b64encode(data).decode("ascii"), original_mime_type=mime)
    return result


def _worker_input(source, expected_sha256, *, operation=EXACT_ORIGINS_ONLY, measure=False, retain=False, file_only=False):
    """Bound input before serialization; omit unused file tokens and names."""
    if not isinstance(source, dict):
        raise ValueError
    # Keep the origin-only diagnostic ahead of process admission and DNS.
    checked_download_url(source.get("download_url"), operation=operation)
    mime = source.get("mime_type")
    measured = measure is True and operation == WRITE_INGEST_HOST_FILES and expected_sha256 is None
    if (type(measure) is not bool or measure and not measured
            or mime is not None and (not isinstance(mime, str) or len(mime) > 100)
            or not measured and (not isinstance(expected_sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256))):
        raise ValueError
    envelope = {"source": {"download_url": source["download_url"], "mime_type": mime}, "sha256": expected_sha256}
    if measured:envelope["measure"] = True
    if type(retain) is not bool or type(file_only) is not bool or ((retain or file_only) and operation != WRITE_INGEST_HOST_FILES) or file_only and not retain:
        raise ValueError
    if retain: envelope["retain"] = True
    if file_only: envelope["file_only"] = True
    raw = json.dumps(envelope, ensure_ascii=True).encode("ascii")
    if len(raw) > MAX_WORKER_INPUT_BYTES:
        raise ValueError
    return raw


def _pump_worker(process, raw, deadline, *, output_limit=MAX_HOST_BUNDLE_BYTES):
    """Concurrent nonblocking stdin/stdout, with a cap before buffering output."""
    output = bytearray()
    offset = 0
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            for key, _ in selector.select(remaining):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                try:
                    if key.fileobj is process.stdin:
                        offset += os.write(key.fd, raw[offset:offset + 65536])
                        if offset == len(raw):
                            selector.unregister(process.stdin)
                            process.stdin.close()
                    else:
                        # Read one extra byte at the boundary to distinguish an
                        # exact-cap response from overflow without growing it.
                        chunk = os.read(key.fd, min(65536, output_limit + 1 - len(output)))
                        if not chunk:
                            selector.unregister(process.stdout)
                            process.stdout.close()
                        elif len(output) + len(chunk) > output_limit:
                            raise ValueError
                        else:
                            output.extend(chunk)
                except (BlockingIOError, InterruptedError):
                    continue
    remaining = deadline - time.monotonic()
    if remaining <= 0 or process.wait(timeout=remaining):
        raise ValueError
    return bytes(output)


def _run_worker(raw, *, operation=EXACT_ORIGINS_ONLY, retain=False):
    operation = _checked_download_operation(operation)
    process = None
    try:
        deadline = time.monotonic() + WORKER_SECONDS
        process = subprocess.Popen(
            [_WORKER_PYTHON, "-I", "-B", "-c", _WORKER_BOOTSTRAP,
             str(_WORKER_SOURCE), _WORKER_SOURCE_SHA256]
            + ([operation] if operation != EXACT_ORIGINS_ONLY else []),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, close_fds=True, cwd=_WORKER_ROOT,
            env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
        if retain:
            if operation != WRITE_INGEST_HOST_FILES: raise ValueError
            return _pump_worker(process, raw, deadline, output_limit=MAX_HOST_BUNDLE_BYTES + 4 * ((MAX_ORIGINAL_BYTES + 2) // 3) + 4096)
        return _pump_worker(process, raw, deadline)
    finally:
        # No communicate() or blocking stdin write. Reap before releasing the
        # slot, including when the pipe pump is interrupted. OS launch/reaping
        # itself cannot promise a strict wall-clock bound on every platform.
        if process is not None:
            primary = sys.exc_info()[1]
            interruption = None
            while True:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    break
                except (KeyboardInterrupt, SystemExit) as exc:
                    # A second interruption must not abandon a live child or
                    # release capacity. Defer it until cleanup has completed.
                    interruption = interruption or exc
            for stream in (process.stdin, process.stdout):
                while not stream.closed:
                    try:
                        stream.close()
                    except (KeyboardInterrupt, SystemExit) as exc:
                        interruption = interruption or exc
            if primary is None and interruption is not None:
                raise interruption


def prepare_host_image(source, expected_sha256, *, operation=EXACT_ORIGINS_ONLY, retain=False):
    # Synchronous contract: an HTTP disconnect does not cancel a worker thread.
    # Its own deadline and cleanup remain responsible for bounding each import.
    acquired = False
    try:
        operation = _checked_download_operation(operation)
        raw = _worker_input(source, expected_sha256, operation=operation, retain=retain)
        acquired = _IMPORT_SLOT.acquire(blocking=False)
        if not acquired:
            raise HostFileError("host_file_busy", "Host file preparation is busy; retry shortly")
        result = json.loads(_run_worker(raw, operation=operation, retain=True) if retain else _run_worker(raw, operation=operation))
        if not isinstance(result, dict):
            raise ValueError
        if "error" in result:
            error = result["error"]
            if (set(result) != {"error"} or not isinstance(error, dict)
                    or set(error) != {"code", "message"}
                    or not isinstance(error["code"], str)
                    or error["code"] not in _WORKER_ERRORS
                    or not isinstance(error["message"], str) or len(error["message"]) > 200):
                raise ValueError
            raise HostFileError(error["code"], _WORKER_ERRORS[error["code"]])
        retained = _checked_retained_bytes(result, expected_sha256) if retain else {}
        if set(result) - set(retained) not in ({"original_sha256", "preview"}, {"original_sha256", "preview", "raster_dimensions"}) or result["original_sha256"] != expected_sha256:
            raise ValueError
        if "raster_dimensions" in result:
            from .raster_evidence import validate_measurement
            validate_measurement(result["raster_dimensions"], expected_sha256)
        preview = result["preview"]
        if (not isinstance(preview, dict) or set(preview) != {"sha256", "derived", "data_url"}
                or preview["derived"] is not True or not isinstance(preview["sha256"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", preview["sha256"])
                or not isinstance(preview["data_url"], str)
                or not re.fullmatch(r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/]+={0,2}", preview["data_url"])):
            raise ValueError
        pixels = base64.b64decode(preview["data_url"].split(",", 1)[1], validate=True)
        if not 0 < len(pixels) <= MAX_HOST_PREVIEW_BYTES or hashlib.sha256(pixels).hexdigest() != preview["sha256"]:
            raise ValueError
        return result
    except HostFileError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired):
        raise HostFileError("host_file_unavailable", "Bounded host file preparation could not complete") from None
    finally:
        if acquired:
            _IMPORT_SLOT.release()


def measure_admitted_host_image(source):
    """Caller owns the existing import slot through final commit and cleanup."""
    try:
        raw = _worker_input(source, None, operation=WRITE_INGEST_HOST_FILES, measure=True, retain=True)
        result = json.loads(_run_worker(raw, operation=WRITE_INGEST_HOST_FILES, retain=True))
        if type(result) is not dict:raise ValueError
        if "error" in result:
            err = result["error"]
            if (set(result) != {"error"} or type(err) is not dict or set(err) != {"code", "message"}
                    or err.get("code") not in _WORKER_ERRORS or type(err.get("message")) is not str
                    or len(err["message"]) > 200):raise ValueError
            raise HostFileError(err["code"], _WORKER_ERRORS[err["code"]])
        retained = _checked_retained_bytes(result, result.get("original_sha256"))
        if (set(result) - set(retained) not in ({"original_sha256", "preview"}, {"original_sha256", "preview", "raster_dimensions"}) or type(result["original_sha256"]) is not str
                or re.fullmatch(r"[a-f0-9]{64}", result["original_sha256"]) is None):raise ValueError
        if "raster_dimensions" in result:
            from .raster_evidence import validate_measurement
            validate_measurement(result["raster_dimensions"], result["original_sha256"])
        preview = result["preview"]
        if (type(preview) is not dict or set(preview) != {"sha256", "derived", "data_url"}
                or preview["derived"] is not True or type(preview["sha256"]) is not str
                or re.fullmatch(r"[a-f0-9]{64}", preview["sha256"]) is None
                or type(preview["data_url"]) is not str
                or re.fullmatch(r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/]+={0,2}", preview["data_url"]) is None):raise ValueError
        pixels = base64.b64decode(preview["data_url"].split(",", 1)[1], validate=True)
        if not 0 < len(pixels) <= MAX_HOST_PREVIEW_BYTES or hashlib.sha256(pixels).hexdigest() != preview["sha256"]:raise ValueError
        return result
    except HostFileError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired):
        raise HostFileError("host_file_unavailable", "Bounded received-file preparation could not complete") from None


def _checked_retained_bytes(result, expected_sha256):
    fields = {"original_base64", "original_mime_type"}
    if (not fields <= result.keys() or type(result["original_base64"]) is not str
            or len(result["original_base64"]) > 4 * ((MAX_ORIGINAL_BYTES + 2) // 3)
            or type(result["original_mime_type"]) is not str or not 1 <= len(result["original_mime_type"]) <= 100):
        raise ValueError
    raw = base64.b64decode(result["original_base64"], validate=True)
    if not 0 < len(raw) <= MAX_ORIGINAL_BYTES or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError
    return {field: result[field] for field in fields}


def prepare_admitted_original(source, expected_sha256):
    """Caller owns import capacity and write credentials through final commit."""
    try:
        raw = _worker_input(source, expected_sha256, operation=WRITE_INGEST_HOST_FILES, retain=True, file_only=True)
        result = json.loads(_run_worker(raw, operation=WRITE_INGEST_HOST_FILES, retain=True))
        if type(result) is not dict:raise ValueError
        if "error" in result:
            error=result["error"]
            if (set(result)!={"error"} or type(error) is not dict or set(error)!={"code","message"}
                    or type(error.get("code")) is not str or error["code"] not in _WORKER_ERRORS
                    or type(error.get("message")) is not str or len(error["message"])>200):raise ValueError
            raise HostFileError(error["code"],_WORKER_ERRORS[error["code"]])
        _checked_retained_bytes(result, expected_sha256)
        if result.get("original_sha256") != expected_sha256 or not {"original_sha256", "original_base64", "original_mime_type"} <= result.keys() or set(result) - {"original_sha256", "original_base64", "original_mime_type", "preview", "raster_dimensions"}:
            raise ValueError
        return result
    except HostFileError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, subprocess.TimeoutExpired):
        raise HostFileError("host_file_unavailable", "Actual original could not be captured safely") from None


def _worker(*, operation=EXACT_ORIGINS_ONLY):
    try:
        operation = _checked_download_operation(operation)
        raw = sys.stdin.buffer.read(MAX_WORKER_INPUT_BYTES + 1)
        if len(raw) > MAX_WORKER_INPUT_BYTES:
            raise ValueError
        value = json.loads(raw)
        # The trusted bootstrap carries the selector separately. No field in
        # this untrusted source envelope can widen the selected policy.
        if type(value) is not dict or not {"source", "sha256"} <= value.keys() or set(value) - {"source", "sha256", "measure", "retain", "file_only"}:
            raise ValueError
        measure = value.get("measure", False)
        if type(measure) is not bool or measure and (operation != WRITE_INGEST_HOST_FILES or value["sha256"] is not None):
            raise ValueError
        retain, file_only = value.get("retain", False), value.get("file_only", False)
        if type(retain) is not bool or type(file_only) is not bool: raise ValueError
        result = _process(value["source"], value["sha256"], operation=operation, measure=measure, retain=retain, file_only=file_only)
    except HostFileError as exc:
        result = {"error": {"code": exc.code, "message": str(exc)}}
    except Exception:
        result = {"error": {"code": "host_file_unavailable", "message": "Host file preparation failed safely"}}
    sys.stdout.write(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    _worker()
