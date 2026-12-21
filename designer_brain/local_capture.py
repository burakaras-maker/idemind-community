# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Local-only, explicit, atomic preview capture. Never a remote filesystem tool."""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys

from .auth import tenant_for
from .display_preview_policy import require_display_preview_write
from .display_previews import bounded_display_image
from .host_files import MAX_HOST_PREVIEW_BYTES, MAX_ORIGINAL_BYTES, _prepared_image_from_original
from .store import BrainStore, BrainStoreError

MAX_BATCH = 20
MAX_DIRECTORY_ENTRIES = 2000
MIME = {".png": "image/png", ".jpeg": "image/jpeg", ".jpg": "image/jpeg"}
BATCH = "local_capture_batch_v1"


def _invalid():
    raise BrainStoreError("invalid_output", "Select regular local PNG or JPEG files of up to 16 MiB")


def _local(path):
    path = Path(path)
    if str(path).startswith(("//", "\\\\")) or ".." in path.parts:
        _invalid()
    path = path.absolute()
    if os.name == "nt":
        import ctypes
        if (path.drive.startswith("\\") or any(":" in part for part in path.parts[1:])
                or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)):
            _invalid()
    elif sys.platform.startswith("linux"):
        # Reject network and virtual mounts before reading a selected path.
        local = {"ext2", "ext3", "ext4", "overlay", "tmpfs", "xfs", "btrfs", "zfs",
                 "f2fs", "vfat", "exfat", "ntfs3", "bcachefs", "ramfs", "squashfs"}
        best = -1
        filesystem = None
        with open("/proc/self/mountinfo", encoding="utf8", errors="surrogateescape") as mounts:
            for line in mounts:
                source, details = line.split(" - ", 1)
                mount = source.split()[4]
                for code, char in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
                    mount = mount.replace(code, char)
                if len(mount) >= best and path.is_relative_to(mount):
                    best, filesystem = len(mount), details.split()[0]
        if filesystem not in local:
            _invalid()
    elif hasattr(os, "ST_LOCAL") and not os.statvfs(path).f_flag & os.ST_LOCAL:
        _invalid()
    for parent in reversed(path.parents):
        if _link(parent.lstat()):
            _invalid()
    return path


def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _selection(files, folder):
    if folder is None:
        if not 1 <= len(files) <= MAX_BATCH:
            raise BrainStoreError("batch_size", "Select 1 to 20 outputs")
        return [_local(p) for p in files]
    root = _local(folder)
    info = root.lstat()
    if files or _link(info) or not stat.S_ISDIR(info.st_mode):
        _invalid()
    selected = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_DIRECTORY_ENTRIES:
                raise BrainStoreError("directory_size", "Use a smaller folder or select files explicitly")
            path = Path(entry.path)
            if path.suffix.lower() not in MIME:
                continue
            _local(path)
            info = entry.stat(follow_symlinks=False)
            if _link(info) or not stat.S_ISREG(info.st_mode):
                continue
            selected.append(path)
            if len(selected) > MAX_BATCH:
                raise BrainStoreError("batch_size", "Select at most 20 outputs explicitly")
    if not selected:
        raise BrainStoreError("empty_selection", "No regular PNG or JPEG outputs in this folder")
    return sorted(selected, key=lambda p: (p.name.casefold(), p.name))


def _prepare(path):
    mime = MIME.get(path.suffix.lower())
    info = path.lstat()
    if (not mime or _link(info) or not stat.S_ISREG(info.st_mode)
            or not 0 < info.st_size <= MAX_ORIGINAL_BYTES):
        _invalid()

    def opener(name, flags):
        return os.open(name, flags | getattr(os, 'O_NOFOLLOW', 0))

    with open(path, 'rb', opener=opener) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            _invalid()
        raw = stream.read(MAX_ORIGINAL_BYTES + 1)
    if len(raw) != info.st_size:
        _invalid()
    digest = sha256(raw).hexdigest()
    image = _prepared_image_from_original(raw, mime, digest)
    prepared = bounded_display_image({**image, "original_sha256": digest}, MAX_HOST_PREVIEW_BYTES)
    return path.name, digest, mime, prepared["preview"]


def _save(store, project, item, key, existing):
    name, digest, mime, preview = item
    revision = store._project(project)["revision"]
    if existing is None:
        match = store._db.execute(
            "SELECT id FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND sha256=? "
            "ORDER BY project_revision DESC,id LIMIT 1",
            (store._tenant_id, project, digest)).fetchone()
        if match is not None:
            existing = match["id"]
        else:
            art = store.add_artifact(project, name, "asset://community/" + digest, digest, key, revision)
            existing, revision = art["id"], art["project_revision"]
    payload = store._display_preview_payload(project, existing, digest, revision, key, "local-image", mime, 1, 1)
    _, artifact = store._workspace_artifact(project, existing, digest)
    pages = store._display_manifests(artifact)
    if pages and (set(pages) != {1} or pages[1]["declared_page_count"] != 1):
        raise BrainStoreError("invalid_output", "Use page capture for multi-page outputs")
    if not pages:
        store._commit_display_preview(payload, key, preview)
    page = store.get_artifact_preview_page(existing, 1)
    if page["preview_sha256"] != preview["sha256"]:
        raise BrainStoreError("preview_mismatch", "A different display image is already attached")
    return {"id": existing, "sha256": digest, "project_revision": revision,
            "preview_sync": {"state": "verified", "page": 1, "reused": bool(pages)},
            "original_stored": False}


def capture_many(db, user, project, revision, files=(), *, folder=None, confirm=None, existing=None):
    """Review a folder without persisting any outputs. Exact retries re-read the saved previews."""
    require_display_preview_write()
    if (not user or type(revision) is not int or revision < 1 or (confirm is not None and folder is None)
            or (existing is not None and (folder is not None or len(files) != 1))):
        _invalid()
    tenant = tenant_for("local", user)
    with BrainStore(db, tenant) as store:
        store._project(project)
        paths = _selection(files, folder)
        items = [_prepare(p) for p in paths]
        selection = [{"name": name, "sha256": digest} for name, digest, _, _ in items]
        seed = [tenant, project, revision, existing, str(_local(folder)) if folder is not None else None, selection]
        fingerprint = sha256(json.dumps(seed, separators=(",", ":")).encode()).hexdigest()
        if folder is not None and confirm is None:
            store._check_revision(store._project(project), revision)
            return {"state": "confirmation_required", "files": selection, "fingerprint": fingerprint,
                    "project_revision": revision, "original_stored": False}
        if folder is not None and confirm != fingerprint:
            raise BrainStoreError("selection_changed", "Review the folder again before confirming")
        with store._write():
            prior, request_hash = store._cached(BATCH, fingerprint, {"fingerprint": fingerprint})
            store._check_revision(store._project(project), prior["revision"] if prior else revision)
            results = []
            for index, item in enumerate(items):
                artifact = prior["ids"][index] if prior else existing
                result = _save(store, project, item, f"capture-{fingerprint}-{index}", artifact)
                results.append({"name": item[0], **result})
            final = store._project(project)["revision"]
            if not prior:
                store._remember(BATCH, fingerprint, request_hash,
                                {"revision": final, "ids": [r["id"] for r in results]})
            return {"state": "verified", "items": results, "project_revision": final,
                    "original_stored": False}


def capture(db, user, project, revision, path, *, existing=None):
    receipt = capture_many(db, user, project, revision, [path], existing=existing)["items"][0]
    receipt.pop("name")
    return receipt
