# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded observations on exact normally applied methods. No text or verdict inference."""
import json
from collections import Counter, defaultdict

PROJECT_LIMIT = 4
TRACE_LIMIT = 64
EVENT_LIMIT = 128
STRUCTURAL = frozenset({"reference_fit", "brand_world", "optical_alignment", "reading_order"})


def project_window(store, project):
    params = (store.tenant_id, project)
    traces = list(store._db.execute(
        "SELECT id,artifact_id,supersedes_trace_id,status,json_extract(snapshot_json,'$.output.sha256') AS sha,"
        "json_extract(snapshot_json,'$.brief.text_sha256') AS brief,json_extract(snapshot_json,'$.task_type') AS task,"
        "json_extract(snapshot_json,'$.evaluation_ref') AS experiment,json_extract(snapshot_json,'$.learning_refs') AS methods,"
        "json_extract(snapshot_json,'$.production_stage') AS stage,json_extract(snapshot_json,'$.outcome') AS outcome,"
        "json_extract(snapshot_json,'$.decision_feedback_ref.feedback_id') AS decision FROM brain_design_traces "
        "WHERE tenant_id=? AND project_id=? ORDER BY created_project_revision DESC LIMIT ?", (*params, TRACE_LIMIT + 1)))
    events = list(store._db.execute(
        "SELECT entity_id,event_type,CASE WHEN event_type='revision_checks_reported' THEN json_extract(payload_json,'$.checks') END AS checks "
        "FROM brain_events WHERE tenant_id=? AND project_id=? ORDER BY event_id DESC LIMIT ?", (*params, EVENT_LIMIT + 1)))
    return {"traces": list(reversed(traces[:TRACE_LIMIT])), "events": events[:EVENT_LIMIT],
            "traces_truncated": len(traces) > TRACE_LIMIT, "events_truncated": len(events) > EVENT_LIMIT,
            "eligibility": {}, "feedback": {}}


def eligible(store, window, kind, ident):
    key = (kind, ident)
    if key not in window["eligibility"]:
        window["eligibility"][key] = store._provenance_decision(kind, ident)["production_personalization_eligible"]
    return window["eligibility"][key]


def units_for_method(store, window, method):
    from .store import REVISION_CHECKS
    experiment_bytes = {t["sha"] for t in window["traces"] if t["experiment"]}
    chains, units = {}, {}
    for trace in window["traces"]:
        if trace["status"] != "recorded" or trace["sha"] in experiment_bytes:
            continue
        key = (trace["brief"], trace["sha"])
        root = trace["supersedes_trace_id"] is None
        if root:
            if trace["task"] != method["scope"]["task_type"]:
                continue
            applied = any(r["decision"] == "applied" and r["id"] == method["id"] and r["version"] == method["version"]
                          and r["content_sha256"] == method["content_sha256"] for r in json.loads(trace["methods"] or "[]"))
            if not applied:
                continue
        elif trace["supersedes_trace_id"] not in chains or chains[trace["supersedes_trace_id"]][:2] != (key, trace["artifact_id"]):
            # Require the exact starting trace; a review alone does not establish an application.
            continue
        if not eligible(store, window, "design_trace", trace["id"]):
            continue
        unit = units.setdefault(key, {"leaves": {}, "stages": set(), "artifacts": set(), "checks": set(), "ever_rejected": False})
        if root:
            unit["stages"].add(trace["stage"] or "unclassified")
        unit["artifacts"].add(trace["artifact_id"])
        unit["leaves"].pop(trace["supersedes_trace_id"], None)
        outcome = None if trace["outcome"] == "unreviewed" else "unknown"
        if trace["decision"] and eligible(store, window, "feedback", trace["decision"]):
            if trace["outcome"] == "working_choice":
                unit["direction_chosen"] = True
                outcome = None
            else:
                outcome = {"final_selected": "accepted", "rejected": "rejected"}.get(trace["outcome"], "unknown")
        if outcome is None and not root:
            outcome = chains[trace["supersedes_trace_id"]][2]
        if outcome == "rejected":
            unit["ever_rejected"] = True
        chains[trace["id"]] = (key, trace["artifact_id"], outcome)
        unit["leaves"][trace["id"]] = outcome
    by_artifact = defaultdict(list)
    for unit in units.values():
        for artifact in unit["artifacts"]:
            by_artifact[artifact].append(unit)
    for event in window["events"] if units else ():
        if event["event_type"] != "revision_checks_reported":
            continue
        fid = event["entity_id"]
        if fid not in window["feedback"]:
            row = store._db.execute("SELECT artifact_id FROM brain_feedback WHERE tenant_id=? AND id=?", (store.tenant_id, fid)).fetchone()
            window["feedback"][fid] = row[0] if row else None
        artifact = window["feedback"][fid]
        if artifact in by_artifact and eligible(store, window, "feedback", fid):
            for unit in by_artifact[artifact]:
                unit["checks"].update(REVISION_CHECKS.intersection(json.loads(event["checks"] or "[]")))
    return units.values()


def production_outcomes(store, method, cache, *, brand=None, project=None):
    scope = method["scope"]
    brand = scope.get("client", brand)
    project = scope.get("project", project)
    projects = [project] if project else []
    more_projects = False
    if "project" not in scope and brand:
        recent = store._db.execute("SELECT id FROM brain_projects WHERE tenant_id=? AND brand_id=? ORDER BY updated_at DESC LIMIT ?",
                                   (store.tenant_id, brand, PROJECT_LIMIT + 1))
        chosen = list(dict.fromkeys([*projects, *(row[0] for row in recent)]))
        projects, more_projects = chosen[:PROJECT_LIMIT], len(chosen) > PROJECT_LIMIT
    buckets = {stage: {"units": 0, "accepted": 0, "rejected": 0, "unknown": 0,
                       "units_ever_explicitly_rejected": 0, "units_with_working_direction_chosen": 0,
                       "units_with_known_structural_corrections": 0, "correction_check_units": Counter()}
               for stage in ("first_draft", "revision", "other", "unclassified")}
    traces_cut = events_cut = False
    for pid in projects:
        if pid not in cache:
            cache[pid] = project_window(store, pid)
        window = cache[pid]
        traces_cut |= window["traces_truncated"]
        events_cut |= window["events_truncated"]
        for unit in units_for_method(store, window, method):
            stage = next(iter(unit["stages"])) if len(unit["stages"]) == 1 else "unclassified"
            bucket = buckets[stage]
            decisions = set(unit["leaves"].values()) - {None}
            bucket[next(iter(decisions)) if len(decisions) == 1 else "unknown"] += 1
            bucket["units"] += 1
            bucket["units_ever_explicitly_rejected"] += int(unit["ever_rejected"])
            bucket["units_with_working_direction_chosen"] += int(unit.get("direction_chosen", False))
            bucket["correction_check_units"].update(sorted(unit["checks"]))
            bucket["units_with_known_structural_corrections"] += int(bool(unit["checks"] & STRUCTURAL))
    return {"stages": buckets, "coverage": {"projects_examined": len(projects), "project_limit": PROJECT_LIMIT,
            "trace_limit_per_project": TRACE_LIMIT, "event_limit_per_project": EVENT_LIMIT,
            "other_projects_outside_window": more_projects, "older_traces_outside_window": traces_cut,
            "older_feedback_events_outside_window": events_cut, "brand_context_required": not (brand or project)},
            "unit": "distinct_registered_output_bytes_per_project_and_brief", "scope": "project" if "project" in scope else "context_brand",
            "basis": "eligible_recorded_applications_and_explicit_decisions_in_window",
            "stage_basis": "reported_on_original_trace", "causation_verified": False,
            "complete_job_capture_verified": False, "source_text_included": False}
