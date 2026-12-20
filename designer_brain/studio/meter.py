# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Admission reservations for a single data directory. No API credentials or URLs."""

from __future__ import annotations
import hashlib, logging, os, sqlite3, time
from contextlib import closing
from pathlib import Path

MIB = 1024 * 1024
log = logging.getLogger(__name__)
# Per-account, then whole service. A configured ceiling may only lower these defaults.
LIMITS = {
    "operations": (5000, 25000),
    "preview": (128 * MIB, 256 * MIB),
    "archive_write": (1024, 4096),
    "archive_read": (6000, 24000),
    "archive_bytes": (64 * MIB, 128 * MIB),
    "controls": (8 * MIB, 8 * MIB),
    "guest": (240, 3000),
    "comment": (40, 800),
    "outgoing": (512 * MIB, 512 * MIB),
    "interactive": (1000, 15000),
    "integration": (2000, 5000),
}


def bounds(kind):
    original = LIMITS[kind]
    result = []
    for name, cap in zip(("USER", "TOTAL"), original):
        value = int(os.getenv("IDEMIND_BUDGET_" + kind.upper() + "_" + name, cap))
        if value <= 0 or value > cap:
            raise ValueError("Outside operator limits")
        result.append(value)
    return tuple(result)


def reserve(db, owner, **items):
    """Commit cost before external calls. Never reset a durable limit on errors."""
    if not owner or not items or not db or str(db) == ":memory:":
        return False
    day = int(time.time() // 86400)
    identity = hashlib.sha256((str(day) + "/" + owner).encode()).hexdigest()
    try:
        with closing(sqlite3.connect(str(db) + ".usage", timeout=1)) as c, c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS uses(day INTEGER,actor TEXT,kind TEXT,n INTEGER NOT NULL,PRIMARY KEY(day,actor,kind)) WITHOUT ROWID"
            )
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM uses WHERE day<?", (day - 1,))
            writes = []
            for k, amount in items.items():
                if type(amount) != int or amount <= 0:
                    return False
                for who, limit in zip((identity, "*"), bounds(k)):
                    r = c.execute(
                        "SELECT n FROM uses WHERE day=? AND actor=? AND kind=?", (day, who, k)
                    ).fetchone()
                    before = r[0] if r else 0
                    if before + amount > limit:
                        return False
                    if who == "*" and before * 5 < limit * 4 <= (before + amount) * 5:
                        log.warning("80 percent of the daily service budget used for %s", k)
                    writes.append((day, who, k, before + amount))
            c.executemany("INSERT OR REPLACE INTO uses VALUES(?,?,?,?)", writes)
        return True
    except (sqlite3.Error, ValueError, OSError, OverflowError):
        log.error("Usage ledger unavailable or invalid configuration")
        return False


def report(db):
    day = int(time.time() // 86400)
    with closing(sqlite3.connect(Path(str(db) + ".usage").resolve().as_uri() + "?mode=ro", uri=True)) as c:
        used = dict(c.execute("SELECT kind,n FROM uses WHERE day=? AND actor='*'", (day,)))
    return {key: dict(used=used.get(key, 0), limit=bounds(key)[1]) for key in LIMITS}


class Egress:
    """Account response bodies before transmission. Keep service controls accessible."""

    def __init__(self, app, db):
        self.app = app
        self.db = db

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (
            scope["type"] != "http"
            or path
            in {
                "/healthz",
                "/v1/account/disconnect",
                "/account/logout",
                "/account/delete",
                "/account/disconnect",
            }
            or (path == "/v1/account" and scope.get("method") == "DELETE")
            or scope.get("method") == "HEAD"
        ):
            return await self.app(scope, receive, send)
        from ..account import run_blocking

        precharged = 0
        started = False
        stopped = False
        start = None

        async def budget_send(m):
            nonlocal start, precharged, started, stopped
            if stopped:
                return
            if m["type"] == "http.response.start":
                start = m
                return
            if m["type"] != "http.response.body":
                return await send(m)
            amount = len(m.get("body", b""))
            need = max(0, amount - precharged)
            if not started:
                length = int(dict(start.get("headers", [])).get(b"content-length", b"0"))
                need = max(need, length)
            control = scope.get("idemind.control") or path in (
                "/account",
                "/account/login",
                "/account/callback",
                "/studio",
                "/studio/assets/studio.css",
                "/studio/assets/studio.js",
            )

            def spend():
                if reserve(self.db, "service", outgoing=need):
                    return True
                return bool(control and reserve(self.db, "service", controls=need))

            if need and not await run_blocking(spend):
                stopped = True
                if not started:
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 429,
                            "headers": [
                                (b"cache-control", b"no-store"),
                                (b"retry-after", str(86400 - int(time.time()) % 86400).encode()),
                            ],
                        }
                    )
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            precharged += need - amount
            if not started:
                await send(start)
                started = True
            await send(m)

        await self.app(scope, receive, budget_send)
