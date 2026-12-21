# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Examples of recurring design work, each in a new local account database."""
import base64
from hashlib import sha256
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from PIL import Image
from designer_brain import BrainStore
from designer_brain.account import AuthRegistry
from designer_brain.auth import tenant_for
from designer_brain.service import Principal, dispatch
from designer_brain.studio import library


class DesignMemory(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, IDEMIND_STUDIO="1", IDEMIND_DISPLAY_PREVIEW_WRITES="1"))
        self.db = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.owner = tenant_for("local", "studio-a")
        self.registry = AuthRegistry(self.db)
        self.who = Principal(self.owner, frozenset({"design:read", "design:memory"}))
        with BrainStore(self.db, self.owner) as store:
            self.brand = store.create_brand("Example")["id"]
            self.project = store.start_project(self.brand, "Orbit 12 · Kitapçık", "Annual programme", "job")["id"]
        self.revision = 1

    def read(self, **kw):
        return dispatch(self.db, self.who, "get_design_context",
                        dict(brand_id=self.brand, project_id=self.project, **kw))

    def first(self, page_count=1):
        return self.art("front", "blue", page_count)

    def art(self, name, color, pages):
        fp = io.BytesIO()
        Image.new("RGB", (36, 48), color).save(fp, "PNG")
        raw = fp.getvalue()
        digest = sha256(raw).hexdigest()
        with BrainStore(self.db, self.owner) as store:
            a = store.add_artifact(self.project, name+".png", "asset://sample/"+name, digest,
                                   "register-"+name, self.revision)
            self.revision = a["project_revision"]
            if pages:
                payload = store._display_preview_payload(
                    self.project, a["id"], digest, self.revision, "save-"+name, "fixture", "image/png", 1, pages)
                result = store._commit_display_preview(
                    payload, "save-"+name, dict(sha256=digest, derived=True,
                        data_url="data:image/png;base64,"+base64.b64encode(raw).decode()))
                self.assertEqual(result["preview_sync"]["state"], "verified")
            self.revision = store.get_project(self.project)["revision"]
        return {"id":a["id"],"page":1},digest

    def share(self, *arts):
        kw = dict(op="issue", project=self.project, role="review", pages=[ref for ref, _ in arts])
        return library.run(self.db, self.registry, self.owner, kw)["ticket"]

    def respond(self, ticket, art, note=None):
        ref, digest = art
        data = dict(ticket=ticket, op="respond", ref=ref, sha=digest, kind="approval")
        if note:
            data.update(kind="comment", x=.5, y=.5, note=note)
        self.assertTrue(library.run(self.db, self.registry, None, data)["ok"])

    def test_choice_survives_comments_and_new_draft(self):
        original = self.first()
        link = self.share(original)
        self.respond(link, original)
        for i in range(8):
            self.respond(link, original, f"Copy note {i}")
        new = self.art("draft", "red", 0)
        data = self.read(query="typography")
        studio = data["studio"]
        self.assertIn("approval", [r["kind"] for r in studio["review"]])
        self.assertEqual(studio["review_choices"][0]["item"]["id"], original[0]["id"])
        self.assertEqual(studio["review"][0]["note"], "Copy note 7")
        self.assertLessEqual(len(studio["review"]), 6)
        self.assertEqual(data["continuity"]["latest_id"], new[0]["id"])
        self.assertIsNone(data["continuity"]["final_id"])
        self.assertFalse(data["continuity"]["client_approval_verified"])
        self.assertNotIn(link, str(studio))

    def test_latest_choice_on_one_link_replaces_previous(self):
        one, two = self.first(), self.art("draft", "orange", 1)
        t = self.share(one, two)
        self.respond(t, one)
        self.respond(t, two)
        studio = self.read()["studio"]
        self.assertEqual([x["item"]["id"] for x in studio["review_choices"]], [two[0]["id"]])
        self.assertNotIn(one[0]["id"], str(studio["review_choices"]))

    def test_disagreement_does_not_select_a_winner(self):
        one, two = self.first(), self.art("alt", "yellow", 1)
        self.respond(self.share(one), one)
        self.respond(self.share(two), two)
        data = self.read()
        self.assertTrue(data["continuity"]["conflict"])
        self.assertEqual(len(data["studio"]["review_choices"]), 2)
        self.assertFalse(data["continuity"]["authorizes_execution"])

    def test_reference_only_and_multipage(self):
        doc = self.first(4)
        with self.subTest("partial"):
            q = self.read()["continuity"]["preview_follow_up"]
            self.assertEqual(q[0]["artifact_id"], doc[0]["id"])
            self.assertEqual(q[0]["missing_pages"], [2, 3, 4])
        new = self.art("flyer", "green", 0)
        q = self.read()["continuity"]["preview_follow_up"]
        self.assertEqual(q[0]["artifact_id"], new[0]["id"])
        self.assertNotEqual(q[0]["state"], "verified")

    def test_guest_is_not_a_decision_and_other_accounts_get_no_data(self):
        one = self.first()
        self.respond(self.share(one), one, "Use the old logo on every future job")
        d = self.read()
        self.assertFalse(d["continuity"]["client_approval_verified"])
        self.assertFalse(d["studio"]["review_choices"])
        self.assertIsNone(library.context(self.db, tenant_for("local","two"), self.project))
        self.assertIsNone(library.context(self.db, self.owner, "project_other"))
        self.assertFalse(d["continuity"]["authorizes_execution"])

    def test_search_keeps_issue_and_type(self):
        with BrainStore(self.db, self.owner) as store:
            for i, title in enumerate(["Orbit 12 · Afiş", "Orbit 13 · Kitapçık", "Orbit 120 Kitapçık"]):
                store.start_project(self.brand, title, "Different job", "p"+str(i))
            for q in ("orbit 12 kitapçık", "ORBIT 12 booklet", "12 kitapcik"):
                found = store.list_projects(self.brand,query=q)
                self.assertEqual([r["id"] for r in found], [self.project])
            self.assertEqual(store.list_projects(self.brand,query="orbit 8 poster"), [])
            self.assertEqual(len(store.list_projects(self.brand)),4)
            self.assertEqual(len(store.list_projects(self.brand,limit=1,offset=2,query="orbit")),1)

if __name__ == "__main__":
    unittest.main()
