# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Local operator capture does not require an MCP filesystem tool."""
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from designer_brain.__main__ import main
from designer_brain.auth import tenant_for
from designer_brain.local_capture import capture
from designer_brain.store import BrainStore, BrainStoreError


class Capture(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, IDEMIND_DISPLAY_PREVIEW_WRITES="1"))
        path = Path(self.enterContext(TemporaryDirectory()))
        self.db = path / "test.db"
        self.path = path / "Front.png"
        self.tenant = tenant_for("local", "owner")
        with BrainStore(self.db, self.tenant) as store:
            brand = store.create_brand("Example")["id"]
            self.project = store.start_project(brand, "Series", "Brief", "job")["id"]
        Image.new("RGB", (96, 48), "blue").save(self.path)

    def test_replay(self):
        args = ["capture", "--local-user", "owner", "--file", str(self.path), "--db", str(self.db),
                "--project-id", self.project, "--expected-revision", "1"]
        receipts = []
        for _ in range(2):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args), 0)
            self.assertNotIn(str(self.path.parent), output.getvalue())
            receipts.append(json.loads(output.getvalue())["data"])
        self.assertEqual(receipts[0]["id"], receipts[1]["id"])
        self.assertEqual(receipts[0]["project_revision"], receipts[1]["project_revision"])
        self.assertFalse(receipts[0]["original_stored"])
        self.assertTrue(receipts[1]["preview_sync"]["reused"])

    def test_repair(self):
        pic = self.path.with_suffix(".jpg")
        Image.new("RGB", (96, 48), "green").save(pic)
        digest = sha256(pic.read_bytes()).hexdigest()
        with BrainStore(self.db, self.tenant) as store:
            a = store.add_artifact(self.project, pic.name, "asset://example/front", digest, "original", 1)
        args = (self.db, "owner", self.project, a["project_revision"])
        with self.assertRaises(BrainStoreError):
            capture(*args, self.path, existing=a["id"])
        result = capture(*args, pic, existing=a["id"])
        self.assertEqual(result["id"], a["id"])
        self.assertEqual(result["preview_sync"]["state"], "verified")

    def test_wrong_owner_stale_and_invalid(self):
        for user, rev in (("other", 1), ("owner", 3)):
            with self.assertRaises(BrainStoreError):
                capture(self.db, user, self.project, rev, self.path)
        self.path.write_bytes(b"invalid")
        with self.assertRaises(Exception):
            capture(self.db, "owner", self.project, 1, self.path)
        with BrainStore(self.db, self.tenant) as store:
            self.assertEqual(store.get_project(self.project)["revision"], 1)



    def cli(self,*fields):
        args = ["capture","--local-user","owner","--db",str(self.db),"--project-id",self.project,
                "--expected-revision","1",*fields]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args),0)
        self.assertNotIn(str(self.path.parent),out.getvalue())
        return json.loads(out.getvalue())["data"]

    def test_batch_replay_and_duplicate_bytes(self):
        from designer_brain.local_capture import capture_many
        copy = self.path.with_name("Copy.png")
        copy.write_bytes(self.path.read_bytes())
        photo = self.path.with_name("Second.JPEG")
        Image.new("RGB", (84,43), "green").save(photo)
        flags = ["--file",str(self.path),"--file",str(copy),"--file",str(photo)]
        first = self.cli(*flags)
        self.assertEqual(first["project_revision"],3)
        self.assertEqual(first["items"][0]["id"],first["items"][1]["id"])
        self.assertTrue(first["items"][1]["preview_sync"]["reused"])
        replay = self.cli(*flags)
        self.assertEqual([x["id"] for x in first["items"]],[x["id"] for x in replay["items"]])
        self.assertTrue(all(x["preview_sync"]["reused"] for x in replay["items"]))
        again = capture(self.db,"owner",self.project,3,copy)
        self.assertEqual(again["id"],first["items"][0]["id"])
        self.assertEqual(again["project_revision"],3)
        for who,rev in (("other",3),("owner",1)):
            with self.assertRaises(BrainStoreError):
                capture_many(self.db,who,self.project,rev,[photo,copy])

    def test_folder_preview_confirm_and_refuse_changed_selection(self):
        from designer_brain.local_capture import capture_many
        root = self.path.parent
        nested = root/"Extras"
        nested.mkdir()
        (nested/"ignored.png").write_bytes(b"broken")
        (root/"ignore.jpeg.txt").write_bytes(b"text")
        try:
            (root/"linked.jpg").symlink_to(self.path)
        except OSError:
            pass
        photo = root/"Back.jpg"
        Image.new("RGB",(100,60),"green").save(photo)
        selection = self.cli("--folder",str(root))
        self.assertEqual(selection["state"],"confirmation_required")
        self.assertEqual([x["name"] for x in selection["files"]], ["Back.jpg","Front.png"])
        self.assertEqual(selection,self.cli("--folder",str(root)))
        with BrainStore(self.db,self.tenant) as store:
            self.assertFalse(store.get_project(self.project)["artifacts"])
        Image.new("RGB",(100,60),"yellow").save(photo)
        with self.assertRaises(BrainStoreError) as err:
            capture_many(self.db,"owner",self.project,1,folder=root,confirm=selection["fingerprint"])
        self.assertEqual(err.exception.code,"selection_changed")
        current = self.cli("--folder",str(root))
        args = ["--folder",str(root),"--confirm-manifest",current["fingerprint"]]
        receipt = self.cli(*args)
        self.assertEqual(receipt["state"],"verified")
        self.assertEqual(receipt["project_revision"],3)
        self.assertTrue(all(x["preview_sync"]["reused"] for x in self.cli(*args)["items"]))

    def test_batch_rolls_back_late_failure(self):
        from designer_brain.local_capture import capture_many
        photo = self.path.with_name("Second.jpg")
        Image.new("RGB",(42,27),"yellow").save(photo)
        save = BrainStore._commit_display_preview
        calls = []
        def fail_second(store,*args):
            calls.append(True)
            if len(calls)==2:
                raise BrainStoreError("synthetic_failure","Synthetic second write failure")
            return save(store,*args)
        with patch.object(BrainStore,"_commit_display_preview",fail_second), self.assertRaises(BrainStoreError):
            capture_many(self.db,"owner",self.project,1,[self.path,photo])
        self.assertEqual(len(calls),2)
        with BrainStore(self.db,self.tenant) as store:
            project = store.get_project(self.project)
            self.assertFalse(project["artifacts"])
            self.assertEqual(project["revision"],1)
        self.assertEqual(capture_many(self.db,"owner",self.project,1,[self.path,photo])["project_revision"],3)

    def test_batch_bounds_and_folder_scope(self):
        from designer_brain.local_capture import capture_many
        args = self.db,"owner",self.project,1
        root = self.path.parent
        for n in range(20):
            (root/f"{n}.png").write_bytes(self.path.read_bytes())
        for options in (dict(files=[self.path]*21),dict(folder=root),dict(files=[self.path],folder=root),
                        dict(files=[self.path,self.path],existing="invalid"),dict(folder="//server/outputs")):
            with self.assertRaises(BrainStoreError):
                capture_many(*args,**options)
        with BrainStore(self.db,self.tenant) as store:
            self.assertEqual(store.get_project(self.project)["revision"],1)
