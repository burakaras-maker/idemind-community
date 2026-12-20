# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Derived media usage, synchronized by the primary SQLite writer transaction.

One application process owns the primary database. Startup or replacing the
database invalidates its cache. A read never initializes or changes a legacy
database. The first authorized media write backfills under BEGIN IMMEDIATE.
No permanent trigger changes the raw records used by offline maintenance.
"""
from collections import defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sqlite3

from .artwork_library import FILE_OPERATION, FILE_EVENT
from .display_previews import BLOB_OPERATION, EVENT

OPERATIONS = (FILE_OPERATION, BLOB_OPERATION)
EVENTS = (FILE_EVENT, EVENT)
_TABLE = "idemind_media_usage_v1"
_DDL = """CREATE TABLE idemind_media_usage_v1(
 slot TEXT PRIMARY KEY,
 epoch TEXT NOT NULL,
 remote INTEGER NOT NULL CHECK(typeof(remote)='integer' AND remote>=0),
 local INTEGER NOT NULL CHECK(typeof(local)='integer' AND local>=0),
 checksum TEXT NOT NULL
) WITHOUT ROWID"""
_PROCESS = secrets.token_bytes(32)
_MAX = 1 << 60
_MAX_ROWS = 1_000_000
_MAX_ACCOUNTS = 100_000


def _check(ok):
    if not ok:
        raise ValueError("media_accounting_invalid")


def _epoch(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    meta = os.stat(path) if path else None
    identity = (os.getpid(), path, meta.st_dev if meta else 0, meta.st_ino if meta else 0)
    return sha256(_PROCESS + repr(identity).encode()).hexdigest()


def _slot(epoch, owner):
    _check(type(owner) is str and 0 < len(owner) <= 512)
    return sha256((epoch + "/" + owner).encode()).hexdigest()


def _schema(db):
    row = db.execute("SELECT type,sql FROM main.sqlite_schema WHERE name=?", (_TABLE,)).fetchone()
    if row is None:
        return False
    _check(tuple(row) == ("table", _DDL))
    return True


def _record(slot, epoch, remote, local):
    _check(type(remote) is int and 0 <= remote <= _MAX and
           type(local) is int and 0 <= local <= _MAX)
    raw = f"{slot}/{epoch}/{remote}/{local}".encode()
    return slot, epoch, remote, local, sha256(raw).hexdigest()


def _read(db, slot):
    row = db.execute("SELECT slot,epoch,remote,local,checksum FROM main.idemind_media_usage_v1 WHERE slot=?",
                     (slot,)).fetchone()
    if row is None:
        return None
    _check(tuple(row) == _record(*tuple(row)[:4]))
    return tuple(row)


def _size(tenant, operation, key, expected, encoded):
    _check(encoded is None)
    return 0


def _scan(db, epoch):
    """Bound pointer reads. Use SQL BLOB length for inline media and event payloads."""
    from .storage import PREFIX, MAX_POINTER
    amounts = defaultdict(lambda:[0,0])
    totals = [0,0]
    sql = """SELECT tenant_id,operation,request_key,payload_hash,length(CAST(response_json AS BLOB)),
               CASE WHEN substr(response_json,1,7)=? THEN substr(response_json,1,?) END
               FROM brain_idempotency WHERE operation IN (?,?)
               UNION ALL
               SELECT tenant_id,NULL,NULL,NULL,length(CAST(payload_json AS BLOB)),NULL
               FROM brain_events WHERE event_type IN (?,?) LIMIT ?"""
    for i, (owner, op, key, sha, n, pointer) in enumerate(db.execute(
            sql,(PREFIX,MAX_POINTER+1,*OPERATIONS,*EVENTS,_MAX_ROWS+1))):
        _check(i < _MAX_ROWS and type(n) is int and n > 0)
        remote = _size(owner,op,key,sha,pointer)
        pair = amounts[_slot(epoch,owner)]
        _check(len(amounts) <= _MAX_ACCOUNTS)
        pair[0] += remote
        pair[1] += n
        totals[0] += remote
        totals[1] += n
    _record("",epoch,*totals)
    amounts[""] = totals
    return amounts


def _write(db, records):
    _check(db.in_transaction)
    db.executemany("""INSERT INTO main.idemind_media_usage_v1 VALUES(?,?,?,?,?)
        ON CONFLICT(slot) DO UPDATE SET epoch=excluded.epoch,remote=excluded.remote,
        local=excluded.local,checksum=excluded.checksum""",records)


def arm(db):
    """Called before media admission and I/O, inside the existing SQLite writer."""
    _check(db.in_transaction)
    epoch = _epoch(db)
    if _schema(db):
        head = _read(db,"")
        if head is not None and head[1] == epoch:
            return
    else:
        db.execute(_DDL)
    amounts = _scan(db,epoch)
    db.execute("DELETE FROM main.idemind_media_usage_v1")
    _write(db, (_record(slot,epoch,*usage) for slot,usage in amounts.items()))


def _load(db, epoch, owners):
    head = _read(db,"") if _schema(db) else None
    if head is None or head[1] != epoch:
        rows = _scan(db,epoch)
        return tuple(rows[""]), {owner:tuple(rows.get(_slot(epoch,owner),(0,0))) for owner in owners}
    totals = head[2:4]
    usage = {}
    for owner in owners:
        row = _read(db,_slot(epoch,owner))
        if row is None:
            _check(db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation IN (?,?) LIMIT 1",
                              (owner,*OPERATIONS)).fetchone() is None)
            usage[owner] = (0,0)
        else:
            _check(row[1] == epoch and row[2] <= totals[0] and row[3] <= totals[1])
            usage[owner] = row[2:4]
    return totals,usage


def usage(db, owners, operations=OPERATIONS):
    _check(len(operations) == 2 and set(operations)==set(OPERATIONS))
    started = not db.in_transaction
    if started:
        db.execute("BEGIN")
    try:
        return _load(db,_epoch(db),owners)
    finally:
        if started:
            db.execute("ROLLBACK")


def add(db, owner, local, remote=0):
    """Called only after the corresponding insert. A replay never enters here."""
    _check(db.in_transaction and type(local) is int and local>0)
    epoch = _epoch(db)
    slot = _slot(epoch,owner)
    head = _read(db,"")
    own = _read(db,slot)
    _check(head and head[1]==epoch and (own is None or own[1]==epoch))
    own = own or _record(slot,epoch,0,0)
    _write(db, [_record(row[0],epoch,row[2]+remote,row[3]+local) for row in (own,head)])


def record(db, tenant, operation, key, expected, encoded):
    from .storage import PREFIX
    remote = _size(tenant,operation,key,expected,encoded if encoded.startswith(PREFIX) else None)
    add(db,tenant,len(encoded.encode("utf8")),remote)


def forget(db,tenant):
    """Account erasure must remain possible if the derived counters are stale."""
    _check(db.in_transaction)
    if not _schema(db):
        return
    epoch = _epoch(db)
    slot = _slot(epoch,tenant)
    try:
        head = _read(db,"")
        _check(head and head[1]==epoch)
        row = _read(db,slot)
        if row is None:
            _check(db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation IN (?,?) LIMIT 1",
                              (tenant,*OPERATIONS)).fetchone() is None)
            return
        _check(row[1]==epoch)
        total = _record("",epoch,head[2]-row[2],head[3]-row[3])
    except ValueError:
        db.execute("DELETE FROM main.idemind_media_usage_v1")
        return
    _write(db,[total])
    db.execute("DELETE FROM main.idemind_media_usage_v1 WHERE slot=?",(slot,))


@contextmanager
def checkout_writer(db, sandbox):
    """Serialize new live capacity holds with media writers. Never span a remote call."""
    if sandbox:
        yield
        return
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+"?mode=rw",uri=True,timeout=2)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield
