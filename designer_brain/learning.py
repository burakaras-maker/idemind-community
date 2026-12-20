# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Product adapter for the existing offline RSI engine. No model or network work.

Registry data is derived, tenant-bound data in the product database. Sources
remain the product's immutable artifacts, traces and exact feedback/notes.
"""
from __future__ import annotations

import hashlib
import json
import math
from types import SimpleNamespace

from designer_memory.memory import MemoryRegistry, draft_transfer_targets
from .traces import TraceInputError, canonical, exact_object, configuration
from .lineage import LINEAGE_POLICY, MAX_LINEAGE_TRACES, RecordedLineage
from .reference_evaluation import (discovered_reference, discovery_policy, presentation_orders,
                                   reference_catalog, selected_reference, study_outcome, validate_discovery_url)
from .learning_outcomes import production_outcomes


REGISTRY_TABLES = ("rsi_items", "rsi_versions", "rsi_reviews", "rsi_replay_runs", "rsi_plans")
SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_rsi_items(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,version INTEGER NOT NULL,kind TEXT NOT NULL,
 scope_json TEXT NOT NULL,claim TEXT NOT NULL,status TEXT NOT NULL,
 evidence_verified INTEGER NOT NULL DEFAULT 0,verification_json TEXT,
 content_sha256 TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_rsi_versions(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,version INTEGER NOT NULL,content_sha256 TEXT NOT NULL,
 payload_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(tenant_id,id,version),
 FOREIGN KEY(tenant_id,id) REFERENCES brain_rsi_items(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_rsi_reviews(
 tenant_id TEXT NOT NULL,review_id INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL,
 version INTEGER NOT NULL,action TEXT NOT NULL,reviewer TEXT NOT NULL,reason TEXT NOT NULL,
 detail_json TEXT NOT NULL,created_at TEXT NOT NULL,
 FOREIGN KEY(tenant_id,id) REFERENCES brain_rsi_items(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_rsi_replay_runs(
 tenant_id TEXT NOT NULL,run_id INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT,version INTEGER,
 input_json TEXT NOT NULL,result_json TEXT NOT NULL,created_at TEXT NOT NULL,
 FOREIGN KEY(tenant_id,id) REFERENCES brain_rsi_items(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_rsi_plans(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,project_id TEXT NOT NULL,plan_json TEXT,
 plan_sha256 TEXT,candidate_id TEXT,candidate_version INTEGER,status TEXT NOT NULL,
 revision INTEGER NOT NULL,run_id INTEGER,created_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,candidate_id) REFERENCES brain_rsi_items(tenant_id,id));
"""
# Preserve append-only history except for owner/source erasure through the
# explicit product invalidation path. No reviewer or learner can edit a version.
for _table in ("versions", "reviews", "replay_runs"):
    for _action in ("UPDATE", "DELETE"):
        SCHEMA += f"""
CREATE TRIGGER IF NOT EXISTS brain_rsi_{_table}_no_{_action.lower()} BEFORE {_action} ON brain_rsi_{_table}
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
 AND NOT EXISTS(SELECT 1 FROM brain_source_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
 AND NOT EXISTS(SELECT 1 FROM brain_designer_note_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'RSI history is append-only outside explicit erasure'); END;
"""


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class LearningAdapter:
    def __init__(self, store):
        self.store = store
        self.db = store._db
        self.tenant = store.tenant_id
        self.registry = MemoryRegistry(SimpleNamespace(db=self.db), initialize=False,
            tenant_id=self.tenant, evidence_verifier=self.verify_payload, transaction=store._write)

    def fail(self, code, message):
        from .store import BrainStoreError
        raise BrainStoreError(code, message)

    def row(self, candidate_id):
        return self.store._get("brain_rsi_items", "learning_candidate", candidate_id)

    def plan(self, evaluation_id):
        return self.store._get("brain_rsi_plans", "learning_evaluation", evaluation_id)

    def key(self, request_key):
        from .store import _text
        return digest(_text(request_key, "request_key", 128))

    def exposure(self, candidate_id):
        """Recorded history only. Never infer an unseen project from its label."""
        row = self.row(candidate_id)
        versions = self.db.execute("SELECT version,payload_json FROM brain_rsi_versions WHERE tenant_id=? AND id=? ORDER BY version", (self.tenant,candidate_id)).fetchall()
        if [v[0] for v in versions] != list(range(1,row["version"]+1)):
            self.fail("history_proof_required", "Retained candidate history is incomplete; preserve it and create a new evidence-bound candidate")
        refs, projects = {}, set()
        for version in versions:
            payload = json.loads(version[1])
            if not payload.get("development_projects") or not self.verify_payload(payload)["evidence_verified"]:
                self.fail("history_proof_required", "Legacy development evidence cannot establish untouched coverage")
            projects.update(payload["development_projects"])
            for e in payload["evidence"]:
                if e["source"] == "design_trace": refs[e["ref"]["id"]] = e["ref"]
        for p in self.db.execute("SELECT plan_json FROM brain_rsi_plans WHERE tenant_id=? AND candidate_id=?", (self.tenant,candidate_id)):
            frozen = json.loads(p[0] or "null")
            if not frozen:
                self.fail("history_proof_required", "An earlier exposure plan lacks retained evidence")
            for ref in frozen["development_trace_refs"] + [c["input_trace_ref"] for c in frozen["cases"]]: refs[ref["id"]] = ref
        # Includes applied, skipped and conflicted use of any retained version.
        for t in self.db.execute("SELECT DISTINCT t.id,t.revision,t.snapshot_sha256 FROM brain_design_traces t,json_each(t.snapshot_json,'$.learning_refs') r WHERE t.tenant_id=? AND t.status='recorded' AND json_extract(r.value,'$.id')=?", (self.tenant,candidate_id)):
            refs[t[0]] = dict(id=t[0],revision=t[1],snapshot_sha256=t[2])
        return {"development_projects": sorted(projects), "trace_refs": list(refs.values()), "recorded_history_only": True}

    def check_holdout(self, frozen, exposure, *, evaluation_id=None):
        traces = [self.trace_ref(r) for r in frozen["development_trace_refs"] + exposure["trace_refs"]]
        seen = [self.trace_ref(c["input_trace_ref"]) for c in frozen["cases"] if c["split"] == "seen"]
        exposed = traces + seen
        projects = set(exposure["development_projects"]) | {t["project_id"] for t in exposed}
        brands = {self.store._project(p)["brand_id"] for p in projects}
        briefs = {t["snapshot"]["brief"]["text_sha256"] for t in exposed}
        inputs = {t["snapshot"]["output"]["sha256"] for t in exposed} | {i["sha256"] for t in exposed for i in t["snapshot"]["inputs"]}
        # Preserve direct leakage diagnostics even when duplicate producers also
        # make the deeper history ambiguous.
        for case in frozen["cases"]:
            if case["split"] != "held_out": continue
            t = self.trace_ref(case["input_trace_ref"])
            if t["snapshot"]["output"]["sha256"] in inputs or any(i["sha256"] in inputs for i in t["snapshot"]["inputs"]):
                self.fail("evaluation_leakage", "Held-out bytes/lineage repeat recorded development or exposure")
            if frozen["scope_mode"] == "project":
                if t["snapshot"]["brief"]["text_sha256"] in briefs:
                    self.fail("evaluation_leakage", "Local held-out brief/input has recorded development or exposure")
            elif case["project_id"] in projects or (frozen["scope_mode"] == "personal" and self.store._project(case["project_id"])["brand_id"] in brands):
                self.fail("evaluation_leakage", "Held-out project/brand has recorded development or prior exposure")
        lineage = RecordedLineage(self, evaluation_id)
        exposed_hashes, exposed_ids = set(), set()
        for trace in exposed:
            closure = lineage.closure(trace)
            exposed_hashes.update(closure["hashes"])
            exposed_ids.update(closure["trace_ids"])
            projects.update(closure["projects"])
        brands = {self.store._project(p)["brand_id"] for p in projects}
        held_hashes, held_ids = set(), set()
        for case in frozen["cases"]:
            if case["split"] != "held_out":
                continue
            closure = lineage.closure(case["input_trace_ref"])
            if (closure["hashes"] & (exposed_hashes | held_hashes) or
                    closure["trace_ids"] & (exposed_ids | held_ids)):
                self.fail("evaluation_leakage", "Held-out recorded ancestry overlaps development, exposure or another held-out unit")
            if frozen["scope_mode"] != "project":
                held_brands = {self.store._project(p)["brand_id"] for p in closure["projects"]}
                if closure["projects"] & projects or (frozen["scope_mode"] == "personal" and held_brands & brands):
                    self.fail("evaluation_leakage", "Held-out ancestry has recorded development or prior project/brand exposure")
            held_hashes.update(closure["hashes"])
            held_ids.update(closure["trace_ids"])
        return lineage.proof()

    def frozen_lineage(self, frozen, payload=None, *, evaluation_id=None):
        """Revalidate as-of evidence, not the current experiment's own exposure.

        Never call exposure(candidate_id) here: its current plan and produced
        arms are expected exposure, not evidence that the original split leaked.
        Old plans remain readable but cannot acquire historical proof on a read.
        """
        if frozen.get("lineage_policy") != LINEAGE_POLICY or not frozen.get("lineage_proof"):
            self.fail("history_proof_required", "Retained evaluation lacks frozen recorded-lineage proof; create a new evaluation plan")
        proof = self.check_holdout(frozen, frozen["exposure"], evaluation_id=evaluation_id)
        if proof != frozen["lineage_proof"]:
            self.fail("history_proof_required", "Recorded ancestry differs from the frozen evaluation proof; create a new evaluation plan")
        if payload and payload.get("binding_evaluation_id"):
            # Only the proof belonging to this plan supplements its as-of scope.
            if payload["binding_evaluation_id"] == evaluation_id:
                binding = payload.get("binding_lineage_proof")
                if not binding or self.check_holdout(frozen, payload["binding_exposure"], evaluation_id=evaluation_id) != binding:
                    self.fail("history_proof_required", "Candidate binding lineage is missing or changed; create a new evaluation plan")
        return proof

    def trace_ref(self, ref):
        exact_object(ref, {"id", "revision", "snapshot_sha256"}, {"id", "revision", "snapshot_sha256"})
        trace = self.store.get_design_trace(ref["id"])
        if (trace["status"] != "recorded" or type(ref["revision"]) is not int or
                trace["revision"] != ref["revision"] or trace["snapshot_sha256"] != ref["snapshot_sha256"]):
            self.fail("evidence_mismatch", "Trace is invalidated or its revision/hash changed")
        # Active memory/brief dependencies can change without source erasure.
        for memory in trace["snapshot"]["memories"]:
            table = "brain_memories" if memory["kind"] == "memory" else "brain_designer_memories"
            row = self.store._get(table, memory["kind"], memory["id"])
            if row["status"] != "active" or row["revision"] != memory["revision"]:
                self.fail("evidence_mismatch", "A trace memory dependency changed")
        return trace

    def quote_ref(self, ref, *, source="feedback"):
        keys = {"id", "revision", "text_sha256", "start", "end", "quote"}
        exact_object(ref, keys, keys)
        table = "brain_feedback" if source == "feedback" else "brain_designer_notes"
        row = self.store._get(table, source, ref["id"])
        body = row["text"] if source == "feedback" else row["selected_text"]
        revision = 1 if source == "feedback" else row["revision"]
        if (body is None or revision != ref["revision"] or type(ref["revision"]) is not int or
                digest(body) != ref["text_sha256"] or type(ref["start"]) is not int or type(ref["end"]) is not int or
                not 0 <= ref["start"] < ref["end"] <= len(body) or body[ref["start"]:ref["end"]] != ref["quote"]):
            self.fail("evidence_mismatch", "Exact feedback/note quote, hash or revision differs")
        return row

    def content(self, content, feedback_refs):
        from .store import _text
        keys = {"approach", "applies_when", "rationale", "rationale_basis", "confidence", "steps", "counterevidence", "rationale_ref_index"}
        exact_object(content, keys, keys - {"rationale_ref_index"})
        for key, maximum in (("approach", 2000), ("applies_when", 1000), ("rationale", 2000)):
            _text(content[key], key, maximum, multiline=True)
        if content["rationale_basis"] not in ("explicit_user", "model_inference"):
            self.fail("validation_error", "Rationale basis must be explicit_user or model_inference")
        if (not isinstance(content["confidence"], (float, int)) or isinstance(content["confidence"], bool) or
                not math.isfinite(content["confidence"]) or not 0 <= content["confidence"] <= 1):
            self.fail("validation_error", "Confidence must be a finite reported 0-1 value")
        for key, maximum in (("steps", 8), ("counterevidence", 8)):
            if not isinstance(content[key], list) or len(content[key]) > maximum or (key == "steps" and not content[key]):
                self.fail("validation_error", "Steps/counterevidence must be bounded lists")
            for text in content[key]:
                _text(text, key, 1000, multiline=True)
        if content["rationale_basis"] == "explicit_user":
            index = content.get("rationale_ref_index")
            if type(index) is not int or not 0 <= index < len(feedback_refs) or content["rationale"] != feedback_refs[index]["quote"]:
                self.fail("evidence_mismatch", "Explicit rationale must be an exact referenced user statement")
        elif "rationale_ref_index" in content:
            self.fail("validation_error", "An inferred rationale cannot claim a user explanation")
        canonical(content)

    def verify_payload(self, payload):
        from .store import BrainStoreError
        checks = []
        for evidence in payload["evidence"]:
            check = {"source": evidence["source"], "source_id": evidence["source_id"], "matched": False}
            try:
                if evidence["source"] == "design_trace":
                    trace = self.trace_ref(evidence["ref"])
                    check.update(matched=True, record_sha256=trace["snapshot_sha256"], revision=trace["revision"])
                else:
                    row = self.quote_ref(evidence["ref"], source=evidence["source"])
                    check.update(matched=True, record_sha256=evidence["ref"]["text_sha256"], revision=evidence["ref"]["revision"])
                if evidence["source"] == "feedback":
                    if row["project_id"] not in payload["development_projects"]:
                        self.fail("evidence_mismatch", "Feedback is outside development evidence")
            except (BrainStoreError, TraceInputError, KeyError):
                check["reason"] = "source_missing_invalidated_or_changed"
            checks.append(check)
        return {"checks": checks, "evidence_verified": bool(checks) and all(c["matched"] for c in checks),
                "claim_truth_verified": False, "aesthetics_verified": False, "instruction_authorized": False,
                "human_review_verified": False, "meaning": "Exact registered references only; rationale and conditions remain host-reported."}

    def summary(self, row, *, context_project=None, in_context=False):
        payload = self.registry._payload(row["id"], row["version"])
        content = dict(payload["content"])
        if in_context and context_project not in payload.get("development_projects", []) and content["rationale_basis"] == "explicit_user":
            content.pop("rationale", None)
            content.pop("rationale_ref_index", None)
        evaluation = self.evaluation_status(row)
        return {"id": row["id"], "version": row["version"], "status": row["status"],
                "content_sha256": row["content_sha256"], "scope": json.loads(row["scope_json"]),
                "content": content, "evidence_current": self.registry._fresh(row),
                "evaluation_evidence_current": evaluation["current"],
                "evaluation_eligibility_reason": evaluation["reason"],
                "human_review_verified": False, "rationale_truth_verified": False,
                "automatic_activation": False, "content_role": "reviewed_conditional_approach" if row["status"] == "active" else "inactive_hypothesis"}

    def propose(self, project_id, task_type, content, trace_refs, feedback_refs, request_key,
                expected_revision, candidate_id=None, expected_version=None, scope_mode="project",
                scope_authorization_ref=None, evaluation_id=None):
        from .store import _identifier, _revision, _now, _id, _json
        task_type = _identifier(task_type, "task_type")
        project = self.store._project(project_id)
        if scope_mode == "brand" and self.store._personal_container_record(project["brand_id"]):
            self.fail("validation_error", "A personal workspace is not a client-wide learning scope; use exact-project or separately reviewed personal scope")
        self.content(content, feedback_refs)
        if not isinstance(trace_refs, list) or not 1 <= len(trace_refs) <= 12 or not isinstance(feedback_refs, list) or not 1 <= len(feedback_refs) <= 12:
            self.fail("validation_error", "A small batch needs 1-12 traces and 1-12 exact feedback quotes")
        traces = [self.trace_ref(ref) for ref in trace_refs]
        if len({t["id"] for t in traces}) != len(traces) or any(t["project_id"] != project_id for t in traces):
            self.fail("not_found", "Development traces must be unique and in this project")
        artifacts = {t["artifact_id"] for t in traces} | {i["id"] for t in traces for i in t["snapshot"]["inputs"]}
        for ref in feedback_refs:
            feedback = self.quote_ref(ref)
            if feedback["project_id"] != project_id or feedback["artifact_id"] not in artifacts:
                self.fail("not_found", "Feedback must address an actual development version")
        if scope_mode not in ("project", "brand", "personal"):
            self.fail("validation_error", "Unknown learning scope")
        scope = {"task_type": task_type}
        if scope_mode != "personal":
            scope["client"] = project["brand_id"]
        if scope_mode == "project":
            scope["project"] = project_id
            if scope_authorization_ref is not None:
                self.fail("validation_error", "Project hypotheses need no generality authority")
        elif scope_authorization_ref is None:
            self.fail("scope_review_required", "Broader scope needs a selected explicit owner statement; a client correction is insufficient")
        else:
            self.quote_ref(scope_authorization_ref, source="designer_note")
        plan = self.plan(evaluation_id) if evaluation_id else None
        payload_input = dict(project_id=project_id, task_type=task_type, content=content, trace_refs=trace_refs,
            feedback_refs=feedback_refs, candidate_id=candidate_id, expected_version=expected_version,
            scope_mode=scope_mode, scope_authorization_ref=scope_authorization_ref, evaluation_id=evaluation_id,
            expected_revision=_revision(expected_revision))
        key = self.key(request_key)
        cached, payload_hash = self.store._cached("propose_learning_candidate", key, payload_input)
        if cached:
            current = self.row(cached["id"])
            if not self.registry._fresh(current):
                self.fail("evidence_mismatch", "A retry cannot restore an invalidated candidate")
            if plan:
                self.plan_lineage(plan)
            return cached
        if plan:
            frozen = json.loads(plan["plan_json"] or "null")
            if plan["status"] != "planned" or plan["candidate_id"] or not frozen or frozen["development_trace_refs"] != trace_refs or frozen["task_type"] != task_type or frozen.get("scope_mode") != scope_mode or frozen.get("policy") != "scoped_replay_v2":
                self.fail("invalid_state", "Evaluation must be frozen before proposing this candidate")
        self.store._check_revision(project, expected_revision)
        if candidate_id:
            old = self.row(candidate_id)
            if old["version"] != _revision(expected_version) or json.loads(old["scope_json"]) != scope:
                self.fail("revision_conflict", "Candidate version or scope changed")
        else:
            # Same evidence and content, even under a new network key, is one hypothesis.
            candidate_identity = {k:v for k,v in payload_input.items() if k not in {"candidate_id", "expected_version", "expected_revision", "evaluation_id"}}
            if self.store._provenance_domain() != "unknown": candidate_identity["capture_domain"] = self.store._provenance_domain()
            candidate_id = "approach_" + digest(_json(candidate_identity))[:32]
        retained = self.db.execute("SELECT 1 FROM brain_rsi_items WHERE tenant_id=? AND id=?", (self.tenant,candidate_id)).fetchone()
        exposure = self.exposure(candidate_id) if retained else {"development_projects": [], "trace_refs": [], "recorded_history_only": True}
        binding_proof = None
        if plan:
            self.frozen_lineage(frozen)
            binding_proof = self.check_holdout(frozen, exposure)
        evidence = [{"source": "design_trace", "source_id": ref["id"], "quote": ref["snapshot_sha256"], "ref": ref} for ref in trace_refs]
        evidence += [{"source": "feedback", "source_id": ref["id"], "quote": ref["quote"], "ref": ref} for ref in feedback_refs]
        if scope_authorization_ref:
            evidence.append({"source": "designer_note", "source_id": scope_authorization_ref["id"], "quote": scope_authorization_ref["quote"], "ref": scope_authorization_ref})
        if plan:
            evidence += [{"source": "design_trace", "source_id": ref["id"], "quote": ref["snapshot_sha256"], "ref": ref} for ref in exposure["trace_refs"]]
        if retained:
            prior = self.registry._payload(candidate_id, self.row(candidate_id)["version"])
            evidence = list({canonical(e)[0]: e for e in prior["evidence"] + evidence}.values())
        candidate = {"id": candidate_id, "kind": "procedure", "claim": content["approach"], "scope": scope,
            "proposed_by": "host_model_inference", "content": content, "evidence": evidence,
            "development_projects": sorted(set(exposure["development_projects"]) | {project_id}), "scope_semantics_verified": False,
            "binding_exposure": exposure if plan else None,
            "binding_evaluation_id": evaluation_id,
            "binding_lineage_proof": binding_proof,
            "caveats": ["Conditional model hypothesis; exact sources do not prove inferred motives or approval."]}
        self.registry.put_candidate(candidate, "host_model_inference", "Version-bound revision batch")
        self.registry.verify(candidate_id)
        row = self.row(candidate_id)
        if plan:
            self.db.execute("UPDATE brain_rsi_plans SET candidate_id=?,candidate_version=?,revision=revision+1 WHERE tenant_id=? AND id=?",
                (candidate_id, row["version"], self.tenant, evaluation_id))
        result = self.summary(row)
        self.store._advance_project(project, "learning_candidate_proposed", {"id": candidate_id, "version": row["version"]})
        self.store._remember("propose_learning_candidate", key, payload_hash, result)
        return result

    def get(self, candidate_id, include_evidence=False):
        if type(include_evidence) is not bool:
            self.fail("validation_error", "include_evidence must be boolean")
        row = self.row(candidate_id)
        result = self.summary(row)
        if result["evidence_current"]:
            result["observed_production"] = production_outcomes(self.store, result, {})
        if include_evidence:
            result["evidence"] = self.registry._payload(candidate_id, row["version"])["evidence"]
            result["history"] = self.registry.history(candidate_id)
        return result

    def _context_rows(self, brand_id, project_id, task_type=None):
        """Exact existing scope, before evidence inspection or selector discovery."""
        requested = {"client": brand_id, "project": project_id, "task_type": task_type}
        for row in self.registry._execute("SELECT * FROM memory_items ORDER BY id"):
            scope = json.loads(row["scope_json"])
            if row["status"] == "rejected" or any(
                    requested.get(key) != value for key, value in scope.items()
                    if key != "task_type" or task_type is not None):
                continue
            if (type(brand_id) is str and brand_id.startswith("personal_")
                    and self.store._personal_container_record(brand_id)
                    and scope.get("client") == brand_id and "project" not in scope):
                continue  # Compatibility containers never establish cross-job scope.
            if self.store._provenance_visible("learning_candidate", row["id"]):
                yield row, scope

    def task_type_inventory(self, brand_id, project_id, offset=0):
        """Discover stored selectors, without selecting or approving a method."""
        from .store import _page
        limit, offset = _page(10, offset)
        inventory = {}
        for row, scope in self._context_rows(brand_id, project_id):
            task_type = scope.get("task_type")
            if not isinstance(task_type, str) or not task_type or not self.registry._fresh(row):
                continue
            item = inventory.setdefault(task_type, {"task_type": task_type,
                "recorded_status_counts": {"active": 0, "candidate": 0},
                "scope_counts": {"project": 0, "brand": 0, "personal": 0}})
            if row["status"] in item["recorded_status_counts"]:
                item["recorded_status_counts"][row["status"]] += 1
            scope_kind = "project" if "project" in scope else "brand" if "client" in scope else "personal"
            item["scope_counts"][scope_kind] += 1
        ordered = [inventory[key] for key in sorted(inventory)]
        page = ordered[offset:offset + limit]
        more = offset + len(page) < len(ordered)
        return {"mode": "task_type_inventory", "items": page,
                "coverage": {"total_task_types": len(ordered), "limit": limit, "offset": offset,
                             "more": more, "next_offset": offset + len(page) if more else None},
                "basis": "fresh_provenance_visible_records_in_confirmed_scope",
                "production_eligibility_evaluated": False, "semantic_fit_verified": False,
                "automatic_selection": False,
                "usage": "Stored labels and recorded status counts only. Assess the actual task, then query one exact task_type with learning_offset=0; its current evaluation/review gates still apply. Inventory pages use learning_offset while task_type is omitted."}

    def context(self, brand_id, project_id, task_type, query="", offset=0):
        if task_type is None or brand_id is None:
            result = {"active": [], "candidates": [], "coverage": {"task_type_required": task_type is None, "confirmed_brand_required": brand_id is None},
                    "selection_status": "not_evaluated_missing_selector",
                    "missing_selectors": [name for name, value in (("task_type", task_type), ("brand_id", brand_id)) if value is None]}
            if brand_id is not None:
                result["task_type_inventory"] = self.task_type_inventory(brand_id, project_id, offset)
            return result
        from .store import _identifier, _page, _query_terms, _search_normalized
        _, offset = _page(3, offset)
        _identifier(task_type, "task_type")
        active, inactive = [], []
        terms, truncated = _query_terms(query)
        for row, scope in self._context_rows(brand_id, project_id, task_type):
            fresh = self.registry._fresh(row)
            eligible = fresh and self.evaluation_current(row) and (self.registry._latest_applicable_gate(row) or {}).get("decision") == "eligible_for_review"
            payload = self.registry._payload(row["id"],row["version"])
            content = payload["content"]
            body = _search_normalized(" ".join([content["approach"],content["applies_when"]] + content["steps"]))
            matched = [t for t in terms if t in body] if fresh else []
            if fresh:
                item = self.summary(row, context_project=project_id, in_context=True)
            else:
                item = {"id": row["id"], "version": row["version"], "status": row["status"], "evidence_current": False, "content_role": "unavailable_evidence"}
            item["retrieval"] = {"lexical_matches": matched, "lexical_score": len(matched), "scope_specificity": len(scope), "semantic_fit_verified": False}
            # Project revisions are the transactional recording order. Wall-clock
            # ties or reversal and opaque IDs must not resurrect an older decision.
            recent = self.db.execute("SELECT r.value,t.id,t.revision,t.snapshot_sha256 FROM brain_design_traces t,json_each(t.snapshot_json,'$.learning_refs') r WHERE t.tenant_id=? AND t.project_id=? AND t.status='recorded' AND json_extract(r.value,'$.id')=? AND json_extract(r.value,'$.version')=? ORDER BY t.created_project_revision DESC,t.id DESC LIMIT 1", (self.tenant,project_id,row["id"],row["version"])).fetchone()
            if recent and fresh and self.store._provenance_visible("design_trace",recent[1]):
                from .store import BrainStoreError
                try:
                    self.trace_ref(dict(id=recent[1],revision=recent[2],snapshot_sha256=recent[3]))
                    item["last_reported_assessment"] = json.loads(recent[0])
                except BrainStoreError:
                    pass
            rank = (-len(matched),-len(scope),row["id"])
            if row["status"] == "active" and eligible:
                active.append((rank,item))
            else:
                if row["status"] == "active" or not fresh or not payload.get("development_projects"):
                    item["skip_reason"] = ("recorded_lineage_proof_required_replan_evaluation"
                        if item.get("evaluation_eligibility_reason") == "history_proof_required"
                        else "evidence_or_scope_history_gate_requires_current_validation")
                inactive.append((rank,item))
        active = [i for _,i in sorted(active, key=lambda pair: pair[0])]
        inactive = [i for _,i in sorted(inactive, key=lambda pair: pair[0])]
        page = inactive[offset:offset+3]
        more = offset+3 < max(len(active),len(inactive))
        active_page = active[offset:offset+3]
        windows = {}
        for item in active_page + page:
            if item["evidence_current"]:
                item["observed_production"] = production_outcomes(self.store, item, windows, brand=brand_id, project=project_id)
        return {"active": active_page, "candidates": [i for i in page if "skip_reason" not in i], "skipped": [i for i in page if "skip_reason" in i],
                # Queried means the existing scoped filters ran, not that any
                # approach is applicable or that learning is globally absent.
                "selection_status": "queried", "missing_selectors": [],
                "coverage": {"active_count": len(active), "candidate_count": len(inactive), "limit": 3, "offset": offset,
                             "more": more, "next_offset": offset+3 if more else None, "query_terms_truncated": truncated},
                "applicability": "Host must assess applies_when against the selected brief and current constraints; candidates are not production instructions.",
                "source_text_included": False, "semantic_matching_verified": False}

    def check_output_pair(self, baseline, candidate, result):
        if baseline["output"]["id"] == candidate["output"]["id"]:
            self.fail("evidence_mismatch", "Comparison needs two registered output versions")
        if (baseline["output"]["sha256"] == candidate["output"]["sha256"] and
                result["baseline"] != result["candidate"]):
            self.fail("evidence_mismatch", "Identical output hashes cannot support different reported scores or outcomes")

    def check_trial_configuration(self, observed, planned):
        config = {k: v for k, v in observed.items() if k != "observed_usage"}
        expected = {k: v for k, v in planned.items() if k != "observed_usage"}
        if config != expected or not all(config.get(k) for k in ("model_id", "tool_versions", "creation_skill_sha256", "format", "budget")):
            self.fail("comparison_confounded", "Known matching production configuration is required")
        usage = observed.get("observed_usage")
        if not usage or any(k not in usage or usage[k] > limit for k, limit in config["budget"].items()):
            self.fail("comparison_confounded", "Both arms need observed use within the frozen budget")

    def plan_lineage(self, plan):
        frozen = json.loads(plan["plan_json"] or "null")
        if not frozen or plan["status"] == "invalidated":
            self.fail("evidence_mismatch", "Evaluation plan evidence was erased")
        payload = self.registry._payload(plan["candidate_id"], plan["candidate_version"]) if plan["candidate_id"] else None
        self.frozen_lineage(frozen, payload, evaluation_id=plan["id"])

    @staticmethod
    def lineage_refs(proof):
        return [{k: r[k] for k in ("id", "revision", "snapshot_sha256")} for r in (proof or {}).get("traces", [])]

    def evaluation_lineage(self, plan, inputs):
        """Own outputs are expected; extra development ancestry is not."""
        frozen = json.loads(plan["plan_json"])
        payload = self.registry._payload(plan["candidate_id"], plan["candidate_version"])
        exposed = frozen["development_trace_refs"] + frozen["exposure"]["trace_refs"]
        exposed += [c["input_trace_ref"] for c in frozen["cases"] if c["split"] == "seen"]
        if payload.get("binding_evaluation_id") == plan["id"]:
            exposed += (payload.get("binding_exposure") or {}).get("trace_refs", [])
        lineage = RecordedLineage(self, plan["id"], include_arm_ancestry=True)
        hashes, ids = set(), set()
        projects = set(frozen["exposure"]["development_projects"])
        if payload.get("binding_evaluation_id") == plan["id"]:
            projects.update((payload.get("binding_exposure") or {}).get("development_projects", []))
        for ref in exposed:
            closure = lineage.closure(ref)
            hashes.update(closure["hashes"]); ids.update(closure["trace_ids"])
            projects.update(closure["projects"])
        cases = {c["id"]: c for c in frozen["cases"]}
        units = {}
        for result in inputs["bound_results"]:
            case = cases[result["id"]]
            if case["split"] == "scope_guard":
                continue
            unit = {"hashes": set(), "trace_ids": set(), "projects": set()}
            for ref in [case["input_trace_ref"], result["baseline_trace_ref"], result["candidate_trace_ref"]]:
                closure = lineage.closure(ref)
                for key in unit:
                    unit[key].update(closure[key])
            if case["split"] == "seen":
                hashes.update(unit["hashes"]); ids.update(unit["trace_ids"])
                projects.update(unit["projects"])
            else:
                units[case["id"]] = unit
        brands = {self.store._project(p)["brand_id"] for p in projects}
        for case_id, closure in units.items():
            other_hashes, other_ids = set(hashes), set(ids)
            for other_id, other in units.items():
                if other_id != case_id:
                    other_hashes.update(other["hashes"]); other_ids.update(other["trace_ids"])
            if closure["hashes"] & other_hashes or closure["trace_ids"] & other_ids:
                self.fail("evaluation_leakage", "Held-out production arms add recorded development, prior exposure or another held-out unit's ancestry")
            if frozen["scope_mode"] != "project":
                arm_brands = {self.store._project(p)["brand_id"] for p in closure["projects"]}
                if closure["projects"] & projects or (frozen["scope_mode"] == "personal" and arm_brands & brands):
                    self.fail("evaluation_leakage", "Held-out production arms add recorded development or prior project/brand exposure")
        return lineage.proof()

    def evaluation_refs(self, inputs, *, require_lineage=True):
        """Recheck frozen inputs as well as produced arms; quotes alone are insufficient."""
        plan = self.plan(inputs["evaluation_id"])
        frozen = json.loads(plan["plan_json"] or "null")
        if not frozen or plan["status"] == "invalidated":
            self.fail("evidence_mismatch", "Evaluation plan evidence was erased")
        if require_lineage and frozen.get("policy") != "scoped_replay_v2":
            self.fail("history_proof_required", "Legacy evaluation lacks scope/history proof; retained data is preserved but cannot activate production")
        if require_lineage:
            self.evaluation_attempts(plan)
        refs = frozen["development_trace_refs"] + [c["input_trace_ref"] for c in frozen["cases"]] + frozen["exposure"]["trace_refs"]
        payload = self.registry._payload(plan["candidate_id"],plan["candidate_version"])
        refs += (payload.get("binding_exposure") or {}).get("trace_refs", [])
        for proof in (frozen.get("lineage_proof"), payload.get("binding_lineage_proof"), inputs.get("result_lineage_proof")):
            refs += self.lineage_refs(proof)
        self.quote_ref(inputs["review_ref"], source="designer_note")
        for case in inputs["bound_results"]:
            self.quote_ref(case["assessment_ref"])
            refs.extend([case["baseline_trace_ref"],case["candidate_trace_ref"]])
        for ref in refs:
            self.trace_ref(ref)
        if require_lineage:
            self.plan_lineage(plan)
            if (inputs.get("result_lineage_policy") != LINEAGE_POLICY or
                    self.evaluation_lineage(plan, inputs) != inputs.get("result_lineage_proof")):
                self.fail("history_proof_required", "Produced-arm lineage lacks current frozen proof; run a new evaluation")
        return refs

    def check_evaluation_output_pairs(self, inputs):
        # Eligibility is separate from reference validity: obsolete assessment
        # rules suppress a retained gate, but do not authorize source erasure.
        for case in inputs["bound_results"]:
            self.check_output_pair(self.trace_ref(case["baseline_trace_ref"])["snapshot"],
                                   self.trace_ref(case["candidate_trace_ref"])["snapshot"], case)

    def evaluation_attempts(self, plan):
        """One production per frozen slot; later linear reviews are not retries.

        Own experiment arms are expected lineage, but must not become an
        unbounded pool from which the caller selects only favorable outcomes.
        Provenance edges locate invalidated arms until the explicit erasure hook
        invalidates their plan before those edges are scrubbed.
        This is an eligibility check, never authority to erase retained data.
        """
        frozen = json.loads(plan["plan_json"] or "null")
        if not frozen:
            self.fail("history_proof_required", "Evaluation attempt history is unavailable")
        cases = {case["id"]: case for case in frozen["cases"]}
        rows = self.db.execute(
            "SELECT t.* FROM brain_design_traces t WHERE t.tenant_id=? AND ("
            "json_extract(t.snapshot_json,'$.evaluation_ref.id')=? OR EXISTS ("
            "SELECT 1 FROM brain_provenance_edges e WHERE e.tenant_id=t.tenant_id "
            "AND e.kind='design_trace' AND e.object_id=t.id "
            "AND e.parent_kind='evaluation_plan' AND e.parent_id=?)) LIMIT ?",
            (self.tenant, plan["id"], plan["id"], MAX_LINEAGE_TRACES + 1)).fetchall()
        if len(rows) > MAX_LINEAGE_TRACES:
            self.fail("history_proof_required", "Evaluation attempt history exceeds its proof budget")
        slots = {}
        for row in rows:
            if row["status"] != "recorded" or not row["snapshot_json"]:
                self.fail("history_proof_required", "An evaluation attempt was invalidated; preserve the plan and use untouched evidence")
            snapshot = json.loads(row["snapshot_json"])
            slot = snapshot.get("evaluation_ref") or {}
            case = cases.get(slot.get("case_id"))
            if (slot.get("id") != plan["id"] or slot.get("arm") not in ("baseline", "candidate")
                    or not case or row["project_id"] != case["project_id"]):
                self.fail("history_proof_required", "Evaluation attempt binding is incomplete")
            slots.setdefault((slot["case_id"], slot["arm"]), []).append(row)
        lineage = RecordedLineage(self, plan["id"])
        for rows in slots.values():
            if len({row["artifact_id"] for row in rows}) != 1:
                self.fail("evaluation_leakage", "Multiple production attempts for one frozen evaluation slot cannot establish held-out benefit")
            if len(rows) > 1:
                # Existing review-chain validation requires one exact immutable
                # production and a linear supersession chain. A changed output,
                # configuration, input, or branching review is not a new trial.
                lineage.review_chain(rows)
        return slots

    def evaluation_status(self, row):
        from .store import BrainStoreError
        run = self.db.execute("SELECT input_json FROM brain_rsi_replay_runs WHERE tenant_id=? AND id=? AND version=? ORDER BY run_id DESC LIMIT 1",
            (self.tenant,row["id"],row["version"])).fetchone()
        if not run:
            return {"current": False, "reason": "evaluation_required"}
        try:
            inputs = json.loads(run[0])
            self.evaluation_refs(inputs)
            self.check_evaluation_output_pairs(inputs)
            gate = self.registry._latest_applicable_gate(row) or {}
            if gate.get("latest_evidence_mismatch"):
                return {"current": False, "reason": "latest_evidence_mismatch"}
            if not gate.get("held_out_improved_cases"):
                return {"current": False, "reason": "held_out_benefit_required"}
            if gate["decision"] != "eligible_for_review":
                return {"current": False, "reason": "replay_gate_blocked"}
            return {"current": True, "reason": None}
        except (BrainStoreError,ValueError,KeyError) as exc:
            return {"current": False, "reason": getattr(exc, "code", "evidence_mismatch")}

    def evaluation_current(self, row):
        return self.evaluation_status(row)["current"]

    def plan_evaluation(self, project_id, task_type, development_trace_refs, cases, baseline_configuration,
                        request_key, expected_revision, candidate_id=None, candidate_version=None, scope_mode="project", draft_targets=None):
        from .store import _id, _now, _revision
        project = self.store._project(project_id)
        if scope_mode == "brand" and self.store._personal_container_record(project["brand_id"]):
            self.fail("validation_error", "A personal workspace is not a client-wide learning scope; use exact-project or separately reviewed personal scope")
        if not isinstance(development_trace_refs, list) or not 1 <= len(development_trace_refs) <= 12:
            self.fail("validation_error", "Evaluation needs bounded development traces")
        traces = [self.trace_ref(ref) for ref in development_trace_refs]
        if any(t["project_id"] != project_id for t in traces):
            self.fail("not_found", "Development evidence is outside this project")
        configuration(baseline_configuration)
        if not isinstance(cases, list) or not 6 <= len(cases) <= 20:
            self.fail("validation_error", "Freeze 6-20 comparison cases before production")
        if scope_mode not in ("project", "brand", "personal"):
            self.fail("validation_error", "Unknown evaluation production scope")
        arguments = dict(project_id=project_id,task_type=task_type,development_trace_refs=development_trace_refs,cases=cases,baseline_configuration=baseline_configuration,candidate_id=candidate_id,candidate_version=candidate_version,scope_mode=scope_mode,expected_revision=expected_revision)
        if draft_targets is not None:
            arguments["draft_targets"] = draft_targets
        key = self.key(request_key)
        cached, payload_hash = self.store._cached("plan_learning_evaluation", key, arguments)
        if cached:
            if self.plan(cached["id"])["status"] == "invalidated": self.fail("evidence_mismatch", "Evaluation was invalidated")
            self.plan_lineage(self.plan(cached["id"]))
            return cached
        ids, inputs, seen, held, held_briefs, held_brands = set(), set(), set(), set(), set(), set()
        guards = 0
        for case in cases:
            fields = {"id", "project_id", "split", "input_trace_ref", "reason"}
            exact_object(case, fields | {"reference_pool", "reference_discovery"}, fields)
            if "reference_discovery" in case:
                if "reference_pool" in case or case["split"] == "scope_guard":
                    self.fail("validation_error", "Independent discovery uses its own in-scope study cases")
                discovery_policy(case["reference_discovery"], baseline_configuration.get("budget"))
            if case["id"] in ids or case["split"] not in (("seen", "held_out", "scope_guard") if scope_mode == "project" else ("seen", "held_out")) or not isinstance(case["reason"], str) or not 1 <= len(case["reason"]) <= 1000:
                self.fail("validation_error", "Cases need unique identities, split and a bounded reason")
            ids.add(case["id"])
            from .store import _identifier
            _identifier(case["id"], "case_id")
            input_trace = self.trace_ref(case["input_trace_ref"])
            input_sha = input_trace["snapshot"]["output"]["sha256"]
            if input_sha in inputs:
                self.fail("evaluation_leakage", "Repeated input versions are not independent evaluation cases")
            inputs.add(input_sha)
            if input_trace["project_id"] != case["project_id"]:
                self.fail("not_found", "Case input belongs to another project")
            if "reference_pool" in case:
                if case["split"] == "scope_guard":
                    self.fail("validation_error", "Out-of-scope guards cannot run the reference-selection method")
                reference_catalog(case["reference_pool"], input_trace["snapshot"], baseline_configuration.get("budget"))
            case_project = self.store._project(case["project_id"])
            if scope_mode == "brand" and case_project["brand_id"] != project["brand_id"]:
                self.fail("not_found", "Brand comparison is outside production scope")
            if scope_mode == "project" and ((case["split"] == "scope_guard") == (case["project_id"] == project_id)):
                self.fail("evaluation_leakage", "Project cases must remain local; guards must be outside production scope")
            if case["split"] == "scope_guard": guards += 1
            elif case["split"] == "seen": seen.add(case["project_id"])
            else:
                held.add(case["project_id"]); held_brands.add(case_project["brand_id"])
                held_briefs.add(input_trace["snapshot"]["brief"]["text_sha256"])
        study_modes = {next((field for field in ("reference_pool", "reference_discovery") if field in case), None)
                       for case in cases if case["split"] != "scope_guard"}
        if len(study_modes) > 1:
            self.fail("validation_error", "Use one study mode for all in-scope cases")
        if scope_mode == "project" and (len(held_briefs) < 2 or guards < 2):
            self.fail("evaluation_leakage", "Project review needs two untouched brief/input units and two non-application guards")
        if scope_mode != "project" and (seen & held or project_id in held or len(held) < 2):
            self.fail("evaluation_leakage", "Two entire held-out projects, disjoint from development/seen cases, are required")
        if (candidate_id is None) != (candidate_version is None):
            self.fail("validation_error", "Follow-up needs both candidate identity and version")
        if candidate_id:
            row = self.row(candidate_id)
            if row["version"] != _revision(candidate_version) or not self.registry._fresh(row):
                self.fail("revision_conflict", "Follow-up evaluation requires the exact current candidate version")
            scope = json.loads(row["scope_json"])
            expected_scope = {"task_type": task_type}
            if scope_mode != "personal": expected_scope["client"] = project["brand_id"]
            if scope_mode == "project": expected_scope["project"] = project_id
            if scope != expected_scope: self.fail("not_found", "Evaluation cannot expand the candidate production scope")
        exposure = self.exposure(candidate_id) if candidate_id else {"development_projects": [], "trace_refs": [], "recorded_history_only": True}
        plan = {"project_id": project_id, "brand_id": project["brand_id"], "task_type": task_type,
                "development_trace_refs": development_trace_refs, "cases": cases,
                "baseline_configuration": baseline_configuration, "policy": "scoped_replay_v2", "scope_mode": scope_mode, "exposure": exposure}
        plan["draft_targets"] = draft_transfer_targets(draft_targets, broad=scope_mode != "project",
            reference=bool(study_modes - {None}))
        unit_count = len(held_briefs) if scope_mode == "project" else len(held_brands) if scope_mode == "personal" else len(held)
        if max(plan["draft_targets"]["minimum_acceptable_units"], plan["draft_targets"]["minimum_improved_units"]) > unit_count:
            self.fail("validation_error", "The frozen case set cannot meet the independent draft transfer targets")
        plan["lineage_policy"] = LINEAGE_POLICY
        plan["lineage_proof"] = self.check_holdout(plan, exposure)
        if scope_mode == "personal" and len(held_brands) < 2:
            self.fail("evaluation_leakage", "Personal transfer requires two independent held-out brands")
        try:
            encoded, sha = canonical(plan)
        except TraceInputError as exc:
            if "exceeds 32 KiB" in str(exc):
                self.fail("history_proof_required", "Frozen plan and lineage exceed the proof size budget; use a smaller evidence-complete plan")
            raise
        self.store._check_revision(project, expected_revision)
        plan_id = _id("evaluation")
        self.db.execute("INSERT INTO brain_rsi_plans VALUES(?,?,?,?,?,?,?,'planned',1,NULL,?)",
            (self.tenant, plan_id, project_id, encoded, sha, candidate_id, candidate_version, _now()))
        result = {"id": plan_id, "revision": 1, "plan_sha256": sha, "status": "planned", "production_invoked": False}
        self.store._advance_project(project, "learning_evaluation_planned", {"id": plan_id, "plan_sha256": sha})
        self.store._remember("plan_learning_evaluation", key, payload_hash, result)
        return result

    def validate_trace_use(self, project_id, refs, evaluation_ref, snapshot, task_type):
        project = self.store._project(project_id)
        if not isinstance(refs, list) or len(refs) > 6:
            self.fail("validation_error", "At most six learning assessments may be traced")
        plan = None
        if evaluation_ref:
            exact_object(evaluation_ref, {"id", "case_id", "arm"}, {"id", "case_id", "arm"})
            plan = self.plan(evaluation_ref["id"])
            frozen = json.loads(plan["plan_json"] or "null")
            if plan["status"] != "planned" or not frozen or evaluation_ref["arm"] not in ("baseline", "candidate"):
                self.fail("invalid_state", "Evaluation production slot is not available")
            self.plan_lineage(plan)
            if frozen["task_type"] != task_type:
                self.fail("not_found", "Evaluation task type differs from the production trace")
            case = next((c for c in frozen["cases"] if c["id"] == evaluation_ref["case_id"]), None)
            if not case or case["project_id"] != project_id:
                self.fail("not_found", "Evaluation case is outside this project")
            previous = self.evaluation_attempts(plan).get((case["id"], evaluation_ref["arm"]), [])
            if previous and previous[0]["artifact_id"] != snapshot["output"]["id"]:
                self.fail("evaluation_leakage", "A frozen evaluation slot already has its production output; retries must reuse the original request")
            input_trace = self.trace_ref(case["input_trace_ref"])
            if snapshot["brief"]["text_sha256"] != input_trace["snapshot"]["brief"]["text_sha256"]:
                self.fail("comparison_confounded", "Production brief differs from the frozen input brief")
            if input_trace["artifact_id"] not in {i["id"] for i in snapshot["inputs"]}:
                self.fail("evidence_mismatch", "Both evaluation arms must use the frozen input artifact")
            if "reference_pool" in case:
                self.check_trial_configuration(snapshot["configuration"], frozen["baseline_configuration"])
                selected_reference(case["reference_pool"], input_trace["snapshot"], snapshot)
            elif "reference_discovery" in case:
                self.check_trial_configuration(snapshot["configuration"], frozen["baseline_configuration"])
                discovered_reference(input_trace["snapshot"], snapshot)
            guard = case["split"] == "scope_guard"
            candidate_uses = [r for r in refs if r.get("decision") == ("skipped" if guard else "applied")]
            if evaluation_ref["arm"] == "candidate" and (len(candidate_uses) != 1 or candidate_uses[0]["id"] != plan["candidate_id"] or candidate_uses[0]["version"] != plan["candidate_version"]):
                self.fail("evidence_mismatch", "Candidate arm must cite the planned exact candidate")
            if evaluation_ref["arm"] == "baseline" and refs:
                self.fail("evidence_mismatch", "Baseline cannot apply the candidate")
            if guard and any(r.get("decision") == "applied" for r in refs):
                self.fail("evidence_mismatch", "Scope guard must not apply any learning method")
        for ref in refs:
            exact_object(ref, {"id", "version", "content_sha256", "decision", "reason"}, {"id", "version", "content_sha256", "decision", "reason"})
            row = self.row(ref["id"])
            if ref.get("decision") == "applied":
                self.store._provenance_require("learning_version" if evaluation_ref else "learning_candidate", ref["id"], ref["version"] if evaluation_ref else None, allow_qa=True)
            if row["version"] != ref["version"] or row["content_sha256"] != ref["content_sha256"] or not self.registry._fresh(row):
                self.fail("evidence_mismatch", "Learning candidate version/hash is stale")
            scope = json.loads(row["scope_json"])
            if ref.get("decision") == "applied" and "project" not in scope and self.store._personal_container_record(scope.get("client")):
                self.fail("validation_error", "Personal-container-wide learning cannot be applied across jobs")
            if scope["task_type"] != task_type:
                self.fail("not_found", "Learning approach has a different task type")
            guard_skip = bool(plan and case["split"] == "scope_guard" and evaluation_ref["arm"] == "candidate" and ref["id"] == plan["candidate_id"] and ref["decision"] == "skipped")
            if not guard_skip and (scope.get("client", project["brand_id"]) != project["brand_id"] or scope.get("project", project_id) != project_id):
                self.fail("not_found", "Learning candidate is outside the production scope")
            if ref["decision"] not in ("applied", "skipped", "conflicted") or not isinstance(ref["reason"], str) or not 1 <= len(ref["reason"]) <= 1000:
                self.fail("validation_error", "Record the host's bounded applicability decision and reason")
            if ref["decision"] == "applied" and (not plan or evaluation_ref["arm"] != "candidate"):
                if row["status"] != "active" or not self.evaluation_current(row) or (self.registry._latest_applicable_gate(row) or {}).get("decision") != "eligible_for_review":
                    self.fail("invalid_state", "Unreviewed hypotheses are only applied in their frozen evaluation slot")

    def inspect_discovery(self, project_id, inspected, note, domains):
        for ident in inspected:
            item = self.store._get("brain_artifacts", "artifact", ident)
            if item["project_id"] != project_id:
                self.fail("not_found", "Inspected reference belongs to another project")
        source = self.store._get("brain_project_sources", "project_source", note["id"])
        if source["project_id"] != project_id or source["status"] != "active":
            self.fail("not_found", "Selected discovery source is no longer present in this project")
        validate_discovery_url(source["reference_uri"], domains)

    def evaluate(self, evaluation_id, case_results, human_review, review_ref, coverage_complete, request_key, expected_revision):
        plan = self.plan(evaluation_id)
        key = self.key(request_key)
        request = dict(evaluation_id=evaluation_id, case_results=case_results, human_review=human_review,
            review_ref=review_ref, coverage_complete=coverage_complete, expected_revision=expected_revision)
        cached, payload_hash = self.store._cached("evaluate_learning_candidate", key, request)
        if cached:
            if plan["status"] == "invalidated":
                self.fail("evidence_mismatch", "Evaluation evidence was erased")
            self.plan_lineage(plan)
            run = self.db.execute("SELECT input_json FROM brain_rsi_replay_runs WHERE tenant_id=? AND run_id=?", (self.tenant, plan["run_id"])).fetchone()
            if not run:
                self.fail("history_proof_required", "Evaluation receipt lacks retained proof")
            self.evaluation_refs(json.loads(run[0]))
            return cached
        self.store._check_revision(plan, expected_revision)
        frozen = json.loads(plan["plan_json"] or "null")
        if not frozen or plan["status"] != "planned" or not plan["candidate_id"]:
            self.fail("invalid_state", "Evaluation has no live bound candidate/plan")
        row = self.row(plan["candidate_id"])
        if row["version"] != plan["candidate_version"]:
            self.fail("revision_conflict", "Evaluation targets an older candidate version")
        self.quote_ref(review_ref, source="designer_note")
        exact_object(human_review, {"approved", "reviewer", "reason"}, {"approved", "reviewer", "reason"})
        if human_review["reason"] != review_ref["quote"]:
            self.fail("evidence_mismatch", "Review reason must cite the actual selected owner statement")
        if not isinstance(case_results, list) or len(case_results) != len(frozen["cases"]):
            self.fail("validation_error", "Every frozen case needs one paired result")
        cases, used, trace_ids = [], set(), set()
        orders = presentation_orders(evaluation_id, frozen["cases"])
        for result in case_results:
            fields = {"id", "baseline_trace_ref", "candidate_trace_ref", "assessment_ref", "baseline", "candidate"}
            exact_object(result, fields | {"reference_comparison"}, fields)
            case = next((c for c in frozen["cases"] if c["id"] == result["id"]), None)
            if not case or result["id"] in used:
                self.fail("validation_error", "Results must match unique frozen cases")
            used.add(result["id"])
            for score in (result["baseline"], result["candidate"]):
                exact_object(score, {"score", "success"}, {"score", "success"})
            arms = [self.trace_ref(result[k]) for k in ("baseline_trace_ref", "candidate_trace_ref")]
            for arm, trace in zip(("baseline", "candidate"), arms):
                if trace["id"] in trace_ids or trace["project_id"] != case["project_id"] or trace["snapshot"].get("evaluation_ref") != {"id": evaluation_id, "case_id": case["id"], "arm": arm}:
                    self.fail("evidence_mismatch", "Result does not cite unique production traces for its frozen slot")
                trace_ids.add(trace["id"])
            baseline, candidate = [t["snapshot"] for t in arms]
            self.check_output_pair(baseline, candidate, result)
            assessment = self.quote_ref(result["assessment_ref"])
            if assessment["project_id"] != case["project_id"] or assessment["artifact_id"] != arms[1]["artifact_id"]:
                self.fail("not_found", "Assessment must address this case's candidate output")
            frozen_input = self.trace_ref(case["input_trace_ref"])["snapshot"]
            research = None
            if "reference_pool" in case or "reference_discovery" in case:
                research = study_outcome(case.get("reference_pool"), frozen_input, baseline, candidate,
                    result.get("reference_comparison"), orders[case["id"]], result["assessment_ref"]["quote"],
                    discovery=case.get("reference_discovery"),
                    inspect_discovery=lambda inspected, note, domains: self.inspect_discovery(
                        case["project_id"], inspected, note, domains))
            elif "reference_comparison" in result:
                self.fail("comparison_confounded", "Reference research must be frozen before producing either arm")
            elif any(baseline[k] != candidate[k] for k in ("brief", "inputs", "sources", "memories")):
                self.fail("comparison_confounded", "Comparison arms differ in brief, assets or memory inputs")
            for snap in (baseline, candidate):
                self.check_trial_configuration(snap["configuration"], frozen["baseline_configuration"])
            cases.append({"id": case["id"], "project_id": case["project_id"], "split": case["split"],
                          "brand_id": self.store._project(case["project_id"])["brand_id"],
                          "input_sha256": frozen_input["output"]["sha256"],
                          "brief_sha256": frozen_input["brief"]["text_sha256"],
                          "baseline": result["baseline"], "candidate": result["candidate"]})
            if research is not None:
                cases[-1]["reference_research"] = research
        payload = {"candidate_id": row["id"], "candidate_version": row["version"], "human_review": human_review,
                   "coverage": {"complete": coverage_complete, "minimum_cases": 6, "minimum_held_out_projects": 2}, "cases": cases,
                   "evaluation_id": evaluation_id, "plan_sha256": plan["plan_sha256"], "bound_results": case_results,
                   "review_ref": review_ref, "human_review_verified": False, "scores_verified": False, "policy": frozen.get("policy")}
        if frozen.get("policy") != "scoped_replay_v2": self.fail("history_proof_required", "Legacy plan lacks scope/history proof")
        payload["result_lineage_policy"] = LINEAGE_POLICY
        if "draft_targets" in frozen:
            payload["draft_targets"] = frozen["draft_targets"]
        payload["result_lineage_proof"] = self.evaluation_lineage(plan, payload)
        self.evaluation_refs(payload)
        gate = self.registry.run_replay(payload)
        result = {**gate, "human_review_verified": False, "scores_verified": False,
                  "production_invoked_by_server": False, "evaluation_id": evaluation_id,
                  "current_state_requires_candidate_read": True}
        self.db.execute("UPDATE brain_rsi_plans SET status=?,run_id=?,revision=revision+1 WHERE tenant_id=? AND id=?",
            ("eligible_for_review" if gate["decision"] == "eligible_for_review" else "blocked", gate["run_id"], self.tenant, evaluation_id))
        self.store._remember("evaluate_learning_candidate", key, payload_hash, result)
        return result

    def review(self, candidate_id, expected_version, decision, reviewer, decision_ref, request_key):
        row = self.row(candidate_id)
        scope=json.loads(row["scope_json"])
        if decision == "activate" and "project" not in scope and self.store._personal_container_record(scope.get("client")):
            self.fail("validation_error", "A personal compatibility container cannot become an active client-wide learning scope")
        self.quote_ref(decision_ref, source="designer_note")
        if decision not in ("activate", "reject", "suspend"):
            self.fail("validation_error", "Review must activate, reject or suspend")
        payload = dict(candidate_id=candidate_id, expected_version=expected_version, decision=decision, reviewer=reviewer, decision_ref=decision_ref)
        key = self.key(request_key)
        cached, payload_hash = self.store._cached("review_learning_candidate", key, payload)
        if cached:
            return cached  # receipt only: never reactivate after a later negative result
        self.store._provenance_preflight("review_learning_candidate", locals(), self.store._capture_state or self.store._provenance_context("review_learning_candidate"))
        if row["version"] != expected_version or type(expected_version) is not int:
            self.fail("revision_conflict", "Review requires the current candidate version")
        if decision == "activate" and not self.evaluation_current(row):
            self.fail("evidence_mismatch", "Activation requires current frozen inputs, outputs and assessment sources")
        if decision == "suspend":
            from .store import _text, _now
            _text(reviewer, "reviewer", 200)
            self.db.execute("UPDATE brain_rsi_items SET status='candidate',updated_at=? WHERE tenant_id=? AND id=?", (_now(), self.tenant, candidate_id))
            self.registry._history(candidate_id, expected_version, "suspended", reviewer, decision_ref["quote"], {"decision_ref": decision_ref, "human_review_verified": False})
        else:
            self.registry.review(candidate_id, "active" if decision == "activate" else "rejected", reviewer, decision_ref["quote"])
            self.registry._history(candidate_id, expected_version, "owner_decision_reference", reviewer, "Exact reported owner decision",
                {"decision_ref": decision_ref, "human_review_verified": False, "decision_source": "explicit_api_call"})
        result = self.summary(self.row(candidate_id))
        result.update(decision_source="explicit_api_call", current_state_requires_read=True)
        self.store._remember("review_learning_candidate", key, payload_hash, result)
        return result

    def rollback(self, candidate_id, restore_version, expected_version, reviewer, decision_ref, request_key):
        row = self.row(candidate_id)
        self.quote_ref(decision_ref, source="designer_note")
        payload = dict(candidate_id=candidate_id, restore_version=restore_version, expected_version=expected_version, reviewer=reviewer, decision_ref=decision_ref)
        key = self.key(request_key)
        cached, payload_hash = self.store._cached("rollback_learning_candidate", key, payload)
        if cached:
            return cached
        self.store._provenance_preflight("rollback_learning_candidate", locals(), self.store._capture_state or self.store._provenance_context("rollback_learning_candidate"))
        if row["version"] != expected_version or type(restore_version) is not int or not 1 <= restore_version < expected_version:
            self.fail("revision_conflict", "Rollback needs the current version and an earlier retained version")
        prior = self.registry._payload(candidate_id, restore_version)
        if not self.verify_payload(prior)["evidence_verified"]:
            self.fail("evidence_mismatch", "Rollback cannot resurrect deleted/changed evidence")
        receipt = self.registry.rollback(candidate_id, restore_version, reviewer, decision_ref["quote"])
        self.registry.verify(candidate_id)
        result = {**self.summary(self.row(candidate_id)), **receipt, "human_review_verified": False}
        self.store._remember("rollback_learning_candidate", key, payload_hash, result)
        return result

    def erase_invalidated(self):
        """Called inside explicit source/note erasure, never on ordinary reads.

        Scrub all versions/history/results/cache carrying derived text for any
        invalidated dependency, retaining only content-free invalidated plans.
        """
        from .store import _json, _now
        invalid_ids = set()
        for row in self.registry._execute("SELECT * FROM memory_items ORDER BY id").fetchall():
            versions = self.db.execute("SELECT payload_json FROM brain_rsi_versions WHERE tenant_id=? AND id=?", (self.tenant,row["id"])).fetchall()
            invalid = any(not self.verify_payload(json.loads(v[0]))["evidence_verified"] for v in versions)
            for version in versions:
                try:
                    for ref in self.lineage_refs(json.loads(version[0]).get("binding_lineage_proof")):
                        self.trace_ref(ref)
                except (ValueError, KeyError):
                    invalid = True
            for review in self.db.execute("SELECT detail_json FROM brain_rsi_reviews WHERE tenant_id=? AND id=?", (self.tenant,row["id"])):
                ref = json.loads(review[0]).get("decision_ref")
                if ref:
                    try:
                        self.quote_ref(ref, source="designer_note")
                    except ValueError:
                        invalid = True
            for run in self.db.execute("SELECT input_json FROM brain_rsi_replay_runs WHERE tenant_id=? AND id=?", (self.tenant,row["id"])):
                inputs = json.loads(run[0])
                try:
                    self.evaluation_refs(inputs, require_lineage=False)
                except (ValueError, KeyError):
                    invalid = True
            if invalid:
                invalid_ids.add(row["id"])
                for table in ("reviews", "replay_runs", "versions"):
                    self.db.execute(f"DELETE FROM brain_rsi_{table} WHERE tenant_id=? AND id=?", (self.tenant,row["id"]))
                self.db.execute("UPDATE brain_rsi_plans SET plan_json=NULL,plan_sha256=NULL,status='invalidated',revision=revision+1 WHERE tenant_id=? AND candidate_id=?", (self.tenant,row["id"]))
                self.db.execute("UPDATE brain_rsi_plans SET candidate_id=NULL WHERE tenant_id=? AND candidate_id=?", (self.tenant,row["id"]))
                self.db.execute("DELETE FROM brain_rsi_items WHERE tenant_id=? AND id=?", (self.tenant,row["id"]))
        for plan in self.db.execute("SELECT * FROM brain_rsi_plans WHERE tenant_id=? AND plan_json IS NOT NULL", (self.tenant,)).fetchall():
            frozen = json.loads(plan["plan_json"])
            refs = frozen["development_trace_refs"] + [c["input_trace_ref"] for c in frozen["cases"]] + frozen.get("exposure", {}).get("trace_refs", [])
            refs += self.lineage_refs(frozen.get("lineage_proof"))
            try:
                # Source erasure scrubs provenance edges after this hook. Do not
                # let that authorized scrub turn an erased produced attempt into
                # a seemingly unused slot. This checks actual erased evidence,
                # never a new eligibility rule as authority to erase history.
                erased_attempt = self.db.execute(
                    "SELECT 1 FROM brain_provenance_edges e JOIN brain_design_traces t "
                    "ON t.tenant_id=e.tenant_id AND t.id=e.object_id "
                    "WHERE e.tenant_id=? AND e.kind='design_trace' "
                    "AND e.parent_kind='evaluation_plan' AND e.parent_id=? "
                    "AND (t.status<>'recorded' OR t.snapshot_json IS NULL) LIMIT 1",
                    (self.tenant, plan["id"])).fetchone()
                if erased_attempt:
                    raise ValueError("Evaluation production evidence was erased")
                for ref in refs:
                    self.trace_ref(ref)
            except (ValueError, KeyError):
                self.db.execute("UPDATE brain_rsi_plans SET plan_json=NULL,plan_sha256=NULL,status='invalidated',revision=revision+1 WHERE tenant_id=? AND id=?", (self.tenant,plan["id"]))
        # All adapter caches are derived receipts; erase them together to avoid
        # hidden quoted text and prevent replay resurrection after deletion.
        self.db.execute("DELETE FROM brain_idempotency WHERE tenant_id=? AND operation IN ('propose_learning_candidate','plan_learning_evaluation','evaluate_learning_candidate','review_learning_candidate','rollback_learning_candidate')", (self.tenant,))

    def dependency_ids(self, refs):
        sources, notes = set(), set()
        def trace_dependencies(trace_id):
            sources.update(r[0] for r in self.db.execute("SELECT source_id FROM brain_trace_source_refs WHERE tenant_id=? AND trace_id=?", (self.tenant,trace_id)))
            notes.update(r[0] for r in self.db.execute("SELECT note_id FROM brain_trace_designer_note_refs WHERE tenant_id=? AND trace_id=?", (self.tenant,trace_id)))
        for ref in refs:
            payload = self.registry._payload(ref["id"], ref["version"])
            for evidence in payload["evidence"]:
                if evidence["source"] == "design_trace":
                    trace_dependencies(evidence["source_id"])
                elif evidence["source"] == "designer_note":
                    notes.add(evidence["source_id"])
            # Production use also depends on its reported review and comparison
            # authority. Withdrawing either must invalidate the dependent trace.
            for row in self.db.execute("SELECT detail_json FROM brain_rsi_reviews WHERE tenant_id=? AND id=? AND version=?", (self.tenant,ref["id"],ref["version"])):
                decision_ref = json.loads(row[0]).get("decision_ref")
                if decision_ref:
                    notes.add(decision_ref["id"])
            for row in self.db.execute("SELECT input_json FROM brain_rsi_replay_runs WHERE tenant_id=? AND id=? AND version=?", (self.tenant,ref["id"],ref["version"])):
                run = json.loads(row[0])
                notes.add(run["review_ref"]["id"])
                for trace_ref in self.evaluation_refs(run, require_lineage=False):
                    trace_dependencies(trace_ref["id"])
        return sources, notes


class LearningStoreMixin:
    def _learning(self):
        return LearningAdapter(self)

    def _require_learning(self):
        from .features import learning_enabled
        from .store import BrainStoreError
        if not learning_enabled():
            raise BrainStoreError("feature_disabled", "Learning is temporarily unavailable; existing design work remains available")

    def _learning_context(self, brand_id, project_id, task_type, query="", offset=0):
        from .features import learning_enabled
        if not learning_enabled():
            return {"enabled": False, "active": [], "candidates": [], "reason": "operationally_disabled",
                    "selection_status": "operationally_disabled",
                    "missing_selectors": [name for name, value in (("task_type", task_type), ("brand_id", brand_id)) if value is None]}
        return self._learning().context(brand_id, project_id, task_type, query=query, offset=offset)

    def _learning_call(self, operation, **arguments):
        from .store import BrainStoreError
        self._require_learning()
        try:
            with self._write():
                return getattr(self._learning(), operation)(**arguments)
        except BrainStoreError:
            raise
        except (ValueError, TypeError, KeyError) as exc:
            raise BrainStoreError("validation_error", str(exc)) from None

    def propose_learning_candidate(self, project_id, task_type, content, trace_refs, feedback_refs, request_key, expected_revision,
            candidate_id=None, expected_version=None, scope_mode="project", scope_authorization_ref=None, evaluation_id=None):
        return self._learning_call("propose", **locals_without_self(locals()))

    def get_learning_candidate(self, candidate_id, include_evidence=False):
        return self._learning_call("get", candidate_id=candidate_id, include_evidence=include_evidence)

    def plan_learning_evaluation(self, project_id, task_type, development_trace_refs, cases, baseline_configuration, request_key,
            expected_revision, candidate_id=None, candidate_version=None, scope_mode="project", draft_targets=None):
        return self._learning_call("plan_evaluation", **locals_without_self(locals()))

    def get_learning_evaluation(self, evaluation_id):
        self._require_learning()
        row = self._learning().plan(evaluation_id)
        result = {k:json.loads(row[k]) if k == "plan_json" and row[k] else row[k] for k in row.keys() if k != "tenant_id"}
        orders = presentation_orders(evaluation_id, (result.get("plan_json") or {}).get("cases", []))
        if orders:
            result["research_presentation_orders"] = orders
        run = self._db.execute("SELECT result_json FROM brain_rsi_replay_runs WHERE tenant_id=? AND run_id=?", (self.tenant_id,row["run_id"])).fetchone()
        result["result"] = json.loads(run[0]) if run else None
        result["result_is_historical_receipt"] = bool(run)
        result["current_state_requires_candidate_read"] = True
        return result

    def evaluate_learning_candidate(self, evaluation_id, case_results, human_review, review_ref, coverage_complete, request_key, expected_revision):
        return self._learning_call("evaluate", **locals_without_self(locals()))

    def review_learning_candidate(self, candidate_id, expected_version, decision, reviewer, decision_ref, request_key):
        return self._learning_call("review", **locals_without_self(locals()))

    def rollback_learning_candidate(self, candidate_id, restore_version, expected_version, reviewer, decision_ref, request_key):
        return self._learning_call("rollback", **locals_without_self(locals()))


def locals_without_self(values):
    return {key:value for key,value in values.items() if key != "self"}
