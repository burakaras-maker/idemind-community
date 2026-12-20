# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Authenticated account lifecycle and local token revocation state."""
from __future__ import annotations

from pathlib import Path
from contextlib import closing, contextmanager
import sqlite3
import os
import asyncio
import threading
import time
import tempfile
import re
from functools import partial

import anyio

REVOCATION_SCHEMA = "CREATE TABLE IF NOT EXISTS brain_revocations(tenant_id TEXT PRIMARY KEY, revoked_before REAL NOT NULL, expires_at REAL NOT NULL)"

HOLD_SCHEMA = """CREATE TABLE IF NOT EXISTS brain_access_holds(
 tenant_id TEXT PRIMARY KEY,
 status TEXT NOT NULL CHECK(status IN ('active','paused','deleted')),
 revision INTEGER NOT NULL CHECK(revision >= 1),
 updated_at REAL NOT NULL
)"""


_worker_tasks = set()


async def run_blocking(function, *args, **kwargs):
    # Queue cancellation prevents dispatch. A started write may still commit.
    limiter = anyio.to_thread.current_default_thread_limiter()
    borrower = object()
    await limiter.acquire_on_behalf_of(borrower)
    try:
        task = asyncio.create_task(anyio.to_thread.run_sync(
            partial(function, *args, **kwargs), abandon_on_cancel=False,
            limiter=anyio.CapacityLimiter(1)))
    except BaseException:
        limiter.release_on_behalf_of(borrower)
        raise
    _worker_tasks.add(task)
    def finished(task):
        _worker_tasks.discard(task)
        limiter.release_on_behalf_of(borrower)
        if not task.cancelled():
            task.exception()  # Consume an undeliverable error, never replay a write.
    task.add_done_callback(finished)
    # Cooperative cancellation waits. Raw asyncio cancellation may lose the
    # response, but cannot release shared capacity before the worker finishes.
    with anyio.CancelScope(shield=True):
        return await asyncio.shield(task)


def _copy_schema_file(source, target, size):
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        while size:
            chunk = incoming.read(min(size, 1024 * 1024))
            if not chunk:
                raise OSError("Schema snapshot changed")
            outgoing.write(chunk)
            size -= len(chunk)
        if incoming.read(1):
            raise OSError("Schema snapshot changed")


def check_schema_compatibility(db_path, allowed_versions=None):
    """Read-only startup check; never open the source WAL/SHM through SQLite.

    Offline migrations may pass their explicit source versions. Deployment is
    single-process; concurrent external migration/startup is unsupported.
    """
    from . import store
    fail = lambda code="unsupported_schema": store.BrainStoreError(code, "This product database requires a different application version")
    allowed = getattr(store, "RUNTIME_SCHEMA_VERSIONS", store.SUPPORTED_SCHEMA_VERSIONS) if allowed_versions is None else allowed_versions
    if str(db_path) == ":memory:":
        return
    path = Path(db_path).resolve()
    files = [path] + [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    def identity():
        result = []
        for item in files:
            try:
                stat = item.stat()
                result.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            except FileNotFoundError:
                result.append(None)
        return result
    before = identity()
    if before[0] is None or before[0][2] == 0:
        if any(before[1:]):
            raise fail()
        return
    if before[3] and before[3][2]:
        raise fail()  # A rollback journal requires separate recovery, not startup.
    # Avoid unbounded temporary disk consumption. No caller may bypass this cap.
    if sum(item[2] for item in before if item) > 1024 * 1024 * 1024:
        raise fail("schema_inspection_limit")
    try:
        with tempfile.TemporaryDirectory(prefix="idemind-schema-") as directory:
            inspect = path
            wal = before[1] is not None and before[1][2] > 0
            if wal:
                inspect = Path(directory) / "database"
                for index, target in enumerate((inspect, Path(str(inspect) + "-wal"))):
                    _copy_schema_file(files[index], target, before[index][2])
                if identity() != before:
                    raise fail("schema_changed")
            uri = inspect.as_uri() + ("?mode=ro" if wal else "?mode=ro&immutable=1")
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA trusted_schema=OFF")
                version = None
                objects = dict(db.execute("SELECT name,type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
                if "brain_schema_info" not in objects:
                    expected = {"brain_access_holds": HOLD_SCHEMA, "brain_revocations": REVOCATION_SCHEMA}
                    if set(objects) - expected.keys() or any(kind != "table" for kind in objects.values()):
                        raise fail()
                    from .backup import _schema_sql
                    for name in objects:
                        actual = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                        # Keep CHECK literal values case-sensitive; SQL keywords are not.
                        literals = lambda sql: re.findall(r"'(?:''|[^'])*'", sql)
                        if (_schema_sql(actual) != _schema_sql(expected[name])
                                or literals(actual) != literals(expected[name])):
                            raise fail()
                else:
                    if objects["brain_schema_info"] != "table":
                        raise fail()
                    if [row[1] for row in db.execute("PRAGMA table_info(brain_schema_info)")] != ["version"]:
                        raise fail()
                    versions = db.execute("SELECT version FROM brain_schema_info LIMIT 2").fetchall()
                    if len(versions) != 1 or type(versions[0][0]) is not int:
                        raise fail()
                    version = versions[0][0]
                    if version not in allowed:
                        raise fail("migration_required" if version in store.SUPPORTED_SCHEMA_VERSIONS else "unsupported_schema")
                    from .backup import BackupError, _inspect
                    try:
                        _inspect(db)
                    except BackupError:
                        raise fail() from None
            if identity() != before:
                raise fail("schema_changed")
            return version
    except (sqlite3.Error, OSError):
        raise fail() from None


_admitted_databases = {}
_admission_guard = threading.RLock()


def _database_identity(db_path):
    path = Path(db_path).resolve()
    try:
        stat = path.stat()
        return str(path), (stat.st_dev, stat.st_ino) if stat.st_size else None
    except FileNotFoundError:
        return str(path), None


def ensure_database_admitted(db_path):
    """One strict check per process/file identity; no hot external migrations."""
    if str(db_path) == ":memory:":
        return
    with _admission_guard:
        path, identity = _database_identity(db_path)
        if identity is not None and _admitted_databases.get(path) == identity:
            return
        version = check_schema_compatibility(db_path)
        if version is not None:
            _admitted_databases[path] = identity


def mark_database_admitted(db_path):
    """Internal: call only after successful schema/policy initialization."""
    if str(db_path) != ":memory:":
        with _admission_guard:
            path, identity = _database_identity(db_path)
            if identity is not None:
                _admitted_databases[path] = identity


class AccessHoldError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class AuthRegistry:
    # The supported deployment is one process/replica. Share admission ordering
    # across all registry instances for that database, including MCP worker threads.
    _locks = {}
    _locks_guard = threading.Lock()

    def __init__(self, db_path):
        self.db_path = str(db_path)
        if (Path(db_path).resolve().parent / "OFFLINE-ONLY.txt").exists():
            raise RuntimeError("Recovery set must stay offline pending reconciliation")
        key = str(Path(db_path).resolve())
        with self._locks_guard:
            self._lock = self._locks.setdefault(key, threading.RLock())
        with self.admission():
            check_schema_compatibility(db_path)
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute(REVOCATION_SCHEMA)
                db.execute(HOLD_SCHEMA)

    @contextmanager
    def admission(self):
        """Serialize synchronous MCP dispatch with hold/purge operations; no await here."""
        with self._lock:
            yield

    def export_tenant(self, tenant_id):
        from .store import BrainStore
        with self.admission():
            with BrainStore(self.db_path, tenant_id) as store:
                result = store.export_tenant()
            result["mcp_access"] = self.access_state(tenant_id)
            return result

    def delete_tenant(self, tenant_id):
        from .store import BrainStore, BrainStoreError, _identifier
        from .storage import has_pointers
        _identifier(tenant_id, "tenant_id")
        with self.admission():
            # Commit before purge: even a crash or failed delete leaves MCP closed.
            self.hold(tenant_id, "deleted")
            from .studio.library import forget
            forget(self.db_path,tenant_id)
            with BrainStore._for_tenant_erasure(self.db_path, tenant_id) as store:
                with closing(sqlite3.connect(self.db_path)) as db:
                    if has_pointers(db, tenant_id):
                        raise BrainStoreError("media_erasure_pending", "This database requires a different storage provider.")
                return store.delete_tenant()

    def access_state(self, tenant_id):
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT status,revision FROM brain_access_holds WHERE tenant_id=?", (tenant_id,)).fetchone()
        return {"status": row[0], "revision": row[1]} if row else {"status": "active", "revision": 0}

    def is_held(self, tenant_id):
        return self.access_state(tenant_id)["status"] != "active"

    def is_revoked(self, tenant_id, issued_at):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute("SELECT revoked_before,expires_at FROM brain_revocations WHERE tenant_id=?", (tenant_id,)).fetchone()
        return bool(row and time.time() <= row[1] and issued_at <= row[0])

    def revoke(self, tenant_id):
        now = time.time()
        with self.admission(), closing(sqlite3.connect(self.db_path)) as db, db:
            self._revoke(db, tenant_id, now)

    @staticmethod
    def _revoke(db, tenant_id, now):
        db.execute("DELETE FROM brain_revocations WHERE expires_at < ?", (now,))
        db.execute("INSERT INTO brain_revocations VALUES(?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET revoked_before=excluded.revoked_before,expires_at=excluded.expires_at", (tenant_id, now, now + 3600))

    def hold(self, tenant_id, status):
        if status not in {"paused", "deleted"}:
            raise ValueError("Unsupported access hold")
        with self.admission(), closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            self._revoke(db, tenant_id, now)
            row = db.execute("SELECT status,revision FROM brain_access_holds WHERE tenant_id=?", (tenant_id,)).fetchone()
            # Deletion cannot be downgraded by a later pause or retried request.
            if row and row[0] == "deleted":
                return {"status": row[0], "revision": row[1]}
            revision = row[1] + 1 if row else 1
            db.execute("INSERT INTO brain_access_holds VALUES(?,?,?,?) ON CONFLICT(tenant_id) DO UPDATE SET status=excluded.status,revision=excluded.revision,updated_at=excluded.updated_at", (tenant_id, status, revision, now))
            return {"status": status, "revision": revision}

    def resume(self, tenant_id, expected_revision):
        if type(expected_revision) is not int or expected_revision < 1:
            raise AccessHoldError("invalid_revision", "Use the current account page to resume access")
        with self.admission(), closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,revision FROM brain_access_holds WHERE tenant_id=?", (tenant_id,)).fetchone()
            if not row or row[1] != expected_revision:
                raise AccessHoldError("revision_conflict", "Access state changed. Open your account page again")
            if row[0] != "paused":
                raise AccessHoldError("invalid_state", "Only paused access can be resumed; deleted accounts stay closed")
            revision = row[1] + 1
            db.execute("UPDATE brain_access_holds SET status='active',revision=?,updated_at=? WHERE tenant_id=?", (revision, time.time(), tenant_id))
            return {"status": "active", "revision": revision}


class RequestBudget:
    """Ephemeral per-account admission budget for the supported single-replica deployment."""
    def __init__(self, limit=120, period=60, capacity=10000):
        self.limit, self.period, self.capacity = limit, period, capacity
        self._counts = {}

    def allow(self, subject):
        now = time.monotonic()
        start, count = self._counts.get(subject, (now, 0))
        if now - start >= self.period:
            start, count = now, 0
        if subject not in self._counts and len(self._counts) >= self.capacity:
            self._counts = {key: value for key, value in self._counts.items() if now - value[0] < self.period}
            if len(self._counts) >= self.capacity:
                return False
        if count >= self.limit:
            return False
        self._counts[subject] = (start, count + 1)
        return True
