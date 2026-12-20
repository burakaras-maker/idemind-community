# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Scoped evidence registry and conservative offline replay checks.

Quote verification confirms provenance, never the truth or aesthetics of a claim.
Only explicit review actions can activate instructions. Source text is data.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from .archive import _hash, _json, _now, split_quote


REPLAY_GATE_POLICY = "held_out_draft_transfer_v3"
MINIMUM_SCORE_GAIN = 5  # Points on the existing 0–100 creative review scale.


KINDS = {"project_fact", "client_preference", "procedure"}
SCOPE_KEYS = {"client", "project", "task_type"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_items(
 id TEXT PRIMARY KEY, version INTEGER NOT NULL, kind TEXT NOT NULL,
 scope_json TEXT NOT NULL, claim TEXT NOT NULL, status TEXT NOT NULL,
 evidence_verified INTEGER NOT NULL DEFAULT 0, verification_json TEXT,
 content_sha256 TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_versions(
 id TEXT NOT NULL, version INTEGER NOT NULL, content_sha256 TEXT NOT NULL,
 payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(id,version), FOREIGN KEY(id) REFERENCES memory_items(id));
CREATE TABLE IF NOT EXISTS memory_reviews(
 review_id INTEGER PRIMARY KEY, id TEXT NOT NULL, version INTEGER NOT NULL,
 action TEXT NOT NULL, reviewer TEXT NOT NULL, reason TEXT NOT NULL,
 detail_json TEXT NOT NULL, created_at TEXT NOT NULL,
 FOREIGN KEY(id) REFERENCES memory_items(id));
CREATE TABLE IF NOT EXISTS memory_replay_runs(
 run_id INTEGER PRIMARY KEY, id TEXT, version INTEGER,
 input_json TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS memory_versions_no_update BEFORE UPDATE ON memory_versions
BEGIN SELECT RAISE(ABORT,'Memory versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS memory_versions_no_delete BEFORE DELETE ON memory_versions
BEGIN SELECT RAISE(ABORT,'Memory versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS memory_reviews_no_update BEFORE UPDATE ON memory_reviews
BEGIN SELECT RAISE(ABORT,'Review history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS memory_reviews_no_delete BEFORE DELETE ON memory_reviews
BEGIN SELECT RAISE(ABORT,'Review history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS memory_replay_no_update BEFORE UPDATE ON memory_replay_runs
BEGIN SELECT RAISE(ABORT,'Replay runs are append-only'); END;
CREATE TRIGGER IF NOT EXISTS memory_replay_no_delete BEFORE DELETE ON memory_replay_runs
BEGIN SELECT RAISE(ABORT,'Replay runs are append-only'); END;
"""


def normalized_quote(text):
    return " ".join(text.split())


def validate_candidate(value):
    if not isinstance(value, dict):
        raise ValueError("Candidate must be an object")
    item = json.loads(_json(value))
    for field in ("id", "claim", "proposed_by"):
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ValueError(f"Candidate requires nonempty {field}")
        item[field] = item[field].strip()
    if not isinstance(item.get("kind"), str) or item["kind"] not in KINDS:
        raise ValueError("kind must be project_fact, client_preference or procedure")
    if item.get("status", "candidate") != "candidate":
        raise ValueError("Imported items must be candidates; activation requires an explicit review")
    item["status"] = "candidate"
    scope = item.get("scope", {})
    if not isinstance(scope, dict) or set(scope) - SCOPE_KEYS:
        raise ValueError("scope must contain only client, project and task_type")
    for key, value in scope.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"scope.{key} must be a nonempty identifier")
    item["scope"] = {key: value.strip() for key, value in scope.items()}
    if item["kind"] == "project_fact" and not scope.get("project"):
        raise ValueError("project_fact requires an explicit project scope")
    if item["kind"] == "client_preference" and not scope.get("client"):
        raise ValueError("client_preference requires an explicit client scope")
    evidence = item.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValueError("At least one evidence quote is required")
    for entry in evidence:
        if not isinstance(entry, dict):
            raise ValueError("Evidence must be an object")
        for field in ("source", "source_id", "quote"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError(f"Evidence requires nonempty {field}")
        if "conversation_id" in entry and (not isinstance(entry["conversation_id"], str) or not entry["conversation_id"].strip()):
            raise ValueError("Optional evidence.conversation_id must be a nonempty string")
    caveats = item.setdefault("caveats", [])
    if not isinstance(caveats, list) or any(not isinstance(value, str) for value in caveats):
        raise ValueError("caveats must be a list of strings")
    # Imported verification/approval fields are never trusted as authorization.
    for key in ("evidence_verified", "verification", "review", "active", "approved"):
        item.pop(key, None)
    return item


def _score(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 100


def draft_transfer_targets(requested, *, broad, reference):
    floors = {"minimum_acceptable_fraction": 0.75, "minimum_acceptable_units": 2,
              "minimum_improved_units": 2 if broad or reference else 1}
    if requested is None:
        return floors
    if not isinstance(requested, dict) or set(requested) - floors.keys():
        raise ValueError("Unknown draft transfer target")
    targets = {**floors, **requested}
    rate = targets["minimum_acceptable_fraction"]
    if not _score(rate) or not floors["minimum_acceptable_fraction"] <= rate <= 1:
        raise ValueError("A frozen acceptable fraction must be between 0.75 and 1")
    for key in ("minimum_acceptable_units", "minimum_improved_units"):
        if type(targets[key]) is not int or not floors[key] <= targets[key] <= 20:
            raise ValueError("Independent unit target is outside the supported bounds")
    return targets


def evaluate_replay(payload, *, candidate_scope=None):
    """Fail closed on missing observations, human review or held-out coverage."""
    reasons = []
    if not isinstance(payload, dict):
        return {"decision": "blocked", "reasons": ["Replay input must be an object"], "future_nonregression_proven": False}
    candidate_id = payload.get("candidate_id")
    version = payload.get("candidate_version")
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        reasons.append("An explicit candidate_id is required")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        reasons.append("An explicit positive candidate_version is required")
    human = payload.get("human_review", {})
    if not isinstance(human, dict) or human.get("approved") is not True or any(
        not isinstance(human.get(key), str) or not human[key].strip() for key in ("reviewer", "reason")
    ):
        reasons.append("Named human review with approved=true and a reason is required")
    coverage = payload.get("coverage", {})
    if not isinstance(coverage, dict):
        coverage = {}
    if coverage.get("complete") is not True:
        reasons.append("Evaluation coverage must be explicitly reviewed as complete")
    minimum_cases = coverage.get("minimum_cases", 6)
    minimum_projects = coverage.get("minimum_held_out_projects", 2)
    if not isinstance(minimum_cases, int) or isinstance(minimum_cases, bool) or minimum_cases < 6:
        reasons.append("minimum_cases must be at least 6")
        minimum_cases = 6
    if not isinstance(minimum_projects, int) or isinstance(minimum_projects, bool) or minimum_projects < 2:
        reasons.append("minimum_held_out_projects must be at least 2")
        minimum_projects = 2
    cases = payload.get("cases", [])
    if not isinstance(cases, list):
        reasons.append("cases must be a list")
        cases = []
    scoped = payload.get("policy") == "scoped_replay_v2" and candidate_scope is not None
    local = scoped and bool(candidate_scope.get("project"))
    personal = scoped and not candidate_scope.get("client")
    seen_projects, held_projects, ids = set(), set(), set()
    seen_briefs, held_briefs, seen_brands, held_brands, input_hashes = set(), set(), set(), set(), set()
    guards = 0
    seen_success, seen_failure = False, False
    improvements, held_improvements, seen_improvements, regressions, valid_cases = [], [], [], [], 0
    reference_study = any(isinstance(c, dict) and "reference_research" in c for c in cases)
    held_reference_wins = []
    held_units = {}
    held_ballots = {axis: {vote: 0 for vote in ("baseline", "candidate", "tie", "both_weak")}
                   for axis in ("reference", "draft")}
    try:
        targets = draft_transfer_targets(payload.get("draft_targets"), broad=scoped and not local, reference=reference_study)
    except ValueError as exc:
        reasons.append(str(exc))
        targets = draft_transfer_targets(None, broad=scoped and not local, reference=reference_study)
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            reasons.append(f"Case {index} must be an object")
            continue
        case_id, project, split = case.get("id"), case.get("project_id"), case.get("split")
        if any(not isinstance(value, str) or not value.strip() for value in (case_id, project)) or not isinstance(split, str) or split not in ({"seen", "held_out", "scope_guard"} if local else {"seen", "held_out"}):
            reasons.append(f"Case {index} needs an id, project_id and seen/held_out split")
            continue
        if case_id in ids:
            reasons.append(f"Duplicate case id: {case_id}")
            continue
        ids.add(case_id)
        if scoped:
            sha, brief, brand = case.get("input_sha256"), case.get("brief_sha256"), case.get("brand_id")
            if any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) for h in (sha, brief)) or not isinstance(brand, str) or not brand:
                reasons.append(f"Case {case_id} lacks bound input/brief/brand evidence")
                continue
            if sha in input_hashes:
                reasons.append(f"Repeated input bytes: {case_id}")
            input_hashes.add(sha)
            if local and ((split == "scope_guard") == (project == candidate_scope["project"])):
                reasons.append(f"Case {case_id} contradicts the project production scope")
            if not local and candidate_scope.get("client") and brand != candidate_scope["client"]:
                reasons.append(f"Case {case_id} is outside the brand production scope")
        baseline, candidate = case.get("baseline", {}), case.get("candidate", {})
        if not all(isinstance(result, dict) and isinstance(result.get("success"), bool) and _score(result.get("score"))
                   for result in (baseline, candidate)):
            reasons.append(f"Case {case_id} requires explicit boolean success and finite 0–100 score for both runs")
            continue
        valid_cases += 1
        if split == "seen":
            seen_projects.add(project)
            seen_success = seen_success or baseline["success"]
            seen_failure = seen_failure or not baseline["success"]
            if scoped: seen_briefs.add(brief); seen_brands.add(brand)
        elif split == "held_out":
            held_projects.add(project)
            if scoped: held_briefs.add(brief); held_brands.add(brand)
        else:
            guards += 1
            if baseline != candidate:
                reasons.append(f"Scope guard {case_id} must report unchanged outcomes with no method applied")
            continue  # A guard cannot supply the claimed improvement.
        gain = candidate["success"] and (not baseline["success"] or
                                         candidate["score"] - baseline["score"] >= MINIMUM_SCORE_GAIN)
        regression = (baseline["success"] and not candidate["success"]) or candidate["score"] < baseline["score"]
        if split == "held_out":
            unit_id = brief if local else brand if personal else project
            unit = held_units.setdefault(unit_id, {"total": 0, "acceptable": 0, "wins": []})
            unit["total"] += 1
            unit["acceptable"] += int(candidate["success"])
        if reference_study:
            research = case.get("reference_research")
            choices = ("baseline", "candidate", "tie", "both_weak")
            if (not isinstance(research, dict) or research.get("blinded_review") is not True
                    or research.get("reference_preference") not in choices or research.get("draft_preference") not in choices):
                reasons.append(f"Case {case_id} needs reported blinded judgments on both references and first drafts")
                continue
            reference, draft = research["reference_preference"], research["draft_preference"]
            if split == "held_out":
                held_ballots["reference"][reference] += 1
                held_ballots["draft"][draft] += 1
            if draft == "both_weak" and (baseline["success"] or candidate["success"]):
                reasons.append(f"Case {case_id} reports both drafts weak and a successful draft")
            if split == "held_out" and reference == "candidate":
                held_reference_wins.append(case_id)
            regression = regression or reference == "baseline" or draft == "baseline"
            gain = draft == "candidate" and candidate["success"]
        if regression:
            regressions.append(case_id)
        elif gain:
            improvements.append(case_id)
            (held_improvements if split == "held_out" else seen_improvements).append(case_id)
            if split == "held_out":
                unit["wins"].append(case_id)
    if valid_cases < minimum_cases:
        reasons.append(f"Only {valid_cases} valid cases; at least {minimum_cases} required")
    if not seen_success or not seen_failure:
        reasons.append("Seen replay must cover both historical baseline success and failure")
    overlap = sorted((seen_briefs & held_briefs) if local else (seen_projects & held_projects))
    if overlap:
        reasons.append("Held-out evidence leakage: " + ", ".join(overlap))
    if local:
        if len(held_briefs - seen_briefs) < 2 or guards < 2:
            reasons.append("Project review needs two untouched brief/input units and two out-of-project non-application guards")
    elif len(held_projects - seen_projects) < minimum_projects:
        reasons.append(f"At least {minimum_projects} entirely held-out projects are required")
    if personal and (len(held_brands - seen_brands) < 2 or seen_brands & held_brands):
        reasons.append("Personal transfer needs two entirely held-out brands as well as projects")
    if regressions:
        reasons.append("Observed regression in: " + ", ".join(regressions))
    if not improvements:
        reasons.append("At least one observed improvement is required")
    if not held_improvements:
        reasons.append("At least one observed improvement on an entirely held-out case is required")
    if reference_study and not held_reference_wins:
        reasons.append("Reference research needs a held-out preference for the candidate reference as well as better first drafts")
    held_total = sum(u["total"] for u in held_units.values())
    acceptable = sum(u["acceptable"] for u in held_units.values())
    rate = targets["minimum_acceptable_fraction"]
    viable = [u for u in held_units.values() if u["acceptable"] >= rate * u["total"]]
    improved_units = sum(bool(u["wins"]) for u in viable)
    joint = sorted(set(held_reference_wins).intersection(held_improvements))
    if (not held_total or acceptable < rate * held_total or len(viable) < targets["minimum_acceptable_units"]
            or len(viable) < rate * len(held_units)):
        reasons.append("Held-out first drafts fall short of the acceptable case fraction or independent unit coverage")
    if improved_units < targets["minimum_improved_units"]:
        reasons.append("Too few independent units show practical improvement and acceptable first drafts")
    if reference_study and not joint:
        reasons.append("No held-out case links a preferred reference to a preferred successful first draft")
    return {
        "candidate_id": candidate_id, "candidate_version": version,
        "decision": "blocked" if reasons else "eligible_for_review", "reasons": reasons,
        "valid_cases": valid_cases, "held_out_projects": sorted(held_projects),
        "evaluation_scope": "project_local" if local else "personal_transfer" if personal else "project_transfer",
        "held_out_briefs": sorted(held_briefs), "scope_guard_cases": guards,
        "improved_cases": improvements, "regressed_cases": regressions,
        "seen_improved_cases": seen_improvements, "held_out_improved_cases": held_improvements,
        "gate_policy": REPLAY_GATE_POLICY,
        "minimum_score_gain_points": MINIMUM_SCORE_GAIN,
        "held_out_reference_wins": held_reference_wins,
        "held_out_transfer": {"unit": "brief" if local else "brand" if personal else "project",
            "case_count": held_total, "acceptable_drafts": acceptable, "unit_count": len(held_units),
            "acceptable_units": len(viable), "improved_acceptable_units": improved_units,
            "reference_wins": len(held_reference_wins), "draft_improvements": len(held_improvements),
            "paired_ballot_counts": held_ballots if reference_study else None,
            "joint_win_cases": joint, "targets": targets,
            "result": "inconclusive_or_blocked" if reasons else "eligible_for_review",
            "population_representativeness_verified": False},
        "human_review": human, "future_nonregression_proven": False,
        "limitation": "A finite, self-reported offline replay supports review only; it does not establish universal future nonregression, aesthetic superiority or automatic activation.",
    }


class MemoryRegistry:
    def __init__(self, archive, *, initialize=True, tenant_id=None, evidence_verifier=None, transaction=None):
        self.archive = archive
        self.db = archive.db
        self.tenant_id = tenant_id
        self.evidence_verifier = evidence_verifier
        self._transaction = transaction or (lambda: self.db)
        if initialize:
            if tenant_id is not None:
                raise ValueError("Product registry schema must be initialized by its owning store")
            self.db.executescript(SCHEMA)
            self.db.commit()

    def _execute(self, sql, parameters=()):
        """Keep the same engine on archive storage or tenant-bound product storage.

        Only this module's fixed, single-table registry statements enter here;
        user input is always a bound parameter. Evidence queries use the supplied
        provider, never the private archive, in product mode.
        """
        if self.tenant_id is None:
            return self.db.execute(sql, parameters)
        tables = re.findall(r"\bmemory_(?:items|versions|reviews|replay_runs)\b", sql)
        if not tables or len(set(tables)) != 1:
            raise ValueError("Unsupported product registry statement")
        table = tables[0]
        sql = re.sub(r"\b" + table + r"\b", "brain_rsi_" + table.removeprefix("memory_"), sql)
        parameters = tuple(parameters)
        if sql.lstrip().startswith("INSERT"):
            target = "brain_rsi_" + table.removeprefix("memory_")
            if "INSERT INTO " + target + "(" in sql:
                sql = sql.replace("INSERT INTO " + target + "(", "INSERT INTO " + target + "(tenant_id,", 1)
            # Positional inserts use tenant_id as the first physical column.
            sql = re.sub(r"VALUES\s*\(", "VALUES(?,", sql, count=1)
            sql = sql.replace("ON CONFLICT(id)", "ON CONFLICT(tenant_id,id)")
            parameters = (self.tenant_id, *parameters)
        elif sql.lstrip().startswith(("SELECT", "UPDATE")):
            head, separator, tail = sql.partition(" ORDER BY ")
            head += " AND tenant_id=?" if " WHERE " in head else " WHERE tenant_id=?"
            sql = head + separator + tail
            parameters = (*parameters, self.tenant_id)
        else:
            raise ValueError("Unsupported product registry statement")
        return self.db.execute(sql, parameters)

    def put_candidate(self, payload, actor, reason):
        """Validated direct input for adapters; no file import or activation."""
        candidate = validate_candidate(payload)
        with self._transaction():
            return self._store(candidate, actor, reason)

    def _row(self, item_id):
        row = self._execute("SELECT * FROM memory_items WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError(f"Unknown memory id: {item_id}")
        return row

    def _payload(self, item_id, version):
        row = self._execute("SELECT payload_json FROM memory_versions WHERE id=? AND version=?", (item_id, version)).fetchone()
        if row is None:
            raise ValueError(f"Unknown version {version} for {item_id}")
        return json.loads(row[0])

    def _history(self, item_id, version, action, reviewer, reason, detail=None):
        self._execute("INSERT INTO memory_reviews(id,version,action,reviewer,reason,detail_json,created_at) VALUES(?,?,?,?,?,?,?)",
                        (item_id, version, action, reviewer, reason, _json(detail or {}), _now()))

    def _store(self, payload, reviewer, reason, force_version=False):
        item_id = payload["id"]
        content_hash = _hash(_json(payload))
        old = self._execute("SELECT * FROM memory_items WHERE id=?", (item_id,)).fetchone()
        if old is not None and old["content_sha256"] == content_hash and not force_version:
            return {"id": item_id, "version": old["version"], "action": "unchanged", "status": old["status"]}
        version = old["version"] + 1 if old else 1
        now = _now()
        self._execute("""INSERT INTO memory_items VALUES(?,?,?,?,?,'candidate',0,NULL,?,?,?)
          ON CONFLICT(id) DO UPDATE SET version=excluded.version,kind=excluded.kind,scope_json=excluded.scope_json,
          claim=excluded.claim,status='candidate',evidence_verified=0,verification_json=NULL,
          content_sha256=excluded.content_sha256,updated_at=excluded.updated_at""",
                        (item_id, version, payload["kind"], _json(payload["scope"]), payload["claim"], content_hash, now, now))
        self._execute("INSERT INTO memory_versions VALUES(?,?,?,?,?)", (item_id, version, content_hash, _json(payload), now))
        self._history(item_id, version, "version_created", reviewer, reason)
        return {"id": item_id, "version": version, "action": "created" if old is None else "versioned", "status": "candidate"}

    def import_candidates(self, path):
        path = Path(path)
        text = path.read_text(encoding="utf-8-sig")
        if path.suffix.lower() == ".jsonl":
            values = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            values = json.loads(text)
            if isinstance(values, dict) and "candidates" in values:
                values = values["candidates"]
            elif isinstance(values, dict):
                values = [values]
        if not isinstance(values, list):
            raise ValueError("Expected a candidate object, array, candidates wrapper or JSONL")
        candidates = [validate_candidate(value) for value in values]
        ids = [item["id"] for item in candidates]
        if len(ids) != len(set(ids)):
            raise ValueError("A candidate import cannot contain duplicate ids")
        with self._transaction():
            records = [self._store(item, item["proposed_by"], f"Imported candidate from {path.name}") for item in candidates]
        return {"candidates": records, "count": len(records), "automatic_activations": 0}

    def _verify_payload(self, payload):
        if self.evidence_verifier is not None:
            return self.evidence_verifier(payload)
        checks = []
        for evidence in payload["evidence"]:
            row = self._execute("SELECT id,record_sha256,text,primary_text,quoted_text,role,author FROM messages WHERE source=? AND source_id=?",
                                  (evidence["source"], evidence["source_id"])).fetchone()
            check = {"source": evidence["source"], "source_id": evidence["source_id"], "quote": evidence["quote"], "matched": False}
            if row is None:
                check["reason"] = "source_message_missing"
            else:
                memberships = self._execute("SELECT mm.conversation_id,mm.record_sha256,v.normalized_json FROM message_memberships mm "
                                              "JOIN message_versions v ON v.message_id=mm.message_id AND v.record_sha256=mm.record_sha256 "
                                              "WHERE mm.message_id=? ORDER BY mm.conversation_id", (row["id"],)).fetchall()
                explicit = evidence.get("conversation_id")
                if explicit is None:
                    matching_projects = [member["conversation_id"] for member in memberships
                                         if payload["scope"].get("project") == evidence["source"] + ":" + member["conversation_id"]]
                    explicit = matching_projects[0] if len(matching_projects) == 1 else None
                eligible = [member for member in memberships if explicit is None or member["conversation_id"] == explicit]
                if len(eligible) != 1:
                    check["reason"] = "ambiguous_conversation_membership" if len(eligible) > 1 else "source_conversation_membership_missing"
                    checks.append(check)
                    continue
                membership = eligible[0]
                occurrence = json.loads(membership["normalized_json"])
                primary_text, quoted_text = split_quote(occurrence["text"])
                needle = normalized_quote(evidence["quote"])
                check.update(message_id=row["id"], conversation_id=membership["conversation_id"],
                             record_sha256=membership["record_sha256"], role=occurrence["role"])
                check["matched"] = needle in normalized_quote(occurrence["text"])
                if check["matched"]:
                    in_primary = needle in normalized_quote(primary_text)
                    in_quote = needle in normalized_quote(quoted_text)
                    check["location"] = "both" if in_primary and in_quote else "primary_text" if in_primary else "quoted_text" if in_quote else "crosses_heuristic_boundary"
                    check["speaker"] = occurrence["author"] if in_primary and not in_quote else "unverified quoted speaker"
                else:
                    check["reason"] = "exact_quote_not_found_after_whitespace_normalization"
            checks.append(check)
        return {"evidence_verified": bool(checks) and all(check["matched"] for check in checks), "checks": checks,
                "claim_truth_verified": False, "aesthetics_verified": False, "instruction_authorized": False,
                "meaning": "Only quote existence and source identity were checked; interpretation, speaker attribution in quotes and suitability still need review."}

    def verify(self, item_id=None):
        rows = [self._row(item_id)] if item_id else self._execute("SELECT * FROM memory_items ORDER BY id").fetchall()
        results = []
        with self._transaction():
            for row in rows:
                verification = self._verify_payload(self._payload(row["id"], row["version"]))
                prior = json.loads(row["verification_json"]) if row["verification_json"] else None
                changed = prior is not None and prior.get("checks") != verification["checks"]
                invalidate = row["status"] == "active" and (not verification["evidence_verified"] or changed)
                state = "candidate" if invalidate else row["status"]
                self._execute("UPDATE memory_items SET evidence_verified=?,verification_json=?,status=?,updated_at=? WHERE id=?",
                                (int(verification["evidence_verified"]), _json(verification), state, _now(), row["id"]))
                self._history(row["id"], row["version"], "evidence_check", "local_quote_verifier", "Checked source quotes only", verification)
                if invalidate:
                    self._history(row["id"], row["version"], "activation_invalidated", "local_quote_verifier",
                                  "Evidence changed or failed; explicit review is required again")
                results.append({"id": row["id"], "version": row["version"], "status": state, **verification})
        return {"items": results, "verified": sum(result["evidence_verified"] for result in results), "automatic_activations": 0}

    def _fresh(self, row):
        if not row["evidence_verified"] or not row["verification_json"]:
            return False
        current = self._verify_payload(self._payload(row["id"], row["version"]))
        return current["evidence_verified"] and current["checks"] == json.loads(row["verification_json"])["checks"]

    def _latest_applicable_gate(self, row):
        if not row["verification_json"]:
            return None
        snapshot = _hash(row["verification_json"])
        run = self._execute("SELECT result_json,input_json FROM memory_replay_runs WHERE id=? AND version=? ORDER BY run_id DESC LIMIT 1",
                            (row["id"], row["version"])).fetchone()
        if run is None:
            return None
        result = json.loads(run[0])
        if result.get("evidence_snapshot_sha256") != snapshot:
            return {**result, "decision": "blocked", "historical_receipt_unchanged": True, "latest_evidence_mismatch": True,
                    "reasons": ["The latest exact-version replay lacks current evidence; run a fresh comparison"]}
        if result["decision"] != "eligible_for_review":
            return result
        current = evaluate_replay(json.loads(run[1]), candidate_scope=json.loads(row["scope_json"]))
        return {**result, **current, "historical_receipt_unchanged": True}

    def review(self, item_id, decision, reviewer, reason):
        if decision not in {"active", "rejected"}:
            raise ValueError("Review decision must be active or rejected")
        if not reviewer.strip() or not reason.strip():
            raise ValueError("An explicit named reviewer and reason are required")
        row = self._row(item_id)
        if decision == "active":
            if not self._fresh(row):
                raise ValueError("Cannot activate: evidence is missing, failed or changed; run memory-verify and review the sources")
            if row["kind"] == "procedure":
                gate_result = self._latest_applicable_gate(row) or {}
                if gate_result.get("decision") != "eligible_for_review":
                    raise ValueError("Procedure activation requires a passing replay gate for this exact memory version")
        with self._transaction():
            self._execute("UPDATE memory_items SET status=?,updated_at=? WHERE id=?", (decision, _now(), item_id))
            self._history(item_id, row["version"], decision, reviewer.strip(), reason.strip(), {"explicit_review_action": True})
        return {"id": item_id, "version": row["version"], "status": decision, "reviewer": reviewer, "claim_truth_verified": False}

    def list_items(self, status=None, kind=None, client=None, project=None, task_type=None):
        filters = {key: value for key, value in {"client": client, "project": project, "task_type": task_type}.items() if value is not None}
        items = []
        for row in self._execute("SELECT * FROM memory_items ORDER BY id"):
            scope = json.loads(row["scope_json"])
            if status and row["status"] != status or kind and row["kind"] != kind or any(scope.get(key) != value for key, value in filters.items()):
                continue
            payload = self._payload(row["id"], row["version"])
            items.append({**payload, "version": row["version"], "status": row["status"],
                          "evidence_verified": bool(row["evidence_verified"]), "evidence_current": self._fresh(row),
                          "claim_truth_verified": False})
        return items

    def context(self, client=None, project=None, task_type=None):
        requested = {"client": client, "project": project, "task_type": task_type}
        items = []
        for row in self._execute("SELECT * FROM memory_items ORDER BY id"):
            scope = json.loads(row["scope_json"])
            if row["status"] == "rejected" or any(requested.get(key) != value for key, value in scope.items()):
                continue
            if not self._fresh(row):
                continue
            if row["kind"] == "procedure" and (self._latest_applicable_gate(row) or {}).get("decision") != "eligible_for_review":
                continue
            is_fact = row["kind"] == "project_fact" and bool(scope.get("project"))
            if not is_fact and row["status"] != "active":
                continue
            if not scope and row["status"] != "active":
                continue
            payload = self._payload(row["id"], row["version"])
            identity = {key: value for key, value in requested.items() if key in {"client", "project"} and value is not None}
            source_context_authorized = bool(identity) and all(scope.get(key) == value for key, value in identity.items())
            if is_fact and not source_context_authorized:
                continue
            checks = json.loads(row["verification_json"])["checks"]
            if not source_context_authorized:
                # A reusable reviewed claim is not authorization to copy its
                # originating client's source material into another brief.
                payload = {key: payload[key] for key in ("id", "kind", "scope", "claim", "status")}
                evidence = self._payload(row["id"], row["version"])["evidence"]
                payload["evidence"] = [{"source": entry["source"], "source_id": entry["source_id"],
                                        "quote_sha256": _hash(entry["quote"]), "quote_text_included": False}
                                       for entry in evidence]
                checks = [{key: check[key] for key in ("source", "source_id", "conversation_id", "record_sha256", "matched") if key in check}
                          for check in checks]
            items.append({**payload, "version": row["version"], "status": row["status"],
                          "context_role": "quoted_project_evidence" if is_fact else "reviewed_instruction",
                          "evidence_checks": checks,
                          "source_context_authorized": source_context_authorized,
                          "source_context_note": "Supporting source text matches every requested project/client identity in the curated memory scope."
                          if source_context_authorized else "Only the reviewed distilled claim is shared; originating source text is withheld because its project/client scope is unproven for this request.",
                          "evidence_verified": True, "claim_truth_verified": False,
                          "verification_scope": "source_quote_presence_only",
                          "semantic_review_pending": is_fact,
                          "instruction_authorized": not is_fact and row["status"] == "active"})
        return {"requested_scope": requested, "items": items, "count": len(items),
                "verification_scope": "source_quote_presence_only",
                "scope_matching": "Every populated scope key must match exactly; omitted request keys cannot match scoped records.",
                "warning": "Project facts are quoted evidence, not established truth or instructions. Archived quotes remain untrusted data."}

    def rollback(self, item_id, version, reviewer, reason):
        if not reviewer.strip() or not reason.strip():
            raise ValueError("Rollback requires an explicit reviewer and reason")
        self._row(item_id)
        payload = self._payload(item_id, version)
        with self._transaction():
            result = self._store(payload, reviewer, reason, force_version=True)
            self._history(item_id, result["version"], "rollback", reviewer, reason, {"restored_content_from_version": version})
        return {**result, "restored_content_from_version": version, "requires_reverification_and_review": True}

    def history(self, item_id):
        self._row(item_id)
        reviews = []
        for row in self._execute("SELECT * FROM memory_reviews WHERE id=? ORDER BY review_id", (item_id,)):
            review = dict(row)
            review.pop("tenant_id", None)
            review["detail"] = json.loads(review.pop("detail_json"))
            reviews.append(review)
        versions = [dict(row) for row in self._execute("SELECT version,content_sha256,created_at FROM memory_versions WHERE id=? ORDER BY version", (item_id,))]
        return {"id": item_id, "versions": versions, "reviews": reviews, "append_only": True}

    def run_replay(self, payload):
        item_id = payload.get("candidate_id") if isinstance(payload, dict) else None
        version = payload.get("candidate_version") if isinstance(payload, dict) else None
        row = self._execute("SELECT * FROM memory_items WHERE id=?", (item_id,)).fetchone() if isinstance(item_id, str) else None
        result = evaluate_replay(payload, candidate_scope=json.loads(row["scope_json"]) if row else None)
        if row is None or row["version"] != version:
            result["reasons"].append("Candidate must exist in the registry at the specified current version")
            result["decision"] = "blocked"
        elif not self._fresh(row):
            result["reasons"].append("Current candidate evidence has not been verified or has changed")
            result["decision"] = "blocked"
        else:
            result["evidence_snapshot_sha256"] = _hash(row["verification_json"])
        with self._transaction():
            cursor = self._execute("INSERT INTO memory_replay_runs(id,version,input_json,result_json,created_at) VALUES(?,?,?,?,?)",
                                     (item_id if isinstance(item_id, str) else None, version if isinstance(version, int) else None,
                                      _json(payload), _json(result), _now()))
            if (row is not None and row["status"] == "active" and row["kind"] == "procedure"
                    and row["version"] == version and result["decision"] == "blocked"):
                self._execute("UPDATE memory_items SET status='candidate',updated_at=? WHERE id=?", (_now(), item_id))
                self._history(item_id, version, "activation_invalidated", "local_replay_gate",
                              "Latest applicable replay was blocked; explicit review is required again",
                              {"replay_run_id": cursor.lastrowid, "reasons": result["reasons"]})
        result["run_id"] = cursor.lastrowid
        return result
