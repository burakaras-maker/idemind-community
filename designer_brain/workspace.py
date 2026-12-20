# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Tenant-bound interactions, explicit handoffs and short-lived verified previews."""
from __future__ import annotations
import hashlib
import json
import time
from uuid import uuid4
from pydantic import ValidationError
from .workspace_models import InteractionDocument
from .native_renditions import NativeRenditionMixin
from .selected_previews import live_condition, effective_expiry, pin_condition, retain_selected_preview

PREVIEW_TTL_SECONDS = 7 * 24 * 60 * 60
PREVIEW_LIMIT = 8
ORIGINAL_REFERENCE_LIMIT = 4096
SCHEMA = """
CREATE TABLE IF NOT EXISTS brain_workspace_interactions(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 artifact_sha256 TEXT NOT NULL,project_revision INTEGER NOT NULL,document_json TEXT NOT NULL,
 request_key TEXT NOT NULL,payload_sha256 TEXT NOT NULL,created_at REAL NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,request_key),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_workspace_requests(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 artifact_sha256 TEXT NOT NULL,project_revision INTEGER NOT NULL,instruction TEXT NOT NULL,
 kind TEXT NOT NULL,interaction_id TEXT,action_id TEXT,value_json TEXT NOT NULL,
 request_key TEXT NOT NULL,payload_sha256 TEXT NOT NULL,status TEXT NOT NULL,
 result_artifact_id TEXT,created_at REAL NOT NULL,updated_at REAL NOT NULL,
 PRIMARY KEY(tenant_id,id),UNIQUE(tenant_id,request_key),UNIQUE(tenant_id,interaction_id),
 UNIQUE(tenant_id,result_artifact_id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id),
 FOREIGN KEY(tenant_id,result_artifact_id) REFERENCES brain_artifacts(tenant_id,id),
 FOREIGN KEY(tenant_id,interaction_id) REFERENCES brain_workspace_interactions(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_workspace_previews(
 tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,artifact_sha256 TEXT NOT NULL,
 preview_sha256 TEXT NOT NULL,data_url TEXT NOT NULL,expires_at REAL NOT NULL,created_at REAL NOT NULL,
 original_file_id TEXT,
 PRIMARY KEY(tenant_id,artifact_id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_workspace_responses(
 tenant_id TEXT NOT NULL,id TEXT NOT NULL,project_id TEXT NOT NULL,request_id TEXT NOT NULL,
 text TEXT NOT NULL,created_at REAL NOT NULL,PRIMARY KEY(tenant_id,id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,request_id) REFERENCES brain_workspace_requests(tenant_id,id));
CREATE TABLE IF NOT EXISTS brain_workspace_original_refs(
 tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 artifact_sha256 TEXT NOT NULL,original_file_id TEXT NOT NULL,retained_at REAL NOT NULL,
 PRIMARY KEY(tenant_id,artifact_id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id),
 CHECK(length(artifact_sha256)=64));
CREATE TABLE IF NOT EXISTS brain_working_selections(
 tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,artifact_id TEXT NOT NULL,
 artifact_sha256 TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,
 updated_at REAL NOT NULL,PRIMARY KEY(tenant_id,project_id),
 FOREIGN KEY(tenant_id,project_id) REFERENCES brain_projects(tenant_id,id),
 FOREIGN KEY(tenant_id,artifact_id) REFERENCES brain_artifacts(tenant_id,id),
 CHECK(length(artifact_sha256)=64),CHECK(version>=1 AND version<9007199254740991),
 CHECK(status IN ('active','invalidated')));
CREATE INDEX IF NOT EXISTS brain_workspace_requests_project ON brain_workspace_requests(tenant_id,project_id,created_at);
"""
TABLES = ("working_selections", "workspace_original_refs", "workspace_responses", "workspace_previews", "workspace_requests", "workspace_interactions")

def error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def text(value, maximum=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\x00" in value:
        raise error("validation_error", "Use bounded nonempty text")
    return value.strip()


def visual_artifact_ids(document):
    """Artifact dependencies declared by passive visuals, including old cards."""
    result, pending = set(), list(document.get("nodes", []))
    while pending:
        node = pending.pop()
        if node["kind"] == "group":
            pending.extend(node["children"])
        elif node["kind"] == "visual_choices":
            result.update(choice["artifact_id"] for choice in node["choices"])
        elif node["kind"] == "comparison":
            result.update(node["artifact_ids"])
        elif node["kind"] == "options":
            for option in node["options"]:
                if option.get("artifact_id"):
                    result.add(option["artifact_id"])
                for item in (option.get("thumbnail") or {}).get("elements", []):
                    if item["kind"] == "artifact":
                        result.add(item["artifact_id"])
    return result


def validate_scene_text_contrast(scene):
    """Reject clearly unreadable solid-underlay text on new writes only.

    Image pixels, partial overlaps, glyph layout and later occlusion are not
    inferred. Unknown underlays require actual visual inspection by the host.
    """
    def luminance(color):
        channels=[int(color[index:index+2],16)/255 for index in (1,3,5)]
        linear=[value/12.92 if value<=0.04045 else ((value+0.055)/1.055)**2.4 for value in channels]
        return sum(value*weight for value,weight in zip(linear,(0.2126,0.7152,0.0722)))

    def bounds(element):
        if element["kind"]=="line":
            half=element.get("stroke_width",1)/2
            return (min(element["x1"],element["x2"])-half,min(element["y1"],element["y2"])-half,
                    max(element["x1"],element["x2"])+half,max(element["y1"],element["y2"])+half)
        return (element["x"],element["y"],element["x"]+element["width"],element["y"]+element["height"])

    def overlaps(a,b):
        return a[0]<b[2] and a[2]>b[0] and a[1]<b[3] and a[3]>b[1]

    def covers(rect,box):
        # The inset rectangle is guaranteed filled, including rounded corners.
        radius=min(rect.get("radius",0),rect["width"]/2,rect["height"]/2)
        return (rect["x"]+radius<=box[0] and rect["y"]+radius<=box[1]
                and rect["x"]+rect["width"]-radius>=box[2]
                and rect["y"]+rect["height"]-radius>=box[3])

    for index,element in enumerate(scene["elements"]):
        if element["kind"]!="text":continue
        box=bounds(element)
        if any(overlaps(bounds(later),box) for later in scene["elements"][index+1:]):
            # Later paint can obscure the glyphs; this is not a known final
            # text/background pair and is not an accessibility pass.
            continue
        underlay=scene["background"]
        for earlier in scene["elements"][:index]:
            if not overlaps(bounds(earlier),box):continue
            underlay=earlier["fill"] if earlier["kind"]=="rect" and covers(earlier,box) else None
        if underlay is not None:
            light,dark=sorted((luminance(element.get("color","#20201F")),luminance(underlay)),reverse=True)
            if (light+0.05)/(dark+0.05)<3:
                raise error("validation_error", "Scene text needs at least 3:1 contrast against its known solid underlay; choose an explicit readable background/text pair")


class WorkspaceMixin(NativeRenditionMixin):
    def _migrate_workspace_state(self):
        """Preserve only validated legacy opaque references, never invent access."""
        from .host_files import checked_host_file_id, HostFileError
        rows = self._db.execute("SELECT p.* FROM brain_workspace_previews p JOIN brain_artifacts a ON a.tenant_id=p.tenant_id AND a.id=p.artifact_id AND a.project_id=p.project_id AND a.sha256=p.artifact_sha256 WHERE p.original_file_id IS NOT NULL ORDER BY p.tenant_id,p.created_at,p.artifact_id").fetchall()
        for row in rows:
            try: reference = checked_host_file_id(row["original_file_id"])
            except HostFileError: continue
            count = self._db.execute("SELECT COUNT(*) FROM brain_workspace_original_refs WHERE tenant_id=?", (row["tenant_id"],)).fetchone()[0]
            if count >= ORIGINAL_REFERENCE_LIMIT:
                raise error("migration_failed", "Original-reference capacity requires an explicit migration decision")
            self._db.execute("INSERT INTO brain_workspace_original_refs VALUES(?,?,?,?,?,?)", (row["tenant_id"],row["project_id"],row["artifact_id"],row["artifact_sha256"],reference,row["created_at"]))
        # No working choice is inferred from latest artifacts, final selection,
        # cached previews, reads or old widget state.

    def _working_selection(self, project_id):
        row = self._db.execute("SELECT * FROM brain_working_selections WHERE tenant_id=? AND project_id=?", (self._tenant_id,project_id)).fetchone()
        if row is None:return None
        self._workspace_artifact(project_id,row["artifact_id"],row["artifact_sha256"])
        provenance = self._provenance_decision("artifact",row["artifact_id"])
        status = row["status"] if provenance["task_use_eligible"] else "invalidated"
        return {"kind":"idemind.working-selection","project_id":project_id,
                "artifact_id":row["artifact_id"],"artifact_sha256":row["artifact_sha256"],
                "version":row["version"],"status":status,"updated_at":row["updated_at"],"provenance":provenance,
                "selection_source":"explicit_api_call","human_intent_verified":False,"user_approval":"unknown"}

    def _default_workspace_artifact(self, project_id):
        working = self._working_selection(project_id)
        if working:return working["artifact_id"] if working["status"] == "active" else None
        row = self._db.execute("SELECT id FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('artifact',id) ORDER BY project_revision DESC,id DESC LIMIT 1", (self._tenant_id,project_id)).fetchone()
        return row["id"] if row else None

    def set_working_artifact(self, project_id, artifact_id, artifact_sha256, observed_project_revision, expected_selection_version):
        """Deliberate working-base choice; viewing and final approval are separate."""
        from .store import _identifier, _sha256, _revision
        from .revision_drafts import _version
        project_id, artifact_id = _identifier(project_id,"project_id"), _identifier(artifact_id,"artifact_id")
        artifact_sha256 = _sha256(artifact_sha256,"artifact_sha256")
        observed_project_revision = _revision(observed_project_revision)
        expected_selection_version = _version(expected_selection_version)
        with self._write():
            self._draft_access()
            project, artifact = self._workspace_artifact(project_id,artifact_id,artifact_sha256)
            self._provenance_require("artifact",artifact_id,allow_qa=True,purpose="task")
            current = self._working_selection(project_id)
            version = current["version"] if current else 0
            matches = bool(current and current["artifact_id"]==artifact_id and current["artifact_sha256"]==artifact_sha256 and current["status"]=="active")
            if version != expected_selection_version:
                if matches and version == expected_selection_version + 1:return current
                raise error("selection_conflict", "Working choice changed; refresh before selecting again")
            self._check_revision(project,observed_project_revision)
            producer = self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?", (self._tenant_id,artifact_id)).fetchone()
            if producer:self._workspace_lineage(project_id,request_id=producer["id"])
            if matches:
                retain_selected_preview(self, project_id, artifact_id)
                return current
            self._db.execute("INSERT INTO brain_working_selections VALUES(?,?,?,?,?,'active',?) ON CONFLICT(tenant_id,project_id) DO UPDATE SET artifact_id=excluded.artifact_id,artifact_sha256=excluded.artifact_sha256,version=excluded.version,status=excluded.status,updated_at=excluded.updated_at", (self._tenant_id,project_id,artifact_id,artifact_sha256,version+1,time.time()))
            result=self._working_selection(project_id)
            self._event("working_selection",project_id,version+1,"working_artifact_selected",result,project_id)
            retain_selected_preview(self, project_id, artifact_id)
            return result

    def _retained_original(self, project_id, artifact_id, sha256):
        artifact = self._get("brain_artifacts", "artifact", artifact_id)
        if self._received_file_semantics(artifact) is not None:return None
        from .host_files import checked_host_file_id, HostFileError
        row=self._db.execute("SELECT * FROM brain_workspace_original_refs WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=?",(self._tenant_id,project_id,artifact_id,sha256)).fetchone()
        if row is None:return None
        try: checked_host_file_id(row["original_file_id"])
        except HostFileError:return None
        producer=self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?",(self._tenant_id,artifact_id)).fetchone()
        if producer:self._workspace_lineage(project_id,request_id=producer["id"])
        return row

    def _migrate_workspace_original_files(self):
        """Add nullable host identity atomically; legacy preview rows stay unmapped."""
        if "original_file_id" not in {row["name"] for row in self._db.execute("PRAGMA table_info(brain_workspace_previews)")}:
            self._db.execute("ALTER TABLE brain_workspace_previews ADD COLUMN original_file_id TEXT")
        if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise error("migration_failed", "Original-file migration failed its foreign-key check")

    def _workspace_artifact(self, project_id, artifact_id, sha256=None):
        project = self._project(project_id)
        artifact = self._get("brain_artifacts", "artifact", artifact_id)
        if artifact["project_id"] != project_id or artifact["brand_id"] != project["brand_id"]:
            raise error("not_found", "Artifact was not found in this project")
        if sha256 is not None and artifact["sha256"] != sha256:
            raise error("evidence_mismatch", "Selected artifact bytes differ")
        return project, artifact

    def _workspace_live_preview(self, project_id, artifact_id, sha256=None):
        """Resolve one exact authorized preview, including permanent display copies.

        Durable readers validate their canonical saved bytes; the ordinary cache
        still requires its existing effective expiry. The shared artwork checker
        enforces the same source, hash and passive transport budgets for either.
        """
        from .artwork import checked_thread_artwork
        from .artwork_source import artwork_presentation_allowed
        from .host_files import MAX_HOST_PREVIEW_BYTES, MAX_HOST_BUNDLE_BYTES
        project, artifact = self._workspace_artifact(project_id, artifact_id, sha256)
        self._provenance_require("artifact", artifact_id, allow_qa=True, purpose="task")
        if not artwork_presentation_allowed(self, artifact):
            return None
        preview = self._archived_preview(artifact)
        if preview is None:
            saved = self._saved_display_preview(artifact)
            preview = saved["preview"] if saved else None
        expires_at, retention = None, "durable"
        if preview is None:
            row = self._db.execute(
                "SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=? AND " + live_condition(),
                (self._tenant_id, project_id, artifact_id, artifact["sha256"], time.time())).fetchone()
            if row is None:
                return None
            preview = {"sha256": row["preview_sha256"], "data_url": row["data_url"], "derived": True}
            expires_at, retention = effective_expiry(self._db, row), "cache"
        checked_thread_artwork(self, project_id, self._preview_bundle(project, [artifact], {artifact_id: preview}, artifact_id),
                               max_thread_bytes=MAX_HOST_BUNDLE_BYTES, max_preview_bytes=MAX_HOST_PREVIEW_BYTES)
        return {"preview": preview, "expires_at": expires_at, "retention": retention}

    def _workspace_context(self, project_id, refs):
        project = self._project(project_id)
        for ref in refs:
            kind, ident = ref["kind"], ref["id"]
            table = {"artifact":"brain_artifacts", "feedback":"brain_feedback", "project_source":"brain_project_sources",
                     "designer_memory":"brain_designer_memories", "memory":"brain_memories"}[kind]
            row = self._get(table, kind, ident)
            if kind in {"artifact", "feedback", "project_source"} and row["project_id"] != project_id:
                raise error("not_found", "Context was not found in this project")
            if kind == "memory" and (row["brand_id"] != project["brand_id"] or row["project_id"] not in (None, project_id)):
                raise error("not_found", "Memory was not found in this scope")
            if kind == "memory":
                from .memory_scope import eligible
                if not eligible(self, row, project_id):
                    raise error("scope_review_required", "Memory has no current authority for this project")
            if kind == "designer_memory":
                from .designer_memory_scope import eligible as personal_eligible
                if not personal_eligible(self, row, project_id):
                    raise error("scope_review_required", "Personal preference has no current authority for this project")
            if kind in {"memory", "designer_memory"} and row["status"] != "active":
                raise error("context_invalidated", "A referenced preference is no longer active")
            if kind == "project_source" and row["status"] == "deleted":
                raise error("context_invalidated", "A referenced source was deleted")
            revision = row["project_revision"] if kind in {"artifact", "feedback"} else row["revision"]
            sha = row["sha256"] if kind == "artifact" else row["text_sha256"] if kind == "project_source" else hashlib.sha256(row["text" if kind == "feedback" else "statement"].encode()).hexdigest()
            if revision != ref["revision"] or sha != ref["sha256"]:
                raise error("context_invalidated", "A referenced context revision differs")

    def _workspace_lineage(self, project_id, *, document=None, interaction_id=None, request_id=None, _validation_nodes=None):
        """Revalidate ancestry; optionally reuse local node reads in one snapshot.

        Only callers owning a transaction pass a short-lived adjacency cache.
        Every root still traverses/counts all its ancestors and detects cycles.
        Cached adjacency is not a claim that a whole subtree was validated.
        """
        if not self._db.in_transaction:
            _validation_nodes = None
        start=("document",document) if document is not None else ("interaction",interaction_id) if interaction_id else ("request",request_id)
        pending=[(*start,False)]
        active, complete = set(), set()
        while pending:
            kind,ident,leaving=pending.pop()
            key=(kind,"root" if kind=="document" else ident)
            if leaving:
                active.remove(key);complete.add(key)
                continue
            if key in active:raise error("context_invalidated","Interaction ancestry is cyclic")
            if key in complete:continue
            if len(active)+len(complete)>=256:raise error("lineage_budget_exceeded","Interaction ancestry validation exceeded its bounded budget; retained evidence is unchanged")
            active.add(key);pending.append((kind,ident,True))
            cache_key=(self._tenant_id,project_id,kind,ident) if kind != "document" else None
            if _validation_nodes is not None and cache_key in _validation_nodes:
                pending.extend(_validation_nodes[cache_key])
                continue
            dependencies=[]
            if kind == "request":
                row=self._get("brain_workspace_requests","request",ident)
                if row["project_id"]!=project_id:raise error("not_found","Ancestor differs from this project")
                self._workspace_artifact(project_id,row["artifact_id"],row["artifact_sha256"])
                if row["status"]=="invalidated":raise error("context_invalidated","Request ancestry was invalidated")
                if row["interaction_id"]:dependencies.append(("interaction",row["interaction_id"],False))
                producer=self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?",(self._tenant_id,row["artifact_id"])).fetchone()
                if producer:dependencies.append(("request",producer["id"],False))
                pending.extend(dependencies)
                if _validation_nodes is not None and len(_validation_nodes)<1024:
                    _validation_nodes[cache_key]=tuple(dependencies)
                continue
            doc=ident if kind=="document" else json.loads(self._get("brain_workspace_interactions","interaction",ident)["document_json"])
            if doc["project_id"]!=project_id:raise error("not_found","Interaction ancestry differs from this project")
            if not doc["nodes"]:raise error("context_invalidated","Interaction ancestry was invalidated")
            self._workspace_artifact(project_id,doc["base_artifact_id"],doc["base_sha256"])
            self._workspace_context(project_id,doc["context_refs"])
            if doc.get("input_request_id"):dependencies.append(("request",doc["input_request_id"],False))
            for artifact_id in visual_artifact_ids(doc) | {doc["base_artifact_id"]}:
                self._workspace_artifact(project_id,artifact_id)
                parent=self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?",(self._tenant_id,artifact_id)).fetchone()
                if parent:dependencies.append(("request",parent["id"],False))
            pending.extend(dependencies)
            if _validation_nodes is not None and cache_key is not None and len(_validation_nodes)<1024:
                _validation_nodes[cache_key]=tuple(dependencies)

    def compose_design_interaction(self, document, request_key):
        from .store import _identifier
        request_key = _identifier(request_key, "request_key")
        if len(request_key) > 128 or len(canonical(document).encode()) > 24000:
            raise error("validation_error", "Interaction exceeds its bounded budget")
        try:
            doc = InteractionDocument.model_validate(document).model_dump(exclude_none=True)
        except ValidationError:
            raise error("validation_error", "Interaction does not match the declarative schema") from None
        if len(canonical(doc).encode()) > 24000:
            raise error("validation_error", "Interaction exceeds its bounded budget after defaults")
        actions = {a["id"]:a for a in doc["actions"]}
        if len(actions) != len(doc["actions"]):
            raise error("validation_error", "Action IDs must be unique")
        ids, used, controls, assets = set(), set(), {}, set()
        def visit(nodes, depth=1):
            if depth > 4:
                raise error("validation_error", "Interaction nesting exceeds four levels")
            for node in nodes:
                if node["id"] in ids or len(ids) >= 32:
                    raise error("validation_error", "Interaction node IDs must be unique and bounded")
                ids.add(node["id"])
                kind = node["kind"]
                if kind == "group": visit(node["children"], depth + 1)
                elif kind == "options":
                    option_ids, visuals = set(), set()
                    for option in node["options"]:
                        if option["id"] in option_ids: raise error("validation_error", "Option IDs must be unique")
                        option_ids.add(option["id"])
                        if option["action_id"] in used: raise error("validation_error", "One input per action")
                        used.add(option["action_id"])
                        if bool(option.get("artifact_id")) == bool(option.get("thumbnail")):
                            raise error("validation_error", "Each new option needs exactly one visual: thumbnail scene or artifact_id")
                        if option.get("thumbnail"):
                            validate_scene_text_contrast(option["thumbnail"])
                        visual={"artifact_id":option["artifact_id"]} if option.get("artifact_id") else {k:v for k,v in option["thumbnail"].items() if k!="alt"}
                        fingerprint=digest(visual)
                        if fingerprint in visuals:
                            raise error("validation_error", "Options must show distinct visuals; do not repeat the same thumbnail or artifact")
                        visuals.add(fingerprint)
                        if option.get("artifact_id"):assets.add(option["artifact_id"])
                        for item in (option.get("thumbnail") or {}).get("elements", []):
                            if item["kind"]=="artifact":assets.add(item["artifact_id"])
                elif kind == "visual_choices":
                    choice_ids, choice_assets = set(), set()
                    for choice in node["choices"]:
                        if choice["id"] in choice_ids or choice["artifact_id"] in choice_assets:
                            raise error("validation_error", "Visual choices need distinct IDs and separate real artifacts")
                        choice_ids.add(choice["id"])
                        choice_assets.add(choice["artifact_id"])
                    assets.update(choice_assets)
                elif kind == "comparison":
                    if node["artifact_ids"][0] == node["artifact_ids"][1]: raise error("validation_error", "Comparison needs two real versions")
                    assets.update(node["artifact_ids"])
                elif kind in {"slider", "question"}:
                    if node["action_id"] in used: raise error("validation_error", "One input per action")
                    used.add(node["action_id"])
                    if node["action_id"] in controls: raise error("validation_error", "One control per action")
                    controls[node["action_id"]] = node
                    if kind == "slider" and not node["minimum"] <= node["initial"] <= node["maximum"]:
                        raise error("validation_error", "Slider bounds differ")
        visit(doc["nodes"])
        if used != set(actions) or sum(n["kind"] == "slider" for n in controls.values()) > 1:
            raise error("validation_error", "All actions must be referenced; at most one bounded slider")
        with self._write():
            project, _ = self._workspace_artifact(doc["project_id"], doc["base_artifact_id"], doc["base_sha256"])
            self._workspace_lineage(doc["project_id"],document=doc)
            for ident in assets:
                if self._workspace_live_preview(doc["project_id"], ident) is None:
                    raise error("preview_expired", "Visual options need an authorized unexpired real preview")
            def validate_choice_bytes(nodes):
                for node in nodes:
                    if node["kind"] == "group": validate_choice_bytes(node["children"])
                    if node["kind"] == "visual_choices":
                        hashes=[self._workspace_artifact(doc["project_id"], choice["artifact_id"])[1]["sha256"] for choice in node["choices"]]
                        if len(set(hashes)) != len(hashes):
                            raise error("validation_error", "Visual choices must not repeat the same original bytes under different artifact IDs")
            validate_choice_bytes(doc["nodes"])
            if assets:
                bundle=self._workspace_bundle(doc["project_id"],doc["base_artifact_id"],document=doc)
                if not bundle:
                    raise error("preview_expired", "The selected design preview must be available to deliver visual artifact references")
                if not assets.issubset({v["artifact_id"] for v in bundle["versions"]}):
                    raise error("validation_error", "Visuals exceed the bounded preview bundle; use fewer real assets or a self-contained direction scene")
            if doc.get("input_request_id"):
                self._workspace_request(doc["input_request_id"], doc["project_id"])
            previous = self._db.execute("SELECT * FROM brain_workspace_interactions WHERE tenant_id=? AND request_key=?", (self._tenant_id,request_key)).fetchone()
            payload = digest(doc)
            if previous:
                if previous["payload_sha256"] != payload: raise error("idempotency_conflict", "Interaction key was used differently")
                # Replay the original receipt only while its stored ancestry is valid.
                self._workspace_lineage(doc["project_id"],interaction_id=previous["id"])
                return {"id":previous["id"], "document":json.loads(previous["document_json"])}
            # The observed revision guards the first write, not an exact safe replay.
            self._check_revision(project, doc["observed_project_revision"])
            ident = "interaction_" + uuid4().hex
            self._db.execute("INSERT INTO brain_workspace_interactions VALUES(?,?,?,?,?,?,?,?,?,?)", (self._tenant_id,ident,doc["project_id"],doc["base_artifact_id"],doc["base_sha256"],project["revision"],canonical(doc),request_key,payload,time.time()))
            return {"id":ident,"document":doc}

    def _workspace_request(self, request_id, project_id=None):
        row = self._get("brain_workspace_requests", "request", request_id)
        if project_id is not None and row["project_id"] != project_id: raise error("not_found", "Request differs from this project")
        self._workspace_artifact(row["project_id"], row["artifact_id"], row["artifact_sha256"])
        if row["status"] == "invalidated": raise error("context_invalidated", "Request context was invalidated")
        self._workspace_lineage(row["project_id"],request_id=request_id)
        return row

    def _request_view(self, row, *, require_intent=False):
        from .store import BrainStoreError
        from .workspace_intent import resolve_selection, selection_summary
        view = {key:row[key] for key in ("id","project_id","artifact_id","artifact_sha256","project_revision","instruction","kind","interaction_id","action_id","status","result_artifact_id")}
        # Callers have already checked _workspace_request or refreshed workspace
        # validity; presentation must not add another ancestry scan per history row.
        # Never reconstruct erased content, even if an old document remains.
        view.update(instruction="", intent=None, app_proposed_context=None)
        if row["status"] == "invalidated":
            return view
        try:
            scope = {"request_id":row["id"], "project_id":row["project_id"],
                     "base_artifact_id":row["artifact_id"], "base_sha256":row["artifact_sha256"],
                     "observed_project_revision":row["project_revision"]}
            if not row["interaction_id"]:
                if row["action_id"] is not None or json.loads(row["value_json"]) is not None:
                    raise ValueError("Direct input binding differs")
                text(row["instruction"], 3100)  # Validate without trimming intent.
                literal = row["instruction"]
                view.update(instruction=literal, intent={"schema_version":1, "source":"caller_supplied_direct_text",
                            "human_confirmation_verified":False, "scope":scope, "text":literal})
                return view
            item = self._get("brain_workspace_interactions", "interaction", row["interaction_id"])
            doc = json.loads(item["document_json"])
            value = json.loads(row["value_json"])
            action, selection = resolve_selection(doc, row["action_id"], value)
            if (item["project_id"], item["artifact_id"], item["artifact_sha256"], item["project_revision"]) != (row["project_id"], row["artifact_id"], row["artifact_sha256"], row["project_revision"]) or (doc["project_id"], doc["base_artifact_id"], doc["base_sha256"], doc["observed_project_revision"]) != (row["project_id"], row["artifact_id"], row["artifact_sha256"], row["project_revision"]):
                raise ValueError("Stored selection scope differs")
            if action["kind"] != row["kind"] or digest(doc) != item["payload_sha256"]:
                raise ValueError("Stored selection identity differs")
            scope.update(interaction_id=row["interaction_id"], action_id=row["action_id"], document_sha256=digest(doc))
            visual = selection.get("visual")
            if visual:
                # An option's visual is evidence, never a replacement editing base.
                visual_ids = [visual["artifact_id"]] if visual["kind"] == "artifact" else visual.pop("artifact_ids")
                visual["artifacts"] = [{"artifact_id":ident, "sha256":self._workspace_artifact(row["project_id"], ident)[1]["sha256"]} for ident in visual_ids]
            view.update(instruction=selection_summary(selection),
                        intent={"schema_version":1, "source":"app_reported_selection", "human_confirmation_verified":False,
                                "display_text_source":"model_authored", "literal_input_source":"app_reported_user_input",
                                "scope":scope, "selection":selection},
                        app_proposed_context={"source":"model_authored_action", "authority":"not_user_approval",
                                              "constraint":"Implementation context only; must not expand or contradict the visible selection or literal input. Normal host permissions still apply.",
                                              "scope":dict(scope), "instruction":action["instruction"]})
            return view
        except (BrainStoreError, ValidationError, ValueError, TypeError, KeyError, UnicodeError, OverflowError):
            # Rows reaching this presentation helper remain readable.
            # Claiming cannot guess missing answers from hidden instructions
            # or transition to uncertain first.
            message = "Stored selection cannot be recovered safely. Refresh the workspace and make a fresh selection or provide a direct instruction. No new handoff can be made from this record."
            if require_intent:
                raise error("intent_unavailable", message) from None
            view["intent_error"] = {"code":"intent_unavailable", "message":message}
            return view

    def create_revision_request(self, project_id, base_artifact_id, base_sha256, observed_project_revision,
                                request_key, instruction=None, interaction_id=None, action_id=None, value=None, draft_version=None):
        from .store import _identifier
        request_key = _identifier(request_key,"request_key")
        if len(request_key) > 128: raise error("validation_error", "Request key exceeds its budget")
        if bool(instruction) == bool(interaction_id) or bool(interaction_id) != bool(action_id):
            raise error("validation_error", "Choose a direct instruction or one stored action")
        if draft_version is not None and interaction_id:
            raise error("validation_error", "Draft submission applies only to direct composer text")
        raw_instruction = instruction
        kind = "revision"
        with self._write():
            if draft_version is not None:
                self._draft_access()
            project, _ = self._workspace_artifact(project_id, base_artifact_id, base_sha256)
            if interaction_id:
                item = self._get("brain_workspace_interactions","interaction",interaction_id)
                if item["project_id"] != project_id or item["artifact_id"] != base_artifact_id or item["artifact_sha256"] != base_sha256 or item["project_revision"] != observed_project_revision:
                    raise error("evidence_mismatch", "Interaction differs from selected design/context")
                doc = json.loads(item["document_json"])
                self._workspace_lineage(project_id,interaction_id=interaction_id)
                from .workspace_intent import resolve_selection
                action, selection = resolve_selection(doc, action_id, value)
                instruction, kind = action["instruction"], action["kind"]
                # Preserve the old persisted instruction and payload identity.
                # Only presentation and handoff use display-derived intent.
                if selection["kind"] == "slider":
                    instruction += "\nSeçilen değer: " + str(value) + " " + selection["unit"]
                elif selection["kind"] == "question": instruction += "\nKullanıcının yanıtı: " + text(value,1000)
            elif value is not None: raise error("validation_error", "Direct instruction has no control value")
            validated_instruction = text(instruction,3100)
            instruction = validated_instruction if interaction_id else raw_instruction
            parts = [project_id,base_artifact_id,base_sha256,observed_project_revision,instruction,interaction_id,action_id,value]
            if draft_version is not None:
                from .revision_drafts import _version
                # Exact untrimmed text is part of this new opt-in contract. Legacy
                # payload identities and request-key retries remain unchanged.
                parts.append({"draft_version": _version(draft_version), "draft_text": raw_instruction})
            payload = digest(parts)
            previous = self._db.execute("SELECT * FROM brain_workspace_requests WHERE tenant_id=? AND (request_key=? OR interaction_id=?)", (self._tenant_id,request_key,interaction_id)).fetchone()
            if previous:
                if previous["payload_sha256"] != payload: raise error("idempotency_conflict", "Request/action was used differently")
                return self._request_view(self._workspace_request(previous["id"],project_id))
            self._check_revision(project, observed_project_revision)
            ident = "revision_" + uuid4().hex
            now = time.time()
            self._db.execute("INSERT INTO brain_workspace_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, ?,?)", (self._tenant_id,ident,project_id,base_artifact_id,base_sha256,project["revision"],instruction,kind,interaction_id,action_id,canonical(value),request_key,payload,"prepared",None,now,now))
            if draft_version is not None:
                self._submit_revision_draft(project_id, base_artifact_id, base_sha256, raw_instruction, draft_version, ident)
            return self._request_view(self._workspace_request(ident))

    def create_production_request(self, project_id, artifact_id, artifact_sha256,
                                  observed_project_revision, request_key, interface_locale="tr"):
        from .production_requests import create_request
        return create_request(self, project_id, artifact_id, artifact_sha256,
                              observed_project_revision, request_key, interface_locale)

    def get_production_request(self, request_id, project_id, artifact_id,
                               artifact_sha256, observed_project_revision=None):
        from .production_requests import read_request
        from .store import _read_snapshot
        @_read_snapshot
        def read(store):
            return read_request(store, request_id, project_id, artifact_id,
                                artifact_sha256, observed_project_revision)
        return read(self)

    def get_revision_request(self, request_id, project_id=None, base_artifact_id=None, base_sha256=None):
        from .store import _read_snapshot
        @_read_snapshot
        def read(store):
            return store._canonical_revision_request(request_id, project_id, base_artifact_id, base_sha256)
        return read(self)

    def _canonical_revision_request(self, request_id, project_id=None, base_artifact_id=None, base_sha256=None):
        """Read one exact canonical request, independent of recent history/context.

        The authenticated store owns tenant scope. This neither claims delivery nor
        authorizes execution; newer project revisions do not erase old requests.
        """
        row = self._workspace_request(request_id, project_id)
        if base_artifact_id is not None and base_artifact_id != row["artifact_id"]:
            raise error("evidence_mismatch", "Request differs from this exact base")
        if base_sha256 is not None and base_sha256 != row["artifact_sha256"]:
            raise error("evidence_mismatch", "Request differs from this original hash")
        view = self._request_view(row, require_intent=True)
        project = self._project(row["project_id"])
        result = None
        if row["result_artifact_id"] is not None:
            result = self._artifact_delivery(row["project_id"], row["result_artifact_id"],
                                             revision_request_id=row["id"])
        return {"kind": "idemind.revision-request", "schema_version": 1,
                "request": view, "current_project_revision": project["revision"],
                "result_delivery": result, "authorizes_execution": False,
                "existing_user_authority": "unchanged_host_must_apply"}

    def begin_revision_handoff(self, request_id, retry_failed=False):
        with self._write():
            row = self._workspace_request(request_id)
            if not (row["status"]=="prepared" or (retry_failed is True and row["status"]=="failed")):
                return {"claimed":False,"request":self._request_view(row)}
            view = self._request_view(row, require_intent=True)
            project = self._project(row["project_id"])
            self._check_revision(project,row["project_revision"])
            stamp=max(time.time(),row["updated_at"]+0.000001)
            self._db.execute("UPDATE brain_workspace_requests SET status='uncertain',updated_at=? WHERE tenant_id=? AND id=?", (stamp,self._tenant_id,request_id))
            from .workspace_intent import handoff_text
            view["status"] = "uncertain"
            return {"claimed":True,"attempt_id":digest([request_id,stamp]),"request":view,
                    "intent":view["intent"],"app_proposed_context":view["app_proposed_context"],
                    "message":{"role":"user","content":[{"type":"text","text":handoff_text(view)}]}}


    def record_revision_handoff(self, request_id, outcome, attempt_id):
        if outcome not in {"transferred","failed","uncertain"}: raise error("validation_error", "Unknown handoff outcome")
        with self._write():
            row = self._workspace_request(request_id)
            if row["status"]=="artifact_registered":return self._request_view(row)
            if attempt_id!=digest([request_id,row["updated_at"]]):raise error("handoff_conflict","Delivery attempt differs from the current claim")
            if row["status"] not in {"uncertain",outcome,"artifact_registered"}: raise error("handoff_conflict", "A claimed handoff is required")
            if row["status"] != "artifact_registered":
                self._db.execute("UPDATE brain_workspace_requests SET status=? WHERE tenant_id=? AND id=?", (outcome,self._tenant_id,request_id))
            return self._request_view(self._workspace_request(request_id))

    def _link_revision_result(self, request_id, artifact):
        row = self._workspace_request(request_id, artifact["project_id"])
        if row["kind"] != "revision" or row["result_artifact_id"] not in (None,artifact["id"]) or artifact["id"] == row["artifact_id"]:
            raise error("revision_result_conflict", "Result must be a new version of one revision request")
        if artifact["project_revision"] <= row["project_revision"]: raise error("revision_result_conflict", "Result predates its request")
        self._db.execute("UPDATE brain_workspace_requests SET result_artifact_id=?,status='artifact_registered',updated_at=? WHERE tenant_id=? AND id=?", (artifact["id"],time.time(),self._tenant_id,request_id))

    def verify_preview_target(self, project_id, artifact_id):
        project, artifact = self._workspace_artifact(project_id,artifact_id)
        from .artwork_source import require_artwork_source
        require_artwork_source(self, artifact)
        return {"project_id":project_id,"observed_project_revision":project["revision"],"artifact":self._artifact_dict(artifact)}

    def _artifact_delivery(self, project_id, artifact_id, sha256=None, revision_request_id=None, *, include_document_review=False):
        """Derive one bounded public checkpoint in the caller's store snapshot.

        Only registered artifacts qualify. No host lookup, presentation observation,
        transport token, authorization or new persistent delivery state is inferred.
        """
        from .artwork import checked_thread_artwork
        from .host_files import MAX_HOST_PREVIEW_BYTES, checked_host_file_id
        project, artifact = self._workspace_artifact(project_id, artifact_id, sha256)
        received = self._received_file_semantics(artifact)
        from .artwork_source import source_review_for_artifact, source_assurance, artwork_presentation_allowed
        assurance = source_assurance(source_review_for_artifact(self, artifact))
        source_allowed = artwork_presentation_allowed(self, artifact)
        producer = self._db.execute(
            "SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND project_id=? AND result_artifact_id=?",
            (self._tenant_id, project_id, artifact_id)).fetchone()
        request = self._workspace_request(producer["id"], project_id) if producer else None
        if request is not None:
            if request["kind"] != "revision":
                raise error("validation_error", "Result delivery requires a revision request")
            if artifact_id == request["artifact_id"] or artifact["project_revision"] <= request["project_revision"]:
                raise error("revision_result_conflict", "Registered result differs from its canonical request")
        if revision_request_id is not None and (request is None or request["id"] != revision_request_id):
            raise error("evidence_mismatch", "Artifact is not the result of this exact request")
        preview = self._db.execute(
            "SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? AND artifact_id=? AND artifact_sha256=?",
            (self._tenant_id, project_id, artifact_id, artifact["sha256"])).fetchone()
        rendition = self._native_rendition_for_preview(artifact, preview)
        from .raster_evidence import read_raster_evidence
        raster_dimensions = read_raster_evidence(self, artifact,
            rendition_sha256=rendition["rendition_sha256"] if rendition else None)
        preview_state, original_state = "unavailable", "unavailable"
        if preview and source_allowed:
            preview_state = "expired"
            if effective_expiry(self._db, preview) > time.time():
                bundle = self._preview_bundle(project, [artifact], {artifact_id: {
                    "sha256": preview["preview_sha256"], "data_url": preview["data_url"], "derived": True}}, artifact_id)
                checked_thread_artwork(self, project_id, bundle, max_thread_bytes=2*1024*1024,
                                       max_preview_bytes=MAX_HOST_PREVIEW_BYTES)
                preview_state = "hash_verified"
                if preview["original_file_id"] is not None:
                    from .host_files import HostFileError
                    try:
                        checked_host_file_id(preview["original_file_id"])
                        original_state = "reference_retained_access_unverified"
                    except HostFileError:
                        pass  # Keep verified pixels usable; do not expose a rejected legacy token.
        retained_original = self._retained_original(project_id, artifact_id, artifact["sha256"])
        original_state = "reference_retained_access_unverified" if retained_original else "unavailable"
        if not source_allowed:
            preview_state, original_state = "unavailable", "unavailable"
        archived_preview = self._archived_preview(artifact) if source_allowed else None
        display = self._saved_display_preview(artifact) if source_allowed else None
        display_only = archived_preview is None and display is not None
        if display_only: archived_preview = display["preview"]
        archived_original = self._archived_file(artifact) if source_allowed else None
        archived_rendition = self._archived_file(artifact, "rendition") if source_allowed else None
        if archived_preview:
            preview_state = "hash_verified"
            # Geometry and binding must describe the displayed durable pixels,
            # rather than an older cache rendition of the same native original.
            rendition = ({"rendition_sha256":archived_rendition["content_sha256"]} if not display_only and archived_rendition and
                (archived_original is None or archived_original["preview_json"] is None) else None)
            raster_dimensions = None if display_only and self._received_file_semantics(artifact) is None else read_raster_evidence(self, artifact,
                rendition_sha256=rendition["rendition_sha256"] if rendition else None)
        verified = preview_state == "hash_verified"
        counts = self._db.execute(
            "SELECT COUNT(*),COUNT(CASE WHEN project_revision<=? THEN 1 END) FROM brain_artifacts WHERE tenant_id=? AND project_id=?",
            (artifact["project_revision"], self._tenant_id, project_id)).fetchone()
        provenance = self._provenance_decision("artifact",artifact_id)
        display_coverage = self._display_coverage(self._display_manifests(artifact)) if source_allowed else None
        document_review = None
        if include_document_review:
            from .document_review import read
            document_review = read(self, project, artifact, proof_allowed=bool(source_allowed and provenance["task_use_eligible"]),
                                   preview_coverage=display_coverage, original_mime=archived_original["mime_type"] if archived_original else None)
        return {
            "kind": "idemind.artifact-delivery", "schema_version": 1,
            "scope": {"project_id": project_id, "brand_id": project["brand_id"],
                "artifact_id": artifact_id, "artifact_sha256": artifact["sha256"],
                "artifact_project_revision": artifact["project_revision"],
                "current_project_revision": project["revision"],
                "revision_request_id": request["id"] if request else None,
                "parent_artifact_id": request["artifact_id"] if request else (self._artifact_declared_base(artifact) or {}).get("artifact_id"),
                "request_project_revision": request["project_revision"] if request else None},
            "provenance": provenance,
            **({"document_readiness":document_review} if document_review is not None else {}),
            "provenance_mode": "qa_history_only" if self._qa_read else "ordinary_or_explicit_history",
            "origin_assurance": "unknown",
            "registration": "registered",
            "source_assurance": assurance,
            "raster_dimensions": raster_dimensions,
            **(received or {}),
            "counts": {"project_artifacts": counts[0], "artifact_version": counts[1]},
            "durable_original": self._archive_receipt(archived_original) if archived_original else {"state": "missing"},
            "durable_rendition": self._archive_receipt(archived_rendition) if archived_rendition else {"state": "missing"},
            "durable_display_preview": display["receipt"] if display else {"state":"missing"},
            "display_preview_coverage": display_coverage,
            "preview": {"state": preview_state, "sha256": archived_preview["sha256"] if archived_preview else preview["preview_sha256"] if verified else None,
                "expires_at": None if archived_preview else effective_expiry(self._db, preview) if preview and source_allowed else None,
                "cache_expires_at": preview["expires_at"] if preview else None,
                "retention": "until_account_deletion" if archived_preview else "while_selected" if preview and effective_expiry(self._db, preview) != preview["expires_at"] else "cache_ttl",
                "original_bytes_verified_at_ingest": False if display_only else True if archived_original and received is None else False if rendition else True if verified and received is None else None,
                "source_bytes_measured": True if display_only else True if verified and (received is not None or rendition or archived_original or archived_rendition) else None,
                **({"preview_binding":"caller_declared_display_preview","original_stored":False,"editable_source":False,
                    "display_dimensions":{"width":display["receipt"]["width"],"height":display["receipt"]["height"],"basis":"stored_display_pixels"}} if display_only else {}),
                **({"preview_binding": "caller_declared_native_rendition", "rendition_sha256": rendition["rendition_sha256"],
                    "native_source_access": "archived" if archived_original else "unverified"} if rendition else {})},
            "original_reference": {"state": "unavailable" if received else original_state, "host_access": "unknown", "editor_access": "unknown", **({"external_mapping": "unproven", "reference_resolves_to_file": False} if received else {})},
            "host_presentation": "unknown", "rendered_verified": False,
            "visual_fidelity": "unknown", "user_approval": "unknown",
            "next_action": {"tool": "show_design_workspace" if verified else "get_artifact",
                "arguments": {"project_id": project_id, "selected_artifact_id": artifact_id} if verified
                    else {"artifact_id": artifact_id},
                "purpose": "retain_reference_and_recover_exact_artwork" if not source_allowed else "present_saved_display_preview_of_declared_version" if verified and display_only else "present_saved_rendition_of_declared_native_version" if verified and rendition else "present_exact_verified_artifact" if verified else "separately_obtain_actual_authorized_source_file" if received else "recover_exact_original_and_check_supported_presentation_format",
                "required_inputs": ["Retain this reference; separately recover and inspect the actual artwork against the exact selected attachment before registering its own identity. Do not ingest or relabel this screenshot as the original."] if not source_allowed else ["Each new visual reply needs a current reply card. With a fresh expanded active_workspace in this conversation, pass its exact expected source binding and this target's project/artifact/hash/current revision to update_workspace_view: the same panel refreshes and the reply receives a compact receipt. Without an expanded panel, use show_design_workspace for a lightweight compact card in this reply, even if an older inline card exists. Only an explicit Open action, either the panel button or the user's typed request via show_design_workspace(open_panel=true), loads previews, history and drafts; do not call get_design_workspace solely to populate an unopened card. render_design_workspace is the legacy catalog fallback. Preserve a verified matching-request active_continuation while its own result refreshes. Pending is not observed display; navigation, draft and pending conflicts do not justify replacing a healthy expanded panel. A distinct authorized job may open its own initial panel; independently authorize cross-job navigation when reusing the current surface. Never guess an instance or use another conversation's context."] if verified else ["Recover the actual authorized PNG/JPEG display image for this exact selected version/page from a separately supported route; only when display-preview capture capability is available use ingest_artifact_display_preview with its registered original hash, current revision, stable key and known page index/count. The binding is caller-declared and does not verify or store original/native bytes. This server-assigned identity does not resolve to an original/editor file. If preview-only capture is unavailable, preserve this exact target and report the pending capture; do not fall back to heavy original/rendition archival."] if received else ["For preview-only retention, only when capture capability is available use the actual authorized PNG/JPEG display image of this exact selected version/page through ingest_artifact_display_preview with the registered original hash, current revision, stable key and known page index/count. If preview-only capture is unavailable, preserve this exact target and report the pending capture. Do not use original/rendition archival APIs unless storing those bytes is explicitly authorized."],
                "presentation_policy": "new_reply_card_and_reuse_expanded_panel" if verified else "recover_exact_selected_source_before_presentation",
                "artifact_substitution_allowed": False,
                "authorizes_execution": False},
            "authorizes_execution": False, "existing_user_authority": "unchanged_host_must_apply",
        }

    def _save_verified_preview(self, project_id, artifact_id, sha256, observed_revision, preview, *, original_file_id=None, _rendition=None, raster_dimensions=None):
        from .host_files import MAX_HOST_PREVIEW_BYTES, checked_host_file_id
        from .artwork import checked_thread_artwork
        from .artwork_source import require_artwork_source
        _, source_artifact = self._workspace_artifact(project_id, artifact_id, sha256)
        require_artwork_source(self, source_artifact)
        if original_file_id is not None:
            original_file_id = checked_host_file_id(original_file_id)
        with self._write():
            project, artifact = self._workspace_artifact(project_id,artifact_id,sha256)
            received = self._received_file_semantics(artifact)
            if received is not None or _rendition is not None:original_file_id = None
            self._check_revision(project, observed_revision)
            if original_file_id is not None:
                producer = self._db.execute("SELECT id FROM brain_workspace_requests WHERE tenant_id=? AND project_id=? AND result_artifact_id=?", (self._tenant_id,project_id,artifact_id)).fetchone()
                if producer:self._workspace_lineage(project_id,request_id=producer["id"])
            bundle = self._preview_bundle(project, [artifact], {artifact_id:preview}, artifact_id)
            checked_thread_artwork(self,project_id,bundle,max_thread_bytes=2*1024*1024,max_preview_bytes=MAX_HOST_PREVIEW_BYTES,_verified_source_preview=True)
            now = _rendition["created_at"] if _rendition is not None else time.time()
            expires_at = _rendition["expires_at"] if _rendition is not None else now+PREVIEW_TTL_SECONDS
            # Native renditions have their own bounded retention contract. A
            # later ordinary/received image must not silently evict those live
            # pixels via the ordinary seven-day cache's rolling window. Verify
            # exact current evidence before choosing only ordinary victims;
            # capacity or corrupt evidence fails inside this same transaction.
            live_rows = self._db.execute(
                "SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND project_id=? "
                "AND artifact_id<>? AND " + live_condition() + " ORDER BY created_at DESC,artifact_id DESC LIMIT ?",
                (self._tenant_id, project_id, artifact_id, now, PREVIEW_LIMIT + 1)).fetchall()
            if len(live_rows) > PREVIEW_LIMIT:
                raise error("resource_limit", "Saved preview capacity is inconsistent; existing previews remain intact")
            protected, ordinary = [], []
            for row in live_rows:
                _, owner = self._workspace_artifact(project_id, row["artifact_id"], row["artifact_sha256"])
                target = protected if (self._native_rendition_for_preview(owner, row) is not None or
                    effective_expiry(self._db, row) != row["expires_at"]) else ordinary
                target.append(row["artifact_id"])
            if len(protected) >= PREVIEW_LIMIT:
                raise error("resource_limit", "Saved preview capacity reached; existing native previews remain intact")
            retained_ids = [artifact_id, *protected, *ordinary[:PREVIEW_LIMIT - 1 - len(protected)]]
            from .selected_previews import TENANT_LIMIT
            tenant_count = self._db.execute("SELECT COUNT(*) FROM brain_workspace_previews WHERE tenant_id=? AND " + live_condition(),
                (self._tenant_id, now)).fetchone()[0]
            replacing = self._db.execute("SELECT 1 FROM brain_workspace_previews WHERE tenant_id=? AND artifact_id=? AND " + live_condition(),
                (self._tenant_id, artifact_id, now)).fetchone()
            victims = sum(row["artifact_id"] not in retained_ids for row in live_rows)
            if tenant_count - victims + (0 if replacing else 1) > TENANT_LIMIT:
                raise error("resource_limit", "Saved preview account capacity reached; selected previews remain intact")
            if _rendition is None:
                from .native_renditions import EVENT, ORIGINAL_EVENT
                if self._db.execute("SELECT 1 FROM brain_events WHERE tenant_id=? AND entity_type='artifact' AND entity_id=? AND event_type=? LIMIT 1",
                                    (self._tenant_id,artifact_id,EVENT)).fetchone():
                    self._event("artifact",artifact_id,1,ORIGINAL_EVENT,
                        {"artifact_sha256":sha256,"preview_sha256":preview["sha256"],
                         "created_at":now,"expires_at":expires_at},project_id)
            if original_file_id is not None:
                existing_ref=self._db.execute("SELECT 1 FROM brain_workspace_original_refs WHERE tenant_id=? AND artifact_id=?",(self._tenant_id,artifact_id)).fetchone()
                if not existing_ref and self._db.execute("SELECT COUNT(*) FROM brain_workspace_original_refs WHERE tenant_id=?",(self._tenant_id,)).fetchone()[0]>=ORIGINAL_REFERENCE_LIMIT:
                    raise error("resource_limit", "Original-reference capacity reached; existing references remain intact")
                self._db.execute("INSERT INTO brain_workspace_original_refs VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id,artifact_id) DO UPDATE SET artifact_sha256=excluded.artifact_sha256,original_file_id=excluded.original_file_id,retained_at=excluded.retained_at",(self._tenant_id,project_id,artifact_id,sha256,original_file_id,now))
            self._db.execute("INSERT INTO brain_workspace_previews(tenant_id,project_id,artifact_id,artifact_sha256,preview_sha256,data_url,expires_at,created_at,original_file_id) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,artifact_id) DO UPDATE SET artifact_sha256=excluded.artifact_sha256,preview_sha256=excluded.preview_sha256,data_url=excluded.data_url,expires_at=excluded.expires_at,created_at=excluded.created_at,original_file_id=excluded.original_file_id", (self._tenant_id,project_id,artifact_id,sha256,preview["sha256"],preview["data_url"],expires_at,now,original_file_id))
            placeholders = ",".join("?" for _ in retained_ids)
            self._db.execute(
                "DELETE FROM brain_workspace_previews WHERE tenant_id=? AND "
                f"project_id=? AND artifact_id NOT IN ({placeholders})",
                (self._tenant_id, project_id, *retained_ids))
            retain_selected_preview(self, project_id, artifact_id)
            from .preview_retention import purge_connection
            purge_connection(self._db, now=now, tenant_id=self._tenant_id)
            if raster_dimensions is not None:
                from .raster_evidence import validate_measurement, save_raster_evidence
                try:
                    validate_measurement(raster_dimensions, _rendition["rendition_sha256"] if _rendition else sha256)
                except (ValueError, KeyError, TypeError):
                    raise error("validation_error", "Invalid measured raster evidence") from None
                save_raster_evidence(self, artifact, raster_dimensions,
                    subject="native_rendition" if _rendition else "original")
            return {"artifact_id":artifact_id,"original_bytes_verified":False if _rendition else True if received is None else None, **(received or {}), "preview_sha256":preview["sha256"],"expires_at":expires_at,"rendered_verified":False,
                    "original_file_context_state":"reference_retained" if original_file_id is not None else "unavailable",
                    "delivery":self._artifact_delivery(project_id,artifact_id,sha256)}

    def _preview_bundle(self, project, artifacts, previews, selected):
        versions = []
        for artifact in artifacts:
            stored_preview = self._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND artifact_id=? AND artifact_sha256=? AND preview_sha256=?",
                                              (self._tenant_id, artifact["id"], artifact["sha256"], previews[artifact["id"]]["sha256"])).fetchone()
            self._native_rendition_for_preview(artifact, stored_preview)
            ordinal = self._db.execute("SELECT COUNT(*) FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND project_revision<=?", (self._tenant_id,project["id"],artifact["project_revision"])).fetchone()[0]
            version = {"artifact_id":artifact["id"],"sha256":artifact["sha256"],"name":artifact["name"],"uri":artifact["uri"],"version":ordinal,"preview":previews[artifact["id"]]}
            received = self._received_file_semantics(artifact)
            if received is not None:version.update(received)
            metadata = self._artifact_design_version(artifact)
            if metadata is not None:
                version["design_version"] = metadata
            versions.append(version)
        return {"kind":"idemind.design-panel","schema_version":1,"project_id":project["id"],"brand_id":project["brand_id"],"title":self._provenance_project_title(project) or "Design project","observed_project_revision":project["revision"],"selected_artifact_id":selected,"versions":versions}

    def _workspace_bundle(self, project_id, selected_artifact_id, *, document=None):
        from .artwork import checked_thread_artwork
        from .host_files import MAX_HOST_PREVIEW_BYTES, MAX_HOST_BUNDLE_BYTES
        project, selected = self._workspace_artifact(project_id,selected_artifact_id)
        from .artwork_source import artwork_presentation_allowed
        if not artwork_presentation_allowed(self, selected):
            return None
        rows = self._db.execute("SELECT a.*,p.data_url,p.preview_sha256 FROM brain_artifacts a JOIN brain_workspace_previews p ON p.tenant_id=a.tenant_id AND p.artifact_id=a.id AND p.artifact_sha256=a.sha256 WHERE a.tenant_id=? AND a.project_id=? AND " + live_condition("p") + " AND brain_provenance_task_eligible('artifact',a.id) ORDER BY a.project_revision DESC,a.id DESC LIMIT ?", (self._tenant_id,project_id,time.time(),PREVIEW_LIMIT)).fetchall()
        # The selected immutable original is independent of the rolling cache.
        # Read at most eight archived versions, with the exact selection first.
        archived = self._archived_preview_owners(project_id, selected_artifact_id, PREVIEW_LIMIT)
        display_owners = self._display_preview_owners(project_id, selected_artifact_id, PREVIEW_LIMIT)
        archived = list({row["id"]:row for row in [*display_owners,*archived]}.values())
        durable_rows = []
        for artifact in archived:
            saved = self._archived_preview(artifact)
            if saved is None:
                display = self._saved_display_preview(artifact)
                saved = display["preview"] if display else None
            if saved:
                durable_rows.append({**dict(artifact), "data_url": saved["data_url"], "preview_sha256": saved["sha256"]})
        durable_ids = {row["id"] for row in durable_rows}
        rows = durable_rows + [row for row in rows if row["id"] not in durable_ids]
        if not rows: return None
        parent=self._db.execute("SELECT artifact_id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?",(self._tenant_id,selected["id"])).fetchone()
        if document is None:
            interaction=self._db.execute("SELECT document_json FROM brain_workspace_interactions WHERE tenant_id=? AND project_id=? AND artifact_id=? AND project_revision=? AND brain_provenance_task_eligible('workspace_interaction',id) ORDER BY created_at DESC,id DESC LIMIT 1",(self._tenant_id,project_id,selected_artifact_id,project["revision"])).fetchone()
            document=json.loads(interaction["document_json"]) if interaction else {}
        visual_ids=visual_artifact_ids(document)
        ordered=sorted(rows,key=lambda r:0 if r["id"]==selected["id"] else 1 if r["id"] in visual_ids else 2 if parent and r["id"]==parent["artifact_id"] else 3)
        included,previews=[],{}
        for row in ordered[:PREVIEW_LIMIT]:
            if not artwork_presentation_allowed(self, row):
                continue
            preview={"sha256":row["preview_sha256"],"data_url":row["data_url"],"derived":True}
            candidate=self._preview_bundle(project,included+[row],{**previews,row["id"]:preview},selected["id"])
            if len(json.dumps(candidate,ensure_ascii=False).encode())>MAX_HOST_BUNDLE_BYTES:continue
            included.append(row);previews[row["id"]]=preview
        bundle = self._preview_bundle(project,included,previews,selected["id"])
        return checked_thread_artwork(self,project_id,bundle,max_thread_bytes=MAX_HOST_BUNDLE_BYTES,max_preview_bytes=MAX_HOST_PREVIEW_BYTES,allow_unpreviewed_selection=True)

    def _workspace_original_files(self, project_id, selected_artifact_id, bundle):
        """Private, bounded durable identity; host/editor access stays unverified."""
        from .store import BrainStoreError
        project=self._project(project_id)
        result={"schema_version":2,"project_id":project_id,"brand_id":project["brand_id"],
                "observed_project_revision":project["revision"],"selected_artifact_id":selected_artifact_id,"files":[]}
        ids=[]
        if selected_artifact_id:
            self._workspace_artifact(project_id,selected_artifact_id);ids.append(selected_artifact_id)
        if bundle:
            if any(bundle.get(key)!=result[key] for key in ("project_id","brand_id","observed_project_revision","selected_artifact_id")):return result
            ids.extend(version["artifact_id"] for version in bundle["versions"])
        for ident in list(dict.fromkeys(ids))[:PREVIEW_LIMIT]:
            _,artifact=self._workspace_artifact(project_id,ident)
            from .artwork_source import artwork_presentation_allowed
            if not artwork_presentation_allowed(self, artifact):
                continue
            try:row=self._retained_original(project_id,ident,artifact["sha256"])
            except BrainStoreError:continue
            if row is not None:
                result["files"].append({"artifact_id":ident,"artifact_sha256":artifact["sha256"],
                    "file_id":row["original_file_id"],"expires_at":None,"provenance":"host-file-param",
                    "retained_at":row["retained_at"],"access_state":"unverified"})
        return result

    def _validate_workspace_read_roots(self, project_id, selected_artifact_id):
        """Validate only roots eligible for this bounded response, before materializing it.

        At most one interaction plus 20 requests, 20 response-request IDs and
        eight retained original-file producers. IDs are deduplicated; each root
        retains the existing 256-node ancestry budget. Checked node adjacency is
        reused only during this read snapshot; invalid roots still use full closure.
        """
        self._project(project_id)
        if selected_artifact_id is None:
            selected_artifact_id = self._default_workspace_artifact(project_id)
        if selected_artifact_id:
            self._workspace_artifact(project_id,selected_artifact_id)
        interaction = self._db.execute("SELECT i.id,i.document_json FROM brain_workspace_interactions i JOIN brain_projects p ON p.tenant_id=i.tenant_id AND p.id=i.project_id AND p.revision=i.project_revision WHERE i.tenant_id=? AND i.project_id=? AND i.artifact_id=? AND brain_provenance_task_eligible('workspace_interaction',i.id) ORDER BY i.created_at DESC,i.id DESC LIMIT 1", (self._tenant_id,project_id,selected_artifact_id)).fetchone()
        request_roots = {row["id"] for row in self._db.execute("SELECT id,status,instruction,value_json FROM brain_workspace_requests WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('revision_request',id) ORDER BY created_at DESC,id DESC LIMIT 20", (self._tenant_id,project_id))
                         if row["status"] != "invalidated" or row["instruction"] != "" or row["value_json"] != "null"}
        # A visible response may belong to an older request outside the request window.
        response_window = self._db.execute("SELECT id,request_id FROM brain_workspace_responses WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('workspace_response',id) ORDER BY created_at DESC,id DESC LIMIT 20", (self._tenant_id,project_id)).fetchall()
        request_roots.update(row["request_id"] for row in response_window)
        # Match the candidate preview window; old retained artifacts remain covered.
        request_roots.update(row["id"] for row in self._db.execute("SELECT r.id FROM (SELECT a.id,p.original_file_id FROM brain_artifacts a JOIN brain_workspace_previews p ON p.tenant_id=a.tenant_id AND p.artifact_id=a.id AND p.artifact_sha256=a.sha256 WHERE a.tenant_id=? AND a.project_id=? AND " + live_condition("p") + " AND brain_provenance_task_eligible('artifact',a.id) ORDER BY a.project_revision DESC,a.id DESC LIMIT ?) kept JOIN brain_workspace_requests r ON r.tenant_id=? AND r.result_artifact_id=kept.id WHERE kept.original_file_id IS NOT NULL", (self._tenant_id,project_id,time.time(),PREVIEW_LIMIT,self._tenant_id)))
        invalid_interactions, invalid_requests = set(), set()
        scope_interactions, scope_requests = set(), set()
        validation_nodes={} if self._db.in_transaction else None
        from .store import BrainStoreError
        if interaction and json.loads(interaction["document_json"])["nodes"]:
            try:self._workspace_lineage(project_id,interaction_id=interaction["id"],_validation_nodes=validation_nodes)
            except BrainStoreError as exc:
                if exc.code == "lineage_budget_exceeded":raise
                if exc.code == "scope_review_required":scope_interactions.add(interaction["id"])
                else:invalid_interactions.add(interaction["id"])
        for ident in request_roots:
            try:self._workspace_lineage(project_id,request_id=ident,_validation_nodes=validation_nodes)
            except BrainStoreError as exc:
                if exc.code == "lineage_budget_exceeded":raise
                if exc.code == "scope_review_required":scope_requests.add(ident)
                else:invalid_requests.add(ident)
        # Drop all cached reads before any invalidation write or materialization.
        validation_nodes=None
        if invalid_interactions or invalid_requests:
            self._invalidate_workspace_interactions(invalid_interactions,request_seeds=invalid_requests)
        # Closure deletes responses. Keep window identities so re-reading fresh data
        # cannot promote an older, unvalidated response into the vacated slots.
        return (tuple(row["id"] for row in response_window if row["request_id"] not in scope_requests),
                {"interactions": sorted(scope_interactions), "requests": sorted(scope_requests)})

    def get_workspace_card(self, project_id, selected_artifact_id=None, presentation_id=None):
        """Scope-only opening receipt; no history, preview, archive or draft reads.

        A presentation locator is checked here, not hydrated or declared ready.
        Full output/lineage/preview validation remains mandatory on explicit open.
        """
        from .store import _identifier
        from .creative_workspace import PRESENTATION_OPERATION, checked_id
        project_id = _identifier(project_id, "project_id")
        with self._write():
            project = self._project(project_id)
            self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            if selected_artifact_id is not None:
                selected_artifact_id = _identifier(selected_artifact_id, "selected_artifact_id")
            if presentation_id is not None:
                checked_id(presentation_id)
                record = self._control_record(PRESENTATION_OPERATION, presentation_id)
                if (record.get("kind") != "creative_workspace_presentation"
                        or record.get("schema_version") != 1 or record.get("id") != presentation_id
                        or record.get("project_id") != project_id
                        or record.get("creation_domain") not in self._presentation_domains()):
                    raise error("not_found", "Workspace presentation is unavailable in this scope")
                if selected_artifact_id is None:
                    selected_artifact_id = self._presentation_viewed_artifact(record)
            elif selected_artifact_id is None:
                selected_artifact_id = self._default_workspace_artifact(project_id)
            selected = None
            if selected_artifact_id is not None:
                _, selected = self._workspace_artifact(project_id, selected_artifact_id)
                self._provenance_require("artifact", selected_artifact_id, allow_qa=True, purpose="task")
            return {"view": "design-workspace-compact", "panel_state": "compact",
                    "project_id": project_id, "title": project["title"],
                    "selected_artifact_id": selected_artifact_id,
                    "selected_artifact_sha256": selected["sha256"] if selected else None,
                    "presentation_id": presentation_id,
                    "observed_project_revision": project["revision"],
                    "display_observed": False, "preview_loaded": False}

    def get_design_workspace(self, project_id, selected_artifact_id=None, artifact_offset=0):
        from .store import _page
        _, artifact_offset = _page(20, artifact_offset)
        from .preview_retention import purge_connection
        with self._write():
            purge_connection(self._db,tenant_id=self._tenant_id)
            response_ids, scope_review = self._validate_workspace_read_roots(project_id,selected_artifact_id)
            # Applicability uncertainty hides active controls, never history bytes.
            return self._materialize_design_workspace(project_id,selected_artifact_id,response_ids,artifact_offset,scope_review=scope_review)

    def _materialize_design_workspace(self, project_id, selected_artifact_id, response_ids, artifact_offset=0, *, scope_review=None):
        scope_review = scope_review or {"interactions": [], "requests": []}
        project = self._project(project_id)
        artifacts = self._db.execute("SELECT * FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('artifact',id) ORDER BY project_revision DESC,id DESC LIMIT 20 OFFSET ?", (self._tenant_id,project_id,artifact_offset)).fetchall()
        page_ids = tuple(row["id"] for row in artifacts)
        selected_artifact_id = selected_artifact_id or self._default_workspace_artifact(project_id)
        if selected_artifact_id:
            _, selected = self._workspace_artifact(project_id,selected_artifact_id)
            if not any(a["id"] == selected_artifact_id for a in artifacts): artifacts.append(selected)
        working = self._working_selection(project_id)
        if working and working["status"] == "active":
            _, base = self._workspace_artifact(project_id,working["artifact_id"],working["artifact_sha256"])
            if not any(a["id"] == base["id"] for a in artifacts):artifacts.append(base)
        # Selected, active working and retained pixel owners are mandatory. Keep
        # the existing 29-record ceiling by trimming only nonessential history.
        retained=self._db.execute("SELECT a.* FROM brain_artifacts a JOIN brain_workspace_previews p ON p.tenant_id=a.tenant_id AND p.artifact_id=a.id AND p.artifact_sha256=a.sha256 WHERE a.tenant_id=? AND a.project_id=? AND " + live_condition("p") + " AND brain_provenance_task_eligible('artifact',a.id) ORDER BY a.project_revision DESC,a.id DESC LIMIT ?",(self._tenant_id,project_id,time.time(),PREVIEW_LIMIT)).fetchall()
        durable = self._archived_preview_owners(project_id, selected_artifact_id, PREVIEW_LIMIT)
        display_owners = self._display_preview_owners(project_id, selected_artifact_id, PREVIEW_LIMIT)
        durable = list({row["id"]:row for row in [*display_owners,*durable]}.values())
        retained = list({row["id"]: row for row in [*retained, *durable]}.values())
        known={a["id"] for a in artifacts}
        artifacts.extend(a for a in retained if a["id"] not in known)
        required = {a["id"] for a in retained}
        if selected_artifact_id:required.add(selected_artifact_id)
        if working and working["status"] == "active":required.add(working["artifact_id"])
        for index in range(len(artifacts)-1,-1,-1):
            if len(artifacts) <= 20 + 1 + PREVIEW_LIMIT:break
            if artifacts[index]["id"] not in required:del artifacts[index]
        # The cap can remove a primary history row to retain an exact selected,
        # working or preview-owning record. Advance only over the contiguous
        # primary prefix actually returned; otherwise that omitted boundary row
        # would be skipped forever. Mandatory rows beyond the gap may repeat on
        # the next page, but no eligible history row becomes undiscoverable.
        returned_ids = {row["id"] for row in artifacts}
        page_count = next((index for index, ident in enumerate(page_ids)
                           if ident not in returned_ids), len(page_ids))
        results = []
        for artifact in artifacts:
            item = self._artifact_dict(artifact)
            preview = self._db.execute("SELECT * FROM brain_workspace_previews WHERE tenant_id=? AND artifact_id=? AND artifact_sha256=?", (self._tenant_id,artifact["id"],artifact["sha256"])).fetchone()
            item["preview_state"] = "verified" if preview and effective_expiry(self._db, preview) > time.time() else "expired" if preview else "unavailable"
            item["preview_expires_at"] = effective_expiry(self._db, preview) if preview else None
            archived_preview = self._archived_preview(artifact)
            display = self._saved_display_preview(artifact)
            if archived_preview is None and display is not None: archived_preview = display["preview"]
            item["display_preview_coverage"] = self._display_coverage(self._display_manifests(artifact))
            if archived_preview is not None:
                item.update(preview_state="verified", preview_expires_at=None, preview_retention="durable")
            original = self._archived_file(artifact)
            item["archive_state"] = "stored" if original else "missing"
            from .artwork_source import artwork_presentation_allowed
            if not artwork_presentation_allowed(self, artifact):
                item["preview_state"], item["preview_expires_at"] = "unavailable", None
                item["archive_state"] = "reference_only"
            link = self._db.execute("SELECT id,artifact_id FROM brain_workspace_requests WHERE tenant_id=? AND result_artifact_id=?", (self._tenant_id,artifact["id"])).fetchone()
            item.update(revision_request_id=link["id"] if link else None,
                        parent_artifact_id=link["artifact_id"] if link else item.get("parent_artifact_id"))
            results.append(item)
        interaction = self._db.execute("SELECT * FROM brain_workspace_interactions WHERE tenant_id=? AND project_id=? AND artifact_id=? AND project_revision=? AND brain_provenance_task_eligible('workspace_interaction',id) ORDER BY created_at DESC,id DESC LIMIT 1", (self._tenant_id,project_id,selected_artifact_id,project["revision"])).fetchone()
        if interaction:
            doc = json.loads(interaction["document_json"])
            if not doc["nodes"] or interaction["id"] in scope_review["interactions"]: interaction = None
        requests = [self._request_view(r) for r in self._db.execute("SELECT * FROM brain_workspace_requests WHERE tenant_id=? AND project_id=? AND brain_provenance_task_eligible('revision_request',id) ORDER BY created_at DESC,id DESC LIMIT 20", (self._tenant_id,project_id)) if r["id"] not in scope_review["requests"]]
        responses = []
        if response_ids:
            placeholders = ",".join("?" for _ in response_ids)
            responses = [dict(r) for r in self._db.execute(f"SELECT id,request_id,text,created_at FROM brain_workspace_responses WHERE tenant_id=? AND project_id=? AND id IN ({placeholders}) AND brain_provenance_task_eligible('workspace_response',id) ORDER BY created_at DESC,id DESC", (self._tenant_id,project_id,*response_ids))]
        delivery, delivery_error = None, None
        if selected_artifact_id:
            from .store import BrainStoreError
            try:
                delivery = self._artifact_delivery(project_id, selected_artifact_id)
            except BrainStoreError as exc:
                if exc.code not in {"context_invalidated", "scope_review_required"}: raise
                # Historical navigation remains available after dependency erasure;
                # invalidated lineage cannot supply a usable delivery checkpoint.
                delivery_error = {"code": exc.code}
        total = self._db.execute("SELECT COUNT(*) FROM brain_artifacts WHERE tenant_id=? AND project_id=? AND (brain_provenance_task_eligible('artifact',id) OR id IN (?,?))",
                                 (self._tenant_id,project_id,selected_artifact_id or "",working["artifact_id"] if working and working["status"] == "active" else "")).fetchone()[0]
        history_coverage = {"listed_artifacts":len(results),"total_artifacts":total,"has_more":total>len(results),
                            "preview_version_limit":PREVIEW_LIMIT,"preview_ttl_seconds":PREVIEW_TTL_SECONDS,
                            "selected_preview_retention":"while_selected","preview_account_limit":128,
                            "artifact_offset":artifact_offset,"artifact_page_size":20,"artifact_page_count":page_count,
                            "next_artifact_offset":artifact_offset+page_count if artifact_offset+page_count<total and page_count else None,
                            "previous_artifact_offset":max(0,artifact_offset-20) if artifact_offset else None}
        from .display_preview_policy import display_preview_capture_capability
        review_gallery = self._review_gallery(project_id, selected_artifact_id)
        return {"view":"design-workspace", "scope_review": {"required": bool(scope_review["interactions"] or scope_review["requests"]), "withheld_active_controls": scope_review, "history_preserved": True, "artwork_retrieval_available": True, "policy": "Historical scope uncertainty withholds dependent controls. Review source evidence and prepare a fresh interaction for new use; saved artwork and historical records are unchanged."}, **({"review_gallery":review_gallery} if review_gallery is not None else {}),"capabilities":{"display_preview_capture":display_preview_capture_capability()},"organization":self._project_organization(project_id),"brief_materials":self._workspace_brief_materials(project),"presentation_groups":self.list_creative_presentations(project_id),"history_coverage":history_coverage,"project":{"id":project_id,"brand_id":project["brand_id"],"title":self._provenance_project_title(project) or "Design project","revision":project["revision"]},"selected_artifact_id":selected_artifact_id,"working_selection":working,"artifacts":results,"requests":requests,"responses":responses,"interaction":{"id":interaction["id"],"document":doc} if interaction else None,"rendered_verified":False,"delivery":delivery,"delivery_error":delivery_error}

    def _workspace_brief_materials(self, project):
        """Bounded task-readable inputs in the caller's authoritative snapshot.

        No source retrieval, preference interpretation or brief selection occurs.
        Historical-source inspection is deliberately narrower than get_project.
        """
        from .store import BrainStoreError
        project_id = project["id"]
        selection = self._current_brief(project)
        result = {"schema_version": 1, "project_id": project_id,
                  "brand_id": project["brand_id"], "observed_project_revision": project["revision"],
                  "current_brief": selection, "current_brief_content": None,
                  "initial_brief_content": None, "brief_availability": "unavailable",
                  "historical_sources": [], "read_only": True,
                  "source_semantics_verified": False}
        try:
            project_provenance = self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            result["project_provenance"] = project_provenance
            self._provenance_context_brief(project_id)
            if selection["state"] == "selected":
                content = self._current_brief_content(project)
                choice = self._provenance_brief_selection(project_id)
                content["selection_provenance"] = self._provenance_require("brief_selection", choice, allow_qa=True, purpose="task")
                ref = content["brief_ref"]
                content["provenance"] = (self._provenance_require("project_source", ref["source_id"], allow_qa=True, purpose="task")
                                         if ref["kind"] == "project_source" else project_provenance)
                result.update(current_brief_content=content, brief_availability="selected")
            elif selection["state"] == "unselected":
                value = project["brief"]
                result.update(brief_availability="unselected", initial_brief_content={
                    "brief_ref": {"kind": "project_initial"}, "selected_text": value,
                    "text_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                    "text_start": 0, "text_end": len(value), "full_text_length": len(value),
                    "truncated": False, "offset_unit": "python_unicode_codepoints",
                    "content_role": "historical_initial_input_not_current_selection",
                    "semantic_claim_verified": False, "provenance": project_provenance})
            else:
                result["brief_availability"] = "invalidated"
        except BrainStoreError as exc:
            if exc.code not in {"provenance_excluded", "provenance_unproven", "provenance_ineligible", "context_invalidated", "not_found"}:
                raise
            result["brief_unavailable_reason"] = exc.code
        predicate = "tenant_id=? AND project_id=? AND brand_id=? AND status='active' AND brain_provenance_task_eligible('project_source',id)"
        args = (self._tenant_id, project_id, project["brand_id"])
        # If the project itself is unavailable, do not disclose its source text.
        if "project_provenance" in result:
            rows = self._db.execute("SELECT * FROM brain_project_sources WHERE " + predicate + " ORDER BY project_revision DESC,id DESC LIMIT 20", args).fetchall()
            result["historical_sources"] = [self._source_dict(row, excerpt=True) for row in rows]
            total = self._db.execute("SELECT COUNT(*) FROM brain_project_sources WHERE " + predicate, args).fetchone()[0]
        else:
            total = 0
        result["coverage"] = {"listed_sources": len(result["historical_sources"]), "total_eligible_sources": total,
                              "source_limit": 20, "has_more": total > len(result["historical_sources"]),
                              "scope": "active_task_eligible_project_sources", "order": "project_revision_desc_id_desc"}
        return result

    def _workspace_snapshot_token(self, workspace):
        """Fingerprint fresh scoped state without loading or returning preview pixels.

        Call only after get_design_workspace, in its enclosing write snapshot.
        The token is a conditional-response hint, never an authorization grant.
        Candidate preview metadata may conservatively invalidate a token even
        when the transport budget would omit that version from the full bundle.
        """
        from . import __version__
        project_id = workspace["project"]["id"]
        previews = [dict(row) for row in self._db.execute("SELECT p.project_id,p.artifact_id,p.artifact_sha256,p.preview_sha256,p.expires_at,p.created_at,p.original_file_id FROM brain_artifacts a JOIN brain_workspace_previews p ON p.tenant_id=a.tenant_id AND p.artifact_id=a.id AND p.artifact_sha256=a.sha256 WHERE a.tenant_id=? AND a.project_id=? AND " + live_condition("p") + " AND brain_provenance_task_eligible('artifact',a.id) ORDER BY a.project_revision DESC,a.id DESC LIMIT ?", (self._tenant_id,project_id,time.time(),PREVIEW_LIMIT))]
        return "ws1:" + digest({"version":1,"runtime":__version__,"tenant_id":self._tenant_id,
                                "workspace":workspace,"retained_previews":previews})

    def record_workspace_response(self, request_id, response):
        response = text(response)
        with self._write():
            row = self._workspace_request(request_id)
            previous = self._db.execute("SELECT id FROM brain_workspace_responses WHERE tenant_id=? AND request_id=? AND text=? AND brain_provenance_domain('workspace_response',id)=?", (self._tenant_id,request_id,response,self._provenance_domain())).fetchone()
            if previous:
                return {"id":previous["id"],"request_id":request_id,"text":response,"source":"explicitly_reported_by_host","creative_completion_verified":False}
            ident = "response_" + uuid4().hex
            self._db.execute("INSERT INTO brain_workspace_responses VALUES(?,?,?,?,?,?)", (self._tenant_id,ident,row["project_id"],request_id,response,time.time()))
            return {"id":ident,"request_id":request_id,"text":response,"source":"explicitly_reported_by_host","creative_completion_verified":False}

    def _invalidate_workspace_context(self, kind, ident):
        seeds={row["id"] for row in self._db.execute("SELECT * FROM brain_workspace_interactions WHERE tenant_id=?",(self._tenant_id,)) if any(r["kind"]==kind and r["id"]==ident for r in json.loads(row["document_json"])["context_refs"])}
        self._invalidate_workspace_interactions(seeds)

    def _invalidate_workspace_interactions(self, seeds, *, request_seeds=()):
        items={r["id"]:json.loads(r["document_json"]) for r in self._db.execute("SELECT * FROM brain_workspace_interactions WHERE tenant_id=?",(self._tenant_id,))}
        requests=self._db.execute("SELECT id,interaction_id,status,artifact_id,result_artifact_id FROM brain_workspace_requests WHERE tenant_id=?",(self._tenant_id,)).fetchall()
        asset_requests={r["result_artifact_id"]:r["id"] for r in requests if r["result_artifact_id"]}
        artifact_dependencies={ident:{asset_requests[a] for a in visual_artifact_ids(doc) | {doc["base_artifact_id"]} if a in asset_requests} for ident,doc in items.items()}
        dead_i=set(seeds);dead_r=set(request_seeds) | {r["id"] for r in requests if r["status"]=="invalidated"}
        while True:
            before=(len(dead_i),len(dead_r))
            dead_r.update(r["id"] for r in requests if r["interaction_id"] in dead_i or asset_requests.get(r["artifact_id"]) in dead_r)
            dead_i.update(i for i,doc in items.items() if doc.get("input_request_id") in dead_r or artifact_dependencies[i] & dead_r)
            if before==(len(dead_i),len(dead_r)):break
        for ident in dead_r:
            self._db.execute("UPDATE brain_workspace_requests SET instruction='',value_json='null',status='invalidated' WHERE tenant_id=? AND id=?",(self._tenant_id,ident))
            self._db.execute("DELETE FROM brain_workspace_responses WHERE tenant_id=? AND request_id=?",(self._tenant_id,ident))
            self._db.execute("UPDATE brain_workspace_previews SET original_file_id=NULL WHERE tenant_id=? AND artifact_id IN (SELECT result_artifact_id FROM brain_workspace_requests WHERE tenant_id=? AND id=?)",(self._tenant_id,self._tenant_id,ident))
            self._db.execute("DELETE FROM brain_workspace_original_refs WHERE tenant_id=? AND artifact_id IN (SELECT result_artifact_id FROM brain_workspace_requests WHERE tenant_id=? AND id=?)",(self._tenant_id,self._tenant_id,ident))
            self._db.execute("UPDATE brain_working_selections SET status='invalidated',version=version+1,updated_at=? WHERE tenant_id=? AND status<>'invalidated' AND artifact_id IN (SELECT result_artifact_id FROM brain_workspace_requests WHERE tenant_id=? AND id=?)",(time.time(),self._tenant_id,self._tenant_id,ident))
        for ident in dead_i:
            doc=items[ident];doc.update(nodes=[],actions=[],rationale="Context invalidated",title="Context invalidated")
            self._db.execute("UPDATE brain_workspace_interactions SET document_json=? WHERE tenant_id=? AND id=?",(canonical(doc),self._tenant_id,ident))

    def _refresh_workspace_validity(self):
        from .store import BrainStoreError
        invalid=set()
        validation_nodes={} if self._db.in_transaction else None
        for row in self._db.execute("SELECT id,project_id FROM brain_workspace_interactions WHERE tenant_id=?",(self._tenant_id,)).fetchall():
            try:self._workspace_lineage(row["project_id"],interaction_id=row["id"],_validation_nodes=validation_nodes)
            except BrainStoreError as exc:
                if exc.code == "lineage_budget_exceeded":raise
                # A newly tightened applicability policy is not source erasure.
                # Keep old content and requests intact; fresh use/read reports a
                # scope-review blocker instead of rewriting historical evidence.
                if exc.code == "scope_review_required":continue
                invalid.add(row["id"])
        validation_nodes=None
        if invalid:self._invalidate_workspace_interactions(invalid)
