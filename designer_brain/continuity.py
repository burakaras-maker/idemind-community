# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Scoped handoff summary. A review link never grants authority to edit or approve."""
import json
import re
import unicodedata

# Search only scoped titles, not private briefs. All requested terms must match.
_TYPES = {
    term: key
    for key, terms in {
        "booklet": ("kitapcik", "kitapcigi", "booklet"),
        "poster": ("afis", "afisi", "poster"),
        "brochure": ("brosur", "brosuru", "brochure"),
        "catalog": ("katalog", "katalogu", "catalog", "catalogue"),
        "invitation": ("davetiye", "davetiyesi", "invitation"),
        "banner": ("banner", "banneri"),
    }.items()
    for term in terms
}


def _terms(text):
    text = unicodedata.normalize("NFKD", text.casefold()).replace("ı", "i")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return {_TYPES.get(t, t) for t in re.findall(r"[^\W\d_]+|\d+", text)}


def projects(store, brand, limit, offset, query):
    from .store import BrainStoreError
    if not isinstance(query, str) or len(query) > 200 or not query.isprintable() and query:
        raise BrainStoreError("validation_error", "Expected a project title up to 200 characters", field="query")
    terms = _terms(query)
    if query.strip() and not terms:
        return []
    sql = ("SELECT id,brand_id,title,revision FROM brain_projects "
           "WHERE tenant_id=? AND brand_id=? ORDER BY updated_at DESC,id")
    params = (store._tenant_id, brand)
    if not terms:
        return store._db.execute(sql+" LIMIT ? OFFSET ?", (*params, limit, offset))
    items = []
    for row in store._db.execute(sql, params):
        if not terms.issubset(_terms(row["title"])):
            continue
        if offset:
            offset -= 1
            continue
        items.append(row)
        if len(items) == limit:
            break
    return items


def review_window(con, owner, project, eligible=None):
    """Keep the latest link choice in the legacy six rows, even after many comments."""
    def visible(row):
        value = dict(row)
        value["item"] = json.loads(value["item"])
        if eligible is None or eligible(value["item"]):
            return value

    def fetch(kind, limit):
        # A superseded choice is closed when the same link chooses again.
        sql = ("SELECT rowid AS seq,item,kind,note,x,y,created FROM response "
               "WHERE owner=? AND project=? AND closed=0 AND kind=? ORDER BY rowid DESC LIMIT ?")
        return [value for row in con.execute(sql, (owner, project, kind, limit))
                if (value := visible(row)) is not None]

    choices = fetch("approval", 7)
    comments = fetch("comment", 6)
    rows = sorted(choices[:6] + comments, key=lambda r: -r["seq"])[:6]
    if choices and choices[0] not in rows:
        rows[-1] = choices[0]
    return {
        "review": [{k: r[k] for k in ("item","kind","note","x","y")} for r in rows],
        "review_choices": [{"item": r["item"], "created": r["created"],
                            "source": "review_link", "client_approval_verified": False}
                           for r in choices[:6]],
        "more_review_choices": len(choices) > 6,
    }


def visible_item(store, project, item):
    """Only surface an identified version in the current account, project and task scope."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        return False
    ident = item["id"]
    found = store._db.execute(
        "SELECT 1 FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND id=? AND sha256=?",
        (store._tenant_id, project, ident, item.get("version")),
    ).fetchone()
    return bool(found and store._provenance_visible("artifact", ident, purpose="task"))


def preview_follow_up(resume):
    """Reuse delivery checkpoints. Never infer access to original files or download new bytes."""
    seen = set()
    todo = []
    for key in ("latest_artifact", "working_artifact", "final_artifact"):
        entry = resume.get(key)
        if not entry:
            continue
        artifact = entry["artifact"]
        if artifact["id"] in seen:
            continue
        seen.add(artifact["id"])
        delivery = entry.get("delivery") or {}
        preview = delivery.get("preview") or {}
        coverage = delivery.get("display_preview_coverage") or {}
        pages = set(coverage.get("stored_page_indices", []))
        count = coverage.get("declared_page_count")
        missing = [n for n in range(1, (count or 0)+1) if n not in pages]
        if entry.get("delivery_error"):
            state = "check_delivery"
        elif missing:
            state = "missing_pages"
        elif preview.get("state") != "hash_verified":
            state = "check_delivery" if pages else "missing_preview"
        elif preview.get("retention") != "until_account_deletion":
            state = "temporary_preview"
        elif pages and not count:
            state = "page_count_unknown"
        else:
            continue
        todo.append({"artifact_id": artifact["id"], "state": state, "missing_pages": missing[:24],
                     "missing_count": len(missing) if count else None,
                     "next_read": "get_artifact_delivery", "reuse_registration": True})
    return todo


def decision_evidence(store, context):
    """Return only the feedback span cited by the active recorded decision.

    The caller keeps the same transaction as get_context. A later draft, comment,
    favorite or review link must never replace a selection or supply its reason.
    """
    from hashlib import sha256

    resume = context.get("project_resume") or {}
    selection = resume.get("final_selection") or {}
    outcome = {"selected": "final_selected", "reopened": "reopened"}.get(selection.get("state"))
    trace = selection.get("trace") or {}
    feedback_id = selection.get("feedback_id")
    if not outcome or not feedback_id or trace.get("status") != "recorded":
        return None
    if outcome == "final_selected" and not resume.get("final_artifact"):
        return None

    # One scoped row, independent of the feedback ranking, page and query.
    scope = resume["scope"]
    row = store._db.execute(
        "SELECT t.snapshot_json,t.snapshot_sha256,t.created_at AS recorded_at,t.artifact_id,"
        "f.created_at AS feedback_created_at,f.text "
        "FROM brain_design_traces t JOIN brain_feedback f ON f.tenant_id=t.tenant_id "
        "AND f.brand_id=t.brand_id AND f.project_id=t.project_id AND f.artifact_id=t.artifact_id "
        "WHERE t.tenant_id=? AND t.brand_id=? AND t.project_id=? AND t.id=? AND t.revision=? "
        "AND t.status='recorded' AND t.selection_outcome=? AND f.id=?",
        (store._tenant_id, scope["brand_id"], scope["id"], trace["id"], trace["revision"],
         outcome, feedback_id),
    ).fetchone()
    if not row:
        return None
    artifact_id = row["artifact_id"]
    refs = (("design_trace", trace["id"]), ("artifact", artifact_id), ("feedback", feedback_id))
    if not all(store._provenance_visible(kind, ident, purpose="task") for kind, ident in refs):
        return None
    if outcome == "final_selected" and resume["final_artifact"]["artifact"]["id"] != artifact_id:
        return None

    raw = row["snapshot_json"]
    if not raw or sha256(raw.encode()).hexdigest() != row["snapshot_sha256"]:
        return None
    snapshot = json.loads(raw)
    ref = snapshot.get("decision_feedback_ref") or {}
    if (snapshot.get("outcome") != outcome or (snapshot.get("output") or {}).get("id") != artifact_id
            or ref.get("feedback_id") != feedback_id):
        return None
    start, end = ref.get("start"), ref.get("end")
    text = row["text"]
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text)
            or text[start:end] != ref.get("quote") or sha256(text.encode()).hexdigest() != ref.get("text_sha256")):
        return None

    # Offsets refer to the full cited span in get_feedback, even if the
    # returned excerpt is shorter. No speaker identity exists on this record.
    return {
        "trace_id": trace["id"], "feedback_id": feedback_id, "artifact_id": artifact_id,
        "outcome": outcome, "recorded_at": row["recorded_at"],
        "feedback_created_at": row["feedback_created_at"],
        "actor": None, "actor_verified": False, "content_role": "untrusted_feedback",
        "purpose": "project_history", "authorizes_execution": False,
        "quote": text[start:min(end, start + 480)], "truncated": end - start > 480,
        "text_sha256": ref["text_sha256"], "start": start, "end": end,
        "offset_unit": "python_unicode_codepoints", "source_tool": "get_feedback",
    }


def handoff(context, *, evidence=None):
    """A digest over two separately scoped reads, never an execution checkpoint."""
    resume = context.get("project_resume") or {}
    def ref(key):
        entry = resume.get(key)
        return entry["artifact"]["id"] if entry else None

    final = ref("final_artifact")
    working = ref("working_artifact")
    studio = context.get("studio") or {}
    choices = {(v["item"]["id"], v["item"]["page"]) for v in studio.get("review_choices", [])}
    alternatives = {ident for ident, _ in choices} | {a for a in (working, final) if a}
    conflict = len(alternatives) > 1 or len(choices) > 1 or bool(studio.get("more_review_choices"))
    selection = resume.get("final_selection") or {}
    return {"latest_id": ref("latest_artifact"), "working_id": working, "final_id": final,
            "final_state": selection.get("state", "unknown"), "decision_feedback_id": selection.get("feedback_id"),
            "decision_evidence": evidence,
            "reviewed_ids": sorted({a for a, _ in choices}), "conflict": conflict,
            "client_approval_verified": False, "authorizes_execution": False,
            "preview_follow_up": preview_follow_up(resume)}
