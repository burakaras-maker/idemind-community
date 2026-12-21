# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Check the persisted preview, including replay after a lost reply."""
from hashlib import sha256
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from designer_brain.auth import tenant_for
from designer_brain.host_files import _prepared_image_from_original
from designer_brain.store import BrainStore


class ReceivedFile(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, IDEMIND_DISPLAY_PREVIEW_WRITES="1", IDEMIND_STUDIO="1"))
        db = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.store = self.enterContext(BrainStore(db, tenant_for("local", "team")))
        brand = self.store.create_brand("Studio")["id"]
        self.project = self.store.start_project(brand, "Print", "Event", "job")["id"]
        stream = io.BytesIO()
        Image.new("RGB", (48, 64), "red").save(stream, "PNG")
        raw = stream.getvalue()
        digest = sha256(raw).hexdigest()
        self.prepared = dict(_prepared_image_from_original(raw, "image/png", digest), original_sha256=digest)
        self.payload = self.store._received_file_payload(self.project, "Cover.png", "fixture", "r1", 1,
                                                        "image/png", retention_mode="preview_only")

    def test_receipt_and_replay(self):
        first = self.store._commit_received_file(self.payload, "r1", self.prepared)
        rev = self.store.get_project(self.project)["revision"]
        second = self.store._received_file_replay(self.payload, "r1")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(rev, self.store.get_project(self.project)["revision"])
        for item in (first, second):
            self.assertEqual(item["preview_sync"]["state"], "verified")
            self.assertEqual(item["display_preview_coverage"]["state"], "full")
            self.assertEqual(item["retention_mode"], "preview_only")
            self.assertNotIn("original_base64", item)
        self.assertFalse(second["new_transport_verified"])
        page = self.store.get_artifact_preview_page(first["id"], 1)
        self.assertEqual(page["preview_sha256"], self.prepared["preview"]["sha256"])

    def test_storage_failure_rolls_back(self):
        with patch.object(self.store, "_commit_display_preview", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store._commit_received_file(self.payload, "r1", self.prepared)
        self.assertEqual(self.store.get_project(self.project)["revision"], 1)
        self.assertIsNone(self.store._received_file_replay(self.payload, "r1"))
        self.assertEqual(self.store._commit_received_file(self.payload, "r1", self.prepared)["preview_sync"]["state"],
                         "verified")
