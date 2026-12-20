# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Read-only, tenant-scoped counts of observed design work.

Counts describe Idemind records, not customer approval, time spent, or a census of chats.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
import json
from math import ceil
import sqlite3
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import BrainStoreError, REVISION_CHECKS, _read_snapshot

RECORD_LIMIT = 1000
SQL_INSTRUCTIONS = 12000000
METRICS = (
    "active_projects", "started_projects", "registered_outputs", "registered_outputs_with_trace", "traced_outputs", "revision_requests", "correction_reports",
    "rejected_outputs", "reopened_outputs", "first_drafts", "first_drafts_reviewed",
    "first_drafts_selected", "first_draft_directions_chosen", "first_drafts_mature", "first_drafts_reviewed_7d",
    "first_drafts_selected_7d", "document_reviews", "document_reviews_with_failures",
)


class WindowTooLarge(Exception):
    pass


def _rows(store, statement, params, limit, source):
    rows = store._db.execute(statement + " LIMIT ?", (*params, limit + 1)).fetchall()
    if len(rows) > limit:
        raise WindowTooLarge(source)
    return rows


def _zone(name):
    if not isinstance(name, str) or not name or len(name) > 100:
        raise BrainStoreError("validation_error", "Choose a supported IANA time zone")
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise BrainStoreError("validation_error", "Choose a supported IANA time zone") from exc


class _ReadIndex:
    """Exact lookup keys for one tenant in this read transaction; retain no record bodies."""

    def __init__(self, store, ids, projects, limit):
        self.store = store
        self.first_event = dict.fromkeys(ids)
        self.origins = {ident: [] for ident in ids}
        self.bases = {}
        self.facts = {}
        self.fact_limit = min(12000, max(1000, 4 * limit))
        if not ids:
            return
        keys = json.dumps(sorted(ids))
        values = (store.tenant_id, keys)
        for row in store._db.execute("""
                SELECT e.entity_id, MIN(e.event_id)
                  FROM brain_events e
                  JOIN brain_artifacts a ON a.tenant_id=e.tenant_id AND a.id=e.entity_id AND a.project_id=e.project_id
                 WHERE e.tenant_id=? AND e.entity_type='artifact' AND e.revision=1
                   AND e.event_type='artifact_version_created'
                   AND e.entity_id IN (SELECT value FROM json_each(?))
                   AND e.project_id IN (SELECT value FROM json_each(?))
                 GROUP BY e.entity_id""", (*values, json.dumps(sorted(projects)))):
            self.first_event[row[0]] = row[1]
        # Invalidated and evaluation traces must be included here. The existing
        # provenance evaluator decides eligibility after following the same edges.
        rows = _rows(store, """
                SELECT artifact_id,id,revision FROM brain_design_traces
                 WHERE tenant_id=? AND artifact_id IN (SELECT value FROM json_each(?))""",
                values,limit,"artifact_origins")
        for artifact_id,trace_id,revision in rows:
            self.origins[artifact_id].append((trace_id,revision))

    def declared_base(self, row):
        key = row["id"]
        if key not in self.bases:
            event = self.store._db.execute("""
                SELECT payload_json FROM brain_events
                 WHERE event_id=? AND tenant_id=? AND project_id=? AND entity_id=?
                   AND entity_type='artifact' AND revision=1 AND event_type='artifact_version_created'""",
                (self.first_event[key], self.store.tenant_id, row["project_id"], key)).fetchone()
            metadata = self.store._artifact_design_version(row,event=event or {})
            self.bases[key] = metadata["base"] if metadata else None
        return self.bases[key]


def _trace_rows(store, keys, end, limit):
    # Select just the project/digest pairs active in this window, including older
    # traces on the same bytes. Those rows prevent a new alias from resetting a
    # cohort or turning an evaluation sample into a production observation.
    if not keys:
        return []
    return _rows(store, """
        SELECT t.project_id, a.sha256, t.id, t.created_at, t.created_project_revision,
               t.supersedes_trace_id, t.artifact_id,
               json_extract(t.snapshot_json,'$.brief.text_sha256') AS brief,
               json_extract(t.snapshot_json,'$.production_stage') AS stage,
               json_extract(t.snapshot_json,'$.outcome') AS outcome,
               json_extract(t.snapshot_json,'$.decision_feedback_ref.feedback_id') AS feedback,
               json_type(t.snapshot_json,'$.evaluation_ref') = 'object' AS experiment,
               json_extract(t.snapshot_json,'$.document_review.traits.series.status') AS series,
               json_extract(t.snapshot_json,'$.document_review.traits.captions.status') AS captions,
               json_extract(t.snapshot_json,'$.document_review.traits.finishing_zones.status') AS finishing,
               json_extract(t.snapshot_json,'$.document_review.traits.source_treatment.status') AS treatment,
               json_type(t.snapshot_json,'$.document_review') = 'object' AS reviewed
          FROM brain_design_traces t
          JOIN brain_artifacts a ON a.tenant_id=t.tenant_id AND a.id=t.artifact_id AND a.project_id=t.project_id
         WHERE t.tenant_id=? AND t.status='recorded' AND t.created_at<=?
           AND (t.project_id,a.sha256) IN
               (SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))
         ORDER BY t.created_at,t.created_project_revision,t.id""",
        (store.tenant_id, end, json.dumps(sorted(keys))),limit,"relevant_trace_history")


def _measure(store, window, cutoff, zone, buckets, limit):
    tenant = store.tenant_id
    start, end = window.isoformat(), cutoff.isoformat()
    starts = _rows(store, """
        SELECT id,created_at FROM brain_projects
         WHERE tenant_id=? AND created_at>=? AND created_at<=?""", (tenant,start,end),limit,"project_starts")
    files = _rows(store, """
        SELECT id,project_id,sha256,created_at FROM brain_artifacts
         WHERE tenant_id=? AND created_at>=? AND created_at<=?""", (tenant,start,end),limit,"registered_files")
    requests = _rows(store, """
        SELECT id,project_id,artifact_id,artifact_sha256 AS sha256,created_at FROM brain_workspace_requests
         WHERE tenant_id=? AND created_at>=? AND created_at<=?""",
        (tenant,window.timestamp(),cutoff.timestamp()),limit,"revision_requests")
    recent = _rows(store, """
        SELECT DISTINCT t.project_id,a.sha256 FROM brain_design_traces t
          JOIN brain_artifacts a ON a.tenant_id=t.tenant_id AND a.id=t.artifact_id AND a.project_id=t.project_id
         WHERE t.tenant_id=? AND t.status='recorded' AND t.created_at>=? AND t.created_at<=?""", (tenant,start,end),limit,"traced_files")
    corrections = _rows(store, """
        SELECT e.entity_id AS id, f.project_id, f.artifact_id, a.sha256, f.created_at,
               json_extract(e.payload_json,'$.checks') AS checks
          FROM brain_events e
          JOIN brain_feedback f ON f.tenant_id=e.tenant_id AND f.id=e.entity_id AND f.project_id=e.project_id
          JOIN brain_artifacts a ON a.tenant_id=f.tenant_id AND a.id=f.artifact_id AND a.project_id=f.project_id
         WHERE e.tenant_id=? AND e.event_type='revision_checks_reported'
           AND f.created_at>=? AND f.created_at<=? AND e.created_at<=?""", (tenant,start,end,end),limit,"correction_events")
    keys = {(row["project_id"], row["sha256"]) for rows in (files, requests, recent, corrections) for row in rows}
    traces = _trace_rows(store, keys, end, limit)
    ids = {row["id"] for row in files}
    ids.update(row["artifact_id"] for rows in (traces,requests,corrections) for row in rows)
    read_index = _ReadIndex(store,ids,{project for project,_ in keys},limit)
    experiments = {(row["project_id"], row["sha256"]) for row in traces if row["experiment"]}
    eligibility = {}

    def eligible(kind, ident):
        key = (kind, ident)
        if key not in eligibility:
            eligibility[key] = store._provenance_decision(kind, ident, read_index=read_index)["production_personalization_eligible"]
        return eligibility[key]

    def count(day, metric, unit, project):
        if day in buckets:
            buckets[day][metric].add(unit)
            buckets[day]["active_projects"].add(project)

    def day_of(stamp):
        return datetime.fromisoformat(stamp).astimezone(zone).date()

    for row in starts:
        if eligible("project_initial", row["id"]):
            count(day_of(row["created_at"]), "started_projects", row["id"], row["id"])
    registrations = defaultdict(set)
    for row in files:
        project = row["project_id"]
        key = (project, row["sha256"])
        if key not in experiments and eligible("artifact", row["id"]):
            day = day_of(row["created_at"])
            count(day, "registered_outputs", key, project)
            registrations[key].add(day)
    for row in requests:
        project = row["project_id"]
        if (project,row["sha256"]) not in experiments and eligible("revision_request", row["id"]):
            day = datetime.fromtimestamp(row["created_at"], zone).date()
            count(day, "revision_requests", row["id"], project)

    for row in corrections:
        project = row["project_id"]
        if ((project,row["sha256"]) in experiments or not eligible("feedback",row["id"])
                or not eligible("artifact",row["artifact_id"])):
            continue
        checks = REVISION_CHECKS.intersection(json.loads(row["checks"] or "[]"))
        day = day_of(row["created_at"])
        if checks and day in buckets:
            count(day, "correction_reports", row["id"], project)
            for check in checks:
                buckets[day]["checks"][check].add(row["id"])

    roots = defaultdict(list)
    decisions = defaultdict(list)
    directions = defaultdict(list)
    observed_feedback = set()
    for row in traces:
        project = row["project_id"]
        key = (project, row["sha256"])
        if key in experiments or not eligible("design_trace", row["id"]) or not eligible("artifact", row["artifact_id"]):
            continue
        day = day_of(row["created_at"])
        order = (row["created_at"], row["created_project_revision"])
        unit = (*key, row["brief"])
        count(day, "traced_outputs", key, project)
        for registration_day in registrations.pop(key, ()):
            count(registration_day, "registered_outputs_with_trace", key, project)
        if row["supersedes_trace_id"] is None:
            roots[unit].append((order, day, row["stage"]))
        if row["reviewed"]:
            count(day, "document_reviews", unit, project)
            if day in buckets:
                buckets[day]["document_status"][unit] = (row["series"],row["finishing"],row["captions"],row["treatment"])
        outcome = row["outcome"]
        feedback = row["feedback"]
        event = (unit,feedback,outcome)
        if (outcome not in {"working_choice","final_selected","rejected","reopened"} or not feedback
                or event in observed_feedback or not eligible("feedback",feedback)):
            continue
        observed_feedback.add(event)
        if outcome == "working_choice":
            directions[unit].append(order)
            continue
        decisions[unit].append((order, day, outcome))
        if outcome in {"rejected","reopened"}:
            count(day, outcome + "_outputs", unit, project)

    current_day = cutoff.astimezone(zone).date()
    for unit, entries in roots.items():
        # Unknown or conflicting stages at the original occurrence cannot be
        # converted into a first draft by re-registering the same bytes later.
        first_order, first_day, first_stage = entries[0]
        stages = {stage for _,_,stage in entries if stage}
        if first_day not in buckets or first_stage != "first_draft" or stages != {"first_draft"}:
            continue
        project = unit[0]
        count(first_day, "first_drafts", unit, project)
        if any(order > first_order for order in directions[unit]):
            count(first_day, "first_draft_directions_chosen", unit, project)
        mature = current_day >= first_day + timedelta(days=7)
        if mature:
            count(first_day, "first_drafts_mature", unit, project)
        outcomes = decisions[unit]
        if not outcomes or outcomes[0][0] < first_order:
            continue
        _, decision_day, outcome = outcomes[0]
        if decision_day == first_day:
            count(first_day,"first_drafts_reviewed",unit,project)
            if outcome == "final_selected":
                count(first_day,"first_drafts_selected",unit,project)
        if mature and decision_day < first_day + timedelta(days=7):
            count(first_day,"first_drafts_reviewed_7d",unit,project)
            if outcome == "final_selected":
                count(first_day,"first_drafts_selected_7d",unit,project)


def _document_counts(latest):
    counts = {}
    for index,trait in enumerate(("series","finishing_zones","captions","source_treatment")):
        values = [statuses[index] or "unreported" for statuses in latest.values()]
        counts[trait] = {state:values.count(state) for state in ("pass","fail","unknown","not_applicable","unreported")}
    return {"document_checks": counts,
            "document_reviews_with_failures": sum("fail" in statuses for statuses in latest.values())}


@_read_snapshot
def get_process_metrics(store, *, days=14, timezone_name="UTC", as_of=None):
    if type(days) is not int or not 1 <= days <= 90:
        raise BrainStoreError("validation_error", "Choose a window of 1 to 90 days")
    zone = _zone(timezone_name)
    cutoff = as_of if as_of is not None else datetime.now(timezone.utc)
    if not isinstance(cutoff, datetime) or cutoff.tzinfo is None:
        raise BrainStoreError("validation_error", "The observation cutoff requires a time zone")
    cutoff = cutoff.astimezone(timezone.utc)
    last = cutoff.astimezone(zone).date()
    first = last - timedelta(days=days-1)
    window = datetime.combine(first,time.min,tzinfo=zone).astimezone(timezone.utc)
    buckets = {first + timedelta(days=n): {key:set() for key in METRICS} for n in range(days)}
    for bucket in buckets.values():
        bucket["checks"] = defaultdict(set)
        bucket["document_status"] = {}
    ticks = 0

    def budget():
        nonlocal ticks
        ticks += 1000
        return int(ticks >= SQL_INSTRUCTIONS)

    state = "complete"
    limit_reason = None
    row_limit = min(6000,RECORD_LIMIT * ceil(days/7))
    store._db.set_progress_handler(budget,1000)
    try:
        _measure(store,window,cutoff,zone,buckets,row_limit)
    except WindowTooLarge as exc:
        state = "limited"
        limit_reason = "row_budget_" + str(exc)
    except sqlite3.OperationalError as exc:
        if getattr(exc,"sqlite_errorcode",None) != sqlite3.SQLITE_INTERRUPT:
            raise
        state = "limited"
        limit_reason = "sqlite_instruction_budget"
    finally:
        store._db.set_progress_handler(None,0)
    rows = []
    latest_reviews = {}
    for day,values in buckets.items():
        counts = {k:len(values[k]) if state=="complete" else None for k in METRICS}
        counts["correction_checks"] = {k:len(v) for k,v in sorted(values["checks"].items())} if state=="complete" else None
        if state=="complete":
            counts.update(_document_counts(values["document_status"]))
            latest_reviews.update(values["document_status"])
        else:
            counts["document_checks"] = None
        rows.append({"date":day.isoformat(),"has_observations":bool(values["active_projects"]) if state=="complete" else None,
                     "partial_day":day==last, **counts})
    totals = {k:len(set().union(*(v[k] for v in buckets.values()))) if state=="complete" else None for k in METRICS}
    totals["correction_checks"] = None
    totals["document_checks"] = None
    if state=="complete":
        totals.update(_document_counts(latest_reviews))
        totals["correction_checks"] = {check:len(set().union(*(v["checks"].get(check,set()) for v in buckets.values())))
                                       for check in sorted(set().union(*(v["checks"].keys() for v in buckets.values())))}
    return {"schema_version":1, "timezone":timezone_name, "from_date":first.isoformat(),"through_date":last.isoformat(),
            "as_of":cutoff.isoformat(),"days":rows,"totals":totals,
            "coverage":{"state":state,"limit_reason":limit_reason,"row_limit_per_source":row_limit,"complete_job_capture_verified":False,"human_approval_verified":False,
                        "sources":["project_starts","artifact_registrations","design_traces","revision_requests","typed_feedback"],
                        "registered_and_traced_have_independent_event_dates":True,
                        "decision_basis":"first_feedback_backed_recorded_selection_rejection_or_reopening",
                        "document_check_basis":"latest_report_per_project_brief_and_output_bytes_in_each_bucket",
                        "followup_days":7,"today_is_partial":True,
                        "complete_account_activity_verified":False,"unmarked_origin_verified":False,
                        "recorded_experiments_and_excluded_provenance_omitted":True,
                        "missing_records_are_not_evidence_of_no_work":True}}

