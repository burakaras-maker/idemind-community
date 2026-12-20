# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Host-reported readiness of a particular document, independent of its transfer mechanism."""
import json
from pathlib import PurePath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .traces import TraceInputError


Sha = Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]
Page = Annotated[int, Field(strict=True, ge=1, le=512)]
TRAITS = ("series", "finishing_zones", "captions")
DOCUMENT_FORMATS = {".pdf", ".indd", ".idml", ".ai", ".eps", ".psd", ".psb", ".ppt", ".pptx", ".odt", ".docx"}


class TraitReview(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["pass", "fail", "unknown", "not_applicable"]
    observation: Annotated[str, Field(min_length=1, max_length=600)]
    pages: Annotated[list[Page], Field(max_length=512)]
    evidence_sha256: Sha | None = None

    @model_validator(mode="after")
    def evidence(self):
        if len(self.pages) != len(set(self.pages)):
            raise ValueError("Duplicate physical page")
        if self.status == "pass" and not (self.pages and self.evidence_sha256):
            raise ValueError("A pass requires checked pages and the digest of the checked report or specification")
        return self


class DocumentTraits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    series: TraitReview | None = None
    finishing_zones: TraitReview | None = None
    captions: TraitReview | None = None
    source_treatment: TraitReview | None = None


class DocumentReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delivery_stage: Literal["proof", "release"]
    output_sha256: Sha
    brief_sha256: Sha
    page_count: Page
    traits: DocumentTraits

    @model_validator(mode="after")
    def page_scope(self):
        for key in (*TRAITS, "source_treatment"):
            trait = getattr(self.traits, key)
            if trait and any(p > self.page_count for p in trait.pages):
                raise ValueError("Review names a page outside the document")
            if key == "series" and trait and trait.status == "pass" and len(trait.pages) != self.page_count:
                raise ValueError("A series pass covers the full declared page set")
        return self


def normalize(value):
    try:
        review = DocumentReview.model_validate(value).model_dump(exclude_none=True)
    except ValidationError as exc:
        raise TraceInputError("Invalid document review, page set, applicability or evidence") from exc
    for field in ("output_sha256", "brief_sha256"):
        review[field] = review[field].lower()
    for trait in review["traits"].values():
        if "evidence_sha256" in trait:
            trait["evidence_sha256"] = trait["evidence_sha256"].lower()
    return review


def bind(review, selection, artifact, brief_ref, brief_sha):
    from .store import BrainStoreError
    identity = selection.get("brief_ref") or {}
    trace_ref = {k:v for k,v in identity.items() if k != "source_revision"}
    if (selection["state"] != "selected" or trace_ref != brief_ref or selection["text_sha256"] != brief_sha
            or review["brief_sha256"] != brief_sha or review["output_sha256"] != artifact["sha256"]):
        raise BrainStoreError("evidence_mismatch", "Document review requires the selected current brief and registered output bytes")
    return {**review, "brief_ref":identity, "selection_project_revision":selection["selection_project_revision"]}


def read(store, project, artifact, *, proof_allowed, preview_coverage, original_mime):
    # Runs only on the explicit single-artifact delivery read. Existing panel/history lists stay bounded.
    trace = store._db.execute(
        "SELECT id,status,snapshot_sha256,json_extract(snapshot_json,'$.document_review') AS review,"
        "json_extract(snapshot_json,'$.outcome') AS outcome "
        "FROM brain_design_traces WHERE tenant_id=? AND project_id=? AND brand_id=? AND artifact_id=? "
        "AND (status!='recorded' OR json_type(snapshot_json,'$.document_review')='object' "
        "OR json_extract(snapshot_json,'$.outcome') IN ('rejected','reopened')) "
        "ORDER BY created_project_revision DESC LIMIT 1",
        (store.tenant_id, project["id"], artifact["brand_id"], artifact["id"])).fetchone()
    coverage = preview_coverage or {}
    page_count = coverage.get("declared_page_count")
    multi_page = (page_count or 0) > 1 or any(p > 1 for p in coverage.get("stored_page_indices", []))
    recognized = multi_page or original_mime in {"application/pdf","application/postscript","application/vnd.adobe.indesign"} or any(
        PurePath(artifact[k]).suffix.casefold() in DOCUMENT_FORMATS for k in ("name","uri"))
    if not recognized and (not trace or trace["review"] is None):
        return None
    result = {"state":"unassessed", "delivery_stage":None, "release_ready":False, "proof_may_be_presented":proof_allowed,
              "proof_display_observed":False, "traits":{}, "host_reported":True, "human_approval":False,
              "physical_execution_verified":False, "authorizes_external_release":False,
              "basis":"reported_document_review_on_registered_identity", "issues":[],
              "scope":{"project_id":project["id"],"brand_id":artifact["brand_id"],"artifact_id":artifact["id"],
                       "output_sha256":artifact["sha256"]}}
    if not trace:
        return {**result, "issues":["document_review_missing"]}
    if trace["status"] != "recorded" or not store._provenance_decision("design_trace",trace["id"])["task_use_eligible"]:
        return {**result, "state":"pending", "issues":["document_review_unavailable"]}
    if trace["outcome"] in {"rejected","reopened"}:
        return {**result, "state":"pending", "issues":["current_output_"+trace["outcome"]]}
    report = json.loads(trace["review"])
    current = store._current_brief(project)
    if (current["state"] != "selected" or current["brief_ref"] != report["brief_ref"]
            or current["text_sha256"] != report["brief_sha256"] or current["selection_project_revision"] != report["selection_project_revision"]
            or report["output_sha256"] != artifact["sha256"]):
        return {**result, "state":"pending", "issues":["document_review_scope_changed"]}
    result["scope"].update(brief_sha256=report["brief_sha256"],brief_ref=report["brief_ref"],
                           selection_project_revision=report["selection_project_revision"])
    result.update(delivery_stage=report["delivery_stage"], page_count=report["page_count"], traits=report["traits"],
                  trace_id=trace["id"], trace_snapshot_sha256=trace["snapshot_sha256"])
    if "source_treatment" not in report["traits"] and report["delivery_stage"] == "release":
        # Older clients may send a complete three-trait report on the same output.
        # Once this exact brief selection required a source comparison, omission cannot clear it.
        prior = store._db.execute(
            "SELECT id, json_extract(snapshot_json,'$.document_review.traits.source_treatment.status') AS treatment "
            "FROM brain_design_traces WHERE tenant_id=? AND project_id=? AND brand_id=? AND artifact_id=? "
            "AND status='recorded' AND json_extract(snapshot_json,'$.document_review.output_sha256')=? "
            "AND json_extract(snapshot_json,'$.document_review.brief_sha256')=? "
            "AND json_extract(snapshot_json,'$.document_review.selection_project_revision')=? "
            "AND json_type(snapshot_json,'$.document_review.traits.source_treatment')='object' "
            "ORDER BY created_project_revision DESC LIMIT 1",
            (store.tenant_id, project["id"], artifact["brand_id"], artifact["id"], artifact["sha256"],
             current["text_sha256"], current["selection_project_revision"])).fetchone()
        if prior and prior["treatment"] != "not_applicable":
            eligible = store._provenance_decision("design_trace", prior["id"])["task_use_eligible"]
            result["issues"].append("source_treatment_missing" if eligible else "document_review_unavailable")
    for key in dict.fromkeys((*TRAITS, *report["traits"])):
        status = report["traits"].get(key, {}).get("status", "missing")
        if status not in {"pass","not_applicable"}:
            result["issues"].append(key+"_"+status)
    if report["delivery_stage"] == "proof":
        result["issues"].append("proof_stage")
    if not proof_allowed:
        result["issues"].append("current_artwork_ineligible_for_presentation")
    if (page_count is not None and page_count != report["page_count"]
            or any(p > report["page_count"] for p in coverage.get("stored_page_indices", []))):
        result["issues"].append("reported_page_count_conflicts_with_registered_preview")
    result["release_ready"] = not result["issues"]
    result["state"] = "review_complete" if result["release_ready"] else "pending"
    return result
