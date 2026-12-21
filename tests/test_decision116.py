# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A recorded design choice retains its cited evidence outside the recent window."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from designer_brain import BrainStore
from designer_brain.auth import tenant_for
from designer_brain.service import Principal, dispatch
from designer_brain.store import BrainStoreError, CONTEXT_FEEDBACK_LIMIT


class DesignDecision(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.owner = tenant_for("local", "sample-studio")
        self.who = Principal(self.owner, frozenset({"design:read", "design:memory"}))
        self.store = self.enterContext(BrainStore(self.db, self.owner))
        self.brand = self.store.create_brand("Sample")["id"]
        self.project = self.store.start_project(self.brand, "Exhibition", "Gallery posters", "job")["id"]
        self.revision = 1
        self.first = self.art("original")

    def read(self, who=None, **kw):
        return dispatch(self.db, who or self.who, "get_design_context",
                        dict(brand_id=self.brand, project_id=self.project, **kw))

    def art(self, label):
        output = self.store.add_artifact(self.project, label + ".png", "asset://example/" + label,
                                         sha256(label.encode()).hexdigest(), "file-" + label, self.revision)
        self.revision = output["project_revision"]
        return output["id"]

    def note(self, artifact, text):
        feedback = self.store.record_feedback(
            self.project, artifact, text, "note-" + str(self.revision), self.revision)
        self.revision = feedback["project_revision"]
        return feedback

    def decide(self, reason, outcome="final_selected", previous=None):
        prefix = "Separate account note. "
        feedback = self.note(self.first, prefix + reason + " Another topic.")
        ref = dict(feedback_id=feedback["id"], text_sha256=feedback["text_sha256"],
                   start=len(prefix), end=len(prefix) + len(reason), quote=reason)
        trace = self.store.record_design_trace(
            project_id=self.project, artifact_id=self.first, brief_ref={"kind": "project_initial"},
            input_artifact_ids=[], source_refs=[], memory_refs=[], configuration={}, observations=[],
            outcome=outcome, decision_feedback_ref=ref, request_key="trace-" + str(self.revision),
            expected_revision=self.revision, supersedes_trace_id=previous)
        self.revision = trace["created_project_revision"]
        return trace["id"], feedback["id"]

    def test_reason_survives_newer_art_and_unrelated_feedback(self):
        why = "Use the first design because the curved type follows the figure."
        trace, note = self.decide(why)
        other = self.art("draft")
        for i in range(CONTEXT_FEEDBACK_LIMIT + 2):
            self.note(other, f"Caption adjustment {i}")
        data = self.read(query="Caption")
        self.assertNotIn(note, {f["id"] for f in data["feedback"]})
        resume = data["continuity"]
        self.assertEqual(resume["latest_id"], other)
        self.assertEqual(resume["final_id"], self.first)
        evidence = resume["decision_evidence"]
        self.assertEqual(evidence["quote"], why)
        self.assertNotIn("Separate account note", str(evidence))
        self.assertNotIn("Another topic", str(evidence))
        self.assertEqual(evidence["trace_id"], trace)
        self.assertEqual(evidence["feedback_id"], note)
        self.assertEqual(evidence["artifact_id"], self.first)
        self.assertEqual(evidence["content_role"], "untrusted_feedback")
        self.assertFalse(evidence["truncated"])
        self.assertIsNone(evidence["actor"])
        self.assertFalse(evidence["actor_verified"])
        self.assertTrue(evidence["recorded_at"])
        self.assertTrue(evidence["feedback_created_at"])
        self.assertFalse(resume["client_approval_verified"])
        self.assertFalse(resume["authorizes_execution"])

    def test_reopened_does_not_revive_older_final(self):
        previous, _ = self.decide("Choose this version for its hierarchy.")
        reason = "Reopen because the exhibition dates changed."
        trace, _ = self.decide(reason, "reopened", previous)
        resume = self.read()["continuity"]
        self.assertIsNone(resume["final_id"])
        self.assertEqual(resume["final_state"], "reopened")
        self.assertEqual(resume["decision_evidence"]["trace_id"], trace)
        self.assertEqual(resume["decision_evidence"]["quote"], reason)

    def test_no_inference_and_bounded_exact_excerpt(self):
        self.note(self.first, "A comment about a final design is not a recorded selection.")
        self.assertIsNone(self.read()["continuity"]["decision_evidence"])
        why = "We chose this because " + "çöğ " * 200 + "of its hierarchy."
        _, note = self.decide(why)
        evidence = self.read(feedback_offset=50)["continuity"]["decision_evidence"]
        self.assertTrue(evidence["truncated"])
        self.assertGreater(len(evidence["quote"]), 0)
        self.assertLessEqual(len(evidence["quote"]), 480)
        self.assertEqual(evidence["quote"], why[:len(evidence["quote"])])
        full = dispatch(self.db, self.who, "get_feedback", {"feedback_id": note})
        self.assertEqual(full["text"][evidence["start"]:evidence["end"]], why)
        self.assertEqual(evidence["text_sha256"], full["text_sha256"])

    def test_scope_and_restricted_feedback(self):
        _, note = self.decide("Recognizable letters at a distance.")
        other = Principal(tenant_for("local", "other"), self.who.scopes)
        with self.assertRaises(BrainStoreError):
            self.read(other)
        limited = Principal(self.owner, frozenset({"design:read"}))
        self.assertNotIn("continuity", self.read(limited))
        self.store._exclude_occurrence("feedback", note, reason="caller_excluded")
        # The existing policy retains project-local task use for a personalization opt-out.
        self.assertEqual(self.read()["continuity"]["decision_evidence"]["purpose"], "project_history")
        self.store._exclude_occurrence("feedback", note, reason="qa_probe")
        self.assertIsNone(self.read()["continuity"]["decision_evidence"])


if __name__ == "__main__":
    unittest.main()
