# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded, tenant-local proof of recorded ancestry, never image similarity.

An untraced registered input is a recorded root, not proof about world history.
Broken declared edges and ambiguous producers cannot establish independence.
Comparisons count as recorded exposure (not a claim that the compared image
was derived).
"""
from __future__ import annotations

import json

from .traces import canonical


LINEAGE_POLICY = "recorded_lineage_v1"
MAX_LINEAGE_TRACES = 256
MAX_LINEAGE_ARTIFACTS = 512
MAX_LINEAGE_EDGES = 2048
MAX_LINEAGE_DEPTH = 128
MAX_LINEAGE_PROOF_BYTES = 32768


class RecordedLineage:
    def __init__(self, adapter, evaluation_id=None, *, include_arm_ancestry=False):
        self.adapter = adapter
        self.db = adapter.db
        self.tenant = adapter.tenant
        self.traces = {}
        self.artifacts = {}
        self.producers = {}
        self.review_roots = {}
        self.closures = {}
        self.visiting = set()
        self.edges = 0
        self.evaluation = adapter.plan(evaluation_id) if evaluation_id else None
        self.frozen = json.loads(self.evaluation["plan_json"]) if self.evaluation else None
        self.include_arm_ancestry = include_arm_ancestry
        self.expected_producers = set()
        self.experiment_hashes = set()

    def expected_arm(self, row):
        """Own frozen experiment outputs are expected exposure, not prior input.

        Exclude only immutable, correctly bound production slots of this plan.
        Their validity is independently rechecked by evaluation_refs/evaluate.
        Other plans and ordinary candidate uses remain recorded ancestry.
        """
        if not self.evaluation or row["status"] != "recorded":
            return False
        snapshot = json.loads(row["snapshot_json"])
        slot = snapshot.get("evaluation_ref") or {}
        if slot.get("id") != self.evaluation["id"] or slot.get("arm") not in ("baseline", "candidate"):
            return False
        case = next((c for c in self.frozen["cases"] if c["id"] == slot.get("case_id")), None)
        if not case or row["project_id"] != case["project_id"]:
            return False
        source = self.adapter.trace_ref(case["input_trace_ref"])
        if (source["artifact_id"] not in {a["id"] for a in snapshot["inputs"]} or
                snapshot["brief"]["text_sha256"] != source["snapshot"]["brief"]["text_sha256"]):
            return False
        refs = snapshot.get("learning_refs", [])
        if slot["arm"] == "baseline":
            return not refs
        decision = "skipped" if case["split"] == "scope_guard" else "applied"
        return any(r.get("id") == self.evaluation["candidate_id"] and
                   r.get("version") == self.evaluation["candidate_version"] and
                   r.get("decision") == decision for r in refs)

    def incomplete(self, reason):
        self.adapter.fail("history_proof_required", "Recorded lineage proof is incomplete: " + reason)

    def artifact(self, ref):
        """Validate immutable references; aliases are resolved by registered hash."""
        row = self.db.execute(
            "SELECT id,sha256,project_id,project_revision FROM brain_artifacts WHERE tenant_id=? AND id=?",
            (self.tenant, ref["id"])).fetchone()
        if (row is None or row["sha256"] != ref["sha256"] or
                row["project_revision"] != ref["project_revision"]):
            self.incomplete("an artifact is missing or changed")
        if row["id"] not in self.artifacts:
            if len(self.artifacts) >= MAX_LINEAGE_ARTIFACTS:
                self.incomplete("artifact traversal budget exceeded")
            self.artifacts[row["id"]] = dict(row)
        return row

    def producer(self, artifact):
        """One production root; exact linear reviews are not new producers.

        Competing aliases/tombstones fail closed. Untraced roots are frozen and
        rechecked before eligibility; neither the newest trace nor an alias wins.
        """
        sha = artifact["sha256"]
        if sha in self.producers:
            return self.producers[sha]
        aliases = self.db.execute(
            "SELECT id,sha256,project_id,project_revision FROM brain_artifacts WHERE tenant_id=? AND sha256=? LIMIT ?",
            (self.tenant, sha, MAX_LINEAGE_ARTIFACTS + 1)).fetchall()
        if not aliases or len(aliases) > MAX_LINEAGE_ARTIFACTS:
            self.incomplete("missing artifact or alias traversal budget exceeded")
        producer_ids = set()
        for alias in aliases:
            rows = self.db.execute(
                "SELECT id,project_id,status,snapshot_json,revision,snapshot_sha256 FROM brain_design_traces WHERE tenant_id=? AND artifact_id=? LIMIT ?",
                (self.tenant, alias["id"], MAX_LINEAGE_TRACES + 1)).fetchall()
            if len(rows) > MAX_LINEAGE_TRACES:
                self.incomplete("producer traversal budget exceeded")
            for row in rows:
                if self.expected_arm(row):
                    self.expected_producers.add(row["id"])
                    self.experiment_hashes.add(sha)
            rows = [r for r in rows if r["id"] not in self.expected_producers]
            if len(rows) > 1:
                producer_ids.add(self.review_chain(rows))
            else:
                producer_ids.update(r["id"] for r in rows)
        if len(producer_ids) > 1:
            self.incomplete("same-byte artifacts have ambiguous producer history")
        producer = next(iter(producer_ids), None)
        self.producers[sha] = producer
        return producer

    def review_chain(self, rows):
        """Only one same-artifact chain with identical production snapshots.

        Validate reviews without adding later events to an older frozen proof.
        Every field except outcome and its exact decision evidence stays fixed.
        Aliases, branches, tombstones and changed production remain ambiguous.
        """
        from .store import BrainStoreError
        if len(set(self.traces) | set(self.review_roots) | {r["id"] for r in rows}) > MAX_LINEAGE_TRACES:
            self.incomplete("review traversal budget exceeded")
        chain = {}
        for row in rows:
            try:
                trace = self.adapter.trace_ref({k: row[k] for k in ("id", "revision", "snapshot_sha256")})
                snap = trace["snapshot"]
                if canonical(snap)[1] != trace["snapshot_sha256"]:
                    raise ValueError
                decision = snap["decision_feedback_ref"]
                if snap["outcome"] not in {"unreviewed", "working_choice", "final_selected", "rejected", "reopened"}:
                    raise ValueError
                if snap["outcome"] != "unreviewed":
                    evidence = dict(decision)
                    evidence["id"] = evidence.pop("feedback_id")
                    evidence["revision"] = 1
                    feedback = self.adapter.quote_ref(evidence)
                    if feedback["artifact_id"] != trace["artifact_id"] or feedback["project_id"] != trace["project_id"]:
                        raise ValueError
                elif decision is not None:
                    raise ValueError
                production = {k: v for k, v in snap.items() if k not in ("outcome", "decision_feedback_ref")}
                chain[trace["id"]] = (trace, production)
            except (BrainStoreError, ValueError, KeyError, TypeError):
                self.incomplete("a review is invalidated or changed")
        roots, parents = [], set()
        first, production = next(iter(chain.values()))
        for tid, (trace, value) in chain.items():
            if value != production or trace["artifact_id"] != first["artifact_id"] or trace["project_id"] != first["project_id"]:
                self.incomplete("review production inputs differ")
            parent = trace["supersedes_trace_id"]
            if parent not in chain:
                roots.append(tid)
            elif parent in parents or chain[parent][0]["created_project_revision"] >= trace["created_project_revision"]:
                self.incomplete("review history branches or cycles")
            else:
                parents.add(parent)
        if len(roots) != 1 or any(tid != roots[0] and t[0]["outcome"] == "unreviewed" for tid, t in chain.items()):
            self.incomplete("an artifact has ambiguous producer history")
        self.review_roots.update((tid, roots[0]) for tid in chain)
        return roots[0]

    def trace(self, trace_id):
        if trace_id in self.traces:
            return self.traces[trace_id]
        if len(set(self.traces) | set(self.review_roots) | {trace_id}) > MAX_LINEAGE_TRACES:
            self.incomplete("trace traversal budget exceeded")
        row = self.db.execute(
            "SELECT id,revision,snapshot_sha256 FROM brain_design_traces WHERE tenant_id=? AND id=?",
            (self.tenant, trace_id)).fetchone()
        if row is None:
            self.incomplete("a producer or superseded trace is missing")
        from .store import BrainStoreError
        try:
            trace = self.adapter.trace_ref(dict(row))
        except (BrainStoreError, ValueError, KeyError):
            self.incomplete("a retained ancestor is invalidated or changed")
        if canonical(trace["snapshot"])[1] != trace["snapshot_sha256"]:
            self.incomplete("a retained trace snapshot does not match its hash")
        self.traces[trace_id] = trace
        return trace

    def closure(self, ref, depth=0):
        trace = self.trace(ref["id"])
        if any(trace[k] != ref[k] for k in ("revision", "snapshot_sha256")):
            self.incomplete("a frozen trace reference changed")
        tid = trace["id"]
        if tid in self.visiting:
            self.incomplete("cyclic recorded ancestry")
        if depth > MAX_LINEAGE_DEPTH:
            self.incomplete("ancestry depth budget exceeded")
        if tid in self.closures:
            return self.closures[tid]
        self.visiting.add(tid)
        snapshot = trace["snapshot"]
        output = self.artifact(snapshot["output"])
        if output["id"] != trace["artifact_id"] or output["project_id"] != trace["project_id"]:
            self.incomplete("output ownership differs from its producer")
        output_producer = self.producer(output)
        expected_output = self.include_arm_ancestry and tid in self.expected_producers
        if output_producer != self.review_roots.get(tid, tid) and not expected_output:
            self.incomplete("output producer identity is ambiguous")
        hashes, ids, projects = {output["sha256"]}, {tid}, {trace["project_id"]}
        parents = []
        artifacts = snapshot["inputs"] + ([snapshot["comparison"]] if snapshot.get("comparison") else [])
        for artifact_ref in artifacts:
            artifact = self.artifact(artifact_ref)
            if artifact["project_id"] != trace["project_id"]:
                self.incomplete("input/comparison ownership differs from its trace")
            hashes.add(artifact["sha256"])
            producer = self.producer(artifact)
            if producer is not None:
                parents.append(producer)
            elif self.include_arm_ancestry and artifact["sha256"] in self.experiment_hashes:
                # A post-plan arm output must not become a seemingly untraced
                # external root merely because own-arm producers are excluded
                # from the as-of split. Require an independently recorded root.
                self.incomplete("an input depends on post-plan experiment output without a frozen origin")
        if trace["supersedes_trace_id"]:
            parent = self.trace(trace["supersedes_trace_id"])
            if parent["project_id"] != trace["project_id"]:
                self.incomplete("superseded trace ownership differs")
            parents.append(parent["id"])
        for parent_id in sorted(set(parents)):
            self.edges += 1
            if self.edges > MAX_LINEAGE_EDGES:
                self.incomplete("edge traversal budget exceeded")
            parent = self.trace(parent_id)
            child = self.closure(parent, depth + 1)
            hashes.update(child["hashes"])
            ids.update(child["trace_ids"])
            projects.update(child["projects"])
        self.visiting.remove(tid)
        result = {"hashes": hashes, "trace_ids": ids, "projects": projects}
        self.closures[tid] = result
        return result

    def proof(self):
        # Include edges not covered by snapshot_sha256 (supersedes is a column).
        proof = {"policy": LINEAGE_POLICY,
                "traces": [{k: t[k] for k in ("id", "revision", "snapshot_sha256", "supersedes_trace_id")}
                           for _, t in sorted(self.traces.items())],
                "artifacts": [a for _, a in sorted(self.artifacts.items())]}
        if len(json.dumps(proof, sort_keys=True, separators=(",", ":")).encode("utf-8")) > MAX_LINEAGE_PROOF_BYTES:
            self.incomplete("frozen proof size budget exceeded")
        return proof


# Persisted negative-only capture provenance; source identity in release evidence.
"""Negative-only, tenant-bound capture provenance. No authorship authentication.

The private runner API is for trusted in-process application code, never model
arguments. Unmarked normal-client input remains of unknown origin.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import hashlib
import inspect
import json
import time
import uuid

PROVENANCE_POLICY = "recorded_exclusion_v1"
PROVENANCE_MAX_NODES, PROVENANCE_MAX_EDGES, PROVENANCE_MAX_DEPTH = 1024, 4096, 128
PROVENANCE_TABLES = ("provenance_restrictions", "provenance_edges", "provenance_occurrences", "provenance_legacy", "provenance_requests", "provenance_erasures", "provenance_runs")
PROVENANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_provenance_restrictions(tenant_id TEXT NOT NULL,kind TEXT NOT NULL,object_id TEXT NOT NULL,revision INTEGER NOT NULL,reason TEXT NOT NULL,policy TEXT NOT NULL,PRIMARY KEY(tenant_id,kind,object_id,revision,reason));
CREATE TABLE IF NOT EXISTS brain_provenance_policy(policy TEXT NOT NULL,minimum_schema INTEGER NOT NULL,census_complete INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS brain_provenance_runs(tenant_id TEXT NOT NULL,id TEXT NOT NULL,reason TEXT NOT NULL,operations_json TEXT NOT NULL,expires REAL NOT NULL,status TEXT NOT NULL,PRIMARY KEY(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_provenance_occurrences(tenant_id TEXT NOT NULL,kind TEXT NOT NULL,object_id TEXT NOT NULL,revision INTEGER NOT NULL,capture_id TEXT NOT NULL,content_digest TEXT NOT NULL,domain TEXT NOT NULL,reasons_json TEXT NOT NULL,operation TEXT NOT NULL,authority_ref TEXT,policy TEXT NOT NULL,provenance_revision INTEGER NOT NULL,dependencies_digest TEXT NOT NULL,PRIMARY KEY(tenant_id,kind,object_id,revision));
CREATE TABLE IF NOT EXISTS brain_provenance_edges(tenant_id TEXT NOT NULL,kind TEXT NOT NULL,object_id TEXT NOT NULL,revision INTEGER NOT NULL,parent_kind TEXT NOT NULL,parent_id TEXT NOT NULL,parent_revision INTEGER NOT NULL,PRIMARY KEY(tenant_id,kind,object_id,revision,parent_kind,parent_id,parent_revision));
CREATE TABLE IF NOT EXISTS brain_provenance_legacy(tenant_id TEXT NOT NULL,kind TEXT NOT NULL,object_id TEXT NOT NULL,revision INTEGER NOT NULL,content_digest TEXT NOT NULL,PRIMARY KEY(tenant_id,kind,object_id,revision));
CREATE TABLE IF NOT EXISTS brain_provenance_requests(tenant_id TEXT NOT NULL,operation TEXT NOT NULL,key_digest TEXT NOT NULL,domain TEXT NOT NULL,PRIMARY KEY(tenant_id,operation,key_digest));
CREATE TABLE IF NOT EXISTS brain_provenance_erasures(tenant_id TEXT NOT NULL,kind TEXT NOT NULL,object_id TEXT NOT NULL,PRIMARY KEY(tenant_id,kind,object_id));
"""
_PROVENANCE_QA = ContextVar("idemind_private_qa_context", default=None)

def _provenance_canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def _provenance_digest(value):
    return hashlib.sha256(_provenance_canonical(value).encode()).hexdigest()

def _provenance_fail(code, message):
    from .store import BrainStoreError
    raise BrainStoreError(code, message)

# A model can supply none of these authority-bearing values through dispatch.
def validate_dispatch_context(tenant, operation):
    context = _PROVENANCE_QA.get()
    if context is not None and (context[0] != tenant or operation not in context[2] or time.time() >= context[3]):
        _provenance_fail("provenance_context_invalid", "The private capture context is unavailable for this operation")

PROVENANCE_KINDS = {
    "brand_identity": "brain_brands", "project_initial": "brain_projects", "designer_note": "brain_designer_notes",
    "project_source": "brain_project_sources", "feedback": "brain_feedback",
    "artifact_capture": "brain_artifacts", "design_trace": "brain_design_traces",
    "memory": "brain_memories", "designer_memory": "brain_designer_memories",
    "learning_version": "brain_rsi_versions", "evaluation_plan": "brain_rsi_plans",
    "evaluation_result": "brain_rsi_replay_runs", "workspace_interaction": "brain_workspace_interactions",
    "revision_request": "brain_workspace_requests", "workspace_response": "brain_workspace_responses",
    "revision_draft": "brain_revision_drafts", "brief_selection": "brain_events",
}

class ProvenanceMixin:
    def _provenance_bind_connection(self):
        self._capture_state = None
        self._qa_read = False
        self._db.create_function("brain_provenance_eligible", 2,
            lambda kind, ident: int(self._provenance_visible(kind, ident)))
        self._db.create_function("brain_provenance_task_eligible", 2,
            lambda kind, ident: int(self._provenance_visible(kind, ident, purpose="task")))
        self._db.create_function("brain_provenance_domain", 2, self._provenance_domain_for)

    def _provenance_initialize(self, legacy):
        self._provenance_bind_connection()
        if legacy:
            # Discover tenants from every inventoried entity table, including
            # valid standalone replay rows whose nullable candidate has no root.
            tenant_query = " UNION ".join(f"SELECT tenant_id FROM {table}" for table in sorted(set(PROVENANCE_KINDS.values()))) + " ORDER BY tenant_id"
            for tenant, in self._db.execute(tenant_query):
                for kind, ident, revision, body in self._provenance_inventory(tenant):
                    self._db.execute("INSERT OR IGNORE INTO brain_provenance_legacy VALUES(?,?,?,?,?)", (tenant,kind,ident,revision,_provenance_digest(body)))
        if not self._db.execute("SELECT 1 FROM brain_provenance_policy").fetchone():
            self._db.execute("INSERT INTO brain_provenance_policy VALUES(?,11,1)", (PROVENANCE_POLICY,))

    def _provenance_inventory(self, tenant):
        for kind, table in PROVENANCE_KINDS.items():
            for row in self._db.execute(f"SELECT * FROM {table} WHERE tenant_id=?" + (" AND event_type='project_brief_selected'" if kind=="brief_selection" else ""), (tenant,)):
                ident = str(row["event_id"]) if kind == "brief_selection" else str(row["run_id"]) if kind == "evaluation_result" else row["artifact_id"] + ":" + row["base_sha256"] if kind == "revision_draft" else row["id"]
                rev = row["version"] if kind in {"learning_version","revision_draft"} else row["revision"] if kind in {"memory","designer_memory","designer_note","project_source","design_trace"} else 1
                yield kind, ident, rev, self._provenance_body(kind, row)

    @contextmanager
    def _qa_run(self, *, reason="qa_probe", operations=None, ttl_seconds=3600):
        """Private server runner, not exposed by service/MCP or as a credential."""
        if reason not in {"qa_probe", "test_only_evaluation"} or type(ttl_seconds) not in {int,float} or not 0 < ttl_seconds <= 86400:
            _provenance_fail("provenance_context_invalid", "A private QA run needs a bounded lifetime and supported reason")
        operations = tuple(sorted(set(operations if operations is not None else PROVENANCE_CAPTURE_OPERATIONS | PROVENANCE_READ_OPERATIONS)))
        if not operations or any(not isinstance(x,str) or x not in PROVENANCE_CAPTURE_OPERATIONS | PROVENANCE_READ_OPERATIONS for x in operations):
            _provenance_fail("provenance_context_invalid", "A private QA run needs known bounded operations")
        if _PROVENANCE_QA.get() is not None:
            _provenance_fail("provenance_context_invalid", "A bound QA context cannot be replaced")
        ident, expiry = "qa_" + uuid.uuid4().hex, time.time() + ttl_seconds
        with self._write():
            self._db.execute("INSERT INTO brain_provenance_runs VALUES(?,?,?,?,?,'open')", (self.tenant_id,ident,reason,_provenance_canonical(operations),expiry))
        token = _PROVENANCE_QA.set((self.tenant_id,ident,operations,expiry))
        try:
            yield ident
        finally:
            _PROVENANCE_QA.reset(token)
            with self._write():
                self._db.execute("UPDATE brain_provenance_runs SET status='closed' WHERE tenant_id=? AND id=?", (self.tenant_id,ident))

    def _provenance_context(self, operation, excluded=False):
        if type(excluded) is not bool:
            _provenance_fail("validation_error", "exclude_from_personalization must be boolean")
        validate_dispatch_context(self.tenant_id, operation)
        context = _PROVENANCE_QA.get()
        reasons, authority = (["caller_excluded"] if excluded else []), None
        domain = "caller_excluded" if excluded else "unknown"
        if context is not None:
            row = self._db.execute("SELECT * FROM brain_provenance_runs WHERE tenant_id=? AND id=?", (self.tenant_id,context[1])).fetchone()
            if row is None or row["status"] != "open" or row["expires"] <= time.time() or operation not in json.loads(row["operations_json"]):
                _provenance_fail("provenance_context_invalid", "The private capture context is unavailable for this operation")
            reasons.append(row["reason"])
            authority = row["id"]
            domain = "qa:" + row["id"] + (":caller_excluded" if excluded else "")
        return dict(domain=domain,reasons=sorted(reasons),authority_ref=authority,operation=operation)

    def _provenance_domain(self):
        return (self._capture_state or {}).get("domain", "unknown")

    def _provenance_domain_for(self, kind, ident):
        row = self._db.execute("SELECT domain,capture_id FROM brain_provenance_occurrences WHERE tenant_id=? AND kind=? AND object_id=? ORDER BY revision LIMIT 1", (self.tenant_id,kind,ident)).fetchone()
        if row:
            if self._db.execute("SELECT 1 FROM brain_provenance_restrictions WHERE tenant_id=? AND kind=? AND object_id=?", (self.tenant_id,kind,ident)).fetchone():
                return "restricted:" + row[1]
            return row[0]
        legacy = self._db.execute("SELECT 1 FROM brain_provenance_legacy WHERE tenant_id=? AND kind=? AND object_id=?", (self.tenant_id,kind,ident)).fetchone()
        return "unknown" if legacy else "unproven"

    def _provenance_request(self, operation, arguments):
        if operation == "prepare_creative_workspace" and (arguments.get("presentation_id") is not None or arguments.get("project_id") is not None and arguments.get("output_count",0) == 0):
            return  # Browsing/resume does not consume a new-round allocation key.
        key = arguments.get("request_key")
        if key is None:
            return
        if operation == "prepare_creative_workspace":
            from .creative_workspace import checked_id
            checked_id(key)
        key = _provenance_digest(key)
        row = self._db.execute("SELECT domain FROM brain_provenance_requests WHERE tenant_id=? AND operation=? AND key_digest=?", (self.tenant_id,operation,key)).fetchone()
        domain = self._provenance_domain()
        if row and row[0] != domain:
            _provenance_fail("idempotency_conflict", "This request key belongs to a different capture context")
        if row and operation == "prepare_creative_workspace":
            alias = self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",(self.tenant_id,operation,arguments["request_key"])).fetchone()
            if alias is None:
                _provenance_fail("context_invalidated", "The original workspace prepare receipt is unavailable; resume an existing canonical presentation rather than allocate another round")
        if not row and operation == "prepare_creative_workspace":
            # A receipt is created only for genuinely new work. Any surviving
            # task binding proves this is incomplete retained state, not a first
            # capture. Do not repair a missing creation-domain link on retry.
            alias=self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",(self.tenant_id,operation,arguments["request_key"])).fetchone()
            canonical=self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation='workspace_presentation_v1' AND json_extract(response_json,'$.prepare_key_digest')=? LIMIT 1",(self.tenant_id,key)).fetchone()
            personal_start=None
            if arguments.get("entry_scope") == "new_personal":
                project_key="personal-job:"+hashlib.sha256(arguments["request_key"].encode()).hexdigest()
                personal_start=self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation='start_project' AND request_key=?",(self.tenant_id,project_key)).fetchone()
            if alias or canonical or personal_start:
                _provenance_fail("context_invalidated", "The original workspace creation-domain receipt is unavailable; retained work cannot be recaptured on retry")
        if not row:
            # Legacy receipt conflict is also checked by the old payload hash;
            # workspace receipts have their own keys and need this explicit guard.
            rawkey = arguments["request_key"]
            if operation in {"compose_design_interaction","create_revision_request"}:
                table = "brain_workspace_interactions" if operation == "compose_design_interaction" else "brain_workspace_requests"
                old = self._db.execute(f"SELECT id FROM {table} WHERE tenant_id=? AND request_key=?", (self.tenant_id,rawkey)).fetchone()
                if old and domain != "unknown":
                    _provenance_fail("idempotency_conflict", "A historical receipt cannot change capture context")
            self._db.execute("INSERT INTO brain_provenance_requests VALUES(?,?,?,?)", (self.tenant_id,operation,key,domain))

    def _provenance_row(self, kind, ident, revision=None):
        table = PROVENANCE_KINDS.get(kind)
        if not table:
            return None
        if kind == "revision_draft":
            artifact, sep, sha = ident.partition(":")
            return self._db.execute(f"SELECT * FROM {table} WHERE tenant_id=? AND artifact_id=? AND base_sha256=?", (self.tenant_id,artifact,sha)).fetchone()
        column = "event_id" if kind == "brief_selection" else "run_id" if kind == "evaluation_result" else "id"
        suffix, args = (" AND event_type='project_brief_selected'" if kind=="brief_selection" else ""), [self.tenant_id,ident]
        if kind == "learning_version":
            if revision is None:
                head = self._db.execute("SELECT version FROM brain_rsi_items WHERE tenant_id=? AND id=?", (self.tenant_id,ident)).fetchone()
                if head is None: return None
                revision = head[0]
            suffix = " AND version=?"; args.append(revision)
        return self._db.execute(f"SELECT * FROM {table} WHERE tenant_id=? AND {column}=?" + suffix, args).fetchone()

    def _provenance_revision(self, kind, row):
        if kind in {"learning_version","revision_draft"}: return row["version"]
        if kind in {"memory","designer_memory","designer_note","project_source","design_trace"}: return row["revision"]
        return 1

    def _provenance_body(self, kind, row):
        if kind=="brand_identity":
            aliases=[tuple(x) for x in self._db.execute("SELECT normalized_alias,display_alias FROM brain_brand_aliases WHERE tenant_id=? AND brand_id=? ORDER BY normalized_alias",(row["tenant_id"],row["id"]))]
            return {"name":row["name"],"aliases":aliases}
        fields = {
            "project_initial": ("title","brief"), "designer_note": ("selected_text",),
            "project_source": ("selected_text","kind","original_sha256","reference_uri"),
            "feedback": ("text","artifact_id"), "artifact_capture": ("sha256","uri","name"),
            "memory": ("statement","source_feedback_id","source_id","source_quote"),
            "designer_memory": ("statement","category","applies_when","source_kind","source_quote"),
            "design_trace": ("snapshot_sha256","supersedes_trace_id"),
            "learning_version": ("content_sha256",), "evaluation_plan": ("plan_sha256",),
            "evaluation_result": ("input_json","result_json"),
            "workspace_interaction": ("payload_sha256",), "revision_request": ("payload_sha256",),
            "workspace_response": ("text","request_id"), "revision_draft": ("text","base_sha256"), "brief_selection": ("payload_json","project_id","revision"),
        }[kind]
        return {k:row[k] for k in fields}

    def _provenance_ref(self, kind, ident, revision=None):
        if kind in {"artifact", "learning_candidate"}:
            return (kind,ident,revision or 1)
        row = self._provenance_row(kind,ident,revision)
        if row is None:
            return (kind,ident,revision or 1)
        return (kind,ident,revision or self._provenance_revision(kind,row))

    def _provenance_capture(self, kind, ident, *, revision=None, dependencies=None):
        row = self._provenance_row(kind, ident, revision)
        if row is None: _provenance_fail("provenance_unproven", "The captured object is unavailable")
        revision = revision or self._provenance_revision(kind,row)
        state = self._capture_state or self._provenance_context("get_context")
        previous = self._db.execute("SELECT * FROM brain_provenance_occurrences WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,kind,ident,revision)).fetchone()
        if previous:
            if previous["domain"] != state["domain"]:
                _provenance_fail("idempotency_conflict", "An existing occurrence cannot change capture context")
            return
        old = self._db.execute("SELECT 1 FROM brain_provenance_legacy WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,kind,ident,revision)).fetchone()
        if old:
            if state["domain"] != "unknown": _provenance_fail("idempotency_conflict", "Legacy occurrences cannot change origin")
            return
        refs = set(dependencies if dependencies is not None else self._provenance_dependencies(kind,ident,revision,row))
        if revision > 1 and kind in {"memory","designer_memory","learning_version","revision_draft"}:
            refs.add((kind,ident,revision-1))
        # Persist even excluded or unproven historical records; use boundaries
        # decide eligibility. Sources and exact hashes remain immutable.
        self._db.execute("INSERT INTO brain_provenance_occurrences VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)",
            (self.tenant_id,kind,ident,revision,"capture_"+uuid.uuid4().hex,_provenance_digest(self._provenance_body(kind,row)),state["domain"],_provenance_canonical(state["reasons"]),state["operation"],state["authority_ref"],PROVENANCE_POLICY,_provenance_digest(sorted(refs))))
        for ref in sorted(refs):
            self._db.execute("INSERT OR IGNORE INTO brain_provenance_edges VALUES(?,?,?,?,?,?,?)", (self.tenant_id,kind,ident,revision,*ref))

    def _provenance_dependencies(self, kind, ident, revision, row):
        refs = []
        def add(k, i, r=None):
            if i is not None: refs.append(self._provenance_ref(k,i,r))
        if kind == "brief_selection":
            ref=json.loads(row["payload_json"])
            add("project_initial",row["project_id"]) if ref["kind"]=="project_initial" else add("project_source",ref["source_id"],ref["source_revision"])
        elif kind == "feedback":
            add("artifact_capture",row["artifact_id"])
            # Bind producer history present when this feedback was captured.
            # A later trace can cite this feedback without inventing a cycle in
            # which the observation depends on its own later decision record.
            for producer in self._db.execute("SELECT id,revision FROM brain_design_traces WHERE tenant_id=? AND artifact_id=? AND created_project_revision<?", (self.tenant_id,row["artifact_id"],row["project_revision"])):
                refs.append(("artifact_origin",producer["id"],producer["revision"]))
        elif kind in {"memory","designer_memory"}:
            add("feedback",row["source_feedback_id"])
            add("project_source",row["source_id"])
            if kind == "designer_memory": add("designer_note",row["source_designer_note_id"])
        elif kind == "artifact_capture":
            base = self._artifact_declared_base(row)
            if base: add("artifact", base["artifact_id"])
            project=self._project(row["project_id"])
            brief=self._current_brief(project)
            if brief["state"]=="selected":
                choice=self._provenance_brief_selection(row["project_id"])
                if choice: add("brief_selection",choice)
            if brief["state"]=="selected" and brief["brief_ref"]["kind"]=="project_source": add("project_source",brief["brief_ref"]["source_id"])
            else: add("project_initial",row["project_id"])
            for request in self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?", (self.tenant_id,ident)):
                add("revision_request",request[0])
        elif kind == "design_trace":
            snap = json.loads(row["snapshot_json"] or "null")
            if snap is None: _provenance_fail("provenance_unproven", "Retained trace evidence is unavailable")
            add("artifact_capture",row["artifact_id"])
            brief = snap["brief"]["ref"]
            add("project_initial",row["project_id"]) if brief["kind"] == "project_initial" else add("project_source",brief["source_id"])
            for source in snap["sources"]: add("project_source",source["id"],source["revision"])
            for memory in snap["memories"]: add(memory["kind"],memory["id"],memory["revision"])
            for artifact in snap["inputs"] + ([snap["comparison"]] if snap.get("comparison") else []):
                slot=snap.get("evaluation_ref") or {}
                # A verified no-op baseline may reuse its frozen input object as
                # output. Bind that exact prior input trace, not this new producer
                # itself. Other self-input cycles remain unproven.
                prior=None
                if artifact["id"]==row["artifact_id"] and slot.get("arm")=="baseline":
                    plan=self._provenance_row("evaluation_plan",slot.get("id"))
                    frozen=json.loads(plan["plan_json"] or "null") if plan else None
                    case=next((c for c in (frozen or {}).get("cases",[]) if c["id"]==slot.get("case_id")),None)
                    prior=case["input_trace_ref"] if case else None
                    source=self._provenance_row("design_trace",prior["id"],prior["revision"]) if prior else None
                    if (source is None or source["artifact_id"]!=artifact["id"] or
                            source["project_id"]!=row["project_id"] or source["revision"]!=prior["revision"] or
                            source["snapshot_sha256"]!=prior["snapshot_sha256"]):
                        prior=None
                if prior:
                    add("artifact_capture",artifact["id"])
                    add("design_trace",prior["id"],prior["revision"])
                else: add("artifact",artifact["id"])
            for observation in snap["observations"]:
                for artifact in observation["evidence_artifact_ids"]:
                    if artifact != row["artifact_id"]: add("artifact",artifact)
            add("design_trace",row["supersedes_trace_id"])
            if snap.get("decision_feedback_ref"): add("feedback",snap["decision_feedback_ref"]["feedback_id"])
            for ref in snap.get("revision_feedback_refs",[]): add("feedback",ref["id"],ref["revision"])
            for ref in snap.get("learning_refs",[]): add("learning_version",ref["id"],ref["version"])
            if snap.get("evaluation_ref"): add("evaluation_plan",snap["evaluation_ref"]["id"])
        elif kind == "workspace_interaction":
            from .workspace import visual_artifact_ids
            doc = json.loads(row["document_json"])
            add("artifact",row["artifact_id"])
            for ref in doc.get("context_refs",[]): add(ref["kind"],ref["id"])
            for artifact in visual_artifact_ids(doc): add("artifact",artifact)
            add("revision_request",doc.get("input_request_id"))
        elif kind == "revision_request":
            add("artifact",row["artifact_id"]); add("workspace_interaction",row["interaction_id"])
        elif kind == "workspace_response": add("revision_request",row["request_id"])
        elif kind == "revision_draft": add("artifact",row["artifact_id"])
        elif kind in {"learning_version","evaluation_plan","evaluation_result"}:
            refs.extend(self._provenance_learning_dependencies(kind,ident,revision,row))
        return refs

    def _provenance_learning_dependencies(self, kind, ident, revision, row):
        refs=[]
        def add(k,i,r=None):
            if i is not None: refs.append(self._provenance_ref(k,i,r))
        if kind == "learning_version":
            payload=json.loads(row["payload_json"])
            for e in payload["evidence"]:
                add(e["source"],e["source_id"],e["ref"]["revision"])
            add("evaluation_plan",payload.get("binding_evaluation_id"))
        elif kind == "evaluation_plan":
            plan=json.loads(row["plan_json"] or "null")
            if plan is None: _provenance_fail("provenance_unproven", "Evaluation plan evidence is unavailable")
            for ref in plan["development_trace_refs"] + [c["input_trace_ref"] for c in plan["cases"]] + plan.get("exposure",{}).get("trace_refs",[]):
                add("design_trace",ref["id"],ref["revision"])
        else:
            data=json.loads(row["input_json"])
            add("evaluation_plan",data.get("evaluation_id"))
            if data.get("review_ref"): add("designer_note",data["review_ref"]["id"],data["review_ref"]["revision"])
            for case in data.get("bound_results",[]):
                for field in ("baseline_trace_ref","candidate_trace_ref"):
                    ref=case[field]; add("design_trace",ref["id"],ref["revision"])
                ref=case["assessment_ref"]; add("feedback",ref["id"],ref["revision"])
        return refs

    def _provenance_virtual(self, kind, ident, revision, *, artifact_origins=None):
        if kind == "artifact":
            refs=[("artifact_capture",ident,1)]
            # Actual occurrences only, not equal-byte aliases. Lineage/holdout
            # independently keeps its stricter same-byte alias policy.
            if artifact_origins is None:
                artifact_origins = self._db.execute(
                    "SELECT id,revision FROM brain_design_traces WHERE tenant_id=? AND artifact_id=?",
                    (self.tenant_id,ident))
            refs.extend(("artifact_origin",trace_id,trace_revision) for trace_id,trace_revision in artifact_origins)
            return refs
        if kind == "artifact_origin":
            row=self._provenance_row("design_trace",ident,revision)
            if row is None or row["snapshot_json"] is None: _provenance_fail("provenance_unproven", "Artifact ancestry is unavailable")
            # Full recorded trace exposure propagates, including decision
            # feedback. Feedback binds only producer history that predated its
            # capture, so this does not create an artificial self-dependency.
            return self._provenance_dependencies("design_trace",ident,revision,row)
        if kind == "learning_candidate":
            row=self._db.execute("SELECT version FROM brain_rsi_items WHERE tenant_id=? AND id=?", (self.tenant_id,ident)).fetchone()
            if row is None: _provenance_fail("provenance_unproven", "Candidate evidence is unavailable")
            version=row[0]
            refs=[("learning_version",ident,version)]
            run=self._db.execute("SELECT run_id FROM brain_rsi_replay_runs WHERE tenant_id=? AND id=? AND version=? ORDER BY run_id DESC LIMIT 1", (self.tenant_id,ident,version)).fetchone()
            if run: refs.append(("evaluation_result",str(run[0]),1))
            for review in self._db.execute("SELECT detail_json FROM brain_rsi_reviews WHERE tenant_id=? AND id=? AND version=? AND action='owner_decision_reference'", (self.tenant_id,ident,version)):
                ref=json.loads(review[0]).get("decision_ref")
                if ref: refs.append(("designer_note",ref["id"],ref["revision"]))
            return refs
        return None

    def _provenance_decision(self, kind, ident, revision=None, *, extra=(), read_index=None):
        if read_index is not None and (read_index.store is not self or not self._db.in_transaction):
            _provenance_fail("provenance_context_invalid", "The lookup requires the same account read transaction")
        root=self._provenance_ref(kind,ident,revision)
        visited,visiting,proof,reasons=set(),set(),[],set()
        edges=0
        def node_facts(ref):
            # This cache lives only in the dashboard's active tenant-bound read
            # transaction. Cache verified edges/evidence, never a subtree verdict.
            if read_index is not None and ref in read_index.facts:
                return read_index.facts[ref]
            node_proof = []
            node_reasons = set()
            k,i,r=ref
            if self._db.execute("SELECT 1 FROM brain_provenance_erasures WHERE tenant_id=? AND kind=? AND object_id=?", (self.tenant_id,k,i)).fetchone():
                _provenance_fail("provenance_unproven", "An erased dependency prevents provenance use")
            if k == "artifact" and read_index is not None and i in read_index.origins:
                virtual = self._provenance_virtual(k,i,r,artifact_origins=read_index.origins[i])
            else:
                virtual = self._provenance_virtual(k,i,r)
            actual_kind="design_trace" if k=="artifact_origin" else k
            if virtual is None or k=="artifact_origin":
                row=self._provenance_row(actual_kind,i,r)
                # Old immutable captures of revised records remain authoritative
                # dependencies; their source availability is separately guarded.
                capture=self._db.execute("SELECT * FROM brain_provenance_occurrences WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,actual_kind,i,r)).fetchone()
                legacy=self._db.execute("SELECT content_digest FROM brain_provenance_legacy WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,actual_kind,i,r)).fetchone()
                if row is None: _provenance_fail("provenance_unproven", "A provenance source is unavailable")
                if actual_kind in {"designer_note","project_source"} and row["status"] != "active": _provenance_fail("provenance_unproven", "A provenance source was deleted")
                if actual_kind=="design_trace" and row["status"] != "recorded": _provenance_fail("provenance_unproven", "A provenance trace was invalidated")
                if not capture and not legacy: _provenance_fail("provenance_unproven", "Required capture provenance is missing")
                expected=capture["content_digest"] if capture else legacy[0]
                current=self._provenance_revision(actual_kind,row)
                if (current==r or actual_kind not in {"memory","designer_memory","revision_draft"}) and expected!=_provenance_digest(self._provenance_body(actual_kind,row)):
                    _provenance_fail("provenance_unproven", "Captured content binding changed")
                if capture:
                    if capture["policy"] != PROVENANCE_POLICY: _provenance_fail("provenance_unproven", "Capture policy is unsupported")
                    captured_reasons=json.loads(capture["reasons_json"])
                    if not isinstance(captured_reasons,list) or any(not isinstance(x,str) or x not in {"caller_excluded","qa_probe","test_only_evaluation"} for x in captured_reasons):
                        _provenance_fail("provenance_unproven", "Capture exclusion metadata is unsupported")
                    captured_reasons=set(captured_reasons)
                    authority=capture["authority_ref"]
                    expected_domain="caller_excluded" if "caller_excluded" in captured_reasons else "unknown"
                    if authority is not None:
                        run=self._db.execute("SELECT reason,operations_json FROM brain_provenance_runs WHERE tenant_id=? AND id=?", (self.tenant_id,authority)).fetchone()
                        if run is None or run["reason"] not in {"qa_probe","test_only_evaluation"} or captured_reasons-{run["reason"],"caller_excluded"} or run["reason"] not in captured_reasons:
                            _provenance_fail("provenance_unproven", "Capture QA exclusion binding is inconsistent")
                        operations=json.loads(run["operations_json"])
                        if not isinstance(operations,list) or capture["operation"] not in operations:
                            _provenance_fail("provenance_unproven", "Capture QA operation binding is inconsistent")
                        expected_domain="qa:"+authority+(":caller_excluded" if "caller_excluded" in captured_reasons else "")
                    elif captured_reasons-{"caller_excluded"}:
                        _provenance_fail("provenance_unproven", "Capture QA authority is unavailable")
                    if capture["domain"] != expected_domain:
                        _provenance_fail("provenance_unproven", "Capture exclusion domain is inconsistent")
                    node_reasons.update(captured_reasons)
                    node_proof.append((actual_kind,i,r,"capture_exclusion",_provenance_digest((capture["domain"],sorted(captured_reasons),capture["operation"],authority))))
                    restrictions=[tuple(x) for x in self._db.execute("SELECT reason,policy FROM brain_provenance_restrictions WHERE tenant_id=? AND kind=? AND object_id=? AND revision=? ORDER BY reason", (self.tenant_id,actual_kind,i,r))]
                    if any(x[1]!=PROVENANCE_POLICY for x in restrictions): _provenance_fail("provenance_unproven", "Restriction policy is unsupported")
                    node_reasons.update(x[0] for x in restrictions)
                    node_proof.append((actual_kind,i,r,"restrictions",_provenance_digest(restrictions)))
                    node_proof.append((actual_kind,i,r,capture["capture_id"],capture["provenance_revision"],expected))
                    stored=[tuple(x) for x in self._db.execute("SELECT parent_kind,parent_id,parent_revision FROM brain_provenance_edges WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,actual_kind,i,r))]
                    if _provenance_digest(sorted(stored)) != capture["dependencies_digest"]: _provenance_fail("provenance_unproven", "Capture dependency binding changed")
                    if virtual is None: virtual=stored
                else:
                    node_proof.append((actual_kind,i,r,"legacy_unknown",expected))
                    if virtual is None: virtual=self._provenance_dependencies(actual_kind,i,r,row)
            if k == "artifact_capture":
                # Older captures predate declared-base edges. Apply their exact
                # immutable creation evidence to current use without rewriting
                # capture digests/edges or historical idempotency receipts. The
                # stored capture and its digest were validated above, including
                # for feedback that depends on capture rather than artifact.
                if read_index is not None and i in read_index.first_event:
                    base = read_index.declared_base(row)
                else:
                    base = self._artifact_declared_base(row)
                if base:
                    virtual = list(virtual or [])
                    parent = ("artifact", base["artifact_id"], 1)
                    if parent not in virtual: virtual.append(parent)
            facts = (tuple(virtual or ()),tuple(node_proof),frozenset(node_reasons))
            if read_index is not None and len(read_index.facts) < read_index.fact_limit:
                read_index.facts[ref] = facts
            return facts
        def walk(ref, depth=0):
            nonlocal edges
            if ref in visiting: _provenance_fail("provenance_unproven", "Cyclic provenance dependency")
            if ref in visited: return
            if depth > PROVENANCE_MAX_DEPTH or len(visited)+len(visiting)>=PROVENANCE_MAX_NODES: _provenance_fail("provenance_unproven", "Provenance traversal budget exceeded")
            visiting.add(ref)
            parents, node_proof, node_reasons = node_facts(ref)
            proof.extend(node_proof)
            reasons.update(node_reasons)
            for dep in parents:
                edges+=1
                if edges>PROVENANCE_MAX_EDGES: _provenance_fail("provenance_unproven", "Provenance edge budget exceeded")
                walk(tuple(dep),depth+1)
            visiting.remove(ref); visited.add(ref)
        try:
            policy=self._db.execute("SELECT policy,minimum_schema,census_complete FROM brain_provenance_policy").fetchall()
            if len(policy)!=1 or tuple(policy[0])!=(PROVENANCE_POLICY,11,1): _provenance_fail("provenance_unproven", "Provenance policy metadata is unavailable")
            for ref in (root,*extra): walk(tuple(ref))
            state="excluded" if reasons else "eligible"
            reason=None
        except (ValueError,KeyError,TypeError,RecursionError) as exc:
            state="unproven"; reason=getattr(exc,"code","provenance_unproven")
        task_eligible = state == "eligible" or (state == "excluded" and reasons <= {"caller_excluded"})
        return {"policy":PROVENANCE_POLICY,"state":state,"production_personalization_eligible":state=="eligible",
                "task_use_eligible":task_eligible,
                "origin_assurance":"unknown","human_origin_verified":False,"eligibility_scope":"negative_provenance_only; existing state, scope, evidence and approval gates still apply","exclusion_reasons":sorted(reasons),
                "eligibility_reason":reason or ("recorded_exclusion" if reasons else "no_recorded_exclusion_unknown_origin"),
                "history_only":not task_eligible,"proof_digest":_provenance_digest(sorted(proof)),"checked_nodes":len(visited)}

    def _provenance_require(self, kind, ident, revision=None, *, extra=(), allow_qa=False, purpose="personalization"):
        if purpose not in {"personalization","task"}:
            _provenance_fail("validation_error", "Unknown provenance use purpose")
        result=self._provenance_decision(kind,ident,revision,extra=extra)
        eligible=result["task_use_eligible"] if purpose=="task" else result["production_personalization_eligible"]
        if result["state"]=="unproven" or (not eligible and not (allow_qa and _PROVENANCE_QA.get() is not None)):
            _provenance_fail("provenance_excluded" if result["state"]=="excluded" else "provenance_unproven", "Recorded evidence is unavailable for the requested use")
        return result

    def _provenance_visible(self, kind, ident, *, purpose="personalization"):
        decision=self._provenance_decision(kind,ident)
        eligible=decision["task_use_eligible"] if purpose=="task" else decision["production_personalization_eligible"]
        return eligible or (self._qa_read and decision["state"]=="excluded")

    def _exclude_occurrence(self, kind, ident, *, reason="qa_probe", revision=None):
        """Private exact-occurrence append-only restriction; no public remediation."""
        if reason not in {"qa_probe","test_only_evaluation","caller_excluded"}: _provenance_fail("validation_error", "Unsupported exclusion reason")
        k,i,r=self._provenance_ref(kind,ident,revision)
        with self._write():
            row=self._db.execute("SELECT * FROM brain_provenance_occurrences WHERE tenant_id=? AND kind=? AND object_id=? AND revision=?", (self.tenant_id,k,i,r)).fetchone()
            if row is None: _provenance_fail("not_found", "A recorded occurrence is required")
            self._db.execute("INSERT OR IGNORE INTO brain_provenance_restrictions VALUES(?,?,?,?,?,?)", (self.tenant_id,k,i,r,reason,PROVENANCE_POLICY))
        return self._provenance_decision(k,i,r)

    def _provenance_erase(self, kind, ident):
        # Include virtual artifact/origin links as well as stored dependencies.
        # A trace can use a source without owning a revision request; deletion
        # still withdraws its durable locator and default working selection.
        children = {}
        for row in self._db.execute("SELECT kind,object_id,parent_kind,parent_id FROM brain_provenance_edges WHERE tenant_id=?", (self.tenant_id,)):
            children.setdefault((row[2],row[3]),set()).add((row[0],row[1]))
        # Legacy captures can lack the stored edge. Stream this tenant's exact
        # identity-bound original bases once for the same current-policy closure;
        # no captures, creation events or receipts are repaired in place.
        for artifact in self._db.execute("SELECT * FROM brain_artifacts WHERE tenant_id=?", (self.tenant_id,)):
            base = self._artifact_declared_base(artifact)
            if base:
                children.setdefault(("artifact",base["artifact_id"]),set()).add(("artifact_capture",artifact["id"]))
        affected, pending, artifacts = set(), [(kind,ident)], set()
        while pending:
            ref = pending.pop()
            if ref in affected:
                continue
            affected.add(ref)
            k,i = ref
            pending.extend(children.get(ref,()))
            if k in {"design_trace","artifact_origin"}:
                pending.append(("artifact_origin",i))
                row = self._db.execute("SELECT artifact_id FROM brain_design_traces WHERE tenant_id=? AND id=?", (self.tenant_id,i)).fetchone()
                if row:
                    pending.append(("artifact",row[0]))
            elif k in {"artifact_capture","artifact"}:
                artifacts.add(i)
                pending.append(("artifact",i))
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for artifact in artifacts:
            if "brain_workspace_original_refs" in tables:
                self._db.execute("DELETE FROM brain_workspace_original_refs WHERE tenant_id=? AND artifact_id=?", (self.tenant_id,artifact))
            if "brain_working_selections" in tables:
                self._db.execute("UPDATE brain_working_selections SET status='invalidated',version=version+1,updated_at=? WHERE tenant_id=? AND artifact_id=? AND status<>'invalidated'", (time.time(),self.tenant_id,artifact))
        for k,i in affected:
            self._db.execute("INSERT OR IGNORE INTO brain_provenance_erasures VALUES(?,?,?)", (self.tenant_id,k,i))
            self._db.execute("DELETE FROM brain_provenance_edges WHERE tenant_id=? AND ((kind=? AND object_id=?) OR (parent_kind=? AND parent_id=?))", (self.tenant_id,k,i,k,i))
            for table in ("provenance_occurrences","provenance_legacy","provenance_restrictions"):
                self._db.execute(f"DELETE FROM brain_{table} WHERE tenant_id=? AND kind=? AND object_id=?", (self.tenant_id,k,i))
        # Domain/request tombstones contain no source text. Keep them against
        # replay laundering; explicit tenant erasure removes them as well.

    def _provenance_export(self):
        """Additive current decisions; never rewrite exported historical rows."""
        records=[]
        for kind,ident,revision,_body in self._provenance_inventory(self.tenant_id):
            record={"kind":kind,"id":ident,"revision":revision,"provenance":self._provenance_decision(kind,ident,revision)}
            records.append(record)
            if kind=="artifact_capture":
                records.append({"kind":"artifact","id":ident,"revision":1,"provenance":self._provenance_decision("artifact",ident)})
        for row in self._db.execute("SELECT id,version,status FROM brain_rsi_items WHERE tenant_id=?", (self.tenant_id,)):
            records.append({"kind":"learning_candidate","id":row["id"],"version":row["version"],"historical_status":row["status"],"provenance":self._provenance_decision("learning_candidate",row["id"])})
        return {"policy":PROVENANCE_POLICY,"origin_assurance":"unknown","human_origin_verified":False,"historical_rows_unchanged":True,"records":records}

    def _provenance_context_brand(self, brand):
        result=self._brand_dict(brand)
        if not self._provenance_visible("brand_identity",brand["id"],purpose="task"):
            result.pop("name",None); result.pop("aliases",None)
            result["identity_labels_omitted_reason"]="recorded_exclusion_or_unproven"
        return result

    def _provenance_project_title(self, project):
        return project["title"] if self._provenance_visible("project_initial",project["id"],purpose="task") else ""

    def _provenance_context_project(self, project):
        result=self._project_dict(project,True)
        if not self._provenance_visible("project_initial",project["id"],purpose="task"):
            result.pop("brief",None)
            result.pop("title",None)
            result["title_omitted_reason"]="recorded_exclusion_or_unproven"
            result["brief_omitted_reason"]="recorded_exclusion_or_unproven"
        return result

    def _provenance_decision_context(self, project_id):
        result=self._decision_context(project_id)
        latest=result["latest_artifact"]
        if latest and not self._provenance_visible("artifact",latest["id"],purpose="task"):
            result["latest_artifact"]=None
            result["latest_artifact_omitted_reason"]="recorded_exclusion_or_unproven"
        choice=result["selection"]
        if choice.get("trace") and not self._provenance_visible("design_trace",choice["trace"]["id"],purpose="task"):
            result["selection"]={"state":"omitted","artifact":None,"trace":None,"feedback_id":None,"reason":"recorded_exclusion_or_unproven","human_review_verified":False,"client_approval_verified":False}
        elif choice.get("artifact") and not self._provenance_visible("artifact",choice["artifact"]["id"],purpose="task"):
            # A later origin can exclude an artifact without changing the older
            # final trace's immutable captured dependencies. Never revive a
            # different final or expose that withheld artifact through context.
            result["selection"]={**choice,"artifact":None,"artifact_omitted_reason":"recorded_exclusion_or_unproven"}
        return result

    def _provenance_annotate(self, value):
        # Inspection/export metadata never changes immutable source evidence.
        if isinstance(value,list): return [self._provenance_annotate(x) for x in value]
        if not isinstance(value,dict): return value
        previous=value.get("provenance")
        value={k:(v if k in {"snapshot","plan_json","evidence","history","document","collections"} else self._provenance_annotate(v)) for k,v in value.items() if k!="provenance"}
        if previous is not None: value["provenance"]=previous
        ident=value.get("id")
        if isinstance(ident,str):
            prefixes=(("brand_","brand_identity"),("project_","project_initial"),("designer_note_","designer_note"),("designer_memory_","designer_memory"),("source_","project_source"),("feedback_","feedback"),("artifact_","artifact"),("trace_","design_trace"),("memory_","memory"),("approach_","learning_candidate"),("evaluation_","evaluation_plan"),("interaction_","workspace_interaction"),("revision_","revision_request"),("response_","workspace_response"))
            kind=next((kind for prefix,kind in prefixes if ident.startswith(prefix)),None)
            if kind: value["provenance"]=self._provenance_decision(kind,ident)
        return value

    def _provenance_brief_selection(self, project_id):
        row=self._db.execute("SELECT event_id FROM brain_events WHERE tenant_id=? AND project_id=? AND event_type='project_brief_selected' ORDER BY event_id DESC LIMIT 1", (self.tenant_id,project_id)).fetchone()
        return str(row[0]) if row else None

    def _provenance_context_brief(self, project_id):
        project=self._project(project_id)
        brief=self._current_brief(project)
        if brief["state"]=="selected":
            choice=self._provenance_brief_selection(project_id)
            if choice: self._provenance_require("brief_selection",choice,allow_qa=True,purpose="task")
        if brief["state"]=="selected" and brief["brief_ref"]["kind"]=="project_source":
            self._provenance_require("project_source",brief["brief_ref"]["source_id"],allow_qa=True,purpose="task")
        elif brief["state"]=="unselected" or (brief["state"]=="selected" and brief["brief_ref"]["kind"]=="project_initial"):
            self._provenance_require("project_initial",project_id,allow_qa=True,purpose="task")

    def _provenance_preflight(self, operation, args, state):
        learning_operations={"propose_learning_candidate","plan_learning_evaluation","evaluate_learning_candidate"}
        if operation in learning_operations:
            if state["reasons"] and _PROVENANCE_QA.get() is None:
                _provenance_fail("provenance_excluded", "Excluded task content cannot supply a personalization evaluation")
            def refs(name):
                values=args.get(name,[])
                if not isinstance(values,list):
                    _provenance_fail("validation_error", "Learning evidence references must be a list")
                return values
            def require_ref(kind, ref):
                if not isinstance(ref,dict) or not isinstance(ref.get("id"),str) or type(ref.get("revision")) is not int or ref["revision"] < 1:
                    _provenance_fail("validation_error", "Learning evidence needs an exact retained reference")
                self._provenance_require(kind,ref["id"],ref["revision"],allow_qa=True)
            if operation=="propose_learning_candidate":
                for ref in refs("trace_refs"): require_ref("design_trace",ref)
                for ref in refs("feedback_refs"): require_ref("feedback",ref)
            elif operation=="plan_learning_evaluation":
                for ref in refs("development_trace_refs"): require_ref("design_trace",ref)
                for case in refs("cases"):
                    require_ref("design_trace",case.get("input_trace_ref") if isinstance(case,dict) else None)
                if args.get("candidate_id") is not None:
                    self._provenance_require("learning_candidate",args["candidate_id"],allow_qa=True)
            else:
                self._provenance_require("evaluation_plan",args["evaluation_id"],allow_qa=True)
                plan=self._provenance_row("evaluation_plan",args["evaluation_id"])
                if plan and plan["candidate_id"] is not None:
                    self._provenance_require("learning_version",plan["candidate_id"],plan["candidate_version"],allow_qa=True)
                require_ref("designer_note",args["review_ref"])
                for case in refs("case_results"):
                    for key,kind in (("baseline_trace_ref","design_trace"),("candidate_trace_ref","design_trace"),("assessment_ref","feedback")):
                        require_ref(kind,case.get(key) if isinstance(case,dict) else None)
        if operation in {"review_memory","review_designer_memory"} and args.get("decision") in {"approve", "active"}:
            kind="memory" if operation=="review_memory" else "designer_memory"
            self._get("brain_memories" if kind=="memory" else "brain_designer_memories",kind,args["memory_id"])
            self._provenance_require(kind,args["memory_id"])
            if state["reasons"]: _provenance_fail("provenance_excluded", "QA review cannot authorize ordinary preferences")
        if operation=="review_learning_candidate" and args.get("decision")=="activate":
            ref=args["decision_ref"]
            self._provenance_require("learning_candidate",args["candidate_id"],extra=[("designer_note",ref["id"],ref["revision"])])
            if state["reasons"]: _provenance_fail("provenance_excluded", "QA review cannot authorize production learning")
        if operation=="rollback_learning_candidate":
            ref=args["decision_ref"]
            self._provenance_require("learning_candidate",args["candidate_id"],extra=[("learning_version",args["candidate_id"],args["restore_version"]),("designer_note",ref["id"],ref["revision"])])
            if state["reasons"]: _provenance_fail("provenance_excluded", "QA rollback cannot authorize production learning")
        if operation=="begin_revision_handoff":
            self._provenance_require("revision_request",args["request_id"],allow_qa=True,purpose="task")

# Wrappers keep the original domain method bodies and exact evidence hashes. The
# transaction encloses both original writes and provenance writes/revalidation.
PROVENANCE_CAPTURE_RESULTS={
    "create_brand":"brand_identity", "select_project_brief":"brief_selection", "start_project":"project_initial", "register_designer_note":"designer_note", "register_project_source":"project_source",
    "add_artifact":"artifact_capture", "record_feedback":"feedback", "record_design_trace":"design_trace",
    "propose_memory":"memory", "propose_source_memory":"memory", "review_memory":"memory", "forget_memory":"memory",
    "propose_designer_memory":"designer_memory", "review_designer_memory":"designer_memory", "forget_designer_memory":"designer_memory",
    "propose_learning_candidate":"learning_version", "plan_learning_evaluation":"evaluation_plan",
    "evaluate_learning_candidate":"evaluation_result", "rollback_learning_candidate":"learning_version",
    "compose_design_interaction":"workspace_interaction", "create_revision_request":"revision_request",
    "record_workspace_response":"workspace_response", "upsert_revision_draft":"revision_draft", "clear_revision_draft":"revision_draft",
}
PROVENANCE_CAPTURE_OPERATIONS=frozenset(PROVENANCE_CAPTURE_RESULTS)|{"create_production_request","classify_artifact_reference","prepare_creative_workspace","create_brand","select_project_brief","review_learning_candidate","begin_revision_handoff","record_revision_handoff","replace_designer_memory","delete_designer_note","delete_project_source","delete_tenant"}
PROVENANCE_READ_OPERATIONS=frozenset({"list_artworks","get_artwork_file","get_creative_presentation","list_creative_presentations","list_brands","resolve_brand","list_projects","get_project","get_artifact","get_artifact_delivery","get_revision_request","get_production_request","get_feedback","get_context","get_production_contract","get_design_trace","list_design_traces","get_project_source","get_designer_note","list_designer_memories","get_designer_memory","get_learning_candidate","get_learning_evaluation","get_design_workspace","list_revision_drafts","read_revision_draft","export_tenant","verify_preview_target"})
PROVENANCE_PUBLIC_FLAG_OPERATIONS=(frozenset(PROVENANCE_CAPTURE_RESULTS)|{"prepare_creative_workspace"})-{"create_brand","review_memory","forget_memory","review_designer_memory","forget_designer_memory","rollback_learning_candidate","clear_revision_draft"}
PROVENANCE_READ_KINDS={"get_project":"project_initial","get_artifact":"artifact","get_feedback":"feedback","get_design_trace":"design_trace","get_project_source":"project_source","get_designer_note":"designer_note","get_designer_memory":"designer_memory","get_learning_candidate":"learning_candidate","get_learning_evaluation":"evaluation_plan"}

def install_provenance(cls):
    for operation in sorted(PROVENANCE_CAPTURE_OPERATIONS|PROVENANCE_READ_OPERATIONS):
        original=getattr(cls,operation)
        signature=inspect.signature(original)
        def make_wrapper(original,operation,signature):
            @wraps(original)
            def wrapped(self,*args,**kwargs):
                excluded=kwargs.pop("exclude_from_personalization",False) if operation in PROVENANCE_PUBLIC_FLAG_OPERATIONS else False
                arguments=dict(signature.bind(self,*args,**kwargs).arguments); arguments.pop("self")
                state=self._provenance_context(operation,excluded)
                old_state,old_read=self._capture_state,self._qa_read
                if old_state and old_state["reasons"]:
                    state["reasons"]=sorted(set(state["reasons"]) | set(old_state["reasons"]))
                    state["domain"]=old_state["domain"] + (":caller_excluded" if excluded and "caller_excluded" not in old_state["reasons"] else "")
                    state["authority_ref"]=old_state["authority_ref"]
                self._capture_state=state
                self._qa_read=_PROVENANCE_QA.get() is not None
                try:
                    # A private read context must remain live even on an old receipt.
                    with self._write() if operation in PROVENANCE_CAPTURE_OPERATIONS else _provenance__snapshot(self):
                        if operation in PROVENANCE_CAPTURE_OPERATIONS:
                            if operation != "delete_tenant" and old_state is None:
                                self._refresh_workspace_validity()
                            self._provenance_request(operation,arguments)
                            if operation not in {"review_learning_candidate","rollback_learning_candidate"}:
                                self._provenance_preflight(operation,arguments,state)
                        if operation in {"get_context","get_production_contract"} and arguments.get("project_id"):
                            self._provenance_context_brief(arguments["project_id"])
                        if operation == "get_production_contract" and arguments.get("revision_request_id"):
                            self._provenance_require("revision_request",arguments["revision_request_id"],allow_qa=True,purpose="task")
                        if operation == "get_design_workspace":
                            selected=arguments.get("selected_artifact_id")
                            if selected is None:
                                selected=self._default_workspace_artifact(arguments["project_id"])
                            if selected: self._provenance_require("artifact",selected,allow_qa=True,purpose="task")
                        result=original(self,*args,**kwargs)
                        kind=PROVENANCE_CAPTURE_RESULTS.get(operation)
                        if kind:
                            ident=self._provenance_brief_selection(arguments["project_id"]) if kind=="brief_selection" else str(result["run_id"]) if kind=="evaluation_result" else arguments["artifact_id"]+":"+arguments["base_sha256"] if kind=="revision_draft" else result["id"]
                            revision=result.get("version") if kind in {"learning_version","revision_draft"} else None
                            deps=None
                            if kind=="revision_request" and arguments.get("draft_version") is not None:
                                row=self._provenance_row(kind,ident)
                                deps=self._provenance_dependencies(kind,ident,1,row)+[("revision_draft",arguments["base_artifact_id"]+":"+arguments["base_sha256"],arguments["draft_version"])]
                            self._provenance_capture(kind,ident,revision=revision,dependencies=deps)
                            result=dict(result)
                            result["provenance"]=self._provenance_decision("learning_candidate" if kind=="learning_version" else "artifact" if kind=="artifact_capture" else kind,ident,revision)
                            if kind=="artifact_capture" and "delivery" in result:
                                result["delivery"]=self._artifact_delivery(arguments["project_id"],ident,arguments["sha256"],arguments.get("revision_request_id"))
                        elif operation in PROVENANCE_READ_KINDS and isinstance(result,dict):
                            kind=PROVENANCE_READ_KINDS[operation]
                            ident=result["id"]
                            result=dict(result,provenance=self._provenance_decision(kind,ident))
                        elif operation=="get_artifact_delivery":
                            result=dict(result,provenance=self._provenance_decision("artifact",result["scope"]["artifact_id"]))
                        elif operation=="read_revision_draft" and result.get("exists"):
                            result=dict(result,provenance=self._provenance_decision("revision_draft",arguments["artifact_id"]+":"+arguments["base_sha256"],result["version"]))
                        elif operation=="review_learning_candidate":
                            result=dict(result,provenance=self._provenance_decision("learning_candidate",arguments["candidate_id"]))
                        if isinstance(result,dict) and operation in PROVENANCE_READ_OPERATIONS:
                            result=self._provenance_annotate(result)
                            result=dict(result,provenance_mode="qa_history_only" if self._qa_read else "ordinary_or_explicit_history",origin_assurance="unknown")
                            if self._qa_read: result["production_personalization_eligible"]=False
                        if operation=="export_tenant":
                            result=dict(result,current_eligibility=self._provenance_export())
                        if isinstance(result,list) and operation in PROVENANCE_READ_OPERATIONS:
                            result=self._provenance_annotate(result)
                        if operation in {"delete_designer_note","delete_project_source"}:
                            self._provenance_erase("designer_note" if operation=="delete_designer_note" else "project_source",arguments["note_id"] if operation=="delete_designer_note" else arguments["source_id"])
                        return result
                finally:
                    self._capture_state,self._qa_read=old_state,old_read
            if operation in PROVENANCE_PUBLIC_FLAG_OPERATIONS:
                wrapped.__signature__=signature.replace(parameters=list(signature.parameters.values())+[inspect.Parameter("exclude_from_personalization",inspect.Parameter.KEYWORD_ONLY,default=False,annotation=bool)])
            return wrapped
        setattr(cls,operation,make_wrapper(original,operation,signature))

@contextmanager
def _provenance__snapshot(store):
    started=not store._db.in_transaction
    if started: store._db.execute("BEGIN")
    try:
        yield
        if started: store._db.execute("COMMIT")
    except BaseException:
        if started: store._db.execute("ROLLBACK")
        raise
