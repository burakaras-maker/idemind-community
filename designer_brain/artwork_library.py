# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Durable, account-bound artwork bytes. No URLs, host IDs or expiry leases.

Inline and verified remote payloads share immutable event identities.
External media needs its own backup. Cache eviction never touches these records.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import time

# Existing schema-12 private canonical-record pattern, also used by raster
# evidence. Only this internal capture seam can create this operation. Large
# bytes stay out of public events, project/context metadata and request links.
FILE_OPERATION = "permanent_artwork_file_v1"
FILE_EVENT = "artifact_file_archived"
MANIFEST_FORMAT = "idemind.artwork-file.v1"
CONTENT_FORMAT = "idemind.artwork-file-content.v1"
MAX_MANIFEST_BYTES = 16384
MAX_RECORD_BYTES = 4 * ((16 * 1024 * 1024 + 2) // 3) + 2 * 1024 * 1024 + 16384
ACCOUNT_BYTES = 256 * 1024 * 1024
SERVICE_BYTES = 512 * 1024 * 1024


def _error(code, text):
    from .store import BrainStoreError
    return BrainStoreError(code, text)


def _download_name(label, mime):
    """A display label is not necessarily a usable filename."""
    name = re.sub(r'[\\/<>:"|?*\x00-\x1f\x7f-\x9f]', '_', label).strip(' .')[:180] or 'artwork'
    stem = name.split('.',1)[0].upper()
    if stem in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}:
        name = 'artwork_' + name
    extensions = {'image/png':('.png',),'image/jpeg':('.jpg','.jpeg'),'application/pdf':('.pdf',),
                  'image/svg+xml':('.svg',),'image/vnd.adobe.photoshop':('.psd','.psb'),
                  'application/vnd.adobe.photoshop':('.psd','.psb')}.get(mime)
    if extensions and not name.lower().endswith(extensions):
        name += extensions[0]
    elif not extensions and re.search(r'\.[A-Za-z0-9]{1,8}$',name) is None:
        name += '.bin'
    return name


class ArtworkLibraryMixin:
    def classify_artifact_reference(self, project_id, artifact_id, artifact_sha256,
                                    source_kind, evidence, expected_revision, request_key):
        """Narrow a known mistaken artwork to reference-only, preserving history."""
        if source_kind not in ("chat_screenshot", "gallery_screenshot") or type(evidence) is not str or not 1 <= len(evidence) <= 2000:
            raise _error("validation_error", "Reference classification needs the observed screenshot kind and exact evidence")
        project, artifact = self._workspace_artifact(project_id, artifact_id, artifact_sha256)
        self._provenance_require("artifact", artifact_id, allow_qa=True, purpose="task")
        payload = {"format":"idemind.artifact-reference.v1", "project_id":project_id,"artifact_id":artifact_id,
                   "artifact_sha256":artifact_sha256,"source_kind":source_kind,"evidence":evidence,
                   "basis":"caller_reported_observation","expected_revision":expected_revision}
        with self._write():
            prior, payload_hash = self._cached("classify_artifact_reference",request_key,payload)
            if prior is not None:return prior
            self._check_revision(self._project(project_id),expected_revision)
            existing = self._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' AND entity_id=? AND event_type='artifact_reference_classified' LIMIT 1",(self._tenant_id,project_id,artifact_id)).fetchone()
            if existing is not None:
                raise _error("already_classified", "This version is already reference-only; retain its original classification")
            self._event("artifact",artifact_id,1,"artifact_reference_classified",payload,project_id)
            revision = self._advance_project(self._project(project_id),"artifact_reference_classified",payload)
            result = {"artifact_id":artifact_id,"artifact_sha256":artifact_sha256,"source_kind":source_kind,
                      "state":"reference_only","project_revision":revision,"original_history_preserved":True}
            self._remember("classify_artifact_reference",request_key,payload_hash,result)
            return result

    def _archive_prepared_file(self, project_id, artifact_id, prepared, *, role="original", original_file_id=None):
        from .artwork_source import require_artwork_source
        from .host_files import MAX_ORIGINAL_BYTES, MAX_HOST_BUNDLE_BYTES, MAX_HOST_PREVIEW_BYTES
        _, artifact = self._workspace_artifact(project_id, artifact_id)
        require_artwork_source(self, artifact)
        if role not in ("original", "rendition"):
            raise _error("validation_error", "Unsupported archived file role")
        try:
            raw = base64.b64decode(prepared["original_base64"], validate=True)
            digest = hashlib.sha256(raw).hexdigest()
            mime = prepared["original_mime_type"]
            if (not 0 < len(raw) <= MAX_ORIGINAL_BYTES or digest != prepared["original_sha256"]
                    or role == "original" and digest != artifact["sha256"]
                    or not isinstance(mime, str) or not 1 <= len(mime) <= 100
                    or re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+",mime) is None):
                raise ValueError
            preview = prepared.get("preview")
            if preview is not None:
                from .artwork import checked_thread_artwork
                bundle = self._preview_bundle(self._project(project_id), [artifact], {artifact_id: preview}, artifact_id)
                checked_thread_artwork(self, project_id, bundle, max_thread_bytes=MAX_HOST_BUNDLE_BYTES,
                    max_preview_bytes=MAX_HOST_PREVIEW_BYTES, _verified_source_preview=True)
        except (KeyError, ValueError, TypeError) as exc:
            from .store import BrainStoreError
            if isinstance(exc,BrainStoreError) and exc.code=="archive_corrupt":raise
            raise _error("validation_error", "Archived bytes or preview differ from their verified identity") from None
        with self._write():
            existing = self._archived_file(artifact, role)
            if existing is not None:
                if existing["content_sha256"] != digest or bytes(existing["content"]) != raw:
                    raise _error("archive_conflict", "This exact version already has different archived bytes")
                return self._archive_receipt(existing)
            from .store import _json
            identity = self._archive_identity(artifact, role)
            key = self._archive_key(identity)
            created = time.time()
            payload = {"format":CONTENT_FORMAT,"identity":identity,"created_at":created,
                       "original_base64":base64.b64encode(raw).decode("ascii"),
                       "mime_type":mime,"preview":preview}
            encoded = _json(payload)
            encoded_size = len(encoded.encode("utf-8"))
            payload_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            manifest = {"format":MANIFEST_FORMAT,"identity":identity,"blob_key":key,
                        "payload_sha256":payload_hash,"content_sha256":digest,
                        "byte_size":len(raw),"encoded_size":encoded_size,"mime_type":mime,
                        "preview_sha256":preview["sha256"] if preview else None,"created_at":created}
            if encoded_size > MAX_RECORD_BYTES:
                raise _error("validation_error", "Archived record exceeds the file budget")
            from .storage import save_media
            save_media(self, FILE_OPERATION, key, payload_hash, payload, manifest)
            self._event("artifact",artifact_id,1,FILE_EVENT,manifest,project_id)
            if prepared.get("raster_dimensions") is not None:
                from .raster_evidence import validate_measurement, save_raster_evidence
                validate_measurement(prepared["raster_dimensions"], digest)
                save_raster_evidence(self, artifact, prepared["raster_dimensions"],
                    subject="original" if role == "original" else "native_rendition")
            if original_file_id is not None and role == "original" and self._received_file_semantics(artifact) is None:
                from .host_files import checked_host_file_id, HostFileError
                from .workspace import ORIGINAL_REFERENCE_LIMIT
                try:
                    original_file_id = checked_host_file_id(original_file_id)
                except HostFileError:
                    original_file_id = None
                if original_file_id is not None:
                    count = self._db.execute("SELECT COUNT(*) FROM brain_workspace_original_refs WHERE tenant_id=?", (self._tenant_id,)).fetchone()[0]
                    prior = self._retained_original(project_id, artifact_id, artifact["sha256"])
                    if count >= ORIGINAL_REFERENCE_LIMIT and prior is None:
                        raise _error("resource_limit", "Original-reference capacity reached; existing records remain intact")
                    self._db.execute("INSERT INTO brain_workspace_original_refs VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id,artifact_id) DO UPDATE SET artifact_sha256=excluded.artifact_sha256,original_file_id=excluded.original_file_id,retained_at=excluded.retained_at",
                        (self._tenant_id,project_id,artifact_id,artifact["sha256"],original_file_id,time.time()))
            return self._archive_receipt(self._archived_file(artifact, role))

    def _archive_identity(self, artifact, role):
        return {"tenant_id":self._tenant_id,"project_id":artifact["project_id"],
                "artifact_id":artifact["id"],"artifact_sha256":artifact["sha256"],"role":role}

    @staticmethod
    def _archive_key(identity):
        from .store import _json
        return "artwork-file:" + hashlib.sha256(_json(identity).encode("utf-8")).hexdigest()

    def _archive_manifest(self, artifact, role="original"):
        """Read small identity metadata; exact bytes are verified on file/preview read."""
        from .host_files import MAX_ORIGINAL_BYTES
        identity = self._archive_identity(artifact, role)
        key = self._archive_key(identity)
        if role not in ("original", "rendition"):
            raise _error("validation_error", "Unsupported archived file role")
        # The SQL CASE bounds data returned to Python before any JSON decoding.
        events = self._db.execute(
            "SELECT CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
            "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' "
            "AND entity_id=? AND event_type=? ORDER BY event_id LIMIT 3",
            (MAX_MANIFEST_BYTES,self._tenant_id,artifact["project_id"],artifact["id"],FILE_EVENT)).fetchall()
        from .storage import SIZE_SQL, manifest_size
        blob = self._db.execute(
            "SELECT payload_hash," + SIZE_SQL + "FROM brain_idempotency "
            "WHERE tenant_id=? AND operation=? AND request_key=?",(self._tenant_id,FILE_OPERATION,key)).fetchone()
        try:
            if len(events)>2:raise ValueError
            manifests={}
            for event in events:
                value=json.loads(event["payload_json"])
                if (type(value) is not dict or set(value)!={"format","identity","blob_key","payload_sha256",
                        "content_sha256","byte_size","encoded_size","mime_type","preview_sha256","created_at"}
                        or value["format"]!=MANIFEST_FORMAT or type(value["identity"]) is not dict):raise ValueError
                subject=value["identity"].get("role")
                if subject not in ("original","rendition") or subject in manifests:raise ValueError
                if value["identity"]!=self._archive_identity(artifact,subject):raise ValueError
                if value["blob_key"]!=self._archive_key(value["identity"]):raise ValueError
                if (type(value["byte_size"]) is not int or not 0<value["byte_size"]<=MAX_ORIGINAL_BYTES
                        or type(value["encoded_size"]) is not int or not 0<value["encoded_size"]<=MAX_RECORD_BYTES
                        or type(value["created_at"]) not in (int,float) or not 0<value["created_at"]<1e12
                        or type(value["mime_type"]) is not str
                        or re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+",value["mime_type"]) is None
                        or len(value["mime_type"])>100):raise ValueError
                for field in ("payload_sha256","content_sha256"):
                    if type(value[field]) is not str or re.fullmatch(r"[a-f0-9]{64}",value[field]) is None:raise ValueError
                if value["preview_sha256"] is not None and (type(value["preview_sha256"]) is not str or re.fullmatch(r"[a-f0-9]{64}",value["preview_sha256"]) is None):raise ValueError
                if subject=="original" and value["content_sha256"]!=artifact["sha256"]:raise ValueError
                manifests[subject]=value
            manifest=manifests.get(role)
            if manifest is None and blob is None:return None
            if (manifest is None or blob is None or blob["payload_hash"]!=manifest["payload_sha256"]
                    or manifest_size(blob, self._tenant_id, FILE_OPERATION, key)!=manifest["encoded_size"]):raise ValueError
            return manifest
        except (ValueError,TypeError,KeyError):
            raise _error("archive_corrupt", "Saved artwork binding failed its identity check") from None

    def _archived_file(self, artifact, role="original"):
        from .store import _json
        from .host_files import MAX_HOST_BUNDLE_BYTES, MAX_HOST_PREVIEW_BYTES
        manifest=self._archive_manifest(artifact,role)
        if manifest is None:return None
        record=self._db.execute(
            "SELECT CASE WHEN length(CAST(response_json AS BLOB))<=? THEN response_json END AS response_json "
            "FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?",
            (MAX_RECORD_BYTES,self._tenant_id,FILE_OPERATION,manifest["blob_key"])).fetchone()
        try:
            from .storage import decode_media
            encoded=decode_media(self._tenant_id, record["response_json"], manifest["payload_sha256"],
                                 FILE_OPERATION, manifest["blob_key"],usage_db=self._studio_db)
            if (type(encoded) is not str or len(encoded.encode("utf-8"))!=manifest["encoded_size"]
                    or hashlib.sha256(encoded.encode("utf-8")).hexdigest()!=manifest["payload_sha256"]):raise ValueError
            payload=json.loads(encoded)
            if (type(payload) is not dict or set(payload)!={"format","identity","created_at","original_base64","mime_type","preview"}
                    or payload["format"]!=CONTENT_FORMAT or payload["identity"]!=manifest["identity"]
                    or payload["created_at"]!=manifest["created_at"] or payload["mime_type"]!=manifest["mime_type"]
                    or _json(payload)!=encoded or type(payload["original_base64"]) is not str):raise ValueError
            raw=base64.b64decode(payload["original_base64"],validate=True)
            if len(raw)!=manifest["byte_size"] or hashlib.sha256(raw).hexdigest()!=manifest["content_sha256"]:raise ValueError
            preview=payload["preview"]
            if preview is None:
                if manifest["preview_sha256"] is not None:raise ValueError
            else:
                from .artwork import preview_dimensions
                # Stored evidence remains readable internally after an audited
                # reference-only classification; display/download enforce the
                # current source policy separately. Never re-admit screenshots.
                if (type(preview) is not dict or set(preview)!={"sha256","data_url","derived"}
                        or type(preview["derived"]) is not bool or preview["sha256"]!=manifest["preview_sha256"]
                        or type(preview["data_url"]) is not str
                        or len(preview["data_url"])>4*((MAX_HOST_PREVIEW_BYTES+2)//3)+32):raise ValueError
                match=re.fullmatch(r"data:image/(png|jpeg);base64,([A-Za-z0-9+/]+={0,2})",preview["data_url"])
                if match is None:raise ValueError
                pixels=base64.b64decode(match[2],validate=True)
                if len(pixels)>MAX_HOST_PREVIEW_BYTES or hashlib.sha256(pixels).hexdigest()!=preview["sha256"]:raise ValueError
                preview_dimensions(pixels,"image/"+match[1])
                if not preview["derived"] and preview["sha256"]!=artifact["sha256"]:raise ValueError
            return {**manifest["identity"],"content_sha256":manifest["content_sha256"],"mime_type":manifest["mime_type"],
                    "content":raw,"preview_json":_json(preview) if preview else None,"created_at":manifest["created_at"]}
        except (ValueError,TypeError,KeyError) as exc:
            if getattr(exc, "code", "") in ("media_unavailable", "media_configuration_invalid"):
                raise
            raise _error("archive_corrupt", "Saved artwork failed its exact byte identity check") from None

    def _archived_preview_owners(self, project_id, selected_artifact_id, limit):
        # Only small immutable events participate in gallery paging. Blob bytes
        # never enter this metadata query or the public project event payload.
        return self._db.execute(
            "SELECT a.* FROM brain_artifacts a WHERE a.tenant_id=? AND a.project_id=? "
            "AND brain_provenance_task_eligible('artifact',a.id) AND EXISTS(SELECT 1 FROM brain_events e "
            "WHERE e.tenant_id=a.tenant_id AND e.project_id=a.project_id AND e.entity_type='artifact' "
            "AND e.entity_id=a.id AND e.event_type=? AND json_extract(e.payload_json,'$.identity.artifact_sha256')=a.sha256 "
            "AND json_extract(e.payload_json,'$.preview_sha256') IS NOT NULL) "
            "ORDER BY (a.id=?) DESC,a.project_revision DESC,a.id DESC LIMIT ?",
            (self._tenant_id,project_id,FILE_EVENT,selected_artifact_id,limit)).fetchall()

    @staticmethod
    def _archive_receipt(row):
        return {"state": "stored", "artifact_id": row["artifact_id"], "artifact_sha256": row["artifact_sha256"],
                "role": row["role"], "content_sha256": row["content_sha256"], "mime_type": row["mime_type"],
                "byte_size": len(row["content"]), "retention": "until_account_deletion", "expires_at": None}

    def _archived_preview(self, artifact):
        from .artwork_source import artwork_presentation_allowed
        if not artwork_presentation_allowed(self, artifact):
            return None
        for role in ("original", "rendition"):
            row = self._archived_file(artifact, role)
            if row is not None and row["preview_json"] is not None:
                preview = json.loads(row["preview_json"])
                pixels = base64.b64decode(preview["data_url"].split(",", 1)[1], validate=True)
                if hashlib.sha256(pixels).hexdigest() != preview["sha256"]:
                    raise _error("archive_corrupt", "Saved artwork preview failed its byte identity check")
                return preview
        return None

    def _campaign_brief_matches(self, brand_id, project_id, terms):
        """Resolve once per scoped project, before catalog pagination in the same read snapshot."""
        from .store import _search_normalized
        needles = [_search_normalized(t).replace("ı", "i") for t in terms]
        sql = ("SELECT p.* FROM brain_projects p WHERE p.tenant_id=? AND p.brand_id=? "
               "AND EXISTS(SELECT 1 FROM brain_artifacts a WHERE a.tenant_id=p.tenant_id "
               "AND a.project_id=p.id AND a.brand_id=p.brand_id)")
        params = [self._tenant_id, brand_id]
        if project_id is not None:
            sql += " AND p.id=?"
            params.append(project_id)
        matches = []
        for project in self._db.execute(sql, params):
            choice = self._current_brief(project)
            if choice["state"] == "invalidated":
                # Deleting a selected brief must not silently revive an older brief.
                continue
            text = project["brief"]
            if choice["state"] == "selected":
                selection = self._provenance_brief_selection(project["id"])
                if not selection or not self._provenance_visible("brief_selection", selection):
                    continue
                ref = choice["brief_ref"]
                if ref["kind"] == "project_source":
                    if not self._provenance_visible("project_source", ref["source_id"]):
                        continue
                    text = self._current_brief_content(project)["selected_text"]
            folded = _search_normalized(text).replace("ı", "i")
            if any(needle in folded for needle in needles):
                matches.append(project["id"])
        return matches

    def list_artworks(self, query="", brand_id=None, project_id=None, offset=0, limit=20, campaign_context=False):
        """Search every registered version in this account, including missing files."""
        if (type(query) is not str or len(query) > 200 or type(offset) is not int or not 0 <= offset <= 100000
                or type(limit) is not int or not 1 <= limit <= 50):
            raise _error("validation_error", "Artwork search needs a bounded query and page")
        if project_id is not None:
            project = self._project(project_id)
            if brand_id is not None and project["brand_id"] != brand_id:
                raise _error("not_found", "Project is outside this brand")
        if brand_id is not None:
            self._get("brain_brands", "brand", brand_id)
        clauses, args = ["a.tenant_id=?", "brain_provenance_task_eligible('artifact',a.id)"], [self._tenant_id]
        if brand_id is not None: clauses.append("a.brand_id=?"); args.append(brand_id)
        if project_id is not None: clauses.append("a.project_id=?"); args.append(project_id)
        if type(campaign_context) is not bool:
            raise _error("validation_error", "Invalid campaign context option")
        if campaign_context:
            if not brand_id or not query.strip():
                raise _error("validation_error", "Campaign discovery needs an explicit brand and search phrase")
            # Historical candidates require personalization eligibility as well as task visibility.
            clauses.extend(["brain_provenance_eligible('project_initial',p.id)",
                            "brain_provenance_eligible('artifact',a.id)"])
        if query:
            # Search-only Unicode/Turkish case folding never merges identities.
            # Only the latest bounded, correctly scoped category event can
            # contribute search text; malformed/latest metadata never falls back.
            from .project_organization import MAX_RECORD_BYTES, FORMAT, EVENT
            category = "(SELECT CASE WHEN length(CAST(e.payload_json AS BLOB))<=? AND json_valid(e.payload_json) THEN " \
                "CASE WHEN json_extract(e.payload_json,'$.format')=? AND json_extract(e.payload_json,'$.project_id')=a.project_id " \
                "AND json_extract(e.payload_json,'$.brand_id')=a.brand_id AND json_type(e.payload_json,'$.category_path')='array' " \
                "THEN json_extract(e.payload_json,'$.category_path') END END FROM brain_events e " \
                "WHERE e.tenant_id=a.tenant_id AND e.project_id=a.project_id AND e.entity_type='project' " \
                "AND e.entity_id=a.project_id AND e.event_type=? ORDER BY e.event_id DESC LIMIT 1)"
            search = "a.name || ' ' || p.title || ' ' || b.name || ' ' || COALESCE("+category+",'')"
            args.extend((MAX_RECORD_BYTES, FORMAT, EVENT))
            if campaign_context:
                from .store import _search_normalized
                folded = _search_normalized(query).replace("ı", "i")
                terms = [query]
                # Expand discovery only. Never infer master status or reuse authority.
                if re.search(r"\b(tanitim|tercih) d[öo]nemi\b", folded):
                    terms.extend(("tercih ana kampanya", "tanıtım kampanya", "tercih dönemi", "tanıtım dönemi"))
                terms = list(dict.fromkeys(terms))
                matched = self._campaign_brief_matches(brand_id, project_id, terms)
                clauses.append("(brain_artwork_match("+search+",?) OR p.id IN (SELECT value FROM json_each(?)) OR " +
                               " OR ".join("brain_artwork_match(p.title || ' ' || a.name,?)" for _ in terms) + ")")
                args.extend([query, json.dumps(matched), *terms])
            else:
                clauses.append("brain_artwork_match("+search+",?)")
                args.append(query)
        rows = self._db.execute("SELECT a.* FROM brain_artifacts a JOIN brain_projects p ON p.tenant_id=a.tenant_id AND p.id=a.project_id "
            "JOIN brain_brands b ON b.tenant_id=a.tenant_id AND b.id=a.brand_id WHERE " + " AND ".join(clauses) +
            " ORDER BY a.created_at DESC,a.id DESC LIMIT ? OFFSET ?", (*args, limit + 1, offset)).fetchall()
        items, organizations = [], {}
        for row in rows[:limit]:
            item = self._artifact_dict(row)
            item["reuse_applicability"] = {
                "source_project_id": row["project_id"],
                "brand_default_approval": "unverified",
                "current_job_selection_established": False,
                "automatic_selection": False,
                "policy": "Catalog discovery, name, recency, favorite and brand_logo role do not authorize reuse in another job. Match the current brief and explicit scope evidence before selecting a logo, partner mark or campaign asset.",
            }
            if row["project_id"] not in organizations:
                organizations[row["project_id"]] = self._project_organization_summary(row["project_id"])
            item["organization"] = organizations[row["project_id"]]
            # Catalog reads never download a whole remote library. Actual file/page
            # reads still verify the complete payload before returning pixels.
            from .artwork_source import artwork_presentation_allowed
            from .storage import pointer_for
            from .display_previews import BLOB_OPERATION
            pages = self._display_manifests(row)
            manifest = self._archive_manifest(row)
            rendition = self._archive_manifest(row, "rendition")
            remote = (any(pointer_for(self._db, self._tenant_id, FILE_OPERATION, m["blob_key"])
                          for m in (manifest, rendition) if m) or
                      (1 in pages and pointer_for(self._db, self._tenant_id, BLOB_OPERATION, pages[1]["blob_key"])))
            if remote:
                allowed = artwork_presentation_allowed(self, row)
                item["archive"] = ({"state":"stored", **{k:manifest["identity"][k] for k in ("artifact_id","artifact_sha256","role")},
                                    **{k:manifest[k] for k in ("content_sha256","mime_type","byte_size")},
                                    "retention":"until_account_deletion","expires_at":None}
                                   if manifest and allowed else {"state":"missing","requires_actual_source":True})
                item["saved_preview_available"] = allowed and bool(pages or any(
                    m and m["preview_sha256"] for m in (manifest, rendition)))
                item["durable_display_preview"] = (self._display_receipt(pages[1])
                    if allowed and 1 in pages else {"state":"missing"})
                item["remote_bytes_checked"] = False
            else:
                original = self._archived_file(row)
                item["archive"] = self._archive_receipt(original) if original else {"state":"missing","requires_actual_source":True}
                display = self._saved_display_preview(row)
                item["saved_preview_available"] = self._archived_preview(row) is not None or display is not None
                item["durable_display_preview"] = display["receipt"] if display else {"state":"missing"}
            item["display_preview_coverage"] = self._display_coverage(pages)
            if campaign_context:
                coverage = item["display_preview_coverage"]
                stored = coverage["stored_page_indices"]
                count = coverage["declared_page_count"]
                item["campaign_evidence"] = {
                    "brand_id": row["brand_id"], "project_id": row["project_id"],
                    "artifact_id": row["id"], "artifact_sha256": row["sha256"],
                    "source_project_id": row["project_id"], "master_status": "unverified",
                    "declared_page_count": count, "page_count_unknown": count is None,
                    "missing_page_indices": [i for i in range(1, (count or max(stored, default=0)) + 1)
                                             if i not in stored],
                    "pending_pages": list(stored), "included": [],
                    "inspection_verified": False, "production_input_verified": False,
                    "review": ["get_design_context", "list_design_traces"],
                }
            items.append(item)
        return {"items": items, "offset": offset, "next_offset": offset + limit if len(rows) > limit else None,
                "scope": "authenticated_account", "historical_files_backfilled": False}

    def get_artwork_file(self, artifact_id, role="original"):
        artifact = self._get("brain_artifacts", "artifact", artifact_id)
        self._provenance_require("artifact", artifact_id, allow_qa=True, purpose="task")
        from .artwork_source import require_artwork_source
        require_artwork_source(self, artifact)
        row = self._archived_file(artifact, role)
        if row is None:
            raise _error("artwork_file_missing", "Actual file bytes were never archived; separately recover the actual original")
        return {**self._archive_receipt(row), "name": _download_name(artifact["name"], row["mime_type"]), "display_name":artifact["name"],
                "content_base64": base64.b64encode(row["content"]).decode("ascii")}
