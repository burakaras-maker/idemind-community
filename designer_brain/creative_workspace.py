# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Scoped workspace entry and output correlation, never a generation service.

Control records use existing tenant-owned idempotency storage. They are not
preferences, authority grants or new provenance entities. Canonical records are
content-minimal and immutable; aliases may only locate an existing record.
"""
from __future__ import annotations
from .selected_previews import live_condition, effective_expiry
import hashlib
import json
import re
import time
from uuid import uuid4

PERSONAL_OPERATION = "workspace_personal_container_v1"
PRESENTATION_OPERATION = "workspace_presentation_v1"
PREPARE_OPERATION = "prepare_creative_workspace"
PAGE_SIZE = 20
MAX_OUTPUTS = 100  # transport-independent capacity; cards are paged, never truncated
MAX_PRESENTATIONS = 4096
KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def checked_id(value):
    from .store import BrainStoreError
    if type(value) is not str or KEY.fullmatch(value) is None:
        raise BrainStoreError("validation_error", "Use a bounded string identifier")
    return value


def fingerprint(value):
    from .store import _json
    return hashlib.sha256(_json(value).encode()).hexdigest()


class CreativeWorkspaceMixin:
    def _control_record(self, operation, key):
        from .store import BrainStoreError
        row = self._db.execute("SELECT payload_hash,response_json FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?", (self._tenant_id, operation, key)).fetchone()
        if row is None:
            raise BrainStoreError("not_found", "Workspace binding is unavailable")
        try:
            record = json.loads(row["response_json"])
            if type(record) is not dict or fingerprint(record) != row["payload_hash"]:
                raise ValueError()
        except (ValueError, TypeError):
            raise BrainStoreError("context_invalidated", "Workspace binding integrity differs") from None
        return record

    def _personal_container_record(self, brand_id):
        if type(brand_id) is not str or not brand_id.startswith("personal_"):
            return None
        record = self._control_record(PERSONAL_OPERATION, brand_id)
        if record.get("kind") != "tenant_personal_workspace" or record.get("container_id") != brand_id:
            from .store import BrainStoreError
            raise BrainStoreError("context_invalidated", "Personal workspace identity differs")
        return record

    def _personal_container(self):
        from .store import BrainStoreError, _now
        domain = self._provenance_domain()
        domain_key = "domain:" + hashlib.sha256(domain.encode()).hexdigest()
        alias = self._db.execute("SELECT response_json FROM brain_idempotency WHERE tenant_id=? AND operation=? AND request_key=?", (self._tenant_id, PERSONAL_OPERATION, domain_key)).fetchone()
        if alias:
            record = self._control_record(PERSONAL_OPERATION, domain_key)
            ident = record.get("container_id")
            canonical = self._personal_container_record(ident)
            if canonical != record or record.get("creation_domain") != domain:
                raise BrainStoreError("context_invalidated", "Personal workspace binding differs")
            self._brand(ident)
            self._provenance_require("brand_identity", ident, allow_qa=True, purpose="task")
            return ident
        # An unaliased canonical record must not be silently replaced.
        existing = self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation=? AND json_extract(response_json,'$.creation_domain')=? LIMIT 1", (self._tenant_id, PERSONAL_OPERATION, domain)).fetchone()
        if existing:
            raise BrainStoreError("context_invalidated", "Personal workspace alias is unavailable")
        ident, now = "personal_" + uuid4().hex, _now()
        record = {"kind": "tenant_personal_workspace", "schema_version": 1, "container_id": ident, "creation_domain": domain}
        # No ordinary brand alias: a manually named brand is never adopted.
        self._db.execute("INSERT INTO brain_brands VALUES(?,?,?,1,?,?)", (self._tenant_id, ident, "Personal work", now, now))
        self._remember(PERSONAL_OPERATION, ident, fingerprint(record), record)
        self._remember(PERSONAL_OPERATION, domain_key, fingerprint(record), record)
        self._provenance_capture("brand_identity", ident)
        self._event("brand", ident, 1, "personal_workspace_created", {"id": ident, "scope_kind": "personal_workspace"})
        return ident

    def _presentation_domains(self):
        domain=self._provenance_domain()
        # Negative-only exclusions remain task-usable; they never become ordinary
        # evidence. QA reads still require the same live, tenant-bound QA context.
        return (domain, "caller_excluded" if domain=="unknown" else domain+":caller_excluded")

    def _presentation_record(self, project_id, presentation_id):
        from .store import BrainStoreError
        checked_id(project_id); checked_id(presentation_id)
        record = self._control_record(PRESENTATION_OPERATION, presentation_id)
        if (record.get("kind") != "creative_workspace_presentation" or record.get("schema_version") != 1
                or record.get("id") != presentation_id or record.get("project_id") != project_id
                or record.get("creation_domain") not in self._presentation_domains()):
            raise BrainStoreError("not_found", "Workspace presentation is unavailable in this scope")
        for name in ("prepare_key_digest","prepare_payload_hash"):
            if type(record.get(name)) is not str or re.fullmatch(r"[0-9a-f]{64}",record[name]) is None:
                raise BrainStoreError("context_invalidated", "Workspace originating request binding differs")
        origin=self._db.execute("SELECT domain FROM brain_provenance_requests WHERE tenant_id=? AND operation=? AND key_digest=?",(self._tenant_id,PREPARE_OPERATION,record["prepare_key_digest"])).fetchone()
        if origin is None or origin["domain"] != record["creation_domain"]:
            raise BrainStoreError("context_invalidated", "Workspace creation-domain receipt is unavailable")
        if type(record.get("round_number")) is not int or not 1 <= record["round_number"] <= MAX_PRESENTATIONS or type(record.get("created_at")) is not str or len(record["created_at"]) > 40:
            raise BrainStoreError("context_invalidated", "Workspace round descriptor differs")
        count = record.get("output_count")
        if type(count) is not int or not 0 <= count <= MAX_OUTPUTS:
            raise BrainStoreError("context_invalidated", "Workspace output binding differs")
        self._project(project_id)
        self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
        selected = record.get("selected_original")
        if selected is not None:
            if (type(selected) is not dict or set(selected) != {"id", "sha256", "project_revision"}
                    or type(selected.get("id")) is not str or KEY.fullmatch(selected["id"]) is None
                    or type(selected.get("sha256")) is not str or re.fullmatch(r"[0-9a-f]{64}",selected["sha256"]) is None
                    or type(selected.get("project_revision")) is not int or selected["project_revision"] < 1):
                raise BrainStoreError("context_invalidated", "Workspace original binding differs")
            _, current = self._workspace_artifact(project_id, selected["id"], selected["sha256"])
            if current["project_revision"] != selected["project_revision"]:
                raise BrainStoreError("context_invalidated", "Workspace selected revision differs")
            self._provenance_require("artifact", current["id"], allow_qa=True, purpose="task")
            self._artifact_delivery(project_id, current["id"], current["sha256"])
        if record.get("revision_request_id"):
            request = self._workspace_request(record["revision_request_id"], project_id)
            if selected is None or request["artifact_id"] != selected["id"] or request["artifact_sha256"] != selected["sha256"]:
                raise BrainStoreError("context_invalidated", "Canonical revision request differs")
        if "existing_output_bindings" in record:
            bindings = record["existing_output_bindings"]
            if type(bindings) is not list or len(bindings) != count or any(type(v) is not dict or set(v) != {"artifact_id", "sha256", "project_revision"} for v in bindings):
                raise BrainStoreError("context_invalidated", "Existing output bindings differ")
            refs = [{"artifact_id": v["artifact_id"], "sha256": v["sha256"]} for v in bindings]
            if self._existing_output_bindings(project_id, refs, record.get("revision_request_id")) != bindings:
                raise BrainStoreError("context_invalidated", "Existing output revisions differ")
        return record

    def _existing_output_bindings(self, project_id, refs, revision_request_id=None):
        """Reauthorize immutable registered outputs without manufacturing captures."""
        from .store import BrainStoreError
        if type(refs) is not list or not 1 <= len(refs) <= MAX_OUTPUTS:
            raise BrainStoreError("validation_error", "Existing outputs must be a bounded nonempty list")
        result, ids, hashes = [], set(), set()
        for ref in refs:
            if (type(ref) is not dict or set(ref) != {"artifact_id", "sha256"}
                    or type(ref.get("artifact_id")) is not str or KEY.fullmatch(ref["artifact_id"]) is None
                    or type(ref.get("sha256")) is not str or re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]) is None):
                raise BrainStoreError("validation_error", "Existing output identity differs")
            if ref["artifact_id"] in ids or ref["sha256"] in hashes:
                raise BrainStoreError("validation_error", "Existing outputs must be distinct")
            ids.add(ref["artifact_id"]); hashes.add(ref["sha256"])
            _, artifact = self._workspace_artifact(project_id, ref["artifact_id"], ref["sha256"])
            self._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
            delivery = self._artifact_delivery(project_id, artifact["id"], artifact["sha256"])
            if revision_request_id is not None and delivery["scope"]["revision_request_id"] != revision_request_id:
                raise BrainStoreError("evidence_mismatch", "Existing output request differs")
            result.append({"artifact_id": artifact["id"], "sha256": artifact["sha256"],
                           "project_revision": artifact["project_revision"]})
        return result

    def _presentation_viewed_artifact(self, record, selected_artifact_id=None):
        if selected_artifact_id is not None:
            self._workspace_artifact(record["project_id"], selected_artifact_id)
            return selected_artifact_id
        working = self._working_selection(record["project_id"])
        if working is not None:
            return working["artifact_id"] if working["status"] == "active" else None
        return (record["selected_original"] or {}).get("id")

    def prepare_creative_workspace(self, request_key=None, project_id=None, title=None, brief=None,
                                   selected_artifact_id=None, output_count=0, revision_request_id=None, presentation_id=None, entry_scope="existing_project", existing_output_refs=None, observed_project_revision=None, *, _personal_replay_only=False):
        from .store import BrainStoreError, _text, _now
        if request_key is not None: checked_id(request_key)
        if type(entry_scope) is not str or entry_scope not in {"existing_project","new_personal"}:
            raise BrainStoreError("validation_error", "Choose an explicit existing-project or new-personal entry scope")
        if (project_id is None) != (entry_scope == "new_personal"):
            raise BrainStoreError("project_identity_required", "An existing or branded job needs its actual project identity; a missing registry record never becomes a personal job")
        for value in (project_id, selected_artifact_id, revision_request_id, presentation_id):
            if value is not None: checked_id(value)
        if type(output_count) is not int or not 0 <= output_count <= MAX_OUTPUTS:
            raise BrainStoreError("validation_error", "output_count must be a bounded nonnegative integer")
        if existing_output_refs is None and observed_project_revision is not None:
            raise BrainStoreError("validation_error", "Observed revision is only valid for existing output groups")
        if existing_output_refs is not None:
            if type(observed_project_revision) is not int or observed_project_revision < 1:
                raise BrainStoreError("validation_error", "Existing output groups need an observed project revision")
            if (entry_scope != "existing_project" or project_id is None or presentation_id is not None
                    or type(existing_output_refs) is not list or len(existing_output_refs) != output_count
                    or not 1 <= output_count <= MAX_OUTPUTS):
                raise BrainStoreError("validation_error", "Existing outputs need an existing project and matching output count")
        if revision_request_id is not None and output_count != 1:
            raise BrainStoreError("validation_error", "A canonical revision request binds exactly one result")
        if presentation_id is not None:
            if project_id is None or title is not None or brief is not None or output_count or revision_request_id is not None or request_key is not None:
                raise BrainStoreError("validation_error", "Explicit resume needs only existing project/presentation and optional viewed artifact")
            with self._write():
                record = self._presentation_record(project_id, presentation_id)
                viewed = self._presentation_viewed_artifact(record, selected_artifact_id)
                if viewed: self._workspace_artifact(project_id, viewed)
                return {**self._presentation_entry(record), "viewed_artifact_id": viewed}
        if project_id is None:
            title = _text(title, "title", 240, trim=True)
            brief = _text(brief, "brief", 32000, multiline=True)
            if selected_artifact_id is not None or revision_request_id is not None:
                raise BrainStoreError("validation_error", "A new personal job cannot claim an existing base")
        elif title is not None or brief is not None:
            raise BrainStoreError("validation_error", "Resume the existing project without replacing its brief")
        if project_id is not None and output_count == 0:
            # Browsing/resume never allocates a new output round. Multiple rounds
            # stay visible for explicit selection; do not choose the newest one.
            groups = self.list_creative_presentations(project_id)
            record = self._presentation_record(project_id, groups["items"][0]["presentation_id"]) if groups["total"] == 1 and groups["items"][0]["state"] == "available" else None
            viewed = self._presentation_viewed_artifact(record, selected_artifact_id) if record else selected_artifact_id or self._default_workspace_artifact(project_id)
            if viewed: self._workspace_artifact(project_id, viewed)
            return {**(self._presentation_entry(record) if record else {"project_id":project_id,"presentation_id":None}), "viewed_artifact_id":viewed}
        if request_key is None:
            raise BrainStoreError("validation_error", "A new job/output round needs a stable request key")
        payload = dict(project_id=project_id, title=title, brief=brief, selected_artifact_id=selected_artifact_id,
                       output_count=output_count, revision_request_id=revision_request_id,entry_scope=entry_scope)
        if existing_output_refs is not None:
            payload["existing_output_refs"] = existing_output_refs
            payload["observed_project_revision"] = observed_project_revision
        with self._write():
            if existing_output_refs is not None and self._project(project_id)["revision"] != observed_project_revision:
                raise BrainStoreError("revision_conflict", "Project revision changed before output grouping")
            cached, payload_hash = self._cached(PREPARE_OPERATION, request_key, payload)
            if cached is not None:
                record = self._presentation_record(cached["project_id"], cached["presentation_id"])
                if cached.get("binding_sha256") != fingerprint(record) or record["prepare_key_digest"] != fingerprint(request_key) or record["prepare_payload_hash"] != payload_hash:
                    raise BrainStoreError("context_invalidated", "Workspace alias binding differs")
                return {**self._presentation_entry(record), "viewed_artifact_id":(record["selected_original"] or {}).get("id")}
            if project_id is None and _personal_replay_only:
                # This is inside the provenance wrapper's transaction. A miss
                # rolls back its request marker as well as any refresh work.
                raise BrainStoreError("first_output_required",
                    "No project was created. Generate the requested image with the host first. "
                    "After it exists, pass that exact PNG/JPEG as source_file with the same request key. "
                    "If generation failed or the file cannot be shared, leave capture pending.")
            if self._db.execute("SELECT COUNT(*) FROM brain_idempotency WHERE tenant_id=? AND operation=?", (self._tenant_id, PRESENTATION_OPERATION)).fetchone()[0] >= MAX_PRESENTATIONS:
                raise BrainStoreError("resource_limit", "Workspace presentation capacity reached; existing jobs remain available")
            if project_id is None:
                container = self._personal_container()
                project = self.start_project(container, title, brief, "personal-job:" + hashlib.sha256(request_key.encode()).hexdigest())
                project_id = project["id"]
            else:
                self._project(project_id)
                self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
            if selected_artifact_id is None:
                selected_artifact_id = self._default_workspace_artifact(project_id)
            selected = None
            if selected_artifact_id is not None:
                _, artifact = self._workspace_artifact(project_id, selected_artifact_id)
                self._provenance_require("artifact", selected_artifact_id, allow_qa=True, purpose="task")
                selected = {key: artifact[key] for key in ("id", "sha256", "project_revision")}
            if revision_request_id is not None:
                request = self._workspace_request(revision_request_id, project_id)
                if selected is None or request["artifact_id"] != selected["id"] or request["artifact_sha256"] != selected["sha256"]:
                    raise BrainStoreError("evidence_mismatch", "Canonical request must match the selected original")
            bindings = (self._existing_output_bindings(project_id, existing_output_refs, revision_request_id)
                        if existing_output_refs is not None else None)
            round_number = self._db.execute("SELECT COUNT(*) FROM brain_idempotency WHERE tenant_id=? AND operation=? AND json_extract(response_json,'$.project_id')=?",(self._tenant_id,PRESENTATION_OPERATION,project_id)).fetchone()[0] + 1
            record = {"kind": "creative_workspace_presentation", "schema_version": 1, "round_number":round_number,"created_at":_now(),
                      "id": "presentation_" + uuid4().hex, "project_id": project_id,
                      "prepare_key_digest":fingerprint(request_key),"prepare_payload_hash":payload_hash,
                      "selected_original": selected, "output_count": output_count,
                      "revision_request_id": revision_request_id, "creation_domain": self._provenance_domain()}
            if bindings is not None:
                record["existing_output_bindings"] = bindings
            self._remember(PRESENTATION_OPERATION, record["id"], fingerprint(record), record)
            self._remember(PREPARE_OPERATION, request_key, payload_hash,
                           {"project_id": project_id, "presentation_id": record["id"], "binding_sha256": fingerprint(record)})
            return {**self._presentation_entry(self._presentation_record(project_id, record["id"])), "viewed_artifact_id":selected_artifact_id}

    def list_creative_presentations(self, project_id, offset=0):
        from .store import BrainStoreError
        checked_id(project_id)
        if type(offset) is not int or offset < 0 or offset > MAX_PRESENTATIONS or offset % PAGE_SIZE:
            raise BrainStoreError("validation_error", "Use a valid presentation page offset")
        self._project(project_id)
        self._provenance_require("project_initial", project_id, allow_qa=True, purpose="task")
        where="tenant_id=? AND operation=? AND json_extract(response_json,'$.project_id')=? AND json_extract(response_json,'$.creation_domain') IN (?,?)"
        args=(self._tenant_id,PRESENTATION_OPERATION,project_id,*self._presentation_domains())
        total=self._db.execute("SELECT COUNT(*) FROM brain_idempotency WHERE "+where,args).fetchone()[0]
        rows=self._db.execute("SELECT request_key FROM brain_idempotency WHERE "+where+" ORDER BY created_at,request_key LIMIT ? OFFSET ?",(*args,PAGE_SIZE,offset)).fetchall()
        items=[]
        for row in rows:
            try:
                record=self._presentation_record(project_id,row["request_key"])
                items.append({**self._presentation_entry(record),"state":"available","output_observation":"requires_fresh_read"})
            except BrainStoreError:
                items.append({"presentation_id":row["request_key"],"project_id":project_id,"state":"unavailable"})
        return {"project_id":project_id,"items":items,"total":total,"offset":offset,"page_size":PAGE_SIZE,
                "next_offset":offset+PAGE_SIZE if offset+PAGE_SIZE<total else None,
                "previous_offset":max(0,offset-PAGE_SIZE) if offset else None}

    def _presentation_entry(self, record, display_offset=None):
        project = self._project(record["project_id"])
        result = {"project_id": record["project_id"], "presentation_id": record["id"],
                "binding_sha256": fingerprint(record), "round_number":record["round_number"], "created_at":record["created_at"], "selected_original": record["selected_original"],
                "output_count": record["output_count"], "page_size": PAGE_SIZE,
                "scope_kind": "personal_workspace" if self._personal_container_record(project["brand_id"]) else "brand_project",
                "generation_state": "not_observed", "authorizes_execution": False,
                "exclude_from_personalization": "caller_excluded" in record["creation_domain"],
                "production_personalization_eligible":False}
        if "existing_output_bindings" in record:
            result["existing_outputs"] = [dict(ref) for ref in record["existing_output_bindings"]]
        selected = record["selected_original"]
        if selected is not None:
            artifact = self._get("brain_artifacts", "artifact", selected["id"])
            measured = self._received_file_semantics(artifact)
            if measured is not None:result["selected_reference_semantics"] = measured
        display_group = self._presentation_display(record, display_offset)
        if display_group is not None:
            result["display_group"] = display_group
        return result

    @staticmethod
    def _presentation_slot_key(record, index):
        return "wp:" + record["id"] + ":" + str(index)

    def _guard_presentation_registration(self, project_id, request_key, sha256, revision_request_id):
        from .store import BrainStoreError
        if type(request_key) is not str or not request_key.startswith("wp:"):
            return
        parts = request_key.split(":")
        if len(parts) != 3 or re.fullmatch(r"0|[1-9][0-9]{0,4}", parts[2]) is None:
            raise BrainStoreError("validation_error", "Workspace slot key differs")
        record = self._presentation_record(project_id, parts[1])
        if record["creation_domain"] != self._provenance_domain():
            raise BrainStoreError("provenance_excluded", "This workspace output must retain its negative-only capture exclusion")
        if "existing_output_bindings" in record:
            raise BrainStoreError("evidence_mismatch", "Existing output groups do not accept capture registration")
        if int(parts[2]) >= record["output_count"] or record["revision_request_id"] != revision_request_id:
            raise BrainStoreError("evidence_mismatch", "Output differs from its workspace request binding")
        prefix = "wp:" + record["id"] + ":"
        duplicate = self._db.execute("SELECT 1 FROM brain_idempotency WHERE tenant_id=? AND operation='add_artifact' AND substr(request_key,1,?)=? AND request_key<>? AND json_extract(response_json,'$.sha256')=? LIMIT 1", (self._tenant_id, len(prefix), prefix, request_key, sha256)).fetchone()
        if duplicate:
            raise BrainStoreError("evidence_mismatch", "One original cannot satisfy two requested outputs")

    def get_creative_presentation(self, project_id, presentation_id, request_nonce, offset=0):
        from .store import BrainStoreError
        checked_id(request_nonce)
        if type(offset) is not int or offset < 0 or offset > MAX_OUTPUTS or offset % PAGE_SIZE:
            raise BrainStoreError("validation_error", "Use a valid workspace page offset")
        with self._write():
            record = self._presentation_record(project_id, presentation_id)
            if offset >= record["output_count"] and offset != 0:
                raise BrainStoreError("validation_error", "Workspace page is outside this request")
            project = self._project(project_id)
            slots, artifacts = [], []
            for index in range(offset, min(offset + PAGE_SIZE, record["output_count"])):
                key = self._presentation_slot_key(record, index)
                slot = {"id": "output-" + str(index + 1), "index": index, "registration_key": key,
                        "status": "awaiting_capture", "artifact_id": None, "delivery": None,
                        "exclude_from_personalization":"caller_excluded" in record["creation_domain"], "production_personalization_eligible":False}
                bindings = record.get("existing_output_bindings")
                cached = (None if bindings is not None else self._db.execute("SELECT response_json FROM brain_idempotency WHERE tenant_id=? AND operation='add_artifact' AND request_key=?", (self._tenant_id, key)).fetchone())
                if bindings is not None:
                    slot["registration_key"] = None
                if cached is not None or bindings is not None:
                    try:
                        locator = ({**bindings[index], "id": bindings[index]["artifact_id"], "project_id": project_id}
                                   if bindings is not None else json.loads(cached["response_json"]))
                        _, artifact = self._workspace_artifact(project_id, locator["id"], locator["sha256"])
                        if artifact["project_revision"] != locator["project_revision"] or locator["project_id"] != project_id:
                            raise BrainStoreError("context_invalidated", "Output locator differs")
                        self._provenance_require("artifact", artifact["id"], allow_qa=True, purpose="task")
                        delivery = self._artifact_delivery(project_id, artifact["id"], artifact["sha256"])
                        if (bindings is None or record["revision_request_id"] is not None) and delivery["scope"]["revision_request_id"] != record["revision_request_id"]:
                            raise BrainStoreError("context_invalidated", "Output request differs")
                        item = self._artifact_dict(artifact)
                        verified = delivery["preview"]["state"] == "hash_verified"
                        resolved = self._workspace_live_preview(project_id, artifact["id"], artifact["sha256"]) if verified else None
                        if verified and (resolved is None or resolved["preview"]["sha256"] != delivery["preview"]["sha256"]):
                            raise BrainStoreError("evidence_mismatch", "Output preview differs from its exact delivery")
                        item.update(preview_state="verified" if verified else "unavailable", preview_expires_at=delivery["preview"]["expires_at"])
                        if resolved is not None and resolved["retention"] == "durable":
                            item["preview_retention"] = "durable"
                        artifacts.append(item)
                        slot.update(status="preview_verified" if verified else "registered_without_preview", artifact_id=artifact["id"], delivery=delivery)
                    except BrainStoreError as exc:
                        if exc.code not in {"not_found", "context_invalidated", "evidence_mismatch", "provenance_unproven", "provenance_ineligible", "provenance_excluded"}: raise
                        slot.update(status="unavailable", error={"code": "context_invalidated"})
                    except (KeyError, ValueError, TypeError):
                        slot.update(status="unavailable", error={"code": "context_invalidated"})
                slots.append(slot)
            result = {"view": "creative-presentation", **self._presentation_entry(record, display_offset=offset),
                      "project": {"id": project_id, "brand_id": project["brand_id"], "revision": project["revision"],
                                  "provenance":self._provenance_decision("project_initial",project_id)},
                      "request_nonce": request_nonce, "offset": offset,
                      "next_offset": offset + PAGE_SIZE if offset + PAGE_SIZE < record["output_count"] else None,
                      "previous_offset": max(0, offset - PAGE_SIZE) if offset else None,
                      "slots": slots, "artifacts": artifacts, "rendered_verified": False}
            result["snapshot_token"] = "cp1:" + fingerprint(result)
            return result

    def _creative_presentation_bundle(self, data):
        """Only this page's current outputs, never unrelated project previews."""
        from .artwork import checked_thread_artwork
        from .host_files import MAX_HOST_BUNDLE_BYTES, MAX_HOST_PREVIEW_BYTES
        project = self._project(data["project_id"])
        if not data["artifacts"]: return None
        anchor = data["artifacts"][0]["id"]
        included, previews = [], {}
        for artifact in data["artifacts"]:
            resolved = self._workspace_live_preview(project["id"], artifact["id"], artifact["sha256"])
            if resolved is None: continue
            preview = resolved["preview"]
            candidate = self._preview_bundle(project, included + [artifact], {**previews, artifact["id"]: preview}, anchor)
            if len(json.dumps(candidate, ensure_ascii=False).encode()) > MAX_HOST_BUNDLE_BYTES: continue
            included.append(artifact); previews[artifact["id"]] = preview
        if not included: return None
        return checked_thread_artwork(self, project["id"], self._preview_bundle(project, included, previews, anchor),
                                     max_thread_bytes=MAX_HOST_BUNDLE_BYTES, max_preview_bytes=MAX_HOST_PREVIEW_BYTES,
                                     allow_unpreviewed_selection=True)
