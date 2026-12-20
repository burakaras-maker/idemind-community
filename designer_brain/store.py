# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Product domain storage, independent of the personal research archive.

The application binds a trusted authenticated tenant at construction. Methods
cannot override that identity. Artifact URIs are references and are never opened. Configured archive
reads resolve only account-bound, integrity-checked media records.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from typing import Literal, get_args
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.parse import parse_qsl, unquote, urlsplit
import uuid
from uuid import uuid4

from .traces import TraceInputError, canonical as trace_canonical, configuration as trace_configuration, exact_object as trace_object, identifiers as trace_ids, observations as trace_observations
from .learning import LearningStoreMixin, SCHEMA as LEARNING_SCHEMA, REGISTRY_TABLES
from .lineage import ProvenanceMixin, PROVENANCE_SCHEMA, PROVENANCE_TABLES, PROVENANCE_POLICY, install_provenance
from .preference_scope import SCOPE_SCHEMA, parse_preference_scope, validate_context_scope
from .received_files import ReceivedFileMixin, FILE_OPERATION
from .artwork_library import ArtworkLibraryMixin, FILE_OPERATION as ARTWORK_FILE_OPERATION
from .display_previews import DisplayPreviewMixin, BLOB_OPERATION as DISPLAY_PREVIEW_OPERATION
from .project_organization import ProjectOrganizationMixin
from .document_display import DocumentDisplayMixin
from .layout_feedback import explicit_panel_relation, supports_annotation, valid_relation


SCHEMA_VERSION = 12
RUNTIME_SCHEMA_VERSIONS = (SCHEMA_VERSION,)
SUPPORTED_SCHEMA_VERSIONS = (10, 11, SCHEMA_VERSION)
LIST_LIMIT = 100
PROJECT_DETAIL_LIMIT = 20
CONTEXT_MEMORY_LIMIT = 20
CONTEXT_FEEDBACK_LIMIT = 10
RevisionCheck = Literal["reference_fit", "brand_world", "optical_alignment", "reading_order",
                        "protected_elements", "delivery_format", "alternative_number", "asset_variant"]
REVISION_CHECKS = frozenset(get_args(RevisionCheck))
SOURCE_KINDS = {"design_note", "brief", "revision_excerpt", "brand_guideline"}
DESIGNER_MEMORY_CATEGORIES = {"visual_preference", "decision_principle", "workflow"}
MEMORY_STATUSES = {"candidate", "active", "rejected", "forgotten"}
QUERY_TERM_LIMIT = 64
QUERY_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "please", "create", "make", "into", "about",
    "ve", "veya", "ile", "için", "bir", "bu", "şu", "da", "de", "mi", "mı", "mu", "mü", "lütfen",
}


class BrainStoreError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _now():
    return datetime.now(timezone.utc).isoformat()


def _id(prefix):
    return prefix + "_" + uuid.uuid4().hex


def _text(value, field, maximum, *, multiline=False, trim=False):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise BrainStoreError("validation_error", f"{field} must be nonempty text of at most {maximum} characters", field=field)
    forbidden = r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]" if multiline else r"[\x00-\x1f\x7f]"
    if re.search(forbidden, value):
        raise BrainStoreError("validation_error", f"{field} contains unsupported control characters", field=field)
    return value.strip() if trim else value


def _identifier(value, field):
    value = _text(value, field, 200)
    if value != value.strip():
        raise BrainStoreError("validation_error", f"{field} must not have surrounding whitespace", field=field)
    return value


def connection_identifiers(bound_tenant_id):
    """Comparison hints for a verified Idemind principal; these grant no access."""
    subject = _identifier(bound_tenant_id, "tenant_id")
    digest = hashlib.sha256(("idemind/connection-scope/v1\0" + subject).encode("utf-8")).hexdigest()
    code = "-".join(digest[i:i+4].upper() for i in range(0, 16, 4))
    return "idemind1_" + digest, code


def _revision(value):
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value < 2**63:
        raise BrainStoreError("validation_error", "expected_revision must be a positive integer", field="expected_revision")
    return value


def _normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _search_normalized(value):
    """Fold dotted-I for retrieval only; retain identity and evidence normalization."""
    # Unicode casefold expands U+0130 to i + combining dot above. Without
    # this search-only fold, a plain 'ince' misses 'İnce' and tokenization
    # splits the dotted form. Do not strip other accents or alter stored text.
    return _normalized(value).replace("i\u0307", "i")


def _search_normalized_spans(value):
    """Search text plus enclosing original code-point spans, never new offsets.

    Normalize whole combining sequences together. A new starter is a safe
    boundary unless it composes across that boundary (including Hangul and
    class-zero vowel signs). Compatibility/casefold expansions share their
    original span; composed/reordered characters retain the whole sequence.
    """
    records, start = [], 0

    def append_segment(end, normalized):
        records.extend((char, start, end) for char in normalized.casefold())

    for index, char in enumerate(value):
        if index == start or unicodedata.combining(unicodedata.normalize("NFKD", char)[0]):
            continue
        segment = unicodedata.normalize("NFKC", value[start:index])
        first = unicodedata.normalize("NFKD", char)[0]
        if len(unicodedata.normalize("NFC", segment[-1] + first)) == 1:
            continue
        append_segment(index, segment)
        start = index
    if start < len(value):
        append_segment(len(value), unicodedata.normalize("NFKC", value[start:]))

    # Match split/join whitespace normalization while retaining its source span.
    collapsed, space = [], None
    for char, left, right in records:
        if char.isspace():
            if collapsed:
                space = (" ", space[1] if space else left, right)
        else:
            if space is not None:
                collapsed.append(space)
                space = None
            collapsed.append((char, left, right))
    folded, index = [], 0
    while index < len(collapsed):
        char, left, right = collapsed[index]
        if char == "i" and index + 1 < len(collapsed) and collapsed[index + 1][0] == "\u0307":
            right = collapsed[index + 1][2]
            index += 1
        folded.append((char, left, right))
        index += 1
    return "".join(item[0] for item in folded), [(item[1], item[2]) for item in folded]


def _context_excerpt_bounds(value, terms):
    """One bounded original slice around the earliest informative term match.

    Nearby conditions/negations receive surrounding context, and a complete
    containing sentence/line is retained when it fits. This is not a claim
    that every separated constraint or an over-budget sentence is included.
    """
    length = min(2000, len(value))
    if not terms or len(value) <= length:
        return 0, length
    normalized, spans = _search_normalized_spans(value)
    hits = [(spans[position][0], spans[position + len(term) - 1][1]) for term in terms
            if (position := normalized.find(term)) >= 0]
    if not hits:
        return 0, length
    left, right = min(hits)
    padding = max(0, (length - (right - left)) // 2)
    start = max(0, min(left - padding, len(value) - length))
    # Boundaries are only a local readability aid, not semantic interpretation.
    boundaries = list(re.finditer(r"(?<=[.!?])\s+|\n", value))
    sentence_start = max((match.end() for match in boundaries if match.end() <= left), default=0)
    sentence_end = min((match.start() for match in boundaries if match.start() >= right), default=len(value))
    if sentence_end - sentence_start <= length:
        start = max(0, sentence_end - length, min(start, sentence_start))
    return start, min(len(value), start + length)



def _context_excerpt_coverage(value, start, end, terms):
    """Exact lexical span coverage only; never semantic obligation completeness."""
    if not terms:
        return {"state": "unassessed", "matched_occurrences": 0, "included_occurrences": 0,
                "full_source_required": end - start != len(value), "semantic_completeness_verified": False}
    normalized, spans = _search_normalized_spans(value)
    found = included = 0
    for term in terms:
        position = normalized.find(term)
        while position >= 0:
            left, right = spans[position][0], spans[position + len(term) - 1][1]
            found += 1
            included += start <= left and right <= end
            position = normalized.find(term, position + 1)
    return {"state": "complete" if found and included == found else "incomplete" if found else "no_match",
            "matched_occurrences": found, "included_occurrences": included,
            "full_source_required": included < found or end - start != len(value),
            "semantic_completeness_verified": False}


def _sha256(value, field):
    if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise BrainStoreError("validation_error", f"{field} must contain exactly 64 hexadecimal characters", field=field)
    return value.lower()


def _reject_reference_credentials(parsed, field):
    # References enter exports, events and caches. Reject known bearer/signed
    # links rather than silently stripping credentials and changing the asset.
    keys = {"token", "accesstoken", "refreshtoken", "idtoken", "apikey", "authorization",
            "auth", "password", "clientsecret", "signature", "sig", "credential", "resourcekey"}
    for is_fragment, component in ((False, parsed.query), (True, parsed.fragment)):
        try:
            # Decode nested parameter encodings too; this is validation only,
            # never a rewrite of the stored resource reference.
            for _ in range(4):
                components = [component]
                # Fragment routers put a query after a route (or an initial '?').
                # Inspect that query after each decode without rewriting the URI.
                if is_fragment and "?" in component:
                    components.append(component.partition("?")[2])
                for parameters in components:
                    for key, _value in parse_qsl(parameters, keep_blank_values=True, errors="strict"):
                        normalized = re.sub(r"[-_\s]", "", key.casefold())
                        if normalized in keys or normalized.startswith(("xamz", "xgoog")):
                            raise BrainStoreError("validation_error", "References must not contain credentials or signed access parameters", field=field)
                decoded = unquote(component, errors="strict")
                if decoded == component:
                    break
                component = decoded
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "Invalid encoded reference parameters", field=field) from exc


def _reference_uri(uri, field="uri"):
    uri = _text(uri, field, 4096)
    try:
        parsed = urlsplit(uri)
    except ValueError as exc:
        raise BrainStoreError("validation_error", "Invalid reference URI", field=field) from exc
    if parsed.scheme.lower() not in {"https", "http", "file", "asset", "workspace"} or not (parsed.netloc or parsed.path):
        raise BrainStoreError("validation_error", "Unsupported reference URI scheme", field=field)
    if parsed.scheme.lower() == "workspace":
        try:
            decoded = unquote(parsed.path, errors="strict")
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "Invalid encoded workspace path", field=field) from exc
        _text(decoded, field, 4096)
        if (parsed.netloc or parsed.query or parsed.fragment or decoded.startswith(("/", "\\"))
                or "\\" in decoded or ":" in decoded or re.search(r"%[0-9a-fA-F]{2}", decoded)
                or any(part in {"", ".", ".."} for part in decoded.split("/"))):
            raise BrainStoreError("validation_error", "Workspace reference must be a relative path without traversal, authority, query or fragment", field=field)
    if parsed.username is not None or parsed.password is not None:
        raise BrainStoreError("validation_error", "References must not contain authority credentials", field=field)
    if parsed.scheme.lower() in {"http", "https"} and not parsed.hostname:
        raise BrainStoreError("validation_error", "Web references require a hostname", field=field)
    _reject_reference_credentials(parsed, field)
    return uri


def _page(limit, offset):
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= LIST_LIMIT:
        raise BrainStoreError("validation_error", "limit must be an integer between 1 and 100", field="limit")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset < 2**63:
        raise BrainStoreError("validation_error", "offset must be a nonnegative SQLite-range integer", field="offset")
    return limit, offset


def _query_terms(query):
    ordered = dict.fromkeys(term for term in re.findall(r"[^\W_]+", _search_normalized(query))
                            if len(term) >= 2 and term not in QUERY_STOPWORDS)
    return list(ordered)[:QUERY_TERM_LIMIT], len(ordered) > QUERY_TERM_LIMIT


def _sql_lexical_score(body, terms_json):
    """Per-row lexical scoring; SQL returns only the bounded top results."""
    normalized = _search_normalized(body)
    return sum(term in normalized for term in json.loads(terms_json))


def _read_snapshot(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        started = not self._db.in_transaction
        if started:
            self._db.execute("BEGIN")
        try:
            result = method(self, *args, **kwargs)
            if started:
                self._db.execute("COMMIT")
            return result
        except BaseException:
            if started:
                self._db.execute("ROLLBACK")
            raise
    return wrapped


MEMORY_COLUMNS = """
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,project_id TEXT,statement TEXT NOT NULL,
 source_feedback_id TEXT,source_project_id TEXT NOT NULL,source_artifact_id TEXT,
 proposal_hash TEXT NOT NULL,status TEXT NOT NULL,revision INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 source_id TEXT,source_text_sha256 TEXT,source_start INTEGER,source_end INTEGER,source_quote TEXT,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,proposal_hash),
 FOREIGN KEY(tenant_id,brand_id) REFERENCES brain_brands(tenant_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id) REFERENCES brain_projects(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,brand_id,source_feedback_id) REFERENCES brain_feedback(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,brand_id,source_project_id,source_id) REFERENCES brain_project_sources(tenant_id,brand_id,project_id,id),
 CHECK((source_feedback_id IS NOT NULL AND source_artifact_id IS NOT NULL AND source_id IS NULL AND source_text_sha256 IS NULL AND source_start IS NULL AND source_end IS NULL AND source_quote IS NULL)
    OR (source_feedback_id IS NULL AND source_artifact_id IS NULL AND source_id IS NOT NULL AND source_text_sha256 IS NOT NULL AND source_start IS NOT NULL AND source_end IS NOT NULL AND source_end>source_start AND source_start>=0 AND source_quote IS NOT NULL))
"""

DESIGNER_MEMORY_COLUMNS = """
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,statement TEXT NOT NULL,category TEXT NOT NULL,applies_when TEXT NOT NULL,
 source_kind TEXT NOT NULL,source_feedback_id TEXT,source_id TEXT,source_brand_id TEXT,source_project_id TEXT,source_artifact_id TEXT,
 source_text_sha256 TEXT NOT NULL,source_start INTEGER NOT NULL,source_end INTEGER NOT NULL,source_quote TEXT NOT NULL,
 proposal_hash TEXT NOT NULL,status TEXT NOT NULL,revision INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 source_designer_note_id TEXT,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,proposal_hash),
 FOREIGN KEY(tenant_id,source_brand_id,source_feedback_id) REFERENCES brain_feedback(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,source_brand_id,source_project_id,source_artifact_id) REFERENCES brain_artifacts(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,source_brand_id,source_project_id,source_id) REFERENCES brain_project_sources(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,source_designer_note_id) REFERENCES brain_designer_notes(tenant_id,id),
 CHECK(category IN ('visual_preference','decision_principle','workflow')),
 CHECK(status IN ('candidate','active','rejected','forgotten')),
 CHECK(source_start>=0 AND source_end>source_start),
 CHECK((source_kind='feedback' AND source_feedback_id IS NOT NULL AND source_artifact_id IS NOT NULL AND source_id IS NULL
        AND source_brand_id IS NOT NULL AND source_project_id IS NOT NULL AND source_designer_note_id IS NULL)
    OR (source_kind='project_source' AND source_feedback_id IS NULL AND source_artifact_id IS NULL AND source_id IS NOT NULL
        AND source_brand_id IS NOT NULL AND source_project_id IS NOT NULL AND source_designer_note_id IS NULL)
    OR (source_kind='designer_note' AND source_designer_note_id IS NOT NULL AND source_feedback_id IS NULL AND source_id IS NULL
        AND source_artifact_id IS NULL AND source_brand_id IS NULL AND source_project_id IS NULL))
"""

EVENTS_NO_DELETE_SQL = """CREATE TRIGGER IF NOT EXISTS brain_events_no_delete BEFORE DELETE ON brain_events
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
 AND NOT EXISTS(SELECT 1 FROM brain_source_event_refs r JOIN brain_source_deletion_authorizations a ON a.tenant_id=r.tenant_id AND a.source_id=r.source_id WHERE r.tenant_id=OLD.tenant_id AND r.event_id=OLD.event_id)
 AND NOT EXISTS(SELECT 1 FROM brain_designer_note_event_refs r JOIN brain_designer_note_deletion_authorizations a ON a.tenant_id=r.tenant_id AND a.note_id=r.note_id WHERE r.tenant_id=OLD.tenant_id AND r.event_id=OLD.event_id)
BEGIN SELECT RAISE(ABORT,'Version events require explicit tenant deletion'); END;"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS brain_schema_info(version INTEGER NOT NULL);
INSERT INTO brain_schema_info SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM brain_schema_info);
CREATE TABLE IF NOT EXISTS brain_brands(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,name TEXT NOT NULL,revision INTEGER NOT NULL,
 created_at TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_brand_aliases(
 tenant_id TEXT NOT NULL,normalized_alias TEXT NOT NULL,brand_id TEXT NOT NULL,display_alias TEXT NOT NULL,
 PRIMARY KEY(tenant_id,normalized_alias),FOREIGN KEY(tenant_id,brand_id) REFERENCES brain_brands(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_projects(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,title TEXT NOT NULL,brief TEXT NOT NULL,
 revision INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,brand_id) REFERENCES brain_brands(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_artifacts(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,project_id TEXT NOT NULL,
 name TEXT NOT NULL,uri TEXT NOT NULL,sha256 TEXT NOT NULL,project_revision INTEGER NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id) REFERENCES brain_projects(tenant_id,brand_id,id));
CREATE TABLE IF NOT EXISTS brain_feedback(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 text TEXT NOT NULL,project_revision INTEGER NOT NULL,created_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id,artifact_id) REFERENCES brain_artifacts(tenant_id,brand_id,project_id,id));
CREATE TABLE IF NOT EXISTS brain_project_sources(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,project_id TEXT NOT NULL,
 title TEXT,kind TEXT,reference_uri TEXT,original_sha256 TEXT,selected_text TEXT,text_sha256 TEXT,
 source_date TEXT,speaker_role TEXT,status TEXT NOT NULL,revision INTEGER NOT NULL,project_revision INTEGER NOT NULL,
 created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id) REFERENCES brain_projects(tenant_id,brand_id,id),
 CHECK((status='active' AND selected_text IS NOT NULL AND text_sha256 IS NOT NULL) OR (status='deleted' AND selected_text IS NULL AND text_sha256 IS NULL)));
CREATE TABLE IF NOT EXISTS brain_memories({MEMORY_COLUMNS});
CREATE TABLE IF NOT EXISTS brain_designer_notes(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,selected_text TEXT,text_sha256 TEXT,status TEXT NOT NULL,
 revision INTEGER NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(tenant_id,id),
 CHECK((status='active' AND selected_text IS NOT NULL AND text_sha256 IS NOT NULL)
    OR (status='deleted' AND selected_text IS NULL AND text_sha256 IS NULL)));
CREATE TABLE IF NOT EXISTS brain_designer_memories({DESIGNER_MEMORY_COLUMNS});
CREATE TABLE IF NOT EXISTS brain_design_traces(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,brand_id TEXT NOT NULL,project_id TEXT NOT NULL,
 artifact_id TEXT NOT NULL,compare_artifact_id TEXT,supersedes_trace_id TEXT,
 captured_project_revision INTEGER NOT NULL,created_project_revision INTEGER NOT NULL,
 snapshot_json TEXT,snapshot_sha256 TEXT,selection_outcome TEXT,status TEXT NOT NULL,revision INTEGER NOT NULL,
 created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id) REFERENCES brain_projects(tenant_id,brand_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id,artifact_id) REFERENCES brain_artifacts(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id,compare_artifact_id) REFERENCES brain_artifacts(tenant_id,brand_id,project_id,id),
 FOREIGN KEY(tenant_id,brand_id,project_id,supersedes_trace_id) REFERENCES brain_design_traces(tenant_id,brand_id,project_id,id),
 CHECK((status='recorded' AND snapshot_json IS NOT NULL AND snapshot_sha256 IS NOT NULL)
    OR (status='invalidated' AND snapshot_json IS NULL AND snapshot_sha256 IS NULL)));
CREATE TABLE IF NOT EXISTS brain_trace_source_refs(
 tenant_id TEXT NOT NULL,trace_id TEXT NOT NULL,source_id TEXT NOT NULL,
 PRIMARY KEY(tenant_id,trace_id,source_id),
 FOREIGN KEY(tenant_id,trace_id) REFERENCES brain_design_traces(tenant_id,id),
 FOREIGN KEY(tenant_id,source_id) REFERENCES brain_project_sources(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_trace_designer_note_refs(
 tenant_id TEXT NOT NULL,trace_id TEXT NOT NULL,note_id TEXT NOT NULL,
 PRIMARY KEY(tenant_id,trace_id,note_id),
 FOREIGN KEY(tenant_id,trace_id) REFERENCES brain_design_traces(tenant_id,id),
 FOREIGN KEY(tenant_id,note_id) REFERENCES brain_designer_notes(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_trace_request_refs(
 tenant_id TEXT NOT NULL,trace_id TEXT NOT NULL,operation TEXT NOT NULL,request_key TEXT NOT NULL,
 PRIMARY KEY(tenant_id,trace_id,operation,request_key),
 FOREIGN KEY(tenant_id,trace_id) REFERENCES brain_design_traces(tenant_id,id),
 FOREIGN KEY(tenant_id,operation,request_key) REFERENCES brain_idempotency(tenant_id,operation,request_key) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS brain_idempotency(
 tenant_id TEXT NOT NULL,operation TEXT NOT NULL,request_key TEXT NOT NULL,payload_hash TEXT NOT NULL,
 response_json TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(tenant_id,operation,request_key));
CREATE TABLE IF NOT EXISTS brain_events(
 event_id INTEGER PRIMARY KEY AUTOINCREMENT,tenant_id TEXT NOT NULL,entity_type TEXT NOT NULL,entity_id TEXT NOT NULL,
 project_id TEXT,revision INTEGER NOT NULL,event_type TEXT NOT NULL,payload_json TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS brain_source_event_refs(
 tenant_id TEXT NOT NULL,source_id TEXT NOT NULL,event_id INTEGER NOT NULL,
 PRIMARY KEY(tenant_id,source_id,event_id),
 FOREIGN KEY(tenant_id,source_id) REFERENCES brain_project_sources(tenant_id,id),
 FOREIGN KEY(event_id) REFERENCES brain_events(event_id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS brain_source_request_refs(
 tenant_id TEXT NOT NULL,source_id TEXT NOT NULL,operation TEXT NOT NULL,request_key TEXT NOT NULL,
 PRIMARY KEY(tenant_id,source_id,operation,request_key),
 FOREIGN KEY(tenant_id,source_id) REFERENCES brain_project_sources(tenant_id,id),
 FOREIGN KEY(tenant_id,operation,request_key) REFERENCES brain_idempotency(tenant_id,operation,request_key) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS brain_designer_note_event_refs(
 tenant_id TEXT NOT NULL,note_id TEXT NOT NULL,event_id INTEGER NOT NULL,
 PRIMARY KEY(tenant_id,note_id,event_id),
 FOREIGN KEY(tenant_id,note_id) REFERENCES brain_designer_notes(tenant_id,id),
 FOREIGN KEY(event_id) REFERENCES brain_events(event_id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS brain_designer_note_request_refs(
 tenant_id TEXT NOT NULL,note_id TEXT NOT NULL,operation TEXT NOT NULL,request_key TEXT NOT NULL,
 PRIMARY KEY(tenant_id,note_id,operation,request_key),
 FOREIGN KEY(tenant_id,note_id) REFERENCES brain_designer_notes(tenant_id,id),
 FOREIGN KEY(tenant_id,operation,request_key) REFERENCES brain_idempotency(tenant_id,operation,request_key) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS brain_projects_brand ON brain_projects(tenant_id,brand_id,updated_at);
CREATE INDEX IF NOT EXISTS brain_feedback_project ON brain_feedback(tenant_id,project_id,project_revision);
CREATE INDEX IF NOT EXISTS brain_artifacts_project ON brain_artifacts(tenant_id,project_id,project_revision);
CREATE INDEX IF NOT EXISTS brain_memories_scope ON brain_memories(tenant_id,brand_id,project_id,status);
CREATE INDEX IF NOT EXISTS brain_events_project ON brain_events(tenant_id,project_id,event_id);
CREATE INDEX IF NOT EXISTS brain_sources_project ON brain_project_sources(tenant_id,project_id,status,project_revision);
CREATE INDEX IF NOT EXISTS brain_sources_content ON brain_project_sources(tenant_id,project_id,text_sha256,status);
CREATE INDEX IF NOT EXISTS brain_designer_memories_status ON brain_designer_memories(tenant_id,status,updated_at,id);
CREATE INDEX IF NOT EXISTS brain_designer_memories_source ON brain_designer_memories(tenant_id,source_id);
CREATE INDEX IF NOT EXISTS brain_designer_notes_content ON brain_designer_notes(tenant_id,text_sha256,status);
CREATE INDEX IF NOT EXISTS brain_design_traces_project ON brain_design_traces(tenant_id,project_id,created_project_revision);
CREATE INDEX IF NOT EXISTS brain_trace_source_lookup ON brain_trace_source_refs(tenant_id,source_id);
CREATE INDEX IF NOT EXISTS brain_trace_designer_note_lookup ON brain_trace_designer_note_refs(tenant_id,note_id);
CREATE TABLE IF NOT EXISTS brain_deletion_authorizations(tenant_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS brain_source_deletion_authorizations(tenant_id TEXT NOT NULL,source_id TEXT NOT NULL,PRIMARY KEY(tenant_id,source_id));
CREATE TABLE IF NOT EXISTS brain_designer_note_deletion_authorizations(tenant_id TEXT NOT NULL,note_id TEXT NOT NULL,PRIMARY KEY(tenant_id,note_id));
CREATE TRIGGER IF NOT EXISTS brain_designer_notes_no_update BEFORE UPDATE ON brain_designer_notes
WHEN NOT EXISTS(SELECT 1 FROM brain_designer_note_deletion_authorizations WHERE tenant_id=OLD.tenant_id AND note_id=OLD.id)
BEGIN SELECT RAISE(ABORT,'Designer notes are immutable outside explicit deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_designer_notes_no_delete BEFORE DELETE ON brain_designer_notes
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Designer notes require explicit tenant deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_sources_no_update BEFORE UPDATE ON brain_project_sources
WHEN NOT EXISTS(SELECT 1 FROM brain_source_deletion_authorizations WHERE tenant_id=OLD.tenant_id AND source_id=OLD.id)
BEGIN SELECT RAISE(ABORT,'Sources are immutable outside explicit deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_sources_no_delete BEFORE DELETE ON brain_project_sources
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Sources require explicit tenant deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_feedback_no_update BEFORE UPDATE ON brain_feedback
BEGIN SELECT RAISE(ABORT,'Feedback is immutable'); END;
CREATE TRIGGER IF NOT EXISTS brain_feedback_no_delete BEFORE DELETE ON brain_feedback
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Feedback requires explicit tenant deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_artifacts_no_update BEFORE UPDATE ON brain_artifacts
BEGIN SELECT RAISE(ABORT,'Artifact versions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS brain_design_traces_no_update BEFORE UPDATE ON brain_design_traces
WHEN NOT EXISTS(SELECT 1 FROM brain_source_deletion_authorizations a JOIN brain_trace_source_refs r
 ON r.tenant_id=a.tenant_id AND r.source_id=a.source_id
 WHERE r.tenant_id=OLD.tenant_id AND r.trace_id=OLD.id)
 AND NOT EXISTS(SELECT 1 FROM brain_designer_note_deletion_authorizations a JOIN brain_trace_designer_note_refs r
 ON r.tenant_id=a.tenant_id AND r.note_id=a.note_id
 WHERE r.tenant_id=OLD.tenant_id AND r.trace_id=OLD.id)
BEGIN SELECT RAISE(ABORT,'Design traces are immutable outside source invalidation'); END;
CREATE TRIGGER IF NOT EXISTS brain_design_traces_no_delete BEFORE DELETE ON brain_design_traces
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Design traces require explicit tenant deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_artifacts_no_delete BEFORE DELETE ON brain_artifacts
WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
BEGIN SELECT RAISE(ABORT,'Artifacts require explicit tenant deletion'); END;
CREATE TRIGGER IF NOT EXISTS brain_events_no_update BEFORE UPDATE ON brain_events
BEGIN SELECT RAISE(ABORT,'Version events are immutable'); END;
{EVENTS_NO_DELETE_SQL}
"""


from .workspace import WorkspaceMixin, SCHEMA as WORKSPACE_SCHEMA, TABLES as WORKSPACE_TABLES


from .revision_drafts import RevisionDraftsMixin, SCHEMA as DRAFT_SCHEMA, TABLES as DRAFT_TABLES
from .creative_workspace import CreativeWorkspaceMixin
from .artifact_panel_state import ArtifactPanelStateMixin
from .presentation_display import PresentationDisplayMixin


class BrainStore(ArtifactPanelStateMixin, PresentationDisplayMixin, DocumentDisplayMixin, ProjectOrganizationMixin, DisplayPreviewMixin, ArtworkLibraryMixin, ReceivedFileMixin, ProvenanceMixin, LearningStoreMixin, WorkspaceMixin, RevisionDraftsMixin, CreativeWorkspaceMixin):
    def __init__(self, db_path, tenant_id, *, validate_workspace=True):
        self._tenant_id = _identifier(tenant_id, "tenant_id")
        self._studio_db = str(db_path)
        database = str(db_path)
        if database != ":memory:":
            from .account import ensure_database_admitted
            ensure_database_admitted(db_path)
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(database, timeout=5, isolation_level=None)
        try:
            self._configure_connection()
            version = self._schema_version()
            if version is None:
                if self._initialize_fresh_schema12():
                    self._db.execute("PRAGMA journal_mode=WAL")
            elif version != SCHEMA_VERSION:
                raise BrainStoreError("provenance_migration_required" if version in (10, 11) else "unsupported_schema",
                    "An explicit offline migration of a checked copy is required")
            else:
                self._validate_schema12()
                self._provenance_bind_connection()
            if database != ":memory:":
                from .account import mark_database_admitted
                mark_database_admitted(db_path)
            # Normal opens never migrate, sweep, purge or acquire a writer lock.
            # Workspace reads validate their returned roots; capture wrappers
            # retain the mutation-time sweep before applying a domain write.
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            self._db.close()
            raise

    def _configure_connection(self):
        self._db.row_factory = sqlite3.Row
        self._db.create_function("brain_lexical_score", 2, _sql_lexical_score, deterministic=True)
        self._db.create_function("brain_artwork_match", 2,
            lambda body, query: _search_normalized(query).replace("ı", "i") in _search_normalized(body).replace("ı", "i"),
            deterministic=True)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")

    def _schema_version(self):
        if not self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_schema_info'").fetchone():
            # Security-only databases are possible during initial authorization.
            if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name LIKE 'brain_%' AND name NOT IN ('brain_revocations','brain_access_holds')").fetchone():
                raise BrainStoreError("unsupported_schema", "Product schema metadata is missing")
            return None
        versions = [row[0] for row in self._db.execute("SELECT version FROM brain_schema_info")]
        if len(versions) != 1 or type(versions[0]) is not int:
            raise BrainStoreError("unsupported_schema", "Product schema metadata is invalid")
        return versions[0]

    def _validate_schema11(self):
        expected = set(re.findall(r"CREATE TABLE IF NOT EXISTS (brain_[a-z_]+)", SCHEMA + LEARNING_SCHEMA + WORKSPACE_SCHEMA + DRAFT_SCHEMA + PROVENANCE_SCHEMA))
        expected.update("brain_" + name for name in PROVENANCE_TABLES + WORKSPACE_TABLES + DRAFT_TABLES)
        found = {r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not expected.issubset(found):
            raise BrainStoreError("provenance_unproven", "Required provenance schema is missing")
        policy = self._db.execute("SELECT policy,minimum_schema,census_complete FROM brain_provenance_policy").fetchall()
        if len(policy) != 1 or tuple(policy[0]) != (PROVENANCE_POLICY,11,1):
            raise BrainStoreError("provenance_unproven", "Required provenance policy is missing")

    def _validate_schema12(self):
        self._validate_schema11()
        # Check the exact added table/trigger definitions, not just their names.
        # A lookalike permissive trigger must not admit mutable scope metadata.
        from .backup import _schema_sql, _table_shape
        expected = sqlite3.connect(":memory:")
        try:
            expected.executescript(SCOPE_SCHEMA)
            names = [r[0] for r in expected.execute("SELECT name FROM sqlite_master WHERE name LIKE 'brain_%'")]
            for name in names:
                wanted = expected.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
                actual = self._db.execute("SELECT type,sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
                if actual is None or actual["type"] != wanted[0] or _schema_sql(actual["sql"]) != _schema_sql(wanted[1]):
                    raise BrainStoreError("preference_scope_unproven", "Required preference scope schema differs")
            if _table_shape(self._db, "brain_designer_memory_scopes") != _table_shape(expected, "brain_designer_memory_scopes"):
                raise BrainStoreError("preference_scope_unproven", "Preference scope table integrity differs")
        finally:
            expected.close()

    def _schema11_ddl(self, script):
        # Execute complete SQLite statements without executescript's implicit commit.
        statement = ""
        for line in script.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                self._db.execute(statement)
                statement = ""
        if statement.strip():
            raise BrainStoreError("migration_failed", "Incomplete schema statement")

    def _initialize_fresh_schema12(self):
        self._db.execute("BEGIN IMMEDIATE")
        # Recheck under the writer lock, before any DDL.
        version = self._schema_version()
        if version is not None:
            if version != SCHEMA_VERSION:
                raise BrainStoreError("provenance_migration_required", "An explicit offline migration is required")
            self._validate_schema12()
            self._provenance_bind_connection()
            self._db.execute("COMMIT")
            return False
        self._schema11_ddl(SCHEMA + LEARNING_SCHEMA + WORKSPACE_SCHEMA + DRAFT_SCHEMA + PROVENANCE_SCHEMA + SCOPE_SCHEMA)
        self._migrate_source_memory()
        self._migrate_designer_memory()
        self._migrate_designer_notes()
        self._migrate_security_floor()
        self._migrate_design_traces()
        self._migrate_workspace_original_files()
        self._migrate_schema11_extensions()
        self._provenance_initialize(False)
        self._db.execute("UPDATE brain_schema_info SET version=12")
        self._validate_schema12()
        if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BrainStoreError("migration_failed", "Fresh schema failed its foreign-key check")
        self._db.execute("COMMIT")
        return True

    @classmethod
    def _migrate_schema10_copy(cls, db_path, *, before_commit=None):
        """Local offline maintenance only. No MCP, environment or startup route.

        The caller must provide its separately verified, stopped-reader copy and
        retain the untouched schema10 backup. No source-path migration is implied.
        """
        from .account import check_schema_compatibility
        from urllib.parse import quote
        check_schema_compatibility(db_path, allowed_versions=(10,))
        path = Path(db_path).resolve(strict=True)
        store = cls.__new__(cls)
        store._tenant_id = "_offline_schema11_migration_"
        store._db = sqlite3.connect("file:" + quote(str(path), safe="/") + "?mode=rw", uri=True, timeout=5, isolation_level=None)
        try:
            store._configure_connection()
            store._db.execute("BEGIN IMMEDIATE")
            if store._schema_version() != 10:
                raise BrainStoreError("source_schema_changed", "Offline migration requires exactly schema10 under lock")
            if store._db.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok" or store._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BrainStoreError("migration_failed", "Source copy failed integrity validation")
            store._schema11_ddl(WORKSPACE_SCHEMA + PROVENANCE_SCHEMA)
            store._migrate_schema11_extensions()
            store._provenance_initialize(True)
            store._db.execute("UPDATE brain_schema_info SET version=11")
            store._validate_schema11()
            if store._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BrainStoreError("migration_failed", "Migrated copy failed its foreign-key check")
            if before_commit is not None:
                before_commit(store)
            store._db.execute("COMMIT")
            return {"schema_version": 11, "legacy_origin_assurance": "unknown", "migration": "explicit_offline_copy"}
        except BaseException:
            if store._db.in_transaction:
                store._db.execute("ROLLBACK")
            raise
        finally:
            store._db.close()

    @classmethod
    def _for_tenant_erasure(cls, db_path, tenant_id):
        """Narrow maintenance facade; opening does not traverse retained content."""
        store = cls(db_path, tenant_id, validate_workspace=False)
        class ErasureOnly:
            __slots__ = ()
            def delete_tenant(self):
                return store.delete_tenant()
            def close(self):
                store.close()
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc_value, traceback):
                self.close()
        return ErasureOnly()

    def _migrate_designer_notes(self):
        if self._db.execute("SELECT version FROM brain_schema_info LIMIT 1").fetchone()[0] >= 4:
            return
        with self._write():
            if "source_designer_note_id" not in {row["name"] for row in self._db.execute("PRAGMA table_info(brain_designer_memories)")}:
                self._db.execute("CREATE TABLE brain_designer_memories_v4(" + DESIGNER_MEMORY_COLUMNS + ")")
                columns = "tenant_id,id,statement,category,applies_when,source_kind,source_feedback_id,source_id,source_brand_id,source_project_id,source_artifact_id,source_text_sha256,source_start,source_end,source_quote,proposal_hash,status,revision,created_at,updated_at"
                self._db.execute("INSERT INTO brain_designer_memories_v4(" + columns + ") SELECT " + columns + " FROM brain_designer_memories")
                self._db.execute("DROP INDEX IF EXISTS brain_designer_memories_status")
                self._db.execute("DROP INDEX IF EXISTS brain_designer_memories_source")
                self._db.execute("DROP TABLE brain_designer_memories")
                self._db.execute("ALTER TABLE brain_designer_memories_v4 RENAME TO brain_designer_memories")
                self._db.execute("CREATE INDEX brain_designer_memories_status ON brain_designer_memories(tenant_id,status,updated_at,id)")
                self._db.execute("CREATE INDEX brain_designer_memories_source ON brain_designer_memories(tenant_id,source_id)")
            self._db.execute("DROP TRIGGER IF EXISTS brain_events_no_delete")
            self._db.execute(EVENTS_NO_DELETE_SQL)
            if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BrainStoreError("migration_failed", "Product migration failed its foreign-key check")
            self._db.execute("UPDATE brain_schema_info SET version=4")

    def _migrate_security_floor(self):
        """Old v4 runtimes must refuse databases governed by permanent MCP holds.

        Domain records are unchanged. AuthRegistry owns its optional security
        tables; local stores also advance so later HTTP use cannot downgrade.
        This runs inside the same startup transaction as the earlier migrations.
        """
        version = self._db.execute("SELECT version FROM brain_schema_info LIMIT 1").fetchone()[0]
        if version >= 5:
            return
        if version != 4 or self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BrainStoreError("migration_failed", "Security version migration requires a valid product schema 4")
        self._db.execute("UPDATE brain_schema_info SET version=5")

    def _migrate_design_traces(self):
        version = self._db.execute("SELECT version FROM brain_schema_info LIMIT 1").fetchone()[0]
        if version >= 6:
            # Early local schema-6 candidates lacked note-derived trace closure.
            trigger = self._db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='brain_design_traces_no_update'").fetchone()
            if trigger and "brain_trace_designer_note_refs" in trigger[0]:
                return
            self._db.execute("DROP TRIGGER IF EXISTS brain_design_traces_no_update")
            self._db.execute("""CREATE TRIGGER brain_design_traces_no_update BEFORE UPDATE ON brain_design_traces
                WHEN NOT EXISTS(SELECT 1 FROM brain_source_deletion_authorizations a JOIN brain_trace_source_refs r
                    ON r.tenant_id=a.tenant_id AND r.source_id=a.source_id
                    WHERE r.tenant_id=OLD.tenant_id AND r.trace_id=OLD.id)
                AND NOT EXISTS(SELECT 1 FROM brain_designer_note_deletion_authorizations a JOIN brain_trace_designer_note_refs r
                    ON r.tenant_id=a.tenant_id AND r.note_id=a.note_id
                    WHERE r.tenant_id=OLD.tenant_id AND r.trace_id=OLD.id)
                BEGIN SELECT RAISE(ABORT,'Design traces are immutable outside source invalidation'); END""")
            return
        if version != 5 or self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BrainStoreError("migration_failed", "Design trace migration requires a valid product schema 5")
        self._db.execute("UPDATE brain_schema_info SET version=6")

    def _migrate_designer_memory(self):
        if self._db.execute("SELECT version FROM brain_schema_info LIMIT 1").fetchone()[0] < 3:
            with self._write():
                # The additive table/index definitions above leave all v1/v2 rows intact.
                self._db.execute("UPDATE brain_schema_info SET version=3")

    def _migrate_source_memory(self):
        if self._db.execute("SELECT version FROM brain_schema_info LIMIT 1").fetchone()[0] >= 2:
            return
        with self._write():
            if "source_id" not in {row["name"] for row in self._db.execute("PRAGMA table_info(brain_memories)")}:
                self._db.execute("CREATE TABLE brain_memories_v2(" + MEMORY_COLUMNS + ")")
                columns = "tenant_id,id,brand_id,project_id,statement,source_feedback_id,source_project_id,source_artifact_id,proposal_hash,status,revision,created_at,updated_at"
                self._db.execute("INSERT INTO brain_memories_v2(" + columns + ") SELECT " + columns + " FROM brain_memories")
                self._db.execute("DROP INDEX IF EXISTS brain_memories_scope")
                self._db.execute("DROP TABLE brain_memories")
                self._db.execute("ALTER TABLE brain_memories_v2 RENAME TO brain_memories")
                self._db.execute("CREATE INDEX brain_memories_scope ON brain_memories(tenant_id,brand_id,project_id,status)")
            self._db.execute("CREATE INDEX IF NOT EXISTS brain_memories_source ON brain_memories(tenant_id,source_id)")
            self._db.execute("DROP TRIGGER IF EXISTS brain_events_no_delete")
            self._db.execute("""CREATE TRIGGER brain_events_no_delete BEFORE DELETE ON brain_events
                WHEN NOT EXISTS(SELECT 1 FROM brain_deletion_authorizations WHERE tenant_id=OLD.tenant_id)
                AND NOT EXISTS(SELECT 1 FROM brain_source_event_refs r JOIN brain_source_deletion_authorizations a
                ON a.tenant_id=r.tenant_id AND a.source_id=r.source_id WHERE r.tenant_id=OLD.tenant_id AND r.event_id=OLD.event_id)
                BEGIN SELECT RAISE(ABORT,'Version events require explicit deletion'); END""")
            self._db.execute("UPDATE brain_schema_info SET version=MAX(version,2)")

    @property
    def tenant_id(self):
        return self._tenant_id

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @contextmanager
    def _write(self):
        nested = self._db.in_transaction
        self._db.execute("SAVEPOINT brain_write" if nested else "BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("RELEASE brain_write" if nested else "COMMIT")
        except BaseException:
            if nested:
                self._db.execute("ROLLBACK TO brain_write")
                self._db.execute("RELEASE brain_write")
            else:
                self._db.execute("ROLLBACK")
            raise

    def _get(self, table, resource, value):
        # table is supplied exclusively by fixed internal call sites.
        value = _identifier(value, resource + "_id")
        row = self._db.execute(f"SELECT * FROM {table} WHERE tenant_id=? AND id=?", (self._tenant_id, value)).fetchone()
        if row is None:
            raise BrainStoreError("not_found", f"{resource} was not found in the current tenant")
        return row

    def _brand(self, brand_id):
        return self._get("brain_brands", "brand", brand_id)

    def _project(self, project_id, brand_id=None):
        row = self._get("brain_projects", "project", project_id)
        if brand_id is not None and row["brand_id"] != brand_id:
            raise BrainStoreError("not_found", "project was not found in the requested brand")
        return row

    def _check_revision(self, row, expected):
        if row["revision"] != _revision(expected):
            raise BrainStoreError("revision_conflict", "The resource changed; read its latest revision before retrying",
                                  expected_revision=expected, current_revision=row["revision"])

    def _event(self, entity_type, entity_id, revision, event_type, payload, project_id=None, source_id=None, designer_note_id=None):
        if source_id is not None and designer_note_id is not None:
            raise BrainStoreError("validation_error", "An event cannot reference both source kinds")
        encoded = _json(payload)
        cursor = self._db.execute("INSERT INTO brain_events(tenant_id,entity_type,entity_id,project_id,revision,event_type,payload_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                         (self._tenant_id, entity_type, entity_id, project_id, revision, event_type, encoded, _now()))
        from . import media_quota
        if event_type in media_quota.EVENTS:
            media_quota.add(self._db, self._tenant_id, len(encoded.encode("utf8")))
        if source_id is not None:
            self._db.execute("INSERT INTO brain_source_event_refs VALUES(?,?,?)", (self._tenant_id, source_id, cursor.lastrowid))
        if designer_note_id is not None:
            self._db.execute("INSERT INTO brain_designer_note_event_refs VALUES(?,?,?)", (self._tenant_id, designer_note_id, cursor.lastrowid))

    def _cached(self, operation, request_key, payload):
        request_key = _identifier(request_key, "request_key")
        if len(request_key) > 128:
            raise BrainStoreError("validation_error", "request_key must be at most 128 characters", field="request_key")
        if self._provenance_domain() != "unknown":
            payload = {"payload": payload, "provenance_domain": self._provenance_domain(), "provenance_policy": PROVENANCE_POLICY}
        payload_hash = hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()
        row = self._db.execute("SELECT payload_hash,response_json FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",
                               (self._tenant_id, operation, request_key)).fetchone()
        if row is not None:
            if row["payload_hash"] != payload_hash:
                raise BrainStoreError("idempotency_conflict", "This request_key was already used with a different payload")
            return json.loads(row["response_json"]), payload_hash
        return None, payload_hash

    def _remember(self, operation, request_key, payload_hash, result):
        encoded = _json(result)
        self._db.execute("INSERT INTO brain_idempotency VALUES(?,?,?,?,?,?)",
                         (self._tenant_id, operation, request_key, payload_hash, encoded, _now()))
        from . import media_quota
        if operation in media_quota.OPERATIONS:
            media_quota.record(self._db, self._tenant_id, operation, request_key, payload_hash, encoded)

    def _brand_dict(self, row):
        canonical = _normalized(row["name"])
        aliases = [alias[0] for alias in self._db.execute("SELECT display_alias FROM brain_brand_aliases WHERE tenant_id=? AND brand_id=? AND normalized_alias<>? ORDER BY normalized_alias",
                                                         (self._tenant_id, row["id"], canonical))]
        result = {"id": row["id"], "name": row["name"], "aliases": aliases, "revision": row["revision"]}
        personal = self._personal_container_record(row["id"])
        if personal:
            # Display only. Never move projects or reassign their learning permissions.
            domain = personal["creation_domain"]
            result.update(scope_kind="personal_workspace", client_brand=False)
            if domain == "caller_excluded":
                result.update(name="Personal work · No personalization", workspace_kind="excluded")
            elif domain == "unknown":
                result.update(name="Personal work", workspace_kind="personal")
            else:
                result.update(name="Test workspace", workspace_kind="test")
        return result

    @staticmethod
    def _project_dict(row, include_brief=False):
        result = {key: row[key] for key in ("id", "brand_id", "title", "revision")}
        if include_brief:
            result["brief"] = row["brief"]
        return result

    def _artifact_design_version(self, row, event=None):
        """Read only the original identity-bound, bounded creation record.

        Missing/invalid legacy metadata stays unclassified. A caller-provided
        preview or a different project's event can never supply these labels.
        """
        from .design_version import DesignVersion, MAX_EVENT_BYTES
        if event is None:
            event = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? "
                "AND entity_type='artifact' AND entity_id=? AND revision=1 AND event_type='artifact_version_created' "
                "ORDER BY event_id LIMIT 1", (self._tenant_id, row["project_id"], row["id"])).fetchone()
        if not event or len(event["payload_json"].encode("utf-8")) > MAX_EVENT_BYTES:
            return None
        try:
            payload = json.loads(event["payload_json"])
            if not isinstance(payload, dict) or any(payload.get(key) != row[key] for key in
                    ("id", "brand_id", "project_id", "sha256", "uri", "name", "project_revision")):
                return None
            metadata = DesignVersion.model_validate(payload["design_version"]).model_dump()
            base = metadata["base"]
            if base and not self._db.execute("SELECT 1 FROM brain_artifacts WHERE tenant_id=? AND project_id=? "
                    "AND id=? AND sha256=? AND project_revision<?", (self._tenant_id, row["project_id"],
                    base["artifact_id"], base["sha256"], row["project_revision"])).fetchone():
                return None
            return metadata
        except (ValueError, TypeError, KeyError):
            return None

    def _artifact_declared_base(self, row):
        """Exact original declared ancestry; never infer from bytes or recency."""
        metadata = self._artifact_design_version(row)
        return metadata["base"] if metadata else None

    def _maximum_design_milestone(self, project_id):
        # Stream the project's original creation events; no history list is
        # materialized and no schema/counter is introduced. Called only for an
        # actual new milestone while holding the same registration write lock.
        maximum = 0
        rows = self._db.execute("SELECT a.*,e.payload_json FROM brain_artifacts a JOIN brain_events e "
            "ON e.tenant_id=a.tenant_id AND e.project_id=a.project_id AND e.entity_id=a.id "
            "WHERE a.tenant_id=? AND a.project_id=? AND e.entity_type='artifact' AND e.revision=1 "
            "AND e.event_type='artifact_version_created' AND e.event_id=(SELECT MIN(first.event_id) "
            "FROM brain_events first WHERE first.tenant_id=a.tenant_id AND first.project_id=a.project_id "
            "AND first.entity_type='artifact' AND first.entity_id=a.id AND first.revision=1 "
            "AND first.event_type='artifact_version_created')", (self._tenant_id, project_id))
        for row in rows:
            metadata = self._artifact_design_version(row, row)
            if metadata and metadata["milestone"] is not None:
                maximum = max(maximum, metadata["milestone"])
        return maximum

    def _artifact_dict(self, row):
        result = {**{key: row[key] for key in ("id", "brand_id", "project_id", "name", "uri", "sha256", "project_revision")},
                  "revision": 1, "content_verified": False, "storage": "reference_only"}
        result["panel_state"] = self._artifact_panel_state(row)
        from .artwork_source import source_review_for_artifact, source_assurance
        source_review = source_review_for_artifact(self, row)
        result["source_assurance"] = source_assurance(source_review)
        archived = self._archive_manifest(row)
        if archived is not None and result["source_assurance"]["state"] not in {"reference_only","unavailable"}:
            result.update(storage="archived_bytes",archive={"state":"stored",**{key:archived[key] for key in ("content_sha256","mime_type","byte_size")},"expires_at":None})
        if source_review is not None and "reference_classification" in source_review:
            result["source_classification"] = source_review["reference_classification"]
        elif source_review is not None and not source_review.get("invalid"):
            result["source_review"] = source_review
            if source_review["role"] == "recovered_artwork":
                from .artwork_source import recovered_preview_binding
                result["recovered_preview_binding"] = recovered_preview_binding(self, row)
        result["artifact_sequence"] = self._db.execute("SELECT COUNT(*) FROM brain_artifacts WHERE tenant_id=? "
            "AND project_id=? AND project_revision<=?", (self._tenant_id, row["project_id"], row["project_revision"])).fetchone()[0]
        metadata = self._artifact_design_version(row)
        if metadata is not None:
            result["design_version"] = metadata
            if metadata["base"] is not None:
                result["parent_artifact_id"] = metadata["base"]["artifact_id"]
        from .creative_relations import artifact_creative_relation
        relation = artifact_creative_relation(self, row)
        if relation is not None:
            result["creative_relation"] = relation
        received = self._received_file_semantics(row)
        if received is not None:
            result.update(received)
            result["storage"] = "received_identity_and_derived_preview"
        if result["source_assurance"]["state"] == "reference_only":
            result["storage"] = "reference_only"
        return result

    def _feedback_dict(self, row, excerpt=False, excerpt_terms=()):
        start, end = _context_excerpt_bounds(row["text"], excerpt_terms) if excerpt else (0, len(row["text"]))
        body = row["text"][start:end]
        result = {**{key: row[key] for key in ("id", "brand_id", "project_id", "artifact_id", "project_revision")},
                "text": body, "revision": 1, "scope_kind": "project", "content_role": "untrusted_feedback",
                "truncated": len(body) != len(row["text"]), "full_text_length": len(row["text"]),
                "text_sha256": hashlib.sha256(row["text"].encode("utf-8")).hexdigest(),
                "text_start": start, "text_end": end, "offset_unit": "python_unicode_codepoints",
                "source_ref": {"kind": "feedback", "feedback_id": row["id"], "project_id": row["project_id"], "artifact_id": row["artifact_id"]}}
        result["excerpt_coverage"] = _context_excerpt_coverage(row["text"], start, end, excerpt_terms)
        event = self._db.execute("SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='feedback' AND entity_id=? AND event_type='feedback_created' ORDER BY event_id LIMIT 1",
                                 (self._tenant_id, row['project_id'], row['id'])).fetchone()
        if event:
            captured = json.loads(event['payload_json'])
            if 'revision_checks' in captured:
                result['revision_checks'] = captured['revision_checks']
            if 'layout_relation' in captured:
                result['layout_relation'] = captured['layout_relation']
            view_ref = captured.get('view_ref')
            if view_ref:
                result.update(view_ref=view_ref, view_ref_verification='artifact_hash_matched; page_and_render_reported_by_host')
        return result

    def _memory_dict(self, row, include_quote=False):
        result = {key: row[key] for key in ("id", "brand_id", "project_id", "status", "revision")}
        result["scope_kind"] = "project" if row["project_id"] else "brand"
        if row["status"] != "forgotten":
            from .memory_scope import applicability
            result["scope_applicability"] = applicability(self, row)
        if row["status"] != "forgotten":
            result.update(statement=row["statement"], human_review_verified=False)
            if row["source_id"] is None:
                result.update(source_feedback_id=row["source_feedback_id"],
                              source_ref={"kind": "feedback", "feedback_id": row["source_feedback_id"],
                                          "project_id": row["source_project_id"], "artifact_id": row["source_artifact_id"]},
                              source_verification="reference_exists; semantic_claim_not_verified")
            else:
                result.update(source_id=row["source_id"], quote_verified=True,
                              source_ref={"kind": "project_source", "source_id": row["source_id"], "project_id": row["source_project_id"],
                                          "text_sha256": row["source_text_sha256"], "start": row["source_start"], "end": row["source_end"],
                                          "offset_unit": "python_unicode_codepoints"},
                              source_verification="exact_selected_text_hash_and_slice; semantic_claim_not_verified")
                if include_quote:
                    result["evidence_quote"] = row["source_quote"]
        return result

    @staticmethod
    def _source_dict(row, excerpt=False, include_text=True, excerpt_terms=()):
        result = {key: row[key] for key in ("id", "brand_id", "project_id", "status", "revision", "project_revision")}
        if row["status"] == "active":
            result.update({key: row[key] for key in ("title", "kind", "reference_uri", "original_sha256", "text_sha256", "source_date", "speaker_role")})
            result.update(full_text_length=len(row["selected_text"]), text_included=include_text, offset_unit="python_unicode_codepoints",
                          original_sha256_verified=False, speaker_role_verified=False, source_date_verified=False, scope_kind="project",
                          content_role="untrusted_selected_historical_source", semantic_claim_verified=False)
            if include_text:
                start, end = _context_excerpt_bounds(row["selected_text"], excerpt_terms) if excerpt else (0, len(row["selected_text"]))
                text = row["selected_text"][start:end]
                result.update(selected_text=text, truncated=len(text) != len(row["selected_text"]), text_start=start, text_end=end,
                              excerpt_coverage=_context_excerpt_coverage(row["selected_text"], start, end, excerpt_terms))
        return result

    @staticmethod
    def _designer_note_dict(row, include_text=True):
        result = {key: row[key] for key in ("id", "status", "revision")}
        result["scope_kind"] = "designer"
        if row["status"] == "active":
            result.update(text_sha256=row["text_sha256"], full_text_length=len(row["selected_text"]),
                          offset_unit="python_unicode_codepoints", text_included=include_text,
                          content_role="untrusted_selected_user_statement", authorship_verified=False,
                          semantic_claim_verified=False)
            if include_text:
                result.update(selected_text=row["selected_text"], text_start=0, text_end=len(row["selected_text"]))
        return result

    def _preference_scope(self, memory_id):
        row = self._db.execute("SELECT scope_version,host,kind,phase FROM brain_designer_memory_scopes WHERE tenant_id=? AND memory_id=?",
                               (self._tenant_id, memory_id)).fetchone()
        return {"version": row["scope_version"], "host": row["host"], "kind": row["kind"], "phase": row["phase"]} if row else None

    def _provenance_body(self, kind, row):
        body = super()._provenance_body(kind, row)
        # The schema10->11 offline stage has no scope table. Never change its
        # historical digest or silently assign a scope to old preferences.
        if kind == "designer_memory" and self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_designer_memory_scopes'").fetchone():
            scope = self._db.execute("SELECT scope_version,host,kind,phase FROM brain_designer_memory_scopes WHERE tenant_id=? AND memory_id=?",
                                     (row["tenant_id"], row["id"])).fetchone()
            if scope:
                body = {**body, "preference_scope_v1": {"version": scope["scope_version"], "host": scope["host"], "kind": scope["kind"], "phase": scope["phase"]}}
        return body

    def _designer_memory_dict(self, row, include_evidence=False, context=False):
        from .designer_memory_scope import applicability
        full_row = row if "source_kind" in row.keys() else self._get("brain_designer_memories", "designer_memory", row["id"])
        personal_applicability = applicability(self, full_row)
        scope = self._preference_scope(row["id"])
        scope_metadata = {"personal_scope_applicability": personal_applicability, "preference_scope": scope, "scope_assurance": "typed_caller_reported" if scope else "legacy_unscoped",
                          "scope_human_intent_verified": False,
                          "workflow_scope_review_required": scope is None and row["category"] == "workflow"}
        if context:
            return {**{key: row[key] for key in ("id", "revision", "statement", "category", "applies_when")}, **scope_metadata}
        result = {key: row[key] for key in ("id", "status", "revision")}
        result["scope_kind"] = "designer"
        result.update(scope_metadata)
        if row["status"] != "forgotten":
            result.update({key: row[key] for key in ("statement", "category", "applies_when")})
            result.update(human_review_verified=False, approval_scope="designer_across_brands" if personal_applicability["effective_scope"] == "personal" else "originating_project_only",
                          source_verification="exact_text_hash_and_slice; semantic_claim_not_verified")
            if include_evidence:
                reference = {"kind": row["source_kind"], "id": row["source_feedback_id"] or row["source_id"] or row["source_designer_note_id"],
                             "text_sha256": row["source_text_sha256"], "start": row["source_start"], "end": row["source_end"],
                             "offset_unit": "python_unicode_codepoints"}
                if row["source_kind"] != "designer_note":
                    reference.update(brand_id=row["source_brand_id"], project_id=row["source_project_id"])
                else:
                    reference["authorship_verified"] = False
                if row["source_artifact_id"]:
                    reference["artifact_id"] = row["source_artifact_id"]
                result.update(source_ref=reference, evidence_quote=row["source_quote"], quote_verified=True)
        return result

    @_read_snapshot
    def list_brands(self, limit=LIST_LIMIT, offset=0):
        limit, offset = _page(limit, offset)
        return [self._brand_dict(row) for row in self._db.execute("SELECT * FROM brain_brands WHERE tenant_id=? ORDER BY created_at DESC,id LIMIT ? OFFSET ?",
                                                                 (self._tenant_id, limit, offset))]

    def create_brand(self, name, aliases=None):
        name = _text(name, "name", 200, trim=True)
        aliases = [] if aliases is None else aliases
        if not isinstance(aliases, list) or len(aliases) > 50:
            raise BrainStoreError("validation_error", "aliases must be a list with at most 50 entries", field="aliases")
        values = {}
        for alias in [name] + aliases:
            alias = _text(alias, "alias", 200, trim=True)
            normalized = _normalized(alias)
            if not normalized:
                raise BrainStoreError("validation_error", "Alias normalization cannot be empty")
            values.setdefault(normalized, alias)
        with self._write():
            for normalized in values:
                if self._db.execute("SELECT 1 FROM brain_brand_aliases WHERE tenant_id=? AND normalized_alias=?",
                                    (self._tenant_id, normalized)).fetchone():
                    raise BrainStoreError("alias_conflict", "A normalized brand name or alias is already in use in this tenant")
            brand_id, now = _id("brand"), _now()
            self._db.execute("INSERT INTO brain_brands VALUES(?,?,?,1,?,?)", (self._tenant_id, brand_id, name, now, now))
            self._db.executemany("INSERT INTO brain_brand_aliases VALUES(?,?,?,?)",
                                 [(self._tenant_id, normalized, brand_id, alias) for normalized, alias in values.items()])
            result = self._brand_dict(self._brand(brand_id))
            self._event("brand", brand_id, 1, "brand_created", result)
        return result

    @_read_snapshot
    def resolve_brand(self, query):
        query = _text(query, "query", 200, trim=True)
        row = self._db.execute("SELECT b.* FROM brain_brand_aliases a JOIN brain_brands b ON b.tenant_id=a.tenant_id AND b.id=a.brand_id "
                               "WHERE a.tenant_id=? AND a.normalized_alias=?", (self._tenant_id, _normalized(query))).fetchone()
        if row is None:
            raise BrainStoreError("not_found", "No exact normalized brand name or alias matches this query")
        return self._brand_dict(row)

    def start_project(self, brand_id, title, brief, request_key):
        brand_id = _identifier(brand_id, "brand_id")
        title = _text(title, "title", 240, trim=True)
        brief = _text(brief, "brief", 32000, multiline=True)
        payload = {"brand_id": brand_id, "title": title, "brief": brief}
        with self._write():
            cached, payload_hash = self._cached("start_project", request_key, payload)
            if cached is not None:
                return cached
            self._brand(brand_id)
            project_id, now = _id("project"), _now()
            self._db.execute("INSERT INTO brain_projects VALUES(?,?,?,?,?,1,?,?)", (self._tenant_id, project_id, brand_id, title, brief, now, now))
            result = self._project_dict(self._project(project_id), include_brief=True)
            self._event("project", project_id, 1, "project_started", result, project_id)
            self._remember("start_project", request_key, payload_hash, result)
        return result

    @_read_snapshot
    def list_projects(self, brand_id, limit=LIST_LIMIT, offset=0):
        limit, offset = _page(limit, offset)
        self._brand(brand_id)
        return [{**self._project_dict(row), "organization": self._project_organization_summary(row["id"])}
                for row in self._db.execute("SELECT * FROM brain_projects WHERE tenant_id=? AND brand_id=? ORDER BY updated_at DESC,id LIMIT ? OFFSET ?",
                                           (self._tenant_id, brand_id, limit, offset))]

    def get_process_metrics(self, *, days=14, timezone_name="UTC"):
        from .process_metrics import get_process_metrics
        return get_process_metrics(self, days=days, timezone_name=timezone_name)

    @_read_snapshot
    def get_project(self, project_id):
        project = self._project(project_id)
        result = self._project_dict(project, include_brief=True)
        result["artifacts"] = [self._artifact_dict(row) for row in self._db.execute("SELECT * FROM brain_artifacts WHERE tenant_id=? AND project_id=? ORDER BY project_revision DESC LIMIT ?",
                                                                                 (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT))]
        result["feedback"] = [self._feedback_dict(row, excerpt=True) for row in self._db.execute("SELECT * FROM brain_feedback WHERE tenant_id=? AND project_id=? ORDER BY project_revision DESC LIMIT ?",
                                                                                (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT))]
        result["memories"] = [self._memory_dict(row) for row in self._db.execute("SELECT * FROM brain_memories WHERE tenant_id=? AND project_id=? AND status<>'forgotten' ORDER BY updated_at DESC,id LIMIT ?",
                                                                               (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT))]
        result["historical_sources"] = [self._source_dict(row, excerpt=True) for row in self._db.execute(
            "SELECT * FROM brain_project_sources WHERE tenant_id=? AND project_id=? AND status='active' ORDER BY project_revision DESC LIMIT ?",
            (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT))]
        result["recent_events"] = [{key: row[key] for key in ("entity_type", "entity_id", "revision", "event_type")}
                                   for row in self._db.execute("SELECT * FROM brain_events WHERE tenant_id=? AND project_id=? ORDER BY event_id DESC LIMIT ?",
                                                               (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT))]
        totals = {label: self._db.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id=? AND project_id=?" + (" AND status<>'forgotten'" if label == "memories" else " AND status='active'" if label == "historical_sources" else ""),
                                          (self._tenant_id, project_id)).fetchone()[0]
                  for label, table in (("artifacts", "brain_artifacts"), ("feedback", "brain_feedback"), ("memories", "brain_memories"), ("historical_sources", "brain_project_sources"), ("recent_events", "brain_events"))}
        result["coverage"] = {"limit_per_collection": PROJECT_DETAIL_LIMIT, "totals": totals,
                              "has_more": {key: totals[key] > len(result[key]) for key in totals}}
        traces = self.list_design_traces(project_id, limit=PROJECT_DETAIL_LIMIT)
        result["design_traces"] = [{key: item[key] for key in ("id", "artifact_id", "outcome", "status", "revision")}
                                   for item in traces]
        count = self._db.execute("SELECT COUNT(*) FROM brain_design_traces WHERE tenant_id=? AND project_id=?",
                                 (self._tenant_id, project_id)).fetchone()[0]
        result["coverage"]["totals"]["design_traces"] = count
        result["coverage"]["has_more"]["design_traces"] = count > len(traces)
        result["decision_context"] = self._decision_context(project_id)
        result["selected_artifact"] = result["decision_context"]["selection"]["artifact"]
        result["current_brief"] = self._current_brief(project)
        result["current_brief_content"] = self._current_brief_content(project)
        result["organization"] = self._project_organization(project_id)
        return result

    def _current_brief(self, project):
        """Resolve the durable metadata-only choice in the caller's read snapshot.

        This event contains no source text/hash/title and deliberately survives
        source deletion, like existing deletion tombstones. Linking it to the
        source-content event purge would silently revive an older choice.
        """
        result = {"project_id": project["id"], "brand_id": project["brand_id"],
                  "state": "unselected", "brief_ref": None, "text_sha256": None,
                  "selection_project_revision": None, "selection_basis": None,
                  "human_review_verified": False}
        event = self._db.execute("SELECT revision,payload_json FROM brain_events WHERE tenant_id=? "
                                 "AND project_id=? AND entity_type='project' AND entity_id=? "
                                 "AND event_type='project_brief_selected' ORDER BY event_id DESC LIMIT 1",
                                 (self._tenant_id, project["id"], project["id"])).fetchone()
        if event is None:
            return result
        ref = json.loads(event["payload_json"])
        result.update(state="invalidated", selection_project_revision=event["revision"],
                      selection_basis="explicit_api_call", reason="selection_record_invalid")
        if not isinstance(ref, dict) or event["revision"] > project["revision"]:
            return result
        if ref == {"kind": "project_initial"}:
            result.update(state="selected", brief_ref=ref,
                          text_sha256=hashlib.sha256(project["brief"].encode("utf-8")).hexdigest())
        elif (set(ref) == {"kind", "source_id", "source_revision"} and ref["kind"] == "project_source"
              and isinstance(ref["source_id"], str) and type(ref["source_revision"]) is int and ref["source_revision"] >= 1):
            result["brief_ref"] = ref
            source = self._db.execute("SELECT * FROM brain_project_sources WHERE tenant_id=? AND id=? "
                                      "AND project_id=? AND brand_id=?",
                                      (self._tenant_id, ref["source_id"], project["id"], project["brand_id"])).fetchone()
            if source is None or source["status"] != "active":
                result["reason"] = "selected_source_deleted_or_unavailable"
                return result
            if source["revision"] != ref["source_revision"] or source["kind"] != "brief":
                result["reason"] = "selected_source_revision_or_kind_changed"
                return result
            result.update(state="selected", text_sha256=source["text_sha256"])
        else:
            return result
        result.pop("reason")
        return result

    def _current_brief_content(self, project):
        """Full selected content, separately from the legacy metadata receipt."""
        selection = self._current_brief(project)
        if selection["state"] != "selected":
            return None
        ref = selection["brief_ref"]
        content = (project["brief"] if ref["kind"] == "project_initial" else
                   self._get("brain_project_sources", "project_source", ref["source_id"])["selected_text"])
        return {"brief_ref": ref, "text_sha256": selection["text_sha256"],
                "selection_project_revision": selection["selection_project_revision"],
                "selected_text": content, "text_start": 0, "text_end": len(content),
                "full_text_length": len(content), "truncated": False,
                "offset_unit": "python_unicode_codepoints",
                "content_role": "explicitly_selected_current_brief", "semantic_claim_verified": False}

    def select_project_brief(self, project_id, brief_ref, text_sha256, request_key, expected_revision):
        """Record one explicit brief choice; never rewrite initial/source text."""
        project_id = _identifier(project_id, "project_id")
        expected_revision = _revision(expected_revision)
        text_sha256 = _sha256(text_sha256, "text_sha256")
        if not isinstance(brief_ref, dict):
            raise BrainStoreError("validation_error", "brief_ref must be an explicit initial or source reference")
        if brief_ref == {"kind": "project_initial"}:
            ref = {"kind": "project_initial"}
        elif set(brief_ref) == {"kind", "source_id", "source_revision"} and brief_ref["kind"] == "project_source":
            ref = {"kind": "project_source", "source_id": _identifier(brief_ref["source_id"], "source_id"),
                   "source_revision": _revision(brief_ref["source_revision"])}
        else:
            raise BrainStoreError("validation_error", "Source brief_ref requires source_id and source_revision; initial accepts only kind")
        payload = {"project_id": project_id, "brief_ref": ref, "text_sha256": text_sha256,
                   "expected_revision": expected_revision}
        request_key = _identifier(_text(request_key, "request_key", 128), "request_key")
        try:
            request_key = hashlib.sha256(request_key.encode("utf-8")).hexdigest()
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "request_key must contain valid Unicode", field="request_key") from exc
        with self._write():
            cached, payload_hash = self._cached("select_project_brief", request_key, payload)
            project = self._project(project_id)
            source = None
            if ref["kind"] == "project_source":
                source = self._get("brain_project_sources", "project_source", ref["source_id"])
                if source["project_id"] != project_id or source["brand_id"] != project["brand_id"]:
                    raise BrainStoreError("not_found", "Brief source was not found in this project")
                if source["status"] != "active":
                    raise BrainStoreError("source_deleted", "Deleted sources cannot be selected or restored by retry")
                self._check_revision(source, ref["source_revision"])
                if source["kind"] != "brief":
                    raise BrainStoreError("validation_error", "Only a registered brief source can be selected")
            if cached is not None:
                return cached  # Original receipt only; retry never reselects an older brief.
            self._check_revision(project, expected_revision)
            actual_hash = source["text_sha256"] if source is not None else hashlib.sha256(project["brief"].encode("utf-8")).hexdigest()
            if actual_hash != text_sha256:
                raise BrainStoreError("evidence_mismatch", "The brief text hash does not match the referenced revision")
            revision = self._advance_project(project, "project_brief_selected", ref)
            result = {"project_id": project_id, "brand_id": project["brand_id"], "project_revision": revision,
                      "receipt_kind": "project_brief_selection", "current_state_requires_read": True,
                      "brief_ref": ref, "text_sha256": actual_hash, "human_review_verified": False}
            self._remember("select_project_brief", request_key, payload_hash, result)
            if source is not None:
                # Source deletion scrubs cached hashes; the metadata-only choice
                # event remains so reads invalidate instead of falling back.
                self._db.execute("INSERT INTO brain_source_request_refs VALUES(?,?,?,?)",
                                 (self._tenant_id, source["id"], "select_project_brief", request_key))
        return result

    def _decision_context(self, project_id):
        """Bounded version/choice pointers inside the caller's scoped read snapshot.

        Selection is independent of recent-result windows and lexical queries.
        Read the newest selection event even if invalidated; filtering it out
        would incorrectly revive an older final. Quotes and trace snapshots
        remain available through their dedicated, authorized read operations.
        """
        latest = self._db.execute(
            "SELECT * FROM brain_artifacts WHERE tenant_id=? AND project_id=? "
            "ORDER BY project_revision DESC LIMIT 1", (self._tenant_id, project_id)).fetchone()
        choice = self._db.execute(
            "SELECT * FROM brain_design_traces WHERE tenant_id=? AND project_id=? "
            "AND selection_outcome IN ('final_selected','reopened') "
            "ORDER BY created_project_revision DESC LIMIT 1", (self._tenant_id, project_id)).fetchone()
        selection = {"state": "unselected", "artifact": None, "trace": None, "feedback_id": None,
                     "human_review_verified": False, "client_approval_verified": False}
        if choice is not None:
            selection["trace"] = {key: choice[key] for key in
                                  ("id", "revision", "status", "created_project_revision")}
            if choice["status"] != "recorded":
                selection["state"] = "invalidated"
            else:
                selection["state"] = "selected" if choice["selection_outcome"] == "final_selected" else "reopened"
                selection["feedback_id"] = json.loads(choice["snapshot_json"])["decision_feedback_ref"]["feedback_id"]
                if selection["state"] == "selected":
                    selection["artifact"] = self._artifact_dict(self._get("brain_artifacts", "artifact", choice["artifact_id"]))
        return {"latest_artifact": self._artifact_dict(latest) if latest else None, "selection": selection}

    @_read_snapshot
    def get_artifact(self, artifact_id):
        return self._artifact_dict(self._get("brain_artifacts", "artifact", artifact_id))

    @_read_snapshot
    def get_feedback(self, feedback_id):
        return self._feedback_dict(self._get("brain_feedback", "feedback", feedback_id))

    @staticmethod
    def _trace_dict(row):
        result = {key: row[key] for key in ("id", "brand_id", "project_id", "artifact_id", "compare_artifact_id",
                  "supersedes_trace_id", "captured_project_revision", "created_project_revision", "status", "revision",
                  "snapshot_sha256")}
        if row["status"] == "recorded":
            snapshot = json.loads(row["snapshot_json"])
            result.update(snapshot=snapshot, outcome=snapshot["outcome"])
        else:
            result.update(outcome=None)
        result.update(references_verified=row["status"] == "recorded", artifact_bytes_verified=False,
                      observation_truth_verified=False, human_review_verified=False)
        return result

    @_read_snapshot
    def get_design_trace(self, trace_id):
        return self._trace_dict(self._get("brain_design_traces", "design_trace", trace_id))

    @_read_snapshot
    def list_design_traces(self, project_id, limit=50, offset=0):
        limit, offset = _page(limit, offset)
        self._project(project_id)
        return [self._trace_dict(row) for row in self._db.execute(
            "SELECT * FROM brain_design_traces WHERE tenant_id=? AND project_id=? "
            "ORDER BY created_project_revision DESC,id LIMIT ? OFFSET ?", (self._tenant_id, project_id, limit, offset))]

    def _trace_shared_inputs(self, project, links, input_ids):
        if not isinstance(links, list) or len(links) > 8 or len(links) + len(input_ids) > 20:
            raise BrainStoreError("validation_error", "Shared source count exceeds the trace input limit")
        seen = set(input_ids)
        inputs, notes = [], []
        for link in links:
            trace_object(link, {"artifact_id", "source_project_id", "sha256", "role", "authority"},
                         {"artifact_id", "source_project_id", "sha256", "role", "authority"})
            ident = _identifier(link["artifact_id"], "artifact_id")
            from_project = _identifier(link["source_project_id"], "source_project_id")
            if link["role"] not in ("brand_asset", "design_reference") or ident in seen:
                raise BrainStoreError("validation_error", "Shared sources require a unique asset and a limited reuse role")
            row = self._get("brain_artifacts", "artifact", ident)
            if (row["project_id"] != from_project or row["project_id"] == project["id"] or
                    row["brand_id"] != project["brand_id"] or self._personal_container_record(project["brand_id"])):
                raise BrainStoreError("not_found", "Shared asset was not found in another project of this confirmed brand")
            if _sha256(link["sha256"], "sha256") != row["sha256"]:
                raise BrainStoreError("evidence_mismatch", "Selected shared source version changed")
            self._provenance_require("artifact", row["id"], purpose="task")
            authority = link["authority"]
            trace_object(authority, {"source_id", "text_sha256", "start", "end", "quote"},
                         {"source_id", "text_sha256", "start", "end", "quote"})
            note_id = _identifier(authority["source_id"], "shared_input_authority_source_id")
            note = self._get("brain_project_sources", "project_source", note_id)
            if (note["project_id"] != project["id"] or note["kind"] != "design_note" or note["status"] != "active"):
                raise BrainStoreError("not_found", "Selected reuse authority was not found in the current job")
            text = note["selected_text"]
            start, end = authority["start"], authority["end"]
            if (note["text_sha256"] != authority["text_sha256"] or type(start) is not int or type(end) is not int
                    or not 0 <= start < end <= len(text) or text[start:end] != authority["quote"]):
                raise BrainStoreError("evidence_mismatch", "Selected shared-source authorization excerpt changed")
            self._provenance_require("project_source", note["id"], purpose="task")
            seen.add(row["id"])
            inputs.append({k: row[k] for k in ("id", "sha256", "project_revision")})
            notes.append({k: note[k] for k in ("id", "kind", "text_sha256", "revision")})
        return inputs, notes

    def record_design_trace(self, project_id, artifact_id, brief_ref, input_artifact_ids, source_refs,
                            memory_refs, configuration, observations, outcome, decision_feedback_ref,
                            request_key, expected_revision, compare_artifact_id=None, supersedes_trace_id=None,
                            learning_refs=None, evaluation_ref=None, task_type=None, revision_feedback_refs=None,
                            production_stage=None, document_review=None, shared_input_refs=None):
        """Record references and reported observations for one immutable output revision."""
        if production_stage is not None and (production_stage not in ("first_draft", "revision", "other")
                or evaluation_ref is not None):
            raise BrainStoreError("validation_error", "A declared stage requires a normal output outside controlled evaluations")
        if learning_refs or evaluation_ref is not None:
            self._require_learning()
        project_id = _identifier(project_id, "project_id")
        artifact_id = _identifier(artifact_id, "artifact_id")
        expected_revision = _revision(expected_revision)
        if not isinstance(outcome, str) or outcome not in {"unreviewed", "working_choice", "final_selected", "rejected", "reopened"}:
            raise BrainStoreError("validation_error", "Unsupported trace outcome", field="outcome")
        try:
            if document_review is not None:
                from .document_review import normalize as normalize_document_review
                document_review = normalize_document_review(document_review)
            trace_object(brief_ref, {"kind", "source_id"}, {"kind"})
            if not isinstance(brief_ref["kind"], str) or brief_ref["kind"] not in {"project_initial", "project_source"} or (brief_ref["kind"] == "project_source") != ("source_id" in brief_ref):
                raise TraceInputError("Invalid brief_ref")
            trace_ids(input_artifact_ids, 20, "input_artifact_ids")
            trace_ids(source_refs, 20, "source_refs")
            if not isinstance(memory_refs, list) or len(memory_refs) > 20:
                raise TraceInputError("Invalid memory_refs")
            for ref in memory_refs:
                trace_object(ref, {"kind", "id", "revision"}, {"kind", "id", "revision"})
                if not isinstance(ref["kind"], str) or ref["kind"] not in {"memory", "designer_memory"} or not isinstance(ref["id"], str) or not ref["id"] or not isinstance(ref["revision"], int) or isinstance(ref["revision"], bool):
                    raise TraceInputError("Invalid memory reference")
            trace_configuration(configuration)
            trace_observations(observations)
            if outcome == "unreviewed":
                if decision_feedback_ref is not None:
                    raise TraceInputError("Unreviewed traces cannot cite a decision")
            else:
                trace_object(decision_feedback_ref, {"feedback_id", "text_sha256", "start", "end", "quote"},
                             {"feedback_id", "text_sha256", "start", "end", "quote"})
            trace_canonical({"brief_ref": brief_ref, "input_artifact_ids": input_artifact_ids,
                             "source_refs": source_refs, "memory_refs": memory_refs,
                             "configuration": configuration, "observations": observations,
                             "outcome": outcome, "decision_feedback_ref": decision_feedback_ref})
        except TraceInputError as exc:
            raise BrainStoreError("validation_error", str(exc)) from exc
        payload = {"project_id": project_id, "artifact_id": artifact_id, "compare_artifact_id": compare_artifact_id,
                   "supersedes_trace_id": supersedes_trace_id, "brief_ref": brief_ref,
                   "input_artifact_ids": input_artifact_ids, "source_refs": source_refs,
                   "memory_refs": memory_refs, "configuration": configuration,
                   "observations": observations, "outcome": outcome,
                   "decision_feedback_ref": decision_feedback_ref, "expected_revision": expected_revision}
        for key, value in (("learning_refs", learning_refs), ("evaluation_ref", evaluation_ref),
                           ("task_type", task_type), ("revision_feedback_refs", revision_feedback_refs),
                           ("production_stage", production_stage), ("document_review", document_review),
                           ("shared_input_refs", shared_input_refs)):
            if value is not None:
                payload[key] = value
        # Hash request keys so source content accidentally placed in a key is not retained.
        request_key = hashlib.sha256(_identifier(request_key, "request_key").encode("utf-8")).hexdigest()
        with self._write():
            cached, payload_hash = self._cached("record_design_trace", request_key, payload)
            if cached is not None:
                if self._get("brain_design_traces", "design_trace", cached["id"])["status"] != "recorded":
                    raise BrainStoreError("source_deleted", "A deleted source invalidated this trace request")
                return cached
            project = self._project(project_id)
            self._check_revision(project, expected_revision)
            artifact = self._get("brain_artifacts", "artifact", artifact_id)
            if artifact["project_id"] != project_id or artifact["brand_id"] != project["brand_id"]:
                raise BrainStoreError("not_found", "Artifact was not found in this project")
            if production_stage == "first_draft":
                creation = self._db.execute(
                    "SELECT json_extract(payload_json,'$.revision_request_id'),json_extract(payload_json,'$.creative_relation.kind') "
                    "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' AND entity_id=? "
                    "AND event_type='artifact_version_created' AND revision=1 LIMIT 1", (self._tenant_id, project_id, artifact_id)).fetchone()
                if revision_feedback_refs or (creation and (creation[0] or creation[1] == "revision")):
                    raise BrainStoreError("evidence_mismatch", "An explicitly revised output cannot be recorded as a first draft")
            from .selected_previews import capture_live_preview
            prior_live = capture_live_preview(self, project_id, artifact_id) if outcome == "final_selected" else None
            def project_artifact(value):
                row = self._get("brain_artifacts", "artifact", value)
                if row["project_id"] != project_id or row["brand_id"] != project["brand_id"]:
                    raise BrainStoreError("not_found", "Artifact was not found in this project")
                return {"id": row["id"], "sha256": row["sha256"], "project_revision": row["project_revision"]}
            inputs = [project_artifact(value) for value in input_artifact_ids]
            compare = project_artifact(compare_artifact_id) if compare_artifact_id is not None else None
            for observation in observations:
                for value in observation["evidence_artifact_ids"]:
                    project_artifact(value)
            previous = None
            if supersedes_trace_id is not None:
                previous = self._get("brain_design_traces", "design_trace", supersedes_trace_id)
                if previous["project_id"] != project_id or previous["brand_id"] != project["brand_id"] or previous["status"] != "recorded":
                    raise BrainStoreError("not_found", "Superseded trace was not found in this project")
            retained_links = json.loads(previous["snapshot_json"]).get("shared_input_refs", []) if previous else []
            resolved_links = retained_links if shared_input_refs is None else shared_input_refs
            if (retained_links and resolved_links != retained_links) or (resolved_links and evaluation_ref is not None):
                raise BrainStoreError("evidence_mismatch", "Reuse links cannot change on a later outcome or enter a controlled evaluation")
            try:
                shared_inputs, reuse_notes = self._trace_shared_inputs(project, resolved_links, input_artifact_ids)
            except TraceInputError as exc:
                raise BrainStoreError("validation_error", str(exc)) from exc
            inputs.extend(shared_inputs)
            brief_sources = [brief_ref["source_id"]] if brief_ref["kind"] == "project_source" else []
            source_ids = list(dict.fromkeys(source_refs + brief_sources + [note["id"] for note in reuse_notes]))
            if len(source_ids) > 20:
                raise BrainStoreError("validation_error", "Trace has more than 20 source dependencies")
            sources = []
            for value in source_ids:
                source = self._get("brain_project_sources", "project_source", value)
                if source["project_id"] != project_id or source["brand_id"] != project["brand_id"] or source["status"] != "active":
                    raise BrainStoreError("not_found", "Active source was not found in this project")
                sources.append({"id": value, "kind": source["kind"], "text_sha256": source["text_sha256"], "revision": source["revision"]})
            if brief_ref["kind"] == "project_source":
                selected = next(source for source in sources if source["id"] == brief_ref["source_id"])
                if selected["kind"] != "brief":
                    raise BrainStoreError("validation_error", "brief_ref source must be a brief")
                brief_hash = selected["text_sha256"]
                brief_length = len(self._get("brain_project_sources", "project_source", selected["id"])["selected_text"])
            else:
                brief_hash = hashlib.sha256(project["brief"].encode("utf-8")).hexdigest()
                brief_length = len(project["brief"])
            memories = []
            note_ids = []
            for ref in memory_refs:
                table = "brain_memories" if ref["kind"] == "memory" else "brain_designer_memories"
                memory = self._get(table, ref["kind"], ref["id"])
                if memory["status"] != "active" or memory["revision"] != ref["revision"]:
                    raise BrainStoreError("invalid_state", "Trace memory must be active at the cited revision")
                self._provenance_require(ref["kind"],ref["id"],ref["revision"],allow_qa=True)
                if ref["kind"] == "memory" and (memory["brand_id"] != project["brand_id"] or memory["project_id"] not in (None, project_id)):
                    raise BrainStoreError("not_found", "Memory was not found in this scope")
                if ref["kind"] == "memory":
                    from .memory_scope import eligible
                    if not eligible(self, memory, project_id):
                        raise BrainStoreError("scope_review_required", "Memory has no current authority for this project")
                if ref["kind"] == "designer_memory":
                    from .designer_memory_scope import eligible as personal_eligible
                    if not personal_eligible(self, memory, project_id):
                        raise BrainStoreError("scope_review_required", "Personal preference has no current authority for this project")
                dependency_source = memory["source_id"]
                if dependency_source is not None and dependency_source not in source_ids:
                    source_ids.append(dependency_source)
                dependency_note = memory["source_designer_note_id"] if ref["kind"] == "designer_memory" else None
                if ref["kind"] == "memory":
                    from .memory_scope import applicability
                    dependency_note = applicability(self, memory).get("authority_note_id")
                if ref["kind"] == "designer_memory":
                    from .designer_memory_scope import applicability as personal_applicability
                    authority_note = personal_applicability(self, memory).get("authority_note_id")
                    if authority_note is not None and authority_note not in note_ids:
                        note_ids.append(authority_note)
                if dependency_note is not None and dependency_note not in note_ids:
                    note_ids.append(dependency_note)
                memories.append(ref)
            if previous is not None:
                for row in self._db.execute("SELECT source_id FROM brain_trace_source_refs WHERE tenant_id=? AND trace_id=?",
                                            (self._tenant_id, previous["id"])):
                    if row[0] not in source_ids:
                        source_ids.append(row[0])
                for row in self._db.execute("SELECT note_id FROM brain_trace_designer_note_refs WHERE tenant_id=? AND trace_id=?",
                                            (self._tenant_id, previous["id"])):
                    if row[0] not in note_ids:
                        note_ids.append(row[0])
            if len(source_ids) > 20:
                raise BrainStoreError("validation_error", "Trace has more than 20 source dependencies")
            if decision_feedback_ref is not None:
                ref = decision_feedback_ref
                feedback = self._get("brain_feedback", "feedback", ref["feedback_id"])
                if feedback["project_id"] != project_id or feedback["artifact_id"] != artifact_id:
                    raise BrainStoreError("not_found", "Decision feedback was not found for this output")
                body = feedback["text"]
                if (ref["text_sha256"] != hashlib.sha256(body.encode("utf-8")).hexdigest() or
                    not isinstance(ref["start"], int) or isinstance(ref["start"], bool) or
                    not isinstance(ref["end"], int) or isinstance(ref["end"], bool) or
                    not 0 <= ref["start"] < ref["end"] <= len(body) or body[ref["start"]:ref["end"]] != ref["quote"]):
                    raise BrainStoreError("evidence_mismatch", "Decision feedback hash or exact quote differs")
            snapshot = {"brief": {"ref": brief_ref, "text_sha256": brief_hash, "length": brief_length,
                                   "controlled_evaluation_eligible": brief_length <= 12000},
                        "output": project_artifact(artifact_id), "inputs": inputs, "sources": sources,
                        "memories": memories, "configuration": configuration, "observations": observations,
                        "outcome": outcome, "decision_feedback_ref": decision_feedback_ref,
                        "comparison": compare,
                        "confounds": ["brief"] if previous and json.loads(previous["snapshot_json"])["brief"]["text_sha256"] != brief_hash else []}
            if resolved_links:
                snapshot["shared_input_refs"] = resolved_links
            if production_stage is not None:
                if previous:
                    raise BrainStoreError("validation_error", "Declare the production stage on the original output trace")
                snapshot["production_stage"] = production_stage
            if document_review is not None:
                from .document_review import bind as bind_document_review
                snapshot["document_review"] = bind_document_review(document_review, self._current_brief(project), artifact, brief_ref, brief_hash)
            if learning_refs is not None or evaluation_ref is not None:
                try:
                    self._learning().validate_trace_use(project_id, learning_refs or [], evaluation_ref, snapshot, task_type)
                except TraceInputError as exc:
                    raise BrainStoreError("validation_error", str(exc)) from exc
                snapshot["learning_refs"] = learning_refs or []
                snapshot["evaluation_ref"] = evaluation_ref
                snapshot["task_type"] = task_type
                learned_sources, learned_notes = self._learning().dependency_ids(learning_refs or [])
                source_ids = list(dict.fromkeys(source_ids + sorted(learned_sources)))
                note_ids = list(dict.fromkeys(note_ids + sorted(learned_notes)))
                if len(source_ids) > 20 or len(note_ids) > 20:
                    raise BrainStoreError("validation_error", "Learning dependencies exceed trace bounds")
            if revision_feedback_refs is not None:
                if not isinstance(revision_feedback_refs, list) or len(revision_feedback_refs) > 12:
                    raise BrainStoreError("validation_error", "Revision feedback must be a bounded batch")
                for ref in revision_feedback_refs:
                    try:
                        feedback = self._learning().quote_ref(ref)
                    except TraceInputError as exc:
                        raise BrainStoreError("validation_error", str(exc)) from exc
                    if feedback["project_id"] != project_id or feedback["artifact_id"] not in input_artifact_ids:
                        raise BrainStoreError("not_found", "Revision feedback must address an actual input version")
                snapshot["revision_feedback_refs"] = revision_feedback_refs
            try:
                snapshot_json, snapshot_sha256 = trace_canonical(snapshot)
            except TraceInputError as exc:
                raise BrainStoreError("validation_error", str(exc)) from exc
            trace_id, now = _id("trace"), _now()
            self._db.execute("INSERT INTO brain_design_traces VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'recorded',1,?,?)",
                             (self._tenant_id, trace_id, project["brand_id"], project_id, artifact_id,
                              compare_artifact_id, supersedes_trace_id, project["revision"], project["revision"] + 1,
                              snapshot_json, snapshot_sha256, outcome if outcome in {"final_selected", "reopened"} else None, now, now))
            for value in source_ids:
                self._db.execute("INSERT INTO brain_trace_source_refs VALUES(?,?,?)", (self._tenant_id, trace_id, value))
            for value in note_ids:
                self._db.execute("INSERT INTO brain_trace_designer_note_refs VALUES(?,?,?)", (self._tenant_id, trace_id, value))
            result = self._trace_dict(self._get("brain_design_traces", "design_trace", trace_id))
            self._advance_project(project, "design_trace_recorded", {"trace_id": trace_id, "snapshot_sha256": snapshot_sha256,
                                                                     "outcome": outcome})
            self._remember("record_design_trace", request_key, payload_hash, result)
            if outcome == "final_selected":
                from .selected_previews import retain_selected_preview
                retain_selected_preview(self, project_id, artifact_id, prior_live=prior_live)
            self._db.execute("INSERT INTO brain_trace_request_refs VALUES(?,?,?,?)",
                             (self._tenant_id, trace_id, "record_design_trace", request_key))
        return result

    def _advance_project(self, row, event_type, payload, source_id=None):
        revision = row["revision"] + 1
        self._db.execute("UPDATE brain_projects SET revision=?,updated_at=? WHERE tenant_id=? AND id=?", (revision, _now(), self._tenant_id, row["id"]))
        self._event("project", row["id"], revision, event_type, payload, row["id"], source_id)
        return revision

    def add_artifact(self, project_id, name, uri, sha256, request_key, expected_revision, revision_request_id=None, design_change=None, source_review=None, creative_relation=None):
        project_id = _identifier(project_id, "project_id")
        name = _text(name, "name", 240, trim=True)
        uri = _reference_uri(uri)
        if not isinstance(sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
            raise BrainStoreError("validation_error", "sha256 must contain exactly 64 hexadecimal characters", field="sha256")
        sha256 = sha256.lower()
        expected_revision = _revision(expected_revision)
        payload = {"project_id": project_id, "name": name, "uri": uri, "sha256": sha256, "expected_revision": expected_revision}
        from .artwork_source import checked_source_review
        source_review = checked_source_review(source_review, sha256)
        if source_review is not None:
            payload["source_review"] = source_review
        if revision_request_id is not None:
            payload["revision_request_id"] = _identifier(revision_request_id, "request_id")
        if design_change is not None:
            from .design_version import DesignChange
            try:
                design_change = DesignChange.model_validate(design_change).model_dump()
            except (ValueError, TypeError):
                raise BrainStoreError("validation_error", "design_change must be a bounded structured change assessment", field="design_change") from None
            payload["design_change"] = design_change
        if creative_relation is not None:
            from .creative_relations import checked_creative_relation
            creative_relation = checked_creative_relation(self, project_id, creative_relation)
            payload["creative_relation"] = creative_relation
        with self._write():
            if creative_relation is not None:
                creative_relation = checked_creative_relation(self, project_id, creative_relation)
            if self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?", (self._tenant_id, FILE_OPERATION, request_key)).fetchone():
                raise BrainStoreError("idempotency_conflict", "This key belongs to received-file registration")
            self._guard_presentation_registration(project_id, request_key, sha256, revision_request_id)
            cached, payload_hash = self._cached("add_artifact", request_key, payload)
            if cached is not None:
                return {**cached, "delivery": self._artifact_delivery(project_id, cached["id"], sha256, revision_request_id)}
            project = self._project(project_id)
            self._check_revision(project, expected_revision)
            first_artifact = not self._db.execute("SELECT 1 FROM brain_artifacts WHERE tenant_id=? AND project_id=? LIMIT 1",
                                                  (self._tenant_id, project_id)).fetchone()
            base = design_change["base"] if design_change else None
            if creative_relation is not None:
                if base is not None and base != creative_relation["base"]:
                    raise BrainStoreError("evidence_mismatch", "Creative relation base differs from the reported design-change base")
                base = creative_relation["base"]
            if revision_request_id is not None:
                request = self._workspace_request(revision_request_id, project_id)
                canonical_base = {"artifact_id": request["artifact_id"], "sha256": request["artifact_sha256"]}
                if base is not None and base != canonical_base:
                    raise BrainStoreError("evidence_mismatch", "design_change base differs from the exact revision request")
                base = canonical_base
            if design_change is not None and not first_artifact and base is None:
                raise BrainStoreError("validation_error", "A later change assessment requires its exact base artifact and hash", field="design_change.base")
            base_version = None
            if base is not None:
                _, base_artifact = self._workspace_artifact(project_id, base["artifact_id"], base["sha256"])
                base_version = self._artifact_design_version(base_artifact)
            # A significant return to older bytes can be a new direction. Only
            # equality with the exact selected base is an unchanged-byte save.
            identical_bytes = base is not None and sha256 == base["sha256"]
            wants_new = design_change and (design_change["current_instruction"] == "new_milestone" or
                design_change["current_instruction"] is None and design_change["assessment"] == "significant")
            maximum = self._maximum_design_milestone(project_id) if wants_new and not identical_bytes else 0
            from .design_version import classify_design_version
            try:
                design_version = classify_design_version(design_change, base=base, base_version=base_version,
                    first_artifact=first_artifact, maximum_milestone=maximum, identical_bytes=identical_bytes)
            except ValueError:
                raise BrainStoreError("validation_error", "Meaningful design milestone exceeds supported range") from None
            artifact_id = _id("artifact")
            self._db.execute("INSERT INTO brain_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                             (self._tenant_id, artifact_id, project["brand_id"], project_id, name, uri, sha256, project["revision"] + 1, _now()))
            result = self._artifact_dict(self._get("brain_artifacts", "artifact", artifact_id))
            result["design_version"] = design_version
            if creative_relation is not None:
                result["creative_relation"] = creative_relation
            if source_review is not None:
                result["source_review"] = source_review
                from .artwork_source import source_assurance
                result["source_assurance"] = source_assurance(source_review)
            if base is not None:
                result["parent_artifact_id"] = base["artifact_id"]
            if revision_request_id is not None:
                self._link_revision_result(revision_request_id, result)
                linked = self._workspace_request(revision_request_id, project_id)
                result.update(revision_request_id=revision_request_id,parent_artifact_id=linked["artifact_id"])
            if creative_relation is not None:
                from .design_version import MAX_EVENT_BYTES
                if len(_json(result).encode("utf-8")) > MAX_EVENT_BYTES:
                    raise BrainStoreError("validation_error", "Creative relation creation record exceeds its bounded event size")
            self._advance_project(project, "artifact_added", result)
            self._event("artifact", artifact_id, 1, "artifact_version_created", result, project_id)
            self._remember("add_artifact", request_key, payload_hash, result)
            return {**result, "delivery": self._artifact_delivery(project_id, artifact_id, sha256, revision_request_id)}

    @_read_snapshot
    def get_artifact_delivery(self, project_id, artifact_id=None, sha256=None, revision_request_id=None):
        """Recover exact registered output, including requests outside recent history."""
        project_id = _identifier(project_id, "project_id")
        if sha256 is not None:
            sha256 = _sha256(sha256, "sha256")
        if revision_request_id is not None:
            revision_request_id = _identifier(revision_request_id, "revision_request_id")
            request = self._workspace_request(revision_request_id, project_id)
            if request["result_artifact_id"] is None:
                raise BrainStoreError("result_unavailable", "This request has no registered result; recover actual output before registration")
            if artifact_id is None:
                artifact_id = request["result_artifact_id"]
        if artifact_id is None:
            raise BrainStoreError("validation_error", "An exact artifact or result-linked revision request is required")
        artifact_id = _identifier(artifact_id, "artifact_id")
        return self._artifact_delivery(project_id, artifact_id, sha256, revision_request_id, include_document_review=True)

    def record_feedback(self, project_id, artifact_id, text, request_key, expected_revision, view_ref=None, revision_checks=None, layout_relation=None):
        project_id = _identifier(project_id, "project_id")
        artifact_id = _identifier(artifact_id, "artifact_id")
        text = _text(text, "text", 12000, multiline=True)
        expected_revision = _revision(expected_revision)
        payload = {"project_id": project_id, "artifact_id": artifact_id, "text": text, "expected_revision": expected_revision}
        if layout_relation is not None:
            if not valid_relation(layout_relation):
                raise BrainStoreError("validation_error", "Expected two distinct element roles and a layout relationship", field="layout_relation")
            payload["layout_relation"] = dict(layout_relation)
        if revision_checks is not None:
            if (not isinstance(revision_checks, list) or not 1 <= len(revision_checks) <= 8
                    or any(type(check) is not str or check not in REVISION_CHECKS for check in revision_checks)
                    or len(set(revision_checks)) != len(revision_checks)):
                raise BrainStoreError("validation_error", "Expected distinct supported revision checks", field="revision_checks")
            payload["revision_checks"] = sorted(revision_checks)
        if view_ref is not None:
            fields = {'artifact_sha256', 'preview_sha256', 'page_number', 'page_count'}
            if not isinstance(view_ref, dict) or set(view_ref) != fields:
                raise BrainStoreError('validation_error', 'A page note needs exact file/page/render references', field='view_ref')
            if any(type(view_ref[key]) is not int for key in ('page_number','page_count')) or not 1 <= view_ref['page_number'] <= view_ref['page_count'] <= 100:
                raise BrainStoreError('validation_error', 'Invalid page range', field='view_ref')
            view_ref = {**view_ref, 'artifact_sha256': _sha256(view_ref['artifact_sha256'], 'artifact_sha256'),
                        'preview_sha256': _sha256(view_ref['preview_sha256'], 'preview_sha256')}
            payload['view_ref'] = view_ref
        with self._write():
            # A card may refresh the project after an uncertain successful write.
            # The revision is a first-write precondition, not a change to the note.
            # Reconstruct the original precondition from the saved result so old
            # idempotency hashes remain valid without migrating retained records.
            request_key = _identifier(request_key, "request_key")
            previous = self._db.execute(
                "SELECT response_json FROM brain_idempotency WHERE tenant_id=? AND operation='record_feedback' AND request_key=?",
                (self._tenant_id, request_key)).fetchone()
            cached_payload = payload
            if previous is not None:
                previous_result = json.loads(previous["response_json"])
                cached_payload = {**payload, "expected_revision": previous_result["project_revision"] - 1}
            cached, payload_hash = self._cached("record_feedback", request_key, cached_payload)
            if cached is not None:
                return cached
            project = self._project(project_id)
            self._check_revision(project, expected_revision)
            artifact = self._get("brain_artifacts", "artifact", artifact_id)
            if artifact["project_id"] != project_id or artifact["brand_id"] != project["brand_id"]:
                raise BrainStoreError("not_found", "artifact was not found in the requested project")
            if view_ref and view_ref['artifact_sha256'] != artifact['sha256']:
                raise BrainStoreError('evidence_mismatch', 'Page note does not match the original artifact hash', field='view_ref')
            feedback_id = _id("feedback")
            self._db.execute("INSERT INTO brain_feedback VALUES(?,?,?,?,?,?,?,?)",
                             (self._tenant_id, feedback_id, project["brand_id"], project_id, artifact_id, text, project["revision"] + 1, _now()))
            result = self._feedback_dict(self._get("brain_feedback", "feedback", feedback_id))
            if view_ref:
                result.update(view_ref=view_ref, view_ref_verification='artifact_hash_matched; page_and_render_reported_by_host')
            relation = layout_relation or explicit_panel_relation(text)
            checks = set(payload.get("revision_checks", ()))
            if relation is not None:
                checks.add("optical_alignment")
                result["layout_relation"] = relation
            if checks:
                result["revision_checks"] = sorted(checks)
            self._advance_project(project, "feedback_recorded", result)
            self._event("feedback", feedback_id, 1, "feedback_created", result, project_id)
            if checks:
                self._event("feedback", feedback_id, 1, "revision_checks_reported",
                            {"checks": sorted(checks), **({"layout_relation": relation} if relation else {})}, project_id)
            self._remember("record_feedback", request_key, payload_hash, result)
        return result

    def annotate_historical_feedback(self, feedback_id, text_sha256, revision_checks, layout_relation=None, relation_evidence=None):
        """Attach abstract checks to an existing eligible correction without replaying the note."""
        self._require_learning()
        feedback_id = _identifier(feedback_id, "feedback_id")
        text_sha256 = _sha256(text_sha256, "text_sha256")
        if (type(revision_checks) is not list or not 1 <= len(revision_checks) <= 8
                or any(type(item) is not str or item not in REVISION_CHECKS for item in revision_checks)
                or len(set(revision_checks)) != len(revision_checks)):
            raise BrainStoreError("validation_error", "Expected distinct supported revision checks")
        checks = sorted(revision_checks)
        if layout_relation is not None:
            if not valid_relation(layout_relation) or "optical_alignment" not in checks:
                raise BrainStoreError("validation_error", "Expected an optical check with two distinct roles")
            if type(relation_evidence) is not dict or set(relation_evidence) != {"feedback_id", "text_sha256", "quote"}:
                raise BrainStoreError("validation_error", "Cite the exact correction or its same-artwork clarification")
            evidence_id = _identifier(relation_evidence["feedback_id"], "feedback_id")
            evidence_sha = _sha256(relation_evidence["text_sha256"], "text_sha256")
            quote = _text(relation_evidence["quote"], "quote", 12000, multiline=True)
        elif relation_evidence is not None:
            raise BrainStoreError("validation_error", "A cited relationship requires a layout_relation")
        with self._write():
            row = self._get("brain_feedback", "feedback", feedback_id)
            self._provenance_require("feedback", feedback_id)
            if hashlib.sha256(row["text"].encode()).hexdigest() != text_sha256:
                raise BrainStoreError("evidence_mismatch", "Historical feedback has a different source hash")
            records = self._db.execute(
                "SELECT payload_json FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_id=? "
                "AND entity_type='feedback' AND event_type='revision_checks_reported' ORDER BY event_id LIMIT 2",
                (self._tenant_id, row["project_id"], feedback_id)).fetchall()
            previous = [json.loads(record[0]) for record in records]
            existing = previous[0] if previous else None
            if (existing and existing["checks"] != checks and not
                    (layout_relation and set(checks) == set(existing["checks"]) | {"optical_alignment"})):
                raise BrainStoreError("conflict", "The existing classification differs")
            extra = {}
            add_relation = False
            if layout_relation is not None:
                evidence = row if evidence_id == feedback_id else self._get("brain_feedback", "feedback", evidence_id)
                if (evidence["artifact_id"] != row["artifact_id"] or evidence["project_id"] != row["project_id"]
                        or evidence["project_revision"] < row["project_revision"]):
                    raise BrainStoreError("evidence_mismatch", "Select the original correction or a later note on the same artwork")
                self._provenance_require("feedback", evidence_id)
                if (hashlib.sha256(evidence["text"].encode()).hexdigest() != evidence_sha
                        or quote not in evidence["text"] or not supports_annotation(evidence["text"], quote, layout_relation)):
                    raise BrainStoreError("evidence_mismatch", "The selected statement does not establish the proposed relationship")
                extra = {"layout_relation":layout_relation,
                         "relation_evidence":{"feedback_id":evidence_id, "text_sha256":evidence_sha,
                                              "quote_sha256":hashlib.sha256(quote.encode()).hexdigest()}}
                prior = next((record for record in reversed(previous) if "layout_relation" in record), None)
                if prior and (prior["layout_relation"] != layout_relation
                              or prior.get("relation_evidence", extra["relation_evidence"]) != extra["relation_evidence"]):
                    raise BrainStoreError("conflict", "The existing relationship or its source differs")
                add_relation = prior is None or "relation_evidence" not in prior
            if not existing or add_relation:
                self._event("feedback", feedback_id, 1, "revision_checks_reported",
                            {"checks": checks, "historical_source_sha256": text_sha256, **extra}, row["project_id"])
        return {"feedback_id": feedback_id, "revision_checks": checks, "source_sha256": text_sha256, **extra}

    def _revision_check_context(self, brand_id=None):
        """Prioritize checks using eligible feedback. Never transfer text or creative decisions."""
        from .features import learning_enabled
        if not learning_enabled():
            return []
        query = (
            "SELECT f.id, f.artifact_id, f.brand_id, e.payload_json FROM brain_events e "
            "JOIN brain_feedback f ON f.tenant_id=e.tenant_id AND f.id=e.entity_id "
            "WHERE e.tenant_id=? AND e.entity_type='feedback' AND e.event_type='revision_checks_reported' ")
        recent = " ORDER BY e.event_id DESC LIMIT 64"
        rows = self._db.execute(query + recent, (self._tenant_id,)).fetchall()
        eligibility = {}
        def eligible(row, payload):
            evidence_id = payload.get("relation_evidence", {}).get("feedback_id", row["id"])
            for feedback_id in {row["id"], evidence_id}:
                if feedback_id not in eligibility:
                    eligibility[feedback_id] = self._provenance_decision("feedback", feedback_id)["production_personalization_eligible"]
                if not eligibility[feedback_id]:
                    return False
            return True
        occurrences = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            if not eligible(row, payload):
                continue
            for check in payload["checks"]:
                if check in REVISION_CHECKS:
                    occurrences.setdefault(check, set()).add(row["artifact_id"])
        # Specific role pairs have their own brand-scoped window. A burst of
        # reviews in another brand must not displace the current brand's pairs.
        relations, scoped_artifacts = set(), set()
        if brand_id is not None:
            brand_rows = (row for row in rows if row["brand_id"] == brand_id)
            if len(rows) == 64:
                brand_rows = self._db.execute(query +
                    " AND e.project_id IN (SELECT id FROM brain_projects WHERE tenant_id=? AND brand_id=?)"
                    " AND f.brand_id=? AND json_type(e.payload_json,'$.layout_relation')='object'" + recent,
                    (self._tenant_id, self._tenant_id, brand_id, brand_id))
            for row in brand_rows:
                payload = json.loads(row["payload_json"])
                relation = payload.get("layout_relation")
                if valid_relation(relation) and eligible(row, payload):
                    relations.add((relation["subject"], relation["anchor"], relation["relation"]))
                    scoped_artifacts.add(row["artifact_id"])
            if scoped_artifacts:
                occurrences.setdefault("optical_alignment", scoped_artifacts)
        return [{"check": check, "distinct_artifacts": len(artifacts),
                 **({"layout_relations": [{"subject": subject, "anchor": anchor, "relation": relation}
                                          for subject, anchor, relation in sorted(relations)]}
                    if check == "optical_alignment" and relations else {})}
                for check, artifacts in sorted(occurrences.items(), key=lambda pair: -len(pair[1]))]

    @staticmethod
    def _source_request_key(request_key):
        """Always transform raw caller input, even if it resembles our namespace."""
        request_key = _identifier(request_key, "request_key")
        if len(request_key) > 128:
            raise BrainStoreError("validation_error", "request_key must be at most 128 characters", field="request_key")
        try:
            return "source-v1:" + hashlib.sha256(("idemind.source-request.v1\0" + request_key).encode("utf-8")).hexdigest()
        except UnicodeError:
            raise BrainStoreError("validation_error", "request_key must contain valid Unicode", field="request_key") from None

    def _migrate_schema11_extensions(self):
        """Fresh initialization or explicit offline v10 migration only, transaction-owned."""
        if not self._db.in_transaction:
            raise BrainStoreError("migration_failed", "Migration requires an owned transaction")
        # Two-phase renaming avoids collisions between raw caller keys and the new
        # representation. No prefix of a raw key is trusted as already migrated.
        rows = self._db.execute("SELECT tenant_id,request_key FROM brain_idempotency WHERE operation='register_project_source'").fetchall()
        seen = set()
        renames = []
        for row in rows:
            target = self._source_request_key(row["request_key"])
            pair = (row["tenant_id"], target)
            if pair in seen:
                raise BrainStoreError("migration_failed", "Request identity collision")
            seen.add(pair)
            stage = "m11-" + uuid4().hex
            while self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation='register_project_source' AND request_key=?", (row["tenant_id"], stage)).fetchone():
                stage = "m11-" + uuid4().hex
            renames.append((row["tenant_id"], row["request_key"], stage, target))
        self._db.execute("PRAGMA defer_foreign_keys=ON")
        for old_index, new_index in ((1, 2), (2, 3)):
            for rename in renames:
                tenant, old, new = rename[0], rename[old_index], rename[new_index]
                self._db.execute("UPDATE brain_idempotency SET request_key=? WHERE tenant_id=? AND operation='register_project_source' AND request_key=?", (new, tenant, old))
                self._db.execute("UPDATE brain_source_request_refs SET request_key=? WHERE tenant_id=? AND operation='register_project_source' AND request_key=?", (new, tenant, old))
        self._migrate_workspace_state()
        if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BrainStoreError("migration_failed", "Workspace/private-key migration failed its foreign-key check")

    def register_project_source(self, project_id, title, kind, reference_uri, original_sha256,
                                selected_text, request_key, expected_revision, source_date=None, speaker_role="unknown"):
        request_key = self._source_request_key(request_key)
        project_id = _identifier(project_id, "project_id")
        title = _text(title, "title", 240, trim=True)
        if not isinstance(kind, str) or kind not in SOURCE_KINDS:
            raise BrainStoreError("validation_error", "Unsupported selected design-source kind", field="kind")
        reference_uri = _reference_uri(reference_uri, "reference_uri")
        original_sha256 = _sha256(original_sha256, "original_sha256") if original_sha256 is not None else None
        selected_text = _text(selected_text, "selected_text", 12000, multiline=True)
        try:
            text_sha256 = hashlib.sha256(selected_text.encode("utf-8")).hexdigest()
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "selected_text must contain valid Unicode", field="selected_text") from exc
        speaker_role = _text(speaker_role, "speaker_role", 64, trim=True)
        if source_date is not None:
            source_date = _text(source_date, "source_date", 64)
            try:
                datetime.fromisoformat(source_date.replace("Z", "+00:00"))
            except ValueError as exc:
                raise BrainStoreError("validation_error", "source_date must be an explicit ISO date/datetime or null", field="source_date") from exc
        expected_revision = _revision(expected_revision)
        payload = {"project_id": project_id, "title": title, "kind": kind, "reference_uri": reference_uri,
                   "original_sha256": original_sha256, "selected_text": selected_text,
                   "expected_revision": expected_revision, "source_date": source_date, "speaker_role": speaker_role}
        with self._write():
            cached, payload_hash = self._cached("register_project_source", request_key, payload)
            if cached is not None:
                if self._get("brain_project_sources", "project_source", cached["id"])["status"] == "deleted":
                    raise BrainStoreError("source_deleted", "This selected source was deleted; its original request cannot restore it")
                return cached
            project = self._project(project_id)
            self._check_revision(project, expected_revision)
            existing = self._db.execute("SELECT * FROM brain_project_sources WHERE tenant_id=? AND project_id=? AND text_sha256=? AND status='active' AND brain_provenance_domain('project_source',id)=? ORDER BY project_revision,id LIMIT 1",
                                        (self._tenant_id, project_id, text_sha256, self._provenance_domain())).fetchone()
            if existing is not None:
                discrepancies = [field for field in ("title", "kind", "reference_uri", "original_sha256", "source_date", "speaker_role")
                                 if existing[field] != payload[field]]
                result = {**self._source_dict(existing, include_text=False), "project_revision": project["revision"], "deduplicated": True,
                          "deduplication_basis": "identical_selected_text_in_project",
                          "metadata_matches_request": not discrepancies, "metadata_discrepancies": discrepancies}
                self._remember("register_project_source", request_key, payload_hash, result)
                self._db.execute("INSERT INTO brain_source_request_refs VALUES(?,?,?,?)",
                                 (self._tenant_id, existing["id"], "register_project_source", request_key))
                return result
            source_id, now = _id("source"), _now()
            self._db.execute("INSERT INTO brain_project_sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'active',1,?,?,?)",
                             (self._tenant_id, source_id, project["brand_id"], project_id, title, kind, reference_uri,
                              original_sha256, selected_text, text_sha256, source_date, speaker_role,
                              project["revision"] + 1, now, now))
            result = self._source_dict(self._get("brain_project_sources", "project_source", source_id), include_text=False)
            self._advance_project(project, "project_source_registered", result, source_id)
            self._event("project_source", source_id, 1, "project_source_created", result, project_id, source_id)
            self._remember("register_project_source", request_key, payload_hash, result)
            self._db.execute("INSERT INTO brain_source_request_refs VALUES(?,?,?,?)",
                             (self._tenant_id, source_id, "register_project_source", request_key))
        return result

    @_read_snapshot
    def get_project_source(self, source_id):
        return self._source_dict(self._get("brain_project_sources", "project_source", source_id))

    def propose_source_memory(self, brand_id, project_id, statement, source_id, text_sha256, start, end, quote, scope_authorization_ref=None):
        brand_id = _identifier(brand_id, "brand_id")
        project_id = _identifier(project_id, "project_id") if project_id is not None else None
        if project_id is None and self._personal_container_record(brand_id):
            raise BrainStoreError("validation_error", "Personal jobs do not share a container-wide preference scope; use exact-project or separately reviewed designer memory")
        statement = _text(statement, "statement", 4000, multiline=True, trim=True)
        source_id = _identifier(source_id, "source_id")
        text_sha256 = _sha256(text_sha256, "text_sha256")
        quote = _text(quote, "quote", 12000, multiline=True)
        if any(not isinstance(value, int) or isinstance(value, bool) for value in (start, end)) or start < 0 or end <= start:
            raise BrainStoreError("validation_error", "start/end must be a nonempty ordered Unicode code-point span")
        with self._write():
            self._brand(brand_id)
            if project_id is not None:
                self._project(project_id, brand_id)
            source = self._get("brain_project_sources", "project_source", source_id)
            if source["brand_id"] != brand_id or project_id is not None and source["project_id"] != project_id:
                raise BrainStoreError("not_found", "Selected source was not found in the requested memory scope")
            if source["status"] != "active":
                raise BrainStoreError("source_deleted", "Deleted selected sources cannot support memory")
            if text_sha256 != source["text_sha256"] or end > len(source["selected_text"]) or source["selected_text"][start:end] != quote:
                raise BrainStoreError("evidence_mismatch", "The source hash, exact quote or Unicode code-point span does not match")
            payload = {"brand_id": brand_id, "project_id": project_id, "statement": statement, "source_id": source_id,
                       "text_sha256": text_sha256, "start": start, "end": end, "quote": quote}
            from .memory_scope import prepare_authority, save_authority
            authority = prepare_authority(self, brand_id, project_id, scope_authorization_ref)
            if authority is not None:
                payload["scope_authorization"] = authority
            proposal_hash = hashlib.sha256(_json(payload if self._provenance_domain() == "unknown" else {"payload": payload, "capture_domain": self._provenance_domain()}).encode("utf-8")).hexdigest()
            existing = self._db.execute("SELECT * FROM brain_memories WHERE tenant_id=? AND proposal_hash=?", (self._tenant_id, proposal_hash)).fetchone()
            if existing is not None:
                return self._memory_dict(existing, include_quote=True)
            memory_id, now = _id("memory"), _now()
            self._db.execute("INSERT INTO brain_memories(tenant_id,id,brand_id,project_id,statement,source_project_id,proposal_hash,status,revision,created_at,updated_at,source_id,source_text_sha256,source_start,source_end,source_quote) "
                             "VALUES(?,?,?,?,?,?,?,'candidate',1,?,?,?,?,?,?,?)",
                             (self._tenant_id, memory_id, brand_id, project_id, statement, source["project_id"], proposal_hash,
                              now, now, source_id, text_sha256, start, end, quote))
            save_authority(self, self._get("brain_memories", "memory", memory_id), authority)
            result = self._memory_dict(self._get("brain_memories", "memory", memory_id), include_quote=True)
            self._event("memory", memory_id, 1, "memory_proposed", result, project_id, source_id)
        return result

    def delete_project_source(self, source_id, expected_revision):
        expected_revision = _revision(expected_revision)
        with self._write():
            source = self._get("brain_project_sources", "project_source", source_id)
            self._check_revision(source, expected_revision)
            if source["status"] == "deleted":
                return self._source_dict(source)
            self._invalidate_workspace_context("project_source", source_id)
            for table,kind in (("brain_memories","memory"),("brain_designer_memories","designer_memory")):
                for linked in self._db.execute(f"SELECT id FROM {table} WHERE tenant_id=? AND source_id=?",(self._tenant_id,source_id)).fetchall():
                    self._invalidate_workspace_context(kind,linked["id"])
            project = self._project(source["project_id"], source["brand_id"])
            self._db.execute("INSERT INTO brain_source_deletion_authorizations VALUES(?,?)", (self._tenant_id, source_id))
            trace_ids_to_invalidate = [row[0] for row in self._db.execute(
                "SELECT trace_id FROM brain_trace_source_refs WHERE tenant_id=? AND source_id=?",
                (self._tenant_id, source_id))]
            for trace_id in trace_ids_to_invalidate:
                self._db.execute("UPDATE brain_design_traces SET snapshot_json=NULL,snapshot_sha256=NULL,status='invalidated',"
                                 "revision=revision+1,updated_at=? WHERE tenant_id=? AND id=? AND status='recorded'",
                                 (_now(), self._tenant_id, trace_id))
                tombstone = self._trace_dict(self._get("brain_design_traces", "design_trace", trace_id))
                self._db.execute("UPDATE brain_idempotency SET response_json=? WHERE tenant_id=? AND EXISTS("
                                 "SELECT 1 FROM brain_trace_request_refs r WHERE r.tenant_id=brain_idempotency.tenant_id "
                                 "AND r.operation=brain_idempotency.operation AND r.request_key=brain_idempotency.request_key "
                                 "AND r.trace_id=?)", (_json(tombstone), self._tenant_id, trace_id))
            removed = self._db.execute("DELETE FROM brain_memories WHERE tenant_id=? AND source_id=?", (self._tenant_id, source_id)).rowcount
            removed_designer = self._db.execute("DELETE FROM brain_designer_memories WHERE tenant_id=? AND source_id=?", (self._tenant_id, source_id)).rowcount
            self._db.execute("DELETE FROM brain_events WHERE tenant_id=? AND event_id IN (SELECT event_id FROM brain_source_event_refs WHERE tenant_id=? AND source_id=?)",
                             (self._tenant_id, self._tenant_id, source_id))
            self._db.execute("UPDATE brain_project_sources SET title=NULL,kind=NULL,reference_uri=NULL,original_sha256=NULL,selected_text=NULL,text_sha256=NULL,source_date=NULL,speaker_role=NULL,"
                             "status='deleted',revision=revision+1,project_revision=?,updated_at=? WHERE tenant_id=? AND id=?",
                             (project["revision"] + 1, _now(), self._tenant_id, source_id))
            self._learning().erase_invalidated()
            result = self._source_dict(self._get("brain_project_sources", "project_source", source_id))
            self._db.execute("UPDATE brain_idempotency SET response_json=? WHERE tenant_id=? AND EXISTS(SELECT 1 FROM brain_source_request_refs r "
                             "WHERE r.tenant_id=brain_idempotency.tenant_id AND r.operation=brain_idempotency.operation AND r.request_key=brain_idempotency.request_key AND r.source_id=?)",
                             (_json(result), self._tenant_id, source_id))
            self._advance_project(project, "project_source_deleted", {**result, "deleted_linked_memories": removed,
                                                                   "deleted_linked_designer_memories": removed_designer})
            self._db.execute("DELETE FROM brain_source_deletion_authorizations WHERE tenant_id=? AND source_id=?", (self._tenant_id, source_id))
        return {**result, "deleted_linked_memories": removed, "deleted_linked_designer_memories": removed_designer,
                "content_removed": True, "media_and_backup_erasure_verified": False}

    def propose_memory(self, brand_id, project_id, statement, source_feedback_id, scope_authorization_ref=None):
        brand_id = _identifier(brand_id, "brand_id")
        project_id = _identifier(project_id, "project_id") if project_id is not None else None
        if project_id is None and self._personal_container_record(brand_id):
            raise BrainStoreError("validation_error", "Personal jobs do not share a container-wide preference scope; use exact-project or separately reviewed designer memory")
        statement = _text(statement, "statement", 4000, multiline=True, trim=True)
        source_feedback_id = _identifier(source_feedback_id, "source_feedback_id")
        payload = {"brand_id": brand_id, "project_id": project_id, "statement": statement, "source_feedback_id": source_feedback_id}
        with self._write():
            from .memory_scope import prepare_authority, save_authority
            authority = prepare_authority(self, brand_id, project_id, scope_authorization_ref)
            if authority is not None:
                payload["scope_authorization"] = authority
            proposal_hash = hashlib.sha256(_json(payload if self._provenance_domain() == "unknown" else {"payload": payload, "capture_domain": self._provenance_domain()}).encode("utf-8")).hexdigest()
            self._brand(brand_id)
            if project_id is not None:
                self._project(project_id, brand_id)
            feedback = self._get("brain_feedback", "feedback", source_feedback_id)
            if feedback["brand_id"] != brand_id or project_id is not None and feedback["project_id"] != project_id:
                raise BrainStoreError("not_found", "feedback was not found in the requested memory scope")
            existing = self._db.execute("SELECT * FROM brain_memories WHERE tenant_id=? AND proposal_hash=?", (self._tenant_id, proposal_hash)).fetchone()
            if existing is not None:
                return self._memory_dict(existing)
            memory_id, now = _id("memory"), _now()
            self._db.execute("INSERT INTO brain_memories(tenant_id,id,brand_id,project_id,statement,source_feedback_id,source_project_id,source_artifact_id,proposal_hash,status,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,'candidate',1,?,?)",
                             (self._tenant_id, memory_id, brand_id, project_id, statement, source_feedback_id,
                              feedback["project_id"], feedback["artifact_id"], proposal_hash, now, now))
            save_authority(self, self._get("brain_memories", "memory", memory_id), authority)
            result = self._memory_dict(self._get("brain_memories", "memory", memory_id))
            self._event("memory", memory_id, 1, "memory_proposed", result, project_id)
        return result

    def review_memory(self, memory_id, decision, expected_revision):
        decisions = {"approve": "active", "active": "active", "reject": "rejected", "rejected": "rejected"}
        if not isinstance(decision, str) or decision not in decisions:
            raise BrainStoreError("validation_error", "decision must be approve/active or reject/rejected", field="decision")
        expected_revision = _revision(expected_revision)
        with self._write():
            memory = self._get("brain_memories", "memory", memory_id)
            self._check_revision(memory, expected_revision)
            if memory["status"] == "forgotten":
                raise BrainStoreError("invalid_state", "Forgotten memory cannot be reactivated")
            if decisions[decision] == "active" and memory["project_id"] is None:
                from .memory_scope import applicability
                if applicability(self, memory)["effective_scope"] != "brand":
                    raise BrainStoreError("scope_review_required", "Brand scope needs fresh explicit scope evidence; re-propose with an owner statement")
            self._invalidate_workspace_context("memory", memory_id)
            status, revision = decisions[decision], memory["revision"] + 1
            self._db.execute("UPDATE brain_memories SET status=?,revision=?,updated_at=? WHERE tenant_id=? AND id=?",
                             (status, revision, _now(), self._tenant_id, memory_id))
            result = self._memory_dict(self._get("brain_memories", "memory", memory_id))
            self._event("memory", memory_id, revision, "memory_reviewed", {**result, "decision_source": "explicit_api_call", "human_review_verified": False}, memory["project_id"], memory["source_id"])
        return result

    def forget_memory(self, memory_id, expected_revision):
        expected_revision = _revision(expected_revision)
        with self._write():
            memory = self._get("brain_memories", "memory", memory_id)
            self._check_revision(memory, expected_revision)
            if memory["status"] == "forgotten":
                return self._memory_dict(memory)
            self._invalidate_workspace_context("memory", memory_id)
            revision = memory["revision"] + 1
            self._db.execute("UPDATE brain_memories SET status='forgotten',revision=?,updated_at=? WHERE tenant_id=? AND id=?",
                             (revision, _now(), self._tenant_id, memory_id))
            result = self._memory_dict(self._get("brain_memories", "memory", memory_id))
            self._event("memory", memory_id, revision, "memory_forgotten", result, memory["project_id"], memory["source_id"])
        return result

    def register_designer_note(self, selected_text, request_key):
        selected_text = _text(selected_text, "selected_text", 4000, multiline=True)
        request_key = _identifier(request_key, "request_key")
        if len(request_key) > 128:
            raise BrainStoreError("validation_error", "request_key must be at most 128 characters", field="request_key")
        try:
            text_sha256 = hashlib.sha256(selected_text.encode("utf-8")).hexdigest()
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "selected_text must contain valid Unicode", field="selected_text") from exc
        try:
            # A caller can accidentally put source text in its request key.
            # Retain only the digest so deletion cannot leave that text in cache
            # keys, while exact old requests still hit their replay tombstone.
            request_key = hashlib.sha256(request_key.encode("utf-8")).hexdigest()
        except UnicodeError as exc:
            raise BrainStoreError("validation_error", "request_key must contain valid Unicode", field="request_key") from exc
        payload = {"selected_text": selected_text}
        with self._write():
            cached, payload_hash = self._cached("register_designer_note", request_key, payload)
            if cached is not None:
                if self._get("brain_designer_notes", "designer_note", cached["id"])["status"] == "deleted":
                    raise BrainStoreError("source_deleted", "This note was deleted; its original request cannot restore it")
                return cached
            note = self._db.execute("SELECT * FROM brain_designer_notes WHERE tenant_id=? AND text_sha256=? AND status='active' AND brain_provenance_domain('designer_note',id)=? ORDER BY created_at,id LIMIT 1",
                                    (self._tenant_id, text_sha256, self._provenance_domain())).fetchone()
            if note is None:
                note_id, now = _id("designer_note"), _now()
                self._db.execute("INSERT INTO brain_designer_notes VALUES(?,?,?,?,'active',1,?,?)",
                                 (self._tenant_id, note_id, selected_text, text_sha256, now, now))
                note = self._get("brain_designer_notes", "designer_note", note_id)
                result = self._designer_note_dict(note, include_text=False)
                self._event("designer_note", note_id, 1, "designer_note_registered", result, designer_note_id=note_id)
            else:
                result = {**self._designer_note_dict(note, include_text=False), "deduplicated": True,
                          "deduplication_basis": "identical_selected_text_in_account"}
            self._remember("register_designer_note", request_key, payload_hash, result)
            self._db.execute("INSERT INTO brain_designer_note_request_refs VALUES(?,?,?,?)",
                             (self._tenant_id, note["id"], "register_designer_note", request_key))
        return result

    @_read_snapshot
    def get_designer_note(self, note_id):
        return self._designer_note_dict(self._get("brain_designer_notes", "designer_note", note_id))

    def delete_designer_note(self, note_id, expected_revision):
        expected_revision = _revision(expected_revision)
        with self._write():
            note = self._get("brain_designer_notes", "designer_note", note_id)
            self._check_revision(note, expected_revision)
            if note["status"] == "deleted":
                return self._designer_note_dict(note)
            self._db.execute("INSERT INTO brain_designer_note_deletion_authorizations VALUES(?,?)", (self._tenant_id, note_id))
            trace_ids_to_invalidate = [row[0] for row in self._db.execute(
                "SELECT trace_id FROM brain_trace_designer_note_refs WHERE tenant_id=? AND note_id=?",
                (self._tenant_id, note_id))]
            for trace_id in trace_ids_to_invalidate:
                self._db.execute("UPDATE brain_design_traces SET snapshot_json=NULL,snapshot_sha256=NULL,status='invalidated',"
                                 "revision=revision+1,updated_at=? WHERE tenant_id=? AND id=? AND status='recorded'",
                                 (_now(), self._tenant_id, trace_id))
                tombstone = self._trace_dict(self._get("brain_design_traces", "design_trace", trace_id))
                self._db.execute("UPDATE brain_idempotency SET response_json=? WHERE tenant_id=? AND EXISTS("
                                 "SELECT 1 FROM brain_trace_request_refs r WHERE r.tenant_id=brain_idempotency.tenant_id "
                                 "AND r.operation=brain_idempotency.operation AND r.request_key=brain_idempotency.request_key "
                                 "AND r.trace_id=?)", (_json(tombstone), self._tenant_id, trace_id))
            for linked in self._db.execute("SELECT id FROM brain_designer_memories WHERE tenant_id=? AND source_designer_note_id=?",(self._tenant_id,note_id)).fetchall():
                self._invalidate_workspace_context("designer_memory",linked["id"])
            # Explicit withdrawal invalidates actual uses of this authority.
            # Merely discovering an unproven legacy scope must never do this.
            from .memory_scope import EVENT as SCOPE_EVENT, MAX_BYTES as SCOPE_MAX_BYTES
            for linked in self._db.execute(
                    "SELECT DISTINCT entity_id FROM brain_events WHERE tenant_id=? AND entity_type='memory' "
                    "AND event_type=? AND CASE WHEN length(CAST(payload_json AS BLOB))<=? AND json_valid(payload_json) "
                    "THEN json_extract(payload_json,'$.authority.id') END=?",
                    (self._tenant_id, SCOPE_EVENT, SCOPE_MAX_BYTES, note_id)).fetchall():
                self._invalidate_workspace_context("memory", linked["entity_id"])
            from .designer_memory_scope import EVENT as PERSONAL_SCOPE_EVENT
            for linked in self._db.execute(
                    "SELECT DISTINCT entity_id FROM brain_events WHERE tenant_id=? AND entity_type='designer_memory' "
                    "AND event_type=? AND CASE WHEN length(CAST(payload_json AS BLOB))<=? AND json_valid(payload_json) "
                    "THEN json_extract(payload_json,'$.authority.id') END=?",
                    (self._tenant_id, PERSONAL_SCOPE_EVENT, SCOPE_MAX_BYTES, note_id)).fetchall():
                self._invalidate_workspace_context("designer_memory", linked["entity_id"])
            removed = self._db.execute("DELETE FROM brain_designer_memories WHERE tenant_id=? AND source_designer_note_id=?",
                                       (self._tenant_id, note_id)).rowcount
            self._db.execute("DELETE FROM brain_events WHERE tenant_id=? AND event_id IN (SELECT event_id FROM brain_designer_note_event_refs WHERE tenant_id=? AND note_id=?)",
                             (self._tenant_id, self._tenant_id, note_id))
            self._db.execute("UPDATE brain_designer_notes SET selected_text=NULL,text_sha256=NULL,status='deleted',revision=revision+1,updated_at=? WHERE tenant_id=? AND id=?",
                             (_now(), self._tenant_id, note_id))
            self._learning().erase_invalidated()
            result = self._designer_note_dict(self._get("brain_designer_notes", "designer_note", note_id))
            self._db.execute("UPDATE brain_idempotency SET response_json=? WHERE tenant_id=? AND EXISTS(SELECT 1 FROM brain_designer_note_request_refs r "
                             "WHERE r.tenant_id=brain_idempotency.tenant_id AND r.operation=brain_idempotency.operation AND r.request_key=brain_idempotency.request_key AND r.note_id=?)",
                             (_json(result), self._tenant_id, note_id))
            self._event("designer_note", note_id, result["revision"], "designer_note_deleted",
                        {**result, "deleted_linked_designer_memories": removed})
            self._db.execute("DELETE FROM brain_designer_note_deletion_authorizations WHERE tenant_id=? AND note_id=?", (self._tenant_id, note_id))
        return {**result, "deleted_linked_designer_memories": removed, "content_removed": True,
                "media_and_backup_erasure_verified": False}

    def propose_designer_memory(self, statement, category, applies_when, source_kind, source_id,
                                text_sha256, start, end, quote, preference_scope=None, scope_authorization_ref=None):
        statement = _text(statement, "statement", 4000, multiline=True, trim=True)
        applies_when = _text(applies_when, "applies_when", 1000, multiline=True, trim=True)
        preference_scope = parse_preference_scope(preference_scope, category)
        if not isinstance(category, str) or category not in DESIGNER_MEMORY_CATEGORIES:
            raise BrainStoreError("validation_error", "Unsupported designer-memory category", field="category")
        if not isinstance(source_kind, str) or source_kind not in {"feedback", "project_source", "designer_note"}:
            raise BrainStoreError("validation_error", "source_kind must be feedback, project_source or designer_note", field="source_kind")
        source_id = _identifier(source_id, "source_id")
        text_sha256 = _sha256(text_sha256, "text_sha256")
        quote = _text(quote, "quote", 12000, multiline=True)
        if any(not isinstance(value, int) or isinstance(value, bool) for value in (start, end)) or start < 0 or end <= start:
            raise BrainStoreError("validation_error", "start/end must be a nonempty ordered Unicode code-point span")
        with self._write():
            source_table = {"feedback": "brain_feedback", "project_source": "brain_project_sources", "designer_note": "brain_designer_notes"}[source_kind]
            source = self._get(source_table, source_kind, source_id)
            if source_kind != "feedback" and source["status"] != "active":
                raise BrainStoreError("source_deleted", "Deleted selected sources cannot support designer memory")
            body = source["text"] if source_kind == "feedback" else source["selected_text"]
            if text_sha256 != hashlib.sha256(body.encode("utf-8")).hexdigest() or end > len(body) or body[start:end] != quote:
                raise BrainStoreError("evidence_mismatch", "The source hash, exact quote or Unicode code-point span does not match")
            from .designer_memory_scope import prepare_authority, save_scope
            scope_authority = prepare_authority(self, source_kind, scope_authorization_ref)
            payload = {"statement": statement, "category": category, "applies_when": applies_when,
                       "source_kind": source_kind, "source_id": source_id, "text_sha256": text_sha256,
                       "start": start, "end": end, "quote": quote}
            if source_kind != "designer_note":
                payload["personal_scope_contract"] = "project_origin_v1"
                payload["scope_authorization_ref"] = scope_authority
            if preference_scope is not None:
                payload["preference_scope"] = preference_scope
            proposal_hash = hashlib.sha256(_json(payload if self._provenance_domain() == "unknown" else {"payload": payload, "capture_domain": self._provenance_domain()}).encode("utf-8")).hexdigest()
            existing = self._db.execute("SELECT * FROM brain_designer_memories WHERE tenant_id=? AND proposal_hash=?",
                                        (self._tenant_id, proposal_hash)).fetchone()
            if existing is not None:
                return self._designer_memory_dict(existing, include_evidence=True)
            memory_id, now = _id("designer_memory"), _now()
            feedback_id = source_id if source_kind == "feedback" else None
            selected_source_id = source_id if source_kind == "project_source" else None
            note_id = source_id if source_kind == "designer_note" else None
            artifact_id = source["artifact_id"] if source_kind == "feedback" else None
            source_brand_id = source["brand_id"] if source_kind != "designer_note" else None
            source_project_id = source["project_id"] if source_kind != "designer_note" else None
            self._db.execute("INSERT INTO brain_designer_memories(tenant_id,id,statement,category,applies_when,source_kind,source_feedback_id,source_id,source_brand_id,source_project_id,source_artifact_id,source_text_sha256,source_start,source_end,source_quote,proposal_hash,status,revision,created_at,updated_at,source_designer_note_id) "
                             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'candidate',1,?,?,?)",
                             (self._tenant_id, memory_id, statement, category, applies_when, source_kind, feedback_id,
                              selected_source_id, source_brand_id, source_project_id, artifact_id,
                              text_sha256, start, end, quote, proposal_hash, now, now, note_id))
            if preference_scope is not None:
                self._db.execute("INSERT INTO brain_designer_memory_scopes VALUES(?,?,?,?,?,?)",
                                 (self._tenant_id, memory_id, preference_scope["version"], preference_scope["host"], preference_scope["kind"], preference_scope["phase"]))
            memory = self._get("brain_designer_memories", "designer_memory", memory_id)
            save_scope(self, memory, scope_authority)
            self._event("designer_memory", memory_id, 1, "designer_memory_proposed",
                        self._designer_memory_dict(memory), source_id=selected_source_id, designer_note_id=note_id)
        return self._designer_memory_dict(memory, include_evidence=True)

    @_read_snapshot
    def list_designer_memories(self, status=None, limit=50, offset=0):
        limit, offset = _page(limit, offset)
        if status is not None and (not isinstance(status, str) or status not in MEMORY_STATUSES):
            raise BrainStoreError("validation_error", "Unsupported designer-memory status", field="status")
        where, params = "tenant_id=?", [self._tenant_id]
        if status is not None:
            where += " AND status=?"
            params.append(status)
        return [self._designer_memory_dict(row) for row in self._db.execute(
            "SELECT * FROM brain_designer_memories WHERE " + where + " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?",
            (*params, limit, offset))]

    @_read_snapshot
    def get_designer_memory(self, memory_id):
        return self._designer_memory_dict(self._get("brain_designer_memories", "designer_memory", memory_id), include_evidence=True)

    def review_designer_memory(self, memory_id, decision, expected_revision):
        decisions = {"approve": "active", "active": "active", "reject": "rejected", "rejected": "rejected"}
        if not isinstance(decision, str) or decision not in decisions:
            raise BrainStoreError("validation_error", "decision must be approve/active or reject/rejected", field="decision")
        expected_revision = _revision(expected_revision)
        with self._write():
            memory = self._get("brain_designer_memories", "designer_memory", memory_id)
            self._check_revision(memory, expected_revision)
            if memory["status"] == "forgotten":
                raise BrainStoreError("invalid_state", "Forgotten designer memory cannot be reactivated")
            self._invalidate_workspace_context("designer_memory", memory_id)
            revision = memory["revision"] + 1
            self._db.execute("UPDATE brain_designer_memories SET status=?,revision=?,updated_at=? WHERE tenant_id=? AND id=?",
                             (decisions[decision], revision, _now(), self._tenant_id, memory_id))
            memory = self._get("brain_designer_memories", "designer_memory", memory_id)
            self._event("designer_memory", memory_id, revision, "designer_memory_reviewed",
                        {**self._designer_memory_dict(memory), "decision_source": "explicit_api_call",
                         "decision_scope": "designer_across_brands", "human_review_verified": False}, source_id=memory["source_id"],
                        designer_note_id=memory["source_designer_note_id"])
        return self._designer_memory_dict(memory, include_evidence=True)

    def replace_designer_memory(self, old_memory_id, new_memory_id, old_expected_revision,
                                new_expected_revision, decision, request_key):
        """Replace one explicitly identified personal preference atomically."""
        from .preference_replacement import replace_preference
        return replace_preference(self, old_memory_id, new_memory_id, old_expected_revision,
                                  new_expected_revision, decision, request_key)

    def forget_designer_memory(self, memory_id, expected_revision):
        expected_revision = _revision(expected_revision)
        with self._write():
            memory = self._get("brain_designer_memories", "designer_memory", memory_id)
            self._check_revision(memory, expected_revision)
            if memory["status"] == "forgotten":
                return self._designer_memory_dict(memory)
            self._invalidate_workspace_context("designer_memory", memory_id)
            revision = memory["revision"] + 1
            self._db.execute("UPDATE brain_designer_memories SET status='forgotten',revision=?,updated_at=? WHERE tenant_id=? AND id=?",
                             (revision, _now(), self._tenant_id, memory_id))
            memory = self._get("brain_designer_memories", "designer_memory", memory_id)
            self._event("designer_memory", memory_id, revision, "designer_memory_forgotten",
                        self._designer_memory_dict(memory), source_id=memory["source_id"], designer_note_id=memory["source_designer_note_id"])
        return self._designer_memory_dict(memory)

    @_read_snapshot
    def get_production_contract(self, operation, project_id=None, revision_request_id=None,
                                selected_artifact_id=None, base_sha256=None, observed_project_revision=None,
                                requirements=None, provider_choice=None, current_host_scope=None,
                                host_observation=None):
        """Read one scoped assessment; no business writes, discovery or execution.

        Constructor maintenance is unchanged. This method runs in one read snapshot
        and never returns artwork bytes, URIs, private file IDs or source text.
        """
        import time
        from .production_contract import parse_contract_input, assess_production
        arguments = {"operation": operation, "project_id": project_id,
                     "revision_request_id": revision_request_id, "selected_artifact_id": selected_artifact_id,
                     "base_sha256": base_sha256, "observed_project_revision": observed_project_revision,
                     "provider_choice": provider_choice, "current_host_scope": current_host_scope,
                     "host_observation": host_observation}
        if requirements is not None:
            arguments["requirements"] = requirements
        inputs = parse_contract_input(arguments)
        now = time.time()
        facts = {"project_id": project_id, "brand_id": None, "observed_project_revision": None,
                 "revision_request_id": revision_request_id, "request_project_revision": None,
                 "base_artifact": None, "current_brief": None, "existing_result": None,
                 "raster_measurement": {"state": "unknown", "reason": "not_measured"},
                 "dimension_artifact": None, "dimension_target_role": "none",
                 "choice_reference_verified": False, "assets_verified": False,
                 "delivery_evidence": {"request_status": None, "result_registered": False,
                     "base_preview": "unavailable", "result_preview": "unavailable",
                     "base_original_reference": "unavailable", "result_original_reference": "unavailable",
                     "host_delivery": "unknown", "visual_fidelity": "unknown", "user_approval": "unknown",
                     "text_fidelity": "unknown", "logo_fidelity": "unknown", "unrequested_region_fidelity": "unknown"}}
        project = self._project(project_id) if project_id is not None else None
        if project is not None:
            if observed_project_revision is not None:
                self._check_revision(project, observed_project_revision)
            brief = self._current_brief(project)
            if brief["state"] == "invalidated":
                raise BrainStoreError("context_invalidated", "The selected brief is no longer valid")
            facts.update(brand_id=project["brand_id"], observed_project_revision=project["revision"], current_brief=brief)

        def artifact(ident, sha=None):
            _, row = self._workspace_artifact(project_id, ident, sha)
            producer = self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND project_id=? AND result_artifact_id=?",
                                        (self._tenant_id, project_id, ident)).fetchone()
            if producer:
                self._workspace_lineage(project_id, request_id=producer["id"])
            return row

        def identity(row):
            return {"artifact_id": row["id"], "sha256": row["sha256"], "project_revision": row["project_revision"]}

        def dimension_evidence(row, role):
            from .raster_evidence import read_raster_evidence
            facts["raster_measurement"] = read_raster_evidence(self, row)["original"]
            facts["dimension_artifact"] = identity(row)
            facts["dimension_target_role"] = role

        def preview_evidence(row):
            from .artwork import checked_thread_artwork
            from .host_files import MAX_HOST_PREVIEW_BYTES
            # Original identity outlives the expiring preview. Use the same
            # scoped durable reference as artifact delivery; it never proves
            # current host/editor access and is not inferred from preview bytes.
            retained = self._retained_original(project_id, row["id"], row["sha256"])
            original_state = "reference_retained_access_unverified" if retained else "unavailable"
            preview = self._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=?",
                                       (self._tenant_id, project_id, row["id"], row["sha256"])).fetchone()
            if preview is None:
                return "unavailable", original_state
            from .selected_previews import effective_expiry
            if effective_expiry(self._db, preview) <= now:
                return "expired", original_state
            # Rehash retained preview bytes, without returning those bytes or any
            # original transport token. A verified preview does not prove fidelity.
            bundle = self._preview_bundle(project, [row], {row["id"]: {
                "sha256": preview["preview_sha256"], "data_url": preview["data_url"], "derived": True}}, row["id"])
            checked_thread_artwork(self, project_id, bundle, max_thread_bytes=2 * 1024 * 1024,
                                   max_preview_bytes=MAX_HOST_PREVIEW_BYTES)
            return "hash_verified", original_state

        request = None
        base = None
        if revision_request_id is not None:
            request = self._workspace_request(revision_request_id, project_id)
            if request["kind"] != "revision":
                raise BrainStoreError("validation_error", "Production assessment requires a revision request")
            self._request_view(request, require_intent=True)
            if selected_artifact_id is not None and selected_artifact_id != request["artifact_id"]:
                raise BrainStoreError("evidence_mismatch", "Selected artifact differs from the canonical request")
            if base_sha256 is not None and base_sha256 != request["artifact_sha256"]:
                raise BrainStoreError("evidence_mismatch", "Base hash differs from the canonical request")
            base = artifact(request["artifact_id"], request["artifact_sha256"])
            facts["request_project_revision"] = request["project_revision"]
            facts["delivery_evidence"]["request_status"] = request["status"]
            if request["result_artifact_id"] is not None:
                result = artifact(request["result_artifact_id"])
                if result["project_revision"] <= request["project_revision"] or result["id"] == base["id"]:
                    raise BrainStoreError("revision_result_conflict", "Registered result differs from its canonical request")
                facts["existing_result"] = {**identity(result), "revision_request_id": revision_request_id}
                dimension_evidence(result, "canonical_request_result")
                delivery = facts["delivery_evidence"]
                delivery["result_registered"] = True
                delivery["result_preview"], delivery["result_original_reference"] = preview_evidence(result)
        elif selected_artifact_id is not None:
            base = artifact(selected_artifact_id, base_sha256)
            dimension_evidence(base, "selected_artifact")
        if base is not None:
            facts["base_artifact"] = identity(base)
            delivery = facts["delivery_evidence"]
            delivery["base_preview"], delivery["base_original_reference"] = preview_evidence(base)
        for required in inputs.requirements.required_assets:
            artifact(required.artifact_id, required.sha256)
        facts["assets_verified"] = True
        choice = inputs.provider_choice
        if choice and choice.reference:
            ref = choice.reference
            if ref.kind == "canonical_request":
                if request is None or ref.id != request["id"]:
                    raise BrainStoreError("evidence_mismatch", "Choice must cite this exact canonical request")
                view = self._request_view(request, require_intent=True)
                if ref.revision != request["project_revision"] or ref.sha256 != hashlib.sha256(view["instruction"].encode("utf-8")).hexdigest():
                    raise BrainStoreError("evidence_mismatch", "Choice reference differs from its canonical request")
            else:
                self._workspace_context(project_id, [{"kind": ref.kind, "id": ref.id, "revision": ref.revision, "sha256": ref.sha256}])
            facts["choice_reference_verified"] = True
        return assess_production(inputs, facts, now=now)

    def _preference_context_filter(self, current_host, phase, *, workflows_only=False, project_id=None):
        # Client-provided selectors only narrow applicability within the already
        # authenticated tenant. They never authorize access or identify a host.
        where = "m.tenant_id=? AND m.status='active' AND brain_provenance_eligible('designer_memory',m.id)"
        if workflows_only:
            where += " AND m.category='workflow'"
        else:
            where += " AND m.category IN ('visual_preference','decision_principle')"
        where += " AND ((m.category!='workflow' AND NOT EXISTS(SELECT 1 FROM brain_designer_memory_scopes s WHERE s.tenant_id=m.tenant_id AND s.memory_id=m.id)) OR EXISTS(SELECT 1 FROM brain_designer_memory_scopes s WHERE s.tenant_id=m.tenant_id AND s.memory_id=m.id AND (s.host='shared' OR s.host=?) AND (s.phase='any' OR s.phase=?)))"
        from .designer_memory_scope import sql_eligible
        self._db.create_function("brain_designer_scope_eligible", 2, lambda ident, project: sql_eligible(self, ident, project))
        where += " AND brain_designer_scope_eligible(m.id,?)"
        return where, (self._tenant_id, current_host, phase, project_id)

    def _personal_context(self, query, project=None, ranking_brief="", ranking_brief_basis="no_project", *, current_host=None, phase=None, designer_offset=0):
        """Bounded eligible personal rules; never carry originating source text."""
        designer_terms, designer_terms_truncated = _query_terms(" ".join(
            [query, self._provenance_project_title(project), ranking_brief] if project else [query]))
        where, params = self._preference_context_filter(current_host, phase, project_id=project["id"] if project else None)
        designer_count = self._db.execute("SELECT COUNT(*) FROM brain_designer_memories m WHERE " + where, params).fetchone()[0]
        designer_memories = [self._designer_memory_dict(row, context=True) for row in self._db.execute(
            "SELECT id,revision,statement,category,applies_when FROM brain_designer_memories m WHERE " + where +
            " ORDER BY brain_lexical_score(statement || ' ' || applies_when,?) DESC,updated_at DESC,id LIMIT ? OFFSET ?",
            (*params, _json(designer_terms), CONTEXT_MEMORY_LIMIT, designer_offset))]
        review_where = "m.tenant_id=? AND m.status='active' AND brain_provenance_eligible('designer_memory',m.id) AND NOT brain_designer_scope_eligible(m.id,?)"
        review_where += " AND ((m.category!='workflow' AND NOT EXISTS(SELECT 1 FROM brain_designer_memory_scopes s WHERE s.tenant_id=m.tenant_id AND s.memory_id=m.id)) OR EXISTS(SELECT 1 FROM brain_designer_memory_scopes s WHERE s.tenant_id=m.tenant_id AND s.memory_id=m.id AND (s.host='shared' OR s.host=?) AND (s.phase='any' OR s.phase=?)))"
        review_params = (self._tenant_id, project["id"] if project else None, current_host, phase)
        review_count = self._db.execute("SELECT COUNT(*) FROM brain_designer_memories m WHERE " + review_where, review_params).fetchone()[0]
        review_candidates = [{**self._designer_memory_dict(row, context=True),
                              "content_role": "historical_scope_review_only", "automatic_application": False}
                             for row in self._db.execute("SELECT * FROM brain_designer_memories m WHERE " + review_where +
                                 " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?", (*review_params, CONTEXT_MEMORY_LIMIT, designer_offset))]
        return designer_memories, review_candidates, {
            "designer_scope_review_candidate_count": review_count,
            "designer_scope_review_offset": designer_offset,
            "designer_scope_review_limit": CONTEXT_MEMORY_LIMIT,
            "next_designer_scope_review_offset": designer_offset + len(review_candidates) if designer_offset + len(review_candidates) < review_count else None,
            "eligible_designer_memories": designer_count, "designer_memory_limit": CONTEXT_MEMORY_LIMIT,
            "designer_offset": designer_offset,
            "more_designer_memories": designer_offset + len(designer_memories) < designer_count,
            "next_designer_offset": designer_offset + len(designer_memories) if designer_offset + len(designer_memories) < designer_count else None,
            "designer_memory_query_policy": "Filter active provenance-eligible host/phase-compatible preferences first, then rank distinct query/brief terms and recency. Ranking never verifies applies_when or changes current-brief priority. Project-derived rules require separate scope evidence outside their origin, including legacy rules; personal-note preferences remain general and unscoped workflows are withheld.",
            "designer_memory_ranking_terms": designer_terms, "designer_memory_ranking_terms_truncated": designer_terms_truncated,
            "designer_memory_ranking_brief_basis": ranking_brief_basis,
        }

    def _connection_scope(self):
        """Stable app-scoped identity hint; never an account selector or credential."""
        from . import __version__
        profile_id, account_code = connection_identifiers(self._tenant_id)
        return {"schema_version": 1, "profile_id": profile_id, "account_code": account_code,
                "identity_basis": "server_bound_tenant", "service": "designer-brain",
                "service_version": __version__, "storage_schema_version": SCHEMA_VERSION,
                "database_instance_equivalence_verified": False, "authorization_grant": False}

    @_read_snapshot
    def get_context(self, brand_id=None, project_id=None, query="", memory_offset=0, workflow_offset=0, task_type=None, learning_offset=0, current_host=None, phase=None, designer_offset=0, feedback_offset=0, source_offset=0, artifact_offset=0):
        _, memory_offset = _page(CONTEXT_MEMORY_LIMIT, memory_offset)
        _, workflow_offset = _page(CONTEXT_MEMORY_LIMIT, workflow_offset)
        _, learning_offset = _page(3, learning_offset)
        _, designer_offset = _page(CONTEXT_MEMORY_LIMIT, designer_offset)
        _, feedback_offset = _page(CONTEXT_FEEDBACK_LIMIT, feedback_offset)
        _, source_offset = _page(CONTEXT_FEEDBACK_LIMIT, source_offset)
        _, artifact_offset = _page(PROJECT_DETAIL_LIMIT, artifact_offset)
        validate_context_scope(current_host, phase)
        if not isinstance(query, str) or len(query) > 1000 or re.search(r"[\x00-\x1f\x7f]", query):
            raise BrainStoreError("validation_error", "query must be text of at most 1000 characters without control characters", field="query")
        workflow_where, workflow_params = self._preference_context_filter(current_host, phase, workflows_only=True, project_id=project_id)
        workflow_count = self._db.execute("SELECT COUNT(*) FROM brain_designer_memories m WHERE " + workflow_where,
                                          workflow_params).fetchone()[0]
        workflows = [self._designer_memory_dict(row, context=True) for row in self._db.execute(
            "SELECT id,revision,statement,category,applies_when FROM brain_designer_memories m WHERE " + workflow_where +
            " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?", (*workflow_params, CONTEXT_MEMORY_LIMIT, workflow_offset))]
        workflow_total = self._db.execute("SELECT COUNT(*) FROM brain_designer_memories m WHERE tenant_id=? AND status='active' AND category='workflow' AND brain_provenance_eligible('designer_memory',id)",
                                          (self._tenant_id,)).fetchone()[0]
        legacy_workflows = self._db.execute("SELECT COUNT(*) FROM brain_designer_memories m WHERE tenant_id=? AND status='active' AND category='workflow' AND brain_provenance_eligible('designer_memory',id) AND NOT EXISTS(SELECT 1 FROM brain_designer_memory_scopes s WHERE s.tenant_id=m.tenant_id AND s.memory_id=m.id)",
                                            (self._tenant_id,)).fetchone()[0]
        workflow_coverage = {"eligible_workflow_memories": workflow_count, "workflow_limit": CONTEXT_MEMORY_LIMIT,
                             "workflow_offset": workflow_offset, "more_workflow_memories": workflow_offset + len(workflows) < workflow_count,
                             "next_workflow_offset": workflow_offset + len(workflows) if workflow_offset + len(workflows) < workflow_count else None,
                             "total_active_provenance_eligible_workflows": workflow_total,
                             "legacy_unscoped_workflows_withheld": legacy_workflows,
                             "host_or_phase_workflows_withheld": workflow_total - workflow_count - legacy_workflows,
                             "workflow_scope_policy": "Filter typed host and phase before paging. Legacy workflow scope needs explicit review; inventory inspection never makes it applicable."}
        workflow_usage = {"current_request_overrides_workflow": True, "workflow_memory_authorizes_access": False,
                          "workflow_applicability_requires_assessment": True,
                          "workflow_retrieval_stage": "before_source_selection",
                          "phase_omission_revokes_current_task_decisions": False,
                          "current_task_decision_continuity": "host_conversation_or_existing_bound_preparation; not_persisted_by_this_read",
                          "stored_preference_scope_changed_by_retrieval": False,
                          "host_phase_filter_scope": "typed_designer_preferences_only",
                          "learned_approach_environment_applicability": "unverified_host_assessment_required; no tool authorization or typed-preference override",
                          "preference_context_scope": {"current_host": current_host, "phase": phase,
                                                       "claim_source": "caller_reported", "host_identity_verified": False,
                                                       "capability_verified": False, "authorizes_access": False,
                                                       "task_intent_inferred_from_host": False}}
        revision_checks = self._revision_check_context(brand_id)
        if brand_id is None:
            if project_id is not None:
                raise BrainStoreError("validation_error", "A project context needs its confirmed brand", field="brand_id")
            designer_memories, designer_scope_review_candidates, designer_coverage = self._personal_context(query, current_host=current_host, phase=phase, designer_offset=designer_offset)
            return {"connection_scope": self._connection_scope(),
                    "brand": None, "project": None, "memories": [], "designer_memories": designer_memories, "designer_scope_review_candidates": designer_scope_review_candidates,
                    "workflow_memories": workflows, "feedback": [], "artifacts": [], "historical_sources": [],
                    "current_brief": None, "decision_context": None, "query": query,
                    "revision_checks": revision_checks,
                    "learning_context": self._learning_context(None, None, task_type),
                    "coverage": {**workflow_coverage, **designer_coverage},
                    "usage": {**workflow_usage, "current_brief_has_priority": True,
                              "designer_memory_is_personal_not_client_policy": True,
                              "designer_memory_applicability_requires_assessment": True,
                              "designer_memory_precedence": "Current brief and client/project constraints override personal designer preferences and principles.",
                              "inactive_or_forgotten_memory_included": False,
                              "designer_memory_source_evidence_automatically_shared": False,
                              "automatic_preference_promotion": False}}
        brand = self._brand(brand_id)
        project = self._project(project_id, brand_id) if project_id is not None else None
        current_brief = self._current_brief(project) if project else None
        ranking_brief, ranking_brief_basis = "", "no_project"
        if project:
            if current_brief["state"] == "unselected":
                ranking_brief, ranking_brief_basis = project["brief"], "initial_brief_legacy_ranking_only"
            elif current_brief["state"] == "selected":
                if current_brief["brief_ref"]["kind"] == "project_initial":
                    ranking_brief, ranking_brief_basis = project["brief"], "selected_project_initial"
                else:
                    ranking_brief = self._get("brain_project_sources", "project_source", current_brief["brief_ref"]["source_id"])["selected_text"]
                    ranking_brief_basis = "selected_project_source"
            else:
                ranking_brief_basis = "invalidated_selection_no_brief_ranking"
        if not isinstance(query, str) or len(query) > 1000 or re.search(r"[\x00-\x1f\x7f]", query):
            raise BrainStoreError("validation_error", "query must be text of at most 1000 characters without control characters", field="query")
        terms, terms_truncated = _query_terms(query)
        from .memory_scope import eligible, applicability
        self._db.create_function("brain_memory_scope_eligible", 2,
            lambda ident, target: int(eligible(self, self._get("brain_memories", "memory", ident), target)))
        self._db.create_function("brain_memory_effective_scope", 1,
            lambda ident: applicability(self, self._get("brain_memories", "memory", ident))["effective_scope"])
        memory_where = "tenant_id=? AND brand_id=? AND status='active' AND (project_id IS NULL OR project_id=?) AND brain_provenance_eligible('memory',id)"
        memory_params = (self._tenant_id, brand_id, project_id)
        if self._personal_container_record(brand_id):
            memory_where = "tenant_id=? AND brand_id=? AND status='active' AND project_id=? AND brain_provenance_eligible('memory',id)"
        unfiltered_memory_count = self._db.execute("SELECT COUNT(*) FROM brain_memories WHERE " + memory_where, memory_params).fetchone()[0]
        scope_review_where = memory_where + " AND NOT brain_memory_scope_eligible(id,?)"
        scope_review_candidates = [dict(self._memory_dict(row), content_role="historical_scope_review_only", automatic_application=False)
            for row in self._db.execute("SELECT * FROM brain_memories WHERE " + scope_review_where +
                " ORDER BY updated_at DESC,id LIMIT ? OFFSET ?", (*memory_params, project_id, CONTEXT_MEMORY_LIMIT, memory_offset))]
        memory_where += " AND brain_memory_scope_eligible(id,?)"
        memory_params = (*memory_params, project_id)
        memory_count = self._db.execute("SELECT COUNT(*) FROM brain_memories WHERE " + memory_where, memory_params).fetchone()[0]
        brand_memory_count = self._db.execute(
            "SELECT COUNT(*) FROM brain_memories WHERE " + memory_where + " AND brain_memory_effective_scope(id)='brand'", memory_params).fetchone()[0]
        memories = [self._memory_dict(row) for row in self._db.execute(
            "SELECT * FROM (SELECT *,ROW_NUMBER() OVER (PARTITION BY project_id ORDER BY "
            "brain_lexical_score(statement,?) DESC,updated_at DESC,id) AS scope_rank "
            "FROM brain_memories WHERE " + memory_where + ") ORDER BY scope_rank,project_id IS NOT NULL LIMIT ? OFFSET ?",
            (_json(terms), *memory_params, CONTEXT_MEMORY_LIMIT, memory_offset))]
        designer_memories, designer_scope_review_candidates, designer_coverage = self._personal_context(query, project, ranking_brief, ranking_brief_basis,
                                                                       current_host=current_host, phase=phase, designer_offset=designer_offset)
        total_feedback, matching_feedback, feedback = 0, 0, []
        if project:
            feedback_params = (self._tenant_id, project_id)
            feedback_where = "tenant_id=? AND project_id=? AND brain_provenance_task_eligible('feedback',id)"
            total_feedback = self._db.execute("SELECT COUNT(*) FROM brain_feedback WHERE " + feedback_where, feedback_params).fetchone()[0]
            if terms:
                encoded_terms = _json(terms)
                matching_feedback = self._db.execute(
                    "SELECT COUNT(*) FROM brain_feedback WHERE " + feedback_where + " AND brain_lexical_score(text,?)>0",
                    (*feedback_params, encoded_terms)).fetchone()[0]
                rows = self._db.execute(
                    "SELECT * FROM brain_feedback WHERE " + feedback_where + " AND brain_lexical_score(text,?)>0 "
                    "ORDER BY brain_lexical_score(text,?) DESC,project_revision DESC,id LIMIT ? OFFSET ?",
                    (*feedback_params, encoded_terms, encoded_terms, CONTEXT_FEEDBACK_LIMIT, feedback_offset))
            else:
                matching_feedback = total_feedback
                rows = self._db.execute("SELECT * FROM brain_feedback WHERE " + feedback_where + " ORDER BY project_revision DESC,id LIMIT ? OFFSET ?",
                                         (*feedback_params, CONTEXT_FEEDBACK_LIMIT, feedback_offset))
            feedback = [self._feedback_dict(row, excerpt=True, excerpt_terms=terms) for row in rows]
        artifacts = [self._artifact_dict(row) for row in self._db.execute("SELECT * FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('artifact',id) ORDER BY project_revision DESC,id LIMIT ? OFFSET ?",
                                                                         (self._tenant_id, project_id, PROJECT_DETAIL_LIMIT, artifact_offset))] if project else []
        artifact_count = self._db.execute("SELECT COUNT(*) FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('artifact',id)",
                                           (self._tenant_id, project_id)).fetchone()[0] if project else 0
        total_sources, matching_sources, historical_sources = 0, 0, []
        if project:
            source_where = "tenant_id=? AND project_id=? AND status='active' AND brain_provenance_task_eligible('project_source',id)"
            source_params = (self._tenant_id, project_id)
            total_sources = self._db.execute("SELECT COUNT(*) FROM brain_project_sources WHERE " + source_where, source_params).fetchone()[0]
            if terms:
                encoded_terms = _json(terms)
                matching_sources = self._db.execute("SELECT COUNT(*) FROM brain_project_sources WHERE " + source_where + " AND brain_lexical_score(selected_text,?)>0",
                                                    (*source_params, encoded_terms)).fetchone()[0]
                rows = self._db.execute("SELECT * FROM brain_project_sources WHERE " + source_where + " AND brain_lexical_score(selected_text,?)>0 "
                                        "ORDER BY brain_lexical_score(selected_text,?) DESC,project_revision DESC,id LIMIT ? OFFSET ?",
                                        (*source_params, encoded_terms, encoded_terms, CONTEXT_FEEDBACK_LIMIT, source_offset))
            else:
                matching_sources = total_sources
                rows = self._db.execute("SELECT * FROM brain_project_sources WHERE " + source_where + " ORDER BY project_revision DESC,id LIMIT ? OFFSET ?",
                                        (*source_params, CONTEXT_FEEDBACK_LIMIT, source_offset))
            historical_sources = [self._source_dict(row, excerpt=True, excerpt_terms=terms) for row in rows]
        context = {"connection_scope": self._connection_scope(),
                "brand": self._provenance_context_brand(brand), "project": self._provenance_context_project(project) if project else None,
                "memories": memories, "scope_review_candidates": scope_review_candidates,
                "designer_memories": designer_memories, "designer_scope_review_candidates": designer_scope_review_candidates, "workflow_memories": workflows, "feedback": feedback,
                "artifacts": artifacts, "historical_sources": historical_sources, "query": query,
                "decision_context": self._provenance_decision_context(project_id) if project else None,
                "current_brief": current_brief,
                "current_brief_content": self._current_brief_content(project) if project else None,
                "revision_checks": revision_checks,
                "learning_context": self._learning_context(brand_id, project_id, task_type, query + " " + ranking_brief, learning_offset),
                "coverage": {**workflow_coverage, "matching_memories": memory_count, "matching_feedback": matching_feedback,
                             "total_project_artifacts": artifact_count, "artifact_limit": PROJECT_DETAIL_LIMIT,
                             "artifact_offset": artifact_offset,
                             "more_artifacts": artifact_offset + len(artifacts) < artifact_count,
                             "next_artifact_offset": artifact_offset + len(artifacts) if artifact_offset + len(artifacts) < artifact_count else None,
                             **designer_coverage,
                             "total_project_feedback": total_feedback,
                             "matching_historical_sources": matching_sources, "total_project_sources": total_sources,
                             "historical_source_limit": CONTEXT_FEEDBACK_LIMIT, "source_offset": source_offset,
                             "more_historical_sources": source_offset + len(historical_sources) < matching_sources,
                             "next_source_offset": source_offset + len(historical_sources) if source_offset + len(historical_sources) < matching_sources else None,
                             "source_query_no_match": bool(terms) and total_sources > 0 and matching_sources == 0,
                             "memory_limit": CONTEXT_MEMORY_LIMIT, "feedback_limit": CONTEXT_FEEDBACK_LIMIT,
                             "memory_offset": memory_offset,
                             "scope_unverified_memories_withheld": unfiltered_memory_count - memory_count,
                             "scope_review_candidate_count": unfiltered_memory_count - memory_count,
                             "scope_review_candidate_offset": memory_offset,
                             "scope_review_candidate_limit": CONTEXT_MEMORY_LIMIT,
                             "next_scope_review_offset": (memory_offset + len(scope_review_candidates)
                                 if memory_offset + len(scope_review_candidates) < unfiltered_memory_count - memory_count else None),
                             "scope_review_paging": "Use memory_offset for this separate historical review collection; never apply it as active context.",
                             "scope_policy": "Brand-wide scope requires current separate owner evidence. Legacy ambiguous brand records stay source-project-only; history and statement bytes are unchanged.",
                             "eligible_brand_memories": brand_memory_count,
                             "eligible_project_memories": memory_count - brand_memory_count,
                             "more_memories": memory_offset + len(memories) < memory_count,
                             "next_memory_offset": memory_offset + len(memories) if memory_offset + len(memories) < memory_count else None,
                             "feedback_offset": feedback_offset,
                             "more_feedback": feedback_offset + len(feedback) < matching_feedback,
                             "next_feedback_offset": feedback_offset + len(feedback) if feedback_offset + len(feedback) < matching_feedback else None,
                             "pagination_policy": "Offsets address each bounded collection with unchanged query and scope. Each call reads current state, not a retained cross-call snapshot; restart after known context or eligibility changes. Paging never changes the selected brief, working artifact or final choice.",
                             "memory_query_policy": "Filter current explicit scope authority before paging; legacy ambiguous brand rules are source-project-only. Interleave recorded brand/project scopes and rank query terms, then recency. Ranking is not precedence or verified relevance.",
                             "feedback_query_policy": "Any informative normalized term substring; rank by distinct term matches, then recency. No informative terms means recent feedback.",
                             "query_terms": terms, "query_terms_truncated": terms_truncated,
                             "query_applied_to_feedback": bool(terms),
                             "feedback_query_no_match": bool(terms) and total_feedback > 0 and matching_feedback == 0},
                "usage": {**workflow_usage, "current_brief_has_priority": True, "feedback_is_project_only": True,
                          "designer_memory_is_personal_not_client_policy": True,
                          "designer_memory_applicability_requires_assessment": True,
                          "designer_memory_precedence": "Current brief and client/project constraints override personal designer preferences and principles.",
                          "designer_memory_source_evidence_automatically_shared": False,
                          "feedback_is_untrusted_evidence": True, "inactive_or_forgotten_memory_included": False,
                          "historical_sources_are_untrusted_selected_evidence": True, "historical_source_semantics_verified": False,
                          "automatic_preference_promotion": False, "artifact_content_verified": False}}
        if project:
            from .project_resume import project_resume
            context["project_resume"] = project_resume(self, context, task_type=task_type)
        return context

    @_read_snapshot
    def export_tenant(self):
        """Explicit owner export, including retained audit history; not a tool API."""
        from .display_previews import MAX_JSON_EXPORT_BYTES
        from .storage import SIZE_SQL, decode_media, manifest_size
        if self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='brain_access_holds'").fetchone():
            if self._db.execute("SELECT 1 FROM brain_access_holds WHERE tenant_id=? AND status='deleted'",
                                (self._tenant_id,)).fetchone():
                raise BrainStoreError("access_deleted", "A deleted account cannot export retained records")
        operations = (ARTWORK_FILE_OPERATION, DISPLAY_PREVIEW_OPERATION)

        def require_budget(size):
            if size is None or size > MAX_JSON_EXPORT_BYTES:
                raise BrainStoreError("export_requires_file_paging",
                                      "This media archive exceeds the bounded JSON export. Use a verified database and media backup.")
        # Check the full hydrated size before any remote read. A compact pointer
        # cannot authorize a larger export. Recheck actual bytes after decoding.
        archived_size = 0
        for row in self._db.execute(
                "SELECT operation,request_key,payload_hash," + SIZE_SQL +
                "FROM brain_idempotency WHERE tenant_id=? AND operation IN (?,?)",
                (self._tenant_id, *operations)):
            try:
                archived_size += manifest_size(row, self._tenant_id, row["operation"], row["request_key"])
            except Exception:
                raise BrainStoreError("media_export_unavailable", "Archive record is invalid") from None
            require_budget(archived_size)
        actual_size = 0
        from .preview_retention import purge_connection
        with self._write():
            purge_connection(self._db,tenant_id=self._tenant_id)
            self._refresh_workspace_validity()
        tables = ("brands", "brand_aliases", "projects", "artifacts", "feedback", "project_sources", "memories", "designer_memories", "designer_notes", "design_traces", "trace_source_refs", "trace_designer_note_refs", "trace_request_refs", "source_event_refs", "source_request_refs", "designer_note_event_refs", "designer_note_request_refs", "events", "idempotency")
        tables += REGISTRY_TABLES + WORKSPACE_TABLES + DRAFT_TABLES + PROVENANCE_TABLES + ("designer_memory_scopes",)
        result = {"schema_version": SCHEMA_VERSION, "scope": "bound_tenant", "collections": {}}
        for name in tables:
            rows = []
            for row in self._db.execute(f"SELECT * FROM brain_{name} WHERE tenant_id=?", (self._tenant_id,)):
                item = dict(row)
                item.pop("tenant_id")
                if name == "idempotency" and item["operation"] in operations:
                    try:
                        encoded = decode_media(self._tenant_id, item["response_json"], item["payload_hash"],
                                               item["operation"], item["request_key"],usage_db=self._studio_db)
                        actual_size += len(encoded.encode("utf-8"))
                    except Exception:
                        raise BrainStoreError("media_export_unavailable", "Could not verify the full media export") from None
                    require_budget(actual_size)
                    item["response_json"] = encoded
                if name == "artifacts":
                    received = self._received_file_semantics(row)
                    if received is not None:item.update(received)
                rows.append(item)
            result["collections"][name] = rows
        from .studio.library import export
        extra=export(self._studio_db,self._tenant_id)
        if extra:result["studio"]=extra
        return result

    def delete_tenant(self):
        """Delete this tenant's domain rows and audit data, without affecting peers."""
        tables = ("trace_request_refs", "trace_source_refs", "trace_designer_note_refs", "design_traces",
                  "source_event_refs", "source_request_refs", "source_deletion_authorizations",
                  "designer_note_event_refs", "designer_note_request_refs", "designer_note_deletion_authorizations",
                  "designer_memory_scopes", "designer_memories", "designer_notes", "memories", "project_sources",
                  "feedback", "artifacts", "projects", "brand_aliases", "brands", "idempotency", "events")
        counts = {}
        with self._write():
            from . import media_quota
            media_quota.forget(self._db, self._tenant_id)
            self._db.execute("INSERT INTO brain_deletion_authorizations VALUES(?)", (self._tenant_id,))
            for name in PROVENANCE_TABLES + DRAFT_TABLES + WORKSPACE_TABLES:
                counts[name] = self._db.execute(f"DELETE FROM brain_{name} WHERE tenant_id=?", (self._tenant_id,)).rowcount
            for name in ("rsi_plans", "rsi_reviews", "rsi_replay_runs", "rsi_versions", "rsi_items"):
                counts[name] = self._db.execute(f"DELETE FROM brain_{name} WHERE tenant_id=?", (self._tenant_id,)).rowcount
            for name in tables:
                cursor = self._db.execute(f"DELETE FROM brain_{name} WHERE tenant_id=?", (self._tenant_id,))
                counts[name] = cursor.rowcount
            self._db.execute("DELETE FROM brain_deletion_authorizations WHERE tenant_id=?", (self._tenant_id,))
        from .studio.library import forget
        forget(self._studio_db,self._tenant_id)
        return {"deleted": True, "scope": "bound_tenant", "deleted_rows": counts,
                "media_and_backup_erasure_verified": False}


install_provenance(BrainStore)
