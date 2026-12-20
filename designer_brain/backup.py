# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Consistent local product-database backups; never overwrites or activates a DB.

A backup is one uncompressed ZIP containing a SQLite snapshot and its SHA-256
manifest. Hashes detect corruption, not malicious replacement or authenticity.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import zipfile

from .store import SCHEMA, SCHEMA_VERSION
from .preference_scope import SCOPE_SCHEMA
from .learning import SCHEMA as LEARNING_SCHEMA
from .workspace import SCHEMA as WORKSPACE_SCHEMA
from .revision_drafts import SCHEMA as DRAFT_SCHEMA
from .lineage import PROVENANCE_SCHEMA, PROVENANCE_POLICY
from .account import HOLD_SCHEMA


FORMAT = "idemind-sqlite-backup"
CHUNK = 1024 * 1024
MANIFEST_LIMIT = 65536
ROLLBACK_WARNING = (
    "Point-in-time restoration can revive subsequently deleted data and roll back "
    "authentication revocation cutoffs. Keep the restored database offline until "
    "later deletions, permanent MCP access holds and security revocations are reconciled "
    "against the latest security ledger. A missing hold in an old backup is not authorization "
    "to reopen access. This tool neither "
    "reconciles them nor activates the restored database."
)


class BackupError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _path(value, *, exists):
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw or "\x00" in raw or ".." in Path(raw).parts:
        raise BackupError("unsafe_path", "Use an ordinary path without parent traversal")
    if os.name == "nt" and (raw.startswith(("\\\\", "//")) or ":" in raw[2:]):
        raise BackupError("unsafe_path", "Network/device paths and alternate data streams are unsupported")
    path = Path(os.path.abspath(raw))
    for component in [*reversed(path.parents), path]:
        try:
            attributes = component.lstat()
        except FileNotFoundError:
            if component != path or exists:
                raise BackupError("missing_path", "The input file and destination parent must already exist")
            continue
        if stat.S_ISLNK(attributes.st_mode) or getattr(attributes, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise BackupError("unsafe_path", "Symlinks, junctions and other reparse points are unsupported")
        if component != path and not stat.S_ISDIR(attributes.st_mode):
            raise BackupError("unsafe_path", "Path ancestors must be ordinary directories")
        if component == path and not stat.S_ISREG(attributes.st_mode):
            raise BackupError("unsafe_path", "The input or destination must be an ordinary file")
    return path


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def _destination(source, destination):
    target = _path(destination, exists=False)
    if source == target or target.exists() and os.path.samefile(source, target):
        raise BackupError("same_path", "Source and destination must be different files")
    if target.exists():
        raise BackupError("destination_exists", "Refusing to overwrite an existing destination")
    # A restore must not accidentally reuse orphaned journal state from an old DB.
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = _path(str(target) + suffix, exists=False)
        if sidecar.exists():
            raise BackupError("destination_exists", "Destination journal sidecars already exist")
    return target


@contextmanager
def _temporary(parent, suffix):
    handle, filename = tempfile.mkstemp(prefix=".idemind-backup-", suffix=suffix, dir=parent)
    os.close(handle)
    path = Path(filename)
    try:
        yield path
    finally:
        # These names are exclusively allocated by this process, never caller paths.
        for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass


@contextmanager
def _readonly(path):
    path = _path(path, exists=True)
    before = _identity(path)
    for suffix in ("-wal", "-shm", "-journal"):
        _path(str(path) + suffix, exists=False)
    connection = None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        if _identity(_path(path, exists=True)) != before:
            raise BackupError("path_changed", "Source path changed while opening")
        yield connection
    except sqlite3.Error as exc:
        raise BackupError("invalid_database", "SQLite could not read or verify the product database") from exc
    finally:
        if connection is not None:
            connection.close()


def _table_shape(connection, name):
    # Names originate from our fixed SCHEMA or an explicit optional auth table.
    columns = [tuple(row[1:6]) for row in connection.execute(f'PRAGMA table_info("{name}")')]
    foreign_keys = sorted(tuple(row[2:]) for row in connection.execute(f'PRAGMA foreign_key_list("{name}")'))
    return columns, foreign_keys


def _schema_sql(sql):
    parts = re.split(r"('(?:''|[^'])*')", sql)
    # v1->v2 changed trigger diagnostics, not CHECK literals or defaults.
    for i in range(1, len(parts), 2):
        if re.search(r"\bRAISE\s*\(\s*ABORT\s*,\s*$", parts[i - 1], re.I) and re.match(r"\s*\)", parts[i + 1]):
            parts[i] = "'diagnostic'"
    for i in range(0, len(parts), 2):
        outside = re.sub(r"\bIF\s+NOT\s+EXISTS\b", "", parts[i], flags=re.I)
        parts[i] = re.sub(r"\s+", "", outside).casefold()
    return "".join(parts)


def _inspect(connection):
    if connection.execute("PRAGMA integrity_check").fetchmany(2) != [("ok",)]:
        raise BackupError("integrity_failed", "SQLite integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise BackupError("integrity_failed", "SQLite foreign-key check failed")
    try:
        version = connection.execute("SELECT version FROM brain_schema_info").fetchall()
    except sqlite3.Error as exc:
        raise BackupError("unsupported_schema", "This is not an Idemind product database") from exc
    if version not in ([(9,)], [(10,)], [(11,)], [(SCHEMA_VERSION,)]):
        raise BackupError("unsupported_schema", f"Only product schemas 9, 10, 11 and {SCHEMA_VERSION} are supported; no migration is performed")
    expected = sqlite3.connect(":memory:")
    try:
        expected.executescript(SCHEMA + LEARNING_SCHEMA + WORKSPACE_SCHEMA + (DRAFT_SCHEMA if version[0][0] >= 10 else "") + (PROVENANCE_SCHEMA if version[0][0] >= 11 else "") + (SCOPE_SCHEMA if version[0][0] >= 12 else ""))
        if version[0][0] < 11:
            for table in ("brain_workspace_original_refs", "brain_working_selections"):
                expected.execute("DROP TABLE IF EXISTS " + table)
        tables = [row[0] for row in expected.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'brain_%'")]
        for table in tables:
            if _table_shape(connection, table) != _table_shape(expected, table):
                raise BackupError("unsupported_schema", "Product database table structure differs from the supported schema")
        if version[0][0] >= 12:
            scope_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='brain_designer_memory_scopes'").fetchone()
            expected_scope_sql = expected.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='brain_designer_memory_scopes'").fetchone()
            if not scope_sql or not expected_scope_sql or _schema_sql(scope_sql[0]) != _schema_sql(expected_scope_sql[0]):
                raise BackupError("unsupported_schema", "Preference scope constraints differ from the supported schema")
        required = {(kind, name): _schema_sql(sql) for kind, name, sql in expected.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE type IN ('trigger','index') AND name LIKE 'brain_%'")}
        actual = {(kind, name): _schema_sql(sql) for kind, name, sql in connection.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE type IN ('trigger','index') AND name LIKE 'brain_%'")}
        if any(actual.get(key) != definition for key, definition in required.items()):
            raise BackupError("unsupported_schema", "Required product indexes or immutable-history triggers differ from the supported schema")
    finally:
        expected.close()
    if version[0][0] >= 11:
        policy = connection.execute("SELECT policy,minimum_schema,census_complete FROM brain_provenance_policy").fetchall()
        if policy != [(PROVENANCE_POLICY,11,1)]:
            raise BackupError("unsupported_schema", "Required provenance policy metadata differs")
    has_revocations = bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_revocations'").fetchone())
    if has_revocations:
        columns = [(row[1], row[2], row[3], row[5]) for row in connection.execute("PRAGMA table_info(brain_revocations)")]
        if columns != [("tenant_id", "TEXT", 0, 1), ("revoked_before", "REAL", 1, 0), ("expires_at", "REAL", 1, 0)]:
            raise BackupError("unsupported_schema", "Authentication revocation table has an unsupported structure")
    has_holds = bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_access_holds'").fetchone())
    if has_holds:
        hold_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='brain_access_holds'").fetchone()[0]
        if _schema_sql(hold_sql) != _schema_sql(HOLD_SCHEMA):
            raise BackupError("unsupported_schema", "MCP access hold table has an unsupported structure")
    schema = connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
    fingerprint = hashlib.sha256(json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"schema_version": version[0][0], "schema_sha256": fingerprint, "includes_auth_revocations": has_revocations,
            "includes_mcp_access_holds": has_holds}


def _digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


@contextmanager
def _read_file(path):
    checked = _path(path, exists=True)
    identity = _identity(checked)
    descriptor = os.open(checked, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
            raise BackupError("path_changed", "Backup file changed while opening")
        yield stream


def _sync(path):
    # Windows FlushFileBuffers requires a writable handle; this is staging only.
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _publish(staged, target, parent_identity):
    _path(staged, exists=True)
    _destination(staged, target)
    if _identity(target.parent) != parent_identity:
        raise BackupError("path_changed", "Destination directory changed during operation")
    _sync(staged)
    try:
        # Exclusive create: unlike replace/rename this cannot overwrite a rival file.
        os.link(staged, target, follow_symlinks=False)
    except FileExistsError as exc:
        raise BackupError("destination_exists", "Destination appeared during operation; nothing was overwritten") from exc
    except OSError as exc:
        raise BackupError("publication_failed", "Atomic publication requires hard-link support in the destination filesystem") from exc
    if os.name != "nt":
        descriptor = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def backup_database(source, destination):
    source = _path(source, exists=True)
    target = _destination(source, destination)
    parent_identity = _identity(target.parent)
    with _temporary(target.parent, ".sqlite3") as snapshot, _temporary(target.parent, ".idembak") as bundle:
        with _readonly(source) as live:
            live.execute("BEGIN")
            info = _inspect(live)
            destination_db = sqlite3.connect(snapshot)
            try:
                live.backup(destination_db, pages=256, sleep=0.05)
                destination_db.execute("PRAGMA journal_mode=DELETE")
                from .storage import has_pointers
                external = has_pointers(destination_db)
                if _inspect(destination_db) != info:
                    raise BackupError("snapshot_mismatch", "Snapshot structure differs from the validated read transaction")
                from .preview_retention import purge_connection
                expired = purge_connection(destination_db)
                destination_db.commit()
                if expired:
                    destination_db.execute("VACUUM")
                    info = _inspect(destination_db)
            finally:
                destination_db.close()
            live.execute("ROLLBACK")
        manifest = {"format": FORMAT, "format_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                    "database_member": "database.sqlite3", "database_bytes": snapshot.stat().st_size,
                    "database_sha256": _digest(snapshot), **info, "scope": "entire_database_all_tenants",
                    "integrity_check": "ok", "warning": ROLLBACK_WARNING,
                    "expired_derived_previews_omitted":expired,
                    "preview_retention":"Ordinary cache TTL is seven days; exact live working/final choices retain their bounded lightweight preview while selected. Immutable backups have separate operator retention."}
        if external:
            manifest.update(external_media_required=True, external_media_included=False,
                            warning=ROLLBACK_WARNING + " This database contains external references. Retain the independent media backup.")
        with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            archive.write(snapshot, "database.sqlite3")
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2))
        _publish(bundle, target, parent_identity)
    return {"operation": "backup", "path": str(target), "verified": True, "manifest": manifest,
            "warning": manifest["warning"], "encrypted": False}


@contextmanager
def _verified_snapshot(backup, parent):
    bundle = _path(backup, exists=True)
    with _temporary(parent, ".sqlite3") as snapshot:
        try:
            with _read_file(bundle) as bundle_file, zipfile.ZipFile(bundle_file, "r") as archive:
                members = archive.infolist()
                if len(members) != 2 or {member.filename for member in members} != {"database.sqlite3", "manifest.json"}:
                    raise BackupError("invalid_backup", "Backup must contain exactly the database and manifest")
                for member in members:
                    mode = member.external_attr >> 16
                    if member.compress_type != zipfile.ZIP_STORED or member.flag_bits & 1 or stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                        raise BackupError("invalid_backup", "Encrypted, compressed or non-regular backup members are unsupported")
                meta = archive.getinfo("manifest.json")
                if meta.file_size > MANIFEST_LIMIT:
                    raise BackupError("invalid_backup", "Manifest exceeds the supported size")
                manifest = json.loads(archive.read(meta))
                if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or manifest.get("format_version") != 1:
                    raise BackupError("invalid_backup", "Unsupported backup format")
                database = archive.getinfo("database.sqlite3")
                if (manifest.get("database_member") != database.filename or type(manifest.get("database_bytes")) is not int
                        or manifest["database_bytes"] != database.file_size or database.file_size < 512
                        or database.file_size > os.fstat(bundle_file.fileno()).st_size):
                    raise BackupError("invalid_backup", "Database size or member declaration is inconsistent")
                digest = hashlib.sha256()
                with archive.open(database) as input_file, snapshot.open("wb") as output_file:
                    for chunk in iter(lambda: input_file.read(CHUNK), b""):
                        output_file.write(chunk)
                        digest.update(chunk)
                if digest.hexdigest() != manifest.get("database_sha256"):
                    raise BackupError("hash_mismatch", "Database SHA-256 does not match the manifest")
            with _readonly(snapshot) as connection:
                info = _inspect(connection)
                from .storage import has_pointers
                external = has_pointers(connection)
                if external and (manifest.get("external_media_required") is not True or
                                 manifest.get("external_media_included") is not False):
                    raise BackupError("manifest_mismatch", "Missing external media backup warning")
            manifest["warning"] = ROLLBACK_WARNING + (
                " This database contains external references. Retain the independent media backup." if external else "")
            # Older format-v1 snapshots predate holds. An absent flag is accepted
            # only when the verified database really has no hold table.
            if any(manifest.get(key, False if key == "includes_mcp_access_holds" else None) != value for key, value in info.items()):
                raise BackupError("manifest_mismatch", "Database schema or revocation state differs from the manifest")
            if manifest.get("scope") != "entire_database_all_tenants" or manifest.get("integrity_check") != "ok":
                raise BackupError("manifest_mismatch", "Unexpected backup scope or integrity declaration")
        except (zipfile.BadZipFile, json.JSONDecodeError, UnicodeError, RuntimeError, EOFError) as exc:
            raise BackupError("invalid_backup", "Backup container or manifest could not be read") from exc
        yield snapshot, manifest


def verify_backup(backup):
    bundle = _path(backup, exists=True)
    # Check the temporary root too: caller-controlled TMPDIR must not redirect via a link.
    temp_parent = _path(Path(tempfile.gettempdir()) / ".idemind-parent-check", exists=False).parent
    with _verified_snapshot(bundle, temp_parent) as (_, manifest):
        return {"operation": "verify", "path": str(bundle), "verified": True, "manifest": manifest,
                "warning": manifest.get("warning", ROLLBACK_WARNING), "authenticity_verified": False}


def restore_backup(backup, destination):
    bundle = _path(backup, exists=True)
    target = _destination(bundle, destination)
    parent_identity = _identity(target.parent)
    with _verified_snapshot(bundle, target.parent) as (snapshot, manifest):
        from .preview_retention import purge_connection
        with closing(sqlite3.connect(snapshot)) as db:
            expired=purge_connection(db);db.commit()
            if expired:db.execute("VACUUM")
            _inspect(db)
        restored_hash=_digest(snapshot)
        _publish(snapshot, target, parent_identity)
    return {"operation": "restore", "path": str(target), "verified": True, "activated": False,
            "manifest": manifest, "warning": manifest.get("warning", ROLLBACK_WARNING), "reconciliation_required": True,
            "latest_security_ledger_required": True, "security_ledger_reconciled": False,
            "expired_derived_previews_removed":expired,"restored_database_sha256":restored_hash}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verified local Idemind SQLite backups; restore only to a new path.")
    commands = parser.add_subparsers(dest="operation", required=True)
    backup = commands.add_parser("backup", help="Back up a product DB through SQLite's read-only backup API")
    backup.add_argument("--source", required=True)
    backup.add_argument("--destination", required=True)
    verify = commands.add_parser("verify", help="Verify bundle hash, schema, integrity and foreign keys")
    verify.add_argument("--backup", required=True)
    restore = commands.add_parser("restore", help="Verify then restore to a new, inactive database file")
    restore.add_argument("--backup", required=True)
    restore.add_argument("--destination", required=True)
    args = parser.parse_args(argv)
    try:
        if args.operation == "backup":
            result = backup_database(args.source, args.destination)
        elif args.operation == "verify":
            result = verify_backup(args.backup)
        else:
            result = restore_backup(args.backup, args.destination)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (BackupError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": getattr(exc, "code", "io_error"), "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
