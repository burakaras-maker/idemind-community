# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Studio workspace acceptance tests. Only disposable files and synthetic identities."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import tempfile
from threading import Barrier
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image
from starlette.testclient import TestClient

from designer_brain import BrainStore
from designer_brain.auth import AuthConfig, SCOPES, tenant_for
from designer_brain.server import create_server, http_app
from designer_brain.studio import library
from designer_brain.web import WebConfig, SESSION_COOKIE

ORIGIN = "https://studio.example.invalid"
SAMPLE = {"nodes": [], "components": {}, "tokens": {"body": {"$type": "fontFamily", "$value": "Inter"}}}


class Sessions:
    """Only the OAuth identity service is replaced in these HTTP tests."""
    def __init__(self):
        self.subjects = {}

    async def verify_token(self, token):
        if token in self.subjects:
            return SimpleNamespace(subject=self.subjects[token], scopes=SCOPES)


def sample_project(db, actor, name):
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), "#304e73").save(buf, format="PNG")
    data = buf.getvalue()
    digest = hashlib.sha256(data).hexdigest()
    with BrainStore(db, actor) as store:
        brand = store.create_brand(name)["id"]
        project = store.start_project(brand, name, "Test handoff", name + "-start")["id"]
        art = store.add_artifact(project, "asset.png", "asset://local/test", digest, name + "-add", 1)
        payload = store._display_preview_payload(project, art["id"], digest, 2, name + "-save",
                                                 "fixture", "image/png", 1, 1)
        preview = dict(sha256=digest, derived=True, data_url="data:image/png;base64," +
                       base64.b64encode(data).decode())
        receipt = store._commit_display_preview(payload, name + "-save", preview)
        assert receipt["preview_sync"]["state"] == "verified"
        return {"project": project, "ref": {"id": art["id"], "page": 1}, "sha": digest}


class Workspaces(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, IDEMIND_STUDIO="1", IDEMIND_DISPLAY_PREVIEW_WRITES="1",
                                     POLAR_MODE="off", IDEMIND_R2_MODE="off"))
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "example.sqlite3"
        self.ids = {x: tenant_for("local", x) for x in ("owner", "editor", "viewer", "reviewer", "other")}
        self.cookies = {}
        verifier = Sessions()
        auth = AuthConfig(ORIGIN + "/issuer", ORIGIN + "/mcp", ORIGIN + "/keys")
        srv = create_server(self.db, auth=auth, verifier=verifier)
        app = http_app(srv, auth, self.db, web_config=WebConfig(ORIGIN, "test", secrets.token_hex(32)))
        self.web = app.state.account_web
        self.client = self.enterContext(TestClient(app, base_url=ORIGIN))
        for who, actor in self.ids.items():
            n = self.cookies[who] = secrets.token_hex(24)
            verifier.subjects[n] = actor
            self.web.sessions[n] = dict(subject=actor, token=n, csrf=n, access_revision=0,
                expires=time.time()+600, expiry=time.monotonic()+600)
        self.a = sample_project(self.db, self.ids["owner"], "Spring")
        self.b = sample_project(self.db, self.ids["owner"], "Autumn")
        self.space = self.api("owner", "team_create", name="Studio One",
                              project=self.a["project"])["workspace"]

    def api(self, who, op, code=200, **args):
        nonce = self.cookies.get(who, "")
        self.client.cookies.clear()
        if nonce:
            self.client.cookies.set(SESSION_COOKIE, nonce)
        r = self.client.post("/review/actions" if who=="guest" else "/studio/actions",
                             headers={"Origin": ORIGIN, "X-CSRF-Token": nonce}, json=dict(op=op, **args))
        self.assertEqual(r.status_code, code, (who, op, r.status_code))
        return r.json()

    def invite(self, who, role, **kwargs):
        ticket = self.api("owner", "team_issue", workspace=self.space,
                          label=who, role=role, **kwargs)["ticket"]
        self.assertEqual(self.api(who, "team_preview", ticket=ticket)["role"], role)
        joined = self.api(who, "accept", ticket=ticket)
        self.assertEqual(joined["workspace"], self.space)
        result = self.api(who, "team_open", workspace=self.space)
        self.assertEqual(result["members"], [])
        self.assertEqual(result["role"], role)
        return result["grant"]

    def test_permissions_and_project_boundary(self):
        view = self.invite("viewer", "viewer")
        edit = self.invite("editor", "editor")
        comment = self.invite("reviewer", "commenter")
        for who, gid in (("viewer", view), ("editor", edit), ("reviewer", comment)):
            self.assertEqual(self.api(who, "open", grant=gid, **self.a)["links"], [])
            self.assertEqual(self.api(who, "image", grant=gid, **self.a)["sha"], self.a["sha"])
            self.api(who, "open", 403, grant=gid, **self.b)
            self.api(who, "image", 403, grant=gid, **{**self.a, "ref": self.b["ref"]})
            self.api(who, "issue", 403, grant=gid, role="member", **self.a)
            self.api(who, "respond", 403, grant=gid, kind="approval", **self.a)
            self.api(who, "team_attach", 403, workspace=self.space, project=self.b["project"])
        self.api("other", "team_open", 403, workspace=self.space)
        self.api("other", "open", 403, grant=edit, **self.a)
        self.api("viewer", "save", 403, role="editor", grant=view, rev=0, system=SAMPLE, **self.a)
        self.api("reviewer", "save", 403, grant=comment, rev=0, system=SAMPLE, **self.a)
        msg = dict(kind="comment", note="Please change the date", x=.4, y=.2, **self.a)
        self.api("viewer", "respond", 403, grant=view, **msg)
        self.api("reviewer", "respond", grant=comment, **msg)
        note = self.api("owner", "open", **self.a)["notes"][0]["id"]
        self.api("reviewer", "resolve", 403, grant=comment, id=note, closed=True, **self.a)
        self.api("editor", "resolve", grant=edit, id=note, closed=True, **self.a)
        self.api("editor", "save", grant=edit, rev=0, system=SAMPLE, **self.a)
        self.api("editor", "save", 409, grant=edit, rev=0, system=SAMPLE, **self.a)
        self.assertEqual(self.api("viewer", "open", grant=view, **self.a)["system"], SAMPLE)
        self.api("owner", "team_attach", workspace=self.space, project=self.b["project"])
        self.assertEqual(self.api("viewer", "open", grant=view, **self.b)["title"], "Autumn")
        self.api("owner", "team_detach", workspace=self.space, project=self.b["project"])
        self.api("viewer", "open", 403, grant=view, **self.b)
        self.assertEqual(self.api("owner", "open", **self.b)["title"], "Autumn")

    def test_role_changes_and_removal_are_immediate(self):
        g = self.invite("editor","editor")
        args=dict(id=g, workspace=self.space)
        self.api("editor", "team_role", 403, role="editor", **args)
        self.api("owner", "team_role", 403, role="owner", **args)
        self.api("owner", "team_role", role="viewer", **args)
        self.api("editor", "save", 403, grant=g, rev=0, system=SAMPLE, **self.a)
        self.assertEqual(self.api("editor", "open", grant=g, **self.a)["role"], "viewer")
        self.api("owner", "team_revoke", **args)
        self.api("editor", "image", 403, grant=g, **self.a)
        self.assertFalse(self.api("editor", "teams")["items"])
        self.invite("viewer","viewer")
        self.api("viewer", "team_leave", workspace=self.space)
        self.api("viewer", "team_open", 403, workspace=self.space)
        self.api("owner", "team_remove", workspace=self.space)
        self.assertNotIn("workspace", self.api("owner", "open", **self.a))

    def test_bound_invite_replay_expiry_and_account_deletion(self):
        code = self.api("editor", "teams")["recipient"]
        invite=dict(label="Design lead", workspace=self.space, role="editor",recipient=code)
        ticket = self.api("owner", "team_issue", **invite)["ticket"]
        self.api("other", "team_preview", 403, ticket=ticket)
        self.api("other", "accept", 403, ticket=ticket)
        self.api("owner", "accept", 403, ticket=ticket)
        self.api("editor", "accept", ticket=ticket)
        self.api("editor", "accept", 403, ticket=ticket)
        self.api("other", "accept", 403, ticket=ticket)
        export = library.export(self.db, self.ids["owner"])
        self.assertEqual(len(export["workspace_projects"]), 1)
        for secret in (ticket, code, self.ids["editor"]):
            self.assertNotIn(secret, json.dumps(export))
        editor = self.api("editor", "team_open", workspace=self.space)["grant"]
        pending = self.api("owner", "team_issue", **{**invite,"label":"Later"})["ticket"]
        with library.connect(self.db) as c:
            c.execute("UPDATE team_member SET expiry=1")
        self.api("editor", "accept", 403, ticket=pending)
        self.api("editor", "open", 403, grant=editor, **self.a)
        self.invite("viewer","viewer")
        library.forget(self.db, self.ids["viewer"])
        self.assertFalse(self.api("viewer", "teams")["items"])
        library.forget(self.db, self.ids["owner"])
        self.assertFalse(self.api("owner", "teams")["items"])

    def test_one_invitation_can_only_join_one_account_concurrently(self):
        ticket = self.api("owner", "team_issue", workspace=self.space, label="One", role="viewer")["ticket"]
        start = Barrier(2)

        def join(who):
            start.wait(timeout=5)
            try:
                library.run(self.db, self.web.registry, self.ids[who], dict(op="accept", ticket=ticket))
            except ValueError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(join, ("editor", "viewer")))
        self.assertEqual(sorted(results), [False, True])
        for who, won in zip(("editor", "viewer"), results):
            self.assertEqual(bool(self.api(who, "teams")["items"]), won)
        self.api("other", "accept", 403, ticket=ticket)

    def test_member_and_page_links_still_work(self):
        old = self.api("owner","issue",role="member",**self.a)["ticket"]
        link = self.api("editor","accept",ticket=old)
        self.api("editor", "save",system=SAMPLE,rev=0,**link)
        self.assertEqual(self.api("editor", "open", **link)["role"], "member")
        guest = self.api("owner", "issue", role="review", pages=[self.a["ref"]], **self.a)["ticket"]
        self.api("guest", "team_open", 403, workspace=self.space, ticket=guest)
        self.api("guest", "respond", ticket=guest, kind="approval", **self.a)
        self.api("guest", "image", 403, ticket=guest, **self.b)
        self.assertEqual(self.api("owner", "open", **self.a)["notes"][0]["kind"],"approval")

    def test_denied_requests_and_account_hold(self):
        self.api("no-session", "teams", 403)
        self.api("owner", "team_issue", 403, workspace=self.space, role="owner", label="Invalid")
        for malformed in (None,False,0,"invalid"):
            self.api("owner", "team_issue", 403, workspace=self.space, role="viewer",
                     label="Invalid", recipient=malformed)
        self.api("other", "team_create", 403, project=self.a["project"], name="Foreign")
        self.assertFalse(self.api("other", "teams")["items"])
        view=self.invite("viewer","viewer")
        with patch.object(self.web.registry, "is_held", side_effect=lambda actor:actor==self.ids["owner"]):
            self.api("viewer", "team_open", 403, workspace=self.space)
            self.api("viewer", "image", 403, grant=view, **self.a)
            self.assertFalse(self.api("viewer", "teams")["items"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
