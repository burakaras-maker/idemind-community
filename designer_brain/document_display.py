# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Optional exact-document display labels; no pixel or native-file mutation.

Physical geometry is caller-measured from the actual native document. These
records establish neither verified original bytes nor approval/source access.
Old readers ignore this separate event and retain their exact v1 pixel schema.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

FORMAT = "idemind.artifact-document-display.v1"
EVENT = "artifact_document_display_recorded"
PROJECT_EVENT = "artifact_document_display_changed"
OPERATION = "record_artifact_document_display_v1"
MAX_RECORD_BYTES = 65_536
MAX_PAGES = 100
PAPER_MM = ((841,1189),(594,841),(420,594),(297,420),(210,297),
            (148,210),(105,148),(74,105),(52,74),(37,52),(26,37))


class DocumentDisplayPage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    page_index: Annotated[int, Field(strict=True, ge=1, le=MAX_PAGES)]
    preview_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    width_mm: Annotated[float, Field(strict=True, gt=0, le=5000, allow_inf_nan=False)]
    height_mm: Annotated[float, Field(strict=True, gt=0, le=5000, allow_inf_nan=False)]
    page_label: Annotated[str, Field(strict=True, min_length=1, max_length=80)] | None = None


def _error(code, message):
    from .store import BrainStoreError
    return BrainStoreError(code, message)


def _label(value, maximum):
    if (type(value) is not str or not 0 < len(value) <= maximum or value != value.strip()
            or any(unicodedata.category(char).startswith("C") for char in value)):
        raise _error("validation_error", "Use a bounded display label without controls")
    return value


def _basename(value):
    value = _label(value, 240)
    if (value in {".",".."} or any(c in value for c in '/\\:<>"|?*')
            or value.endswith((".", " "))
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", value)):
        raise _error("validation_error", "Use a safe file basename, not a path or URL")
    return value


def _pages(value):
    if type(value) is not list or not 1 <= len(value) <= MAX_PAGES:
        raise _error("validation_error", "Use the complete bounded set of stored display pages")
    result = []
    for page in value:
        if type(page) is not dict or not {"page_index","preview_sha256","width_mm","height_mm"} <= set(page) or set(page)-{"page_index","preview_sha256","width_mm","height_mm","page_label"}:
            raise _error("validation_error", "Use exact page identity and caller-measured millimetres")
        try:
            checked = DocumentDisplayPage.model_validate(page).model_dump()
            for field in ("width_mm","height_mm"):
                if type(page[field]) not in (int,float) or not math.isfinite(page[field]):
                    raise ValueError
            if checked["page_label"] is not None:
                _label(checked["page_label"], 80)
        except (ValueError, TypeError, OverflowError):
            raise _error("validation_error", "Invalid page identity, label or finite millimetres") from None
        result.append(checked)
    result.sort(key=lambda item: item["page_index"])
    if len({page["page_index"] for page in result}) != len(result):
        raise _error("validation_error", "Display page indices must be unique")
    return result


def _dimension(page):
    small, large = sorted((page["width_mm"],page["height_mm"]))
    matches = [(abs(small-w)+abs(large-h), i) for i,(w,h) in enumerate(PAPER_MM)
               if abs(small-w) <= 1 and abs(large-h) <= 1]
    if matches:
        return "A"+str(min(matches)[1])
    return f'{page["width_mm"]:g} × {page["height_mm"]:g} mm'


def _display(page, file_name, version_label):
    dimension = _dimension(page)
    label = page["page_label"] or dimension
    if version_label is not None:
        label += " · "+version_label
    return {"label":label,"file_name":file_name,"dimension_label":dimension,
            "version_label":version_label}


class DocumentDisplayMixin:
    def _document_scope(self, project_id, artifact_id, artifact_sha256):
        from .artwork_source import require_artwork_source
        project, artifact = self._workspace_artifact(project_id,artifact_id,artifact_sha256)
        self._provenance_require("project_initial",project_id,allow_qa=True,purpose="task")
        self._provenance_require("artifact",artifact_id,allow_qa=True,purpose="task")
        require_artwork_source(self,artifact)
        return project,artifact

    def _document_pages(self, artifact, pages, *, verify_pixels=False):
        manifests = self._display_manifests(artifact)
        coverage = self._display_coverage(manifests)
        if (coverage["state"] != "full" or coverage["declared_page_count"] != len(pages)
                or coverage["stored_page_indices"] != [page["page_index"] for page in pages]):
            raise _error("evidence_mismatch", "Labels require the complete declared stored page set")
        for page in pages:
            index = page["page_index"]
            if manifests[index]["preview_sha256"] != page["preview_sha256"]:
                raise _error("evidence_mismatch", "Page labels must match the exact stored preview hash")
            if verify_pixels and self._saved_display_preview(artifact,index) is None:
                raise _error("display_preview_missing", "This exact display page is unavailable")
        return manifests

    def _artifact_document_display(self, artifact):
        from .store import _json
        row = self._db.execute(
            "SELECT event_id,revision,CASE WHEN length(CAST(payload_json AS BLOB))<=? THEN payload_json END AS payload_json "
            "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='artifact' "
            "AND entity_id=? AND event_type=? ORDER BY event_id DESC LIMIT 1",
            (MAX_RECORD_BYTES,self._tenant_id,artifact["project_id"],artifact["id"],EVENT)).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row["payload_json"])
            expected = {"tenant_id":self._tenant_id,"project_id":artifact["project_id"],
                        "artifact_id":artifact["id"],"artifact_sha256":artifact["sha256"]}
            if (type(value) is not dict
                    or set(value) != {"format","identity","file_name","version_label","pages","source_binding","original_geometry_verified"}
                    or value["format"] != FORMAT or value["identity"] != expected
                    or _json(value) != row["payload_json"] or value["source_binding"] != "caller_measured"
                    or value["original_geometry_verified"] is not False
                    or _basename(value["file_name"]) != value["file_name"]
                    or value["version_label"] is not None and _label(value["version_label"],40) != value["version_label"]
                    or _json(_pages(value["pages"])) != _json(value["pages"])
                    or not artifact["project_revision"] < row["revision"] <= self._project(artifact["project_id"])["revision"]):
                raise ValueError
            self._document_pages(artifact,value["pages"])
            anchors=self._db.execute(
                "SELECT event_id,CASE WHEN length(CAST(payload_json AS BLOB))<=1024 THEN payload_json END AS payload_json "
                "FROM brain_events WHERE tenant_id=? AND project_id=? AND entity_type='project' "
                "AND entity_id=? AND revision=? AND event_type=? LIMIT 2",
                (self._tenant_id,artifact["project_id"],artifact["project_id"],row["revision"],PROJECT_EVENT)).fetchall()
            expected_anchor={"artifact_id":artifact["id"],"artifact_sha256":artifact["sha256"],
                "metadata_sha256":hashlib.sha256(_json(value).encode()).hexdigest()}
            if (len(anchors)!=1 or anchors[0]["event_id"]>=row["event_id"]
                    or anchors[0]["payload_json"]!=_json(expected_anchor)):
                raise ValueError
            return value
        except (ValueError, TypeError, KeyError, OverflowError):
            raise _error("document_display_invalid", "Saved document display metadata failed its exact binding") from None

    def _document_page_display(self, artifact):
        self._document_scope(artifact["project_id"],artifact["id"],artifact["sha256"])
        value = self._artifact_document_display(artifact)
        if value is None:
            return {}
        return {page["page_index"]:_display(page,value["file_name"],value["version_label"])
                for page in value["pages"]}

    def _review_gallery(self, project_id, selected_artifact_id):
        if selected_artifact_id is None:
            return None
        from .artwork_source import artwork_presentation_allowed
        _, artifact = self._workspace_artifact(project_id,selected_artifact_id)
        if not artwork_presentation_allowed(self,artifact):
            return None
        self._document_scope(project_id,artifact["id"],artifact["sha256"])
        value = self._artifact_document_display(artifact)
        if value is None:
            versions = [{"artifact_id":artifact["id"],"artifact_sha256":artifact["sha256"],
                         "page_index":None,"label":artifact["name"],"file_name":artifact["name"],
                         "dimension_label":None,"preview_sha256":None}]
        else:
            versions = [{"artifact_id":artifact["id"],"artifact_sha256":artifact["sha256"],
                         "page_index":page["page_index"],"preview_sha256":page["preview_sha256"],
                         **{k:v for k,v in _display(page,value["file_name"],value["version_label"]).items()
                            if k != "version_label"}} for page in value["pages"]]
        return {"schema_version":1,"versions":versions,"basis":"exact_selected_output"}

    def record_artifact_document_display(self,project_id,artifact_id,artifact_sha256,expected_revision,
                                         request_key,file_name,pages,version_label=None):
        from .store import _identifier,_revision,_sha256,_json
        from .display_preview_policy import require_display_preview_write
        require_display_preview_write()
        project_id=_identifier(project_id,"project_id");artifact_id=_identifier(artifact_id,"artifact_id")
        artifact_sha256=_sha256(artifact_sha256,"artifact_sha256");expected_revision=_revision(expected_revision)
        file_name=_basename(file_name);version_label=None if version_label is None else _label(version_label,40)
        pages=_pages(pages)
        payload={"format":FORMAT,"identity":{"tenant_id":self._tenant_id,"project_id":project_id,
                 "artifact_id":artifact_id,"artifact_sha256":artifact_sha256},"file_name":file_name,
                 "version_label":version_label,"pages":pages,"source_binding":"caller_measured",
                 "original_geometry_verified":False}
        if len(_json(payload).encode()) > MAX_RECORD_BYTES:
            raise _error("validation_error", "Document display metadata exceeds its bounded record")
        with self._write():
            require_display_preview_write()
            project,artifact=self._document_scope(project_id,artifact_id,artifact_sha256)
            self._document_pages(artifact,pages,verify_pixels=True)
            cached,payload_hash=self._cached(OPERATION,request_key,{**payload,"expected_revision":expected_revision})
            if cached is not None:
                return {**cached,"replay":True}
            self._check_revision(project,expected_revision)
            revision=self._advance_project(project,PROJECT_EVENT,{"artifact_id":artifact_id,
                "artifact_sha256":artifact_sha256,"metadata_sha256":hashlib.sha256(_json(payload).encode()).hexdigest()})
            self._event("artifact",artifact_id,revision,EVENT,payload,project_id)
            result={"project_id":project_id,"artifact_id":artifact_id,"artifact_sha256":artifact_sha256,
                    "metadata_revision":revision,"source_binding":"caller_measured",
                    "original_geometry_verified":False,"replay":False}
            self._remember(OPERATION,request_key,payload_hash,result)
            return result
