# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Explicit project collections for Studio. No MCP access or transfer of ownership.

All reads and writes run in the caller's Studio transaction, including the final
image recheck. Separate tables keep old clients from interpreting read-only
membership as an unrestricted legacy editor invitation.
"""

import hashlib
import re
import secrets

from ..service import Principal, dispatch
from .system import check, key, label


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_space(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, created INT NOT NULL,
    UNIQUE(owner,name));
CREATE TABLE IF NOT EXISTS team_project(
    owner TEXT NOT NULL, project TEXT NOT NULL, space TEXT NOT NULL,
    PRIMARY KEY(owner,project));
CREATE INDEX IF NOT EXISTS team_project_space ON team_project(space,owner);
CREATE TABLE IF NOT EXISTS team_member(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, space TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('editor','commenter','viewer')),
    label TEXT NOT NULL, secret TEXT UNIQUE, member TEXT, recipient TEXT, expiry INT NOT NULL,
    UNIQUE(space,member));
CREATE INDEX IF NOT EXISTS team_member_subject ON team_member(member,expiry);
CREATE INDEX IF NOT EXISTS team_member_owner ON team_member(owner,expiry);
"""

READ = frozenset(("open", "image", "component"))
RIGHTS = {
    "viewer": READ,
    "commenter": READ | {"respond"},
    "editor": READ | {"respond", "resolve", "save"},
}
OPS = frozenset((
    "teams", "team_create", "team_open", "team_attach", "team_detach", "team_remove",
    "team_issue", "team_role", "team_revoke", "team_preview", "team_leave",
))


def _digest(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def recipient_code(actor):
    """A shareable account reference. Possession alone grants no access."""
    return _digest("Idemind Studio recipient v1\n" + actor)[:32]


def _count(c, query, *params):
    return c.execute(query, params).fetchone()[0]


def _title(db, owner, project):
    return dispatch(db, Principal(owner, frozenset({"design:read"})),
                    "get_project", {"project_id": project})["title"]


def _role(value):
    check(type(value) is str and value in RIGHTS)
    return value


def forget(c, actor):
    """Remove the subject's own collections, received grants and pending bound invites."""
    c.execute("DELETE FROM team_member WHERE owner=? OR member=? OR recipient=?",
              (actor, actor, recipient_code(actor)))
    c.execute("DELETE FROM team_project WHERE owner=?", (actor,))
    c.execute("DELETE FROM team_space WHERE owner=?", (actor,))


def export(c, actor):
    # Private invitation tokens, recipient codes and other accounts' IDs stay private.
    return {
        "workspaces": [dict(r) for r in c.execute(
            "SELECT id,name,created FROM team_space WHERE owner=?", (actor,))],
        "workspace_projects": [dict(r) for r in c.execute(
            "SELECT project,space FROM team_project WHERE owner=?", (actor,))],
        "workspace_access": [dict(r) for r in c.execute(
            "SELECT id,space,role,label,expiry FROM team_member WHERE owner=?", (actor,))],
        "joined_workspaces": [dict(r) for r in c.execute(
            "SELECT id,space,role,expiry FROM team_member WHERE member=?", (actor,))],
    }


def _directory(c, registry, actor, now):
    rows = c.execute(
        """SELECT t.id,t.name,t.owner,m.id AS grant_id,m.role,m.expiry,
               (SELECT count(*) FROM team_project p WHERE p.owner=t.owner AND p.space=t.id) AS count
           FROM team_space t LEFT JOIN team_member m
             ON m.space=t.id AND m.owner=t.owner AND m.member=? AND m.expiry>?
           WHERE t.owner=? OR m.id IS NOT NULL
           ORDER BY t.created DESC,t.id""", (actor, now, actor))
    items = []
    for row in rows:
        if row["owner"] != actor and registry.is_held(row["owner"]):
            continue
        items.append(dict(id=row["id"], name=row["name"], count=row["count"],
                          role="owner" if row["owner"] == actor else _role(row["role"]),
                          expiry=row["expiry"]))
    return {"items": items, "recipient": recipient_code(actor)}


def membership(c, actor, project, grant_id, op, now):
    """Resolve the principal server-side, including project membership on every use."""
    row = c.execute(
        """SELECT m.owner,m.role,m.space,t.name
           FROM team_member m
           JOIN team_space t ON t.owner=m.owner AND t.id=m.space
           JOIN team_project p ON p.owner=m.owner AND p.space=m.space
           WHERE m.id=? AND m.member=? AND m.expiry>? AND p.project=?""",
        (key(grant_id), actor, now, key(project)),
    ).fetchone()
    check(row is not None and op in RIGHTS[_role(row["role"])])
    return row["owner"], row["role"], {"id": row["space"], "name": row["name"]}


def project_space(c, owner, project):
    row = c.execute(
        """SELECT t.id,t.name FROM team_space t JOIN team_project p
           ON t.id=p.space AND t.owner=p.owner WHERE p.owner=? AND p.project=?""",
        (owner, project)).fetchone()
    return dict(row) if row else None


def accept(c, registry, actor, token, now, *, preview=False):
    check(type(token) is str and re.fullmatch(r"w\.[A-Za-z0-9_-]{43}", token))
    row = c.execute(
        """SELECT m.*,t.name FROM team_member m
           JOIN team_space t ON t.id=m.space AND t.owner=m.owner
           WHERE m.secret=? AND m.member IS NULL AND m.expiry>?""",
        (_digest(token), now)).fetchone()
    check(row is not None and actor != row["owner"] and not registry.is_held(row["owner"]))
    check(row["recipient"] is None or row["recipient"] == recipient_code(actor))
    result = dict(workspace=row["space"], name=row["name"], role=_role(row["role"]),
                  expiry=row["expiry"])
    if preview:
        return result
    c.execute("DELETE FROM team_member WHERE member=? AND expiry<=?", (actor, now))
    check(_count(c, "SELECT count(*) FROM team_member WHERE member=?", actor) < 64)
    check(_count(c, "SELECT count(*) FROM team_member WHERE member=? AND space=?", actor, row["space"]) == 0)
    check(c.execute(
        """UPDATE team_member SET member=?,secret=NULL,recipient=NULL
           WHERE id=? AND member IS NULL AND secret=? AND expiry>?""",
        (actor, row["id"], _digest(token), now)).rowcount == 1)
    return result


def _overview(c, db, registry, actor, space, now):
    row = c.execute(
        """SELECT t.name,t.owner,m.id AS grant_id,m.role,m.expiry
           FROM team_space t LEFT JOIN team_member m
             ON t.owner=m.owner AND t.id=m.space AND m.member=? AND m.expiry>?
           WHERE t.id=? AND (t.owner=? OR m.id IS NOT NULL)""",
        (actor, now, space, actor)).fetchone()
    check(row is not None and not registry.is_held(row["owner"]))
    owner = row["owner"]
    role = "owner" if owner == actor else _role(row["role"])
    projects = [
        {"id": p[0], "title": _title(db, owner, p[0])}
        for p in c.execute("SELECT project FROM team_project WHERE owner=? AND space=? ORDER BY project",
                           (owner, space))
    ]
    members = []
    if role == "owner":
        members = [dict(r) for r in c.execute(
            """SELECT id,label,role,expiry,member IS NOT NULL AS joined,recipient IS NOT NULL AS bound
               FROM team_member WHERE owner=? AND space=? AND expiry>? ORDER BY expiry,id""",
            (owner, space, now))]
    return dict(name=row["name"], projects=projects, role=role, grant=row["grant_id"],
                members=members, expiry=row["expiry"])


def _invite(c, actor, space, d, now):
    role = _role(d["role"])
    name = label(d["label"], 54)
    recipient = d.get("recipient", "")
    check(type(recipient) is str)
    recipient = recipient or None
    if recipient is not None:
        check(type(recipient) is str and re.fullmatch("[a-f0-9]{32}", recipient))
        check(recipient != recipient_code(actor))
    c.execute("DELETE FROM team_member WHERE expiry<=?", (now,))
    check(_count(c, "SELECT count(*) FROM team_member") < 3000)
    check(_count(c, "SELECT count(*) FROM team_member WHERE owner=?", actor) < 100)
    check(_count(c, "SELECT count(*) FROM team_member WHERE space=?", space) < 32)
    check(_count(c, "SELECT count(*) FROM team_member WHERE space=? AND label=?", space, name) == 0)
    token = "w." + secrets.token_urlsafe(32)
    expiry = now + 30 * 86400
    c.execute("""INSERT INTO team_member(id,owner,space,role,label,secret,member,recipient,expiry)
                 VALUES(?,?,?,?,?,?,NULL,?,?)""",
              ("w_" + secrets.token_hex(12), actor, space, role, name, _digest(token), recipient, expiry))
    return {"ticket": token, "expiry": expiry}


def run(c, db, registry, actor, d, now):
    op = d["op"]
    check(type(actor) is str and actor and not registry.is_held(actor) and not d.get("grant"))
    if op == "teams":
        return _directory(c, registry, actor, now)
    if op == "team_preview":
        return accept(c, registry, actor, d["ticket"], now, preview=True)
    if op == "team_create":
        name = label(d["name"], 64)
        check(_count(c, "SELECT count(*) FROM team_space") < 3000)
        check(_count(c, "SELECT count(*) FROM team_space WHERE owner=?", actor) < 24)
        check(_count(c, "SELECT count(*) FROM team_space WHERE owner=? AND name=?", actor, name) == 0)
        space = secrets.token_hex(12)
        c.execute("INSERT INTO team_space VALUES(?,?,?,?)", (space, actor, name, now))
        if "project" not in d:
            return {"workspace": space}
        op = "team_attach"
    else:
        space = key(d["workspace"])
    if op == "team_open":
        return _overview(c, db, registry, actor, space, now)
    if op == "team_leave":
        check(c.execute("DELETE FROM team_member WHERE space=? AND member=?", (space, actor)).rowcount == 1)
        return {"ok": True}

    # All remaining mutations require ownership of this exact workspace.
    check(c.execute("SELECT 1 FROM team_space WHERE owner=? AND id=?", (actor, space)).fetchone())
    if op == "team_issue":
        return _invite(c, actor, space, d, now)
    if op == "team_attach":
        project = key(d["project"])
        _title(db, actor, project)
        check(project_space(c, actor, project) is None)
        check(_count(c, "SELECT count(*) FROM team_project WHERE space=?", space) < 24)
        c.execute("INSERT INTO team_project VALUES(?,?,?)", (actor, project, space))
    elif op == "team_detach":
        check(c.execute("DELETE FROM team_project WHERE owner=? AND space=? AND project=?",
                        (actor, space, key(d["project"]))).rowcount == 1)
    elif op == "team_revoke":
        check(c.execute("DELETE FROM team_member WHERE owner=? AND space=? AND id=?",
                        (actor, space, key(d["id"]))).rowcount == 1)
    elif op == "team_role":
        check(c.execute("""UPDATE team_member SET role=? WHERE owner=? AND space=? AND id=?
                         AND member IS NOT NULL AND expiry>?""",
                        (_role(d["role"]), actor, space, key(d["id"]), now)).rowcount == 1)
    elif op == "team_remove":
        c.execute("DELETE FROM team_member WHERE owner=? AND space=?", (actor, space))
        c.execute("DELETE FROM team_project WHERE owner=? AND space=?", (actor, space))
        c.execute("DELETE FROM team_space WHERE owner=? AND id=?", (actor, space))
    else:
        raise ValueError("Unknown workspace action")
    return {"workspace": space}
