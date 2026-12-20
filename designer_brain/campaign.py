# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Historical images are inspection evidence, never current-job authority."""
import json
from .artwork_image_context import MAX_IMAGE_CONTEXT_BYTES, original_image_context
from .store import BrainStoreError
from mcp.types import CallToolResult, ImageContent, TextContent


def campaign_reply(data, call):
    images = []
    remaining = MAX_IMAGE_CONTEXT_BYTES
    for item in data["items"]:
        evidence = item["campaign_evidence"]
        pending = evidence["pending_pages"]
        evidence["next_action"] = ("resolve_missing_pages" if evidence["missing_page_indices"]
                                   else "verify_page_count" if evidence["page_count_unknown"]
                                   else "review_source_project_and_decisions")
        if not pending:
            evidence["next_action"] = ("get_artwork_file" if item["archive"]["state"] != "missing"
                                       else "inspect_saved_preview_or_resolve_source")
            archive = item["archive"]
            if (len(images) < 3 and archive.get("mime_type") in ("image/jpeg", "image/png")
                    and archive.get("byte_size", 0) <= remaining):
                result = call("get_artwork_file", {"artifact_id": item["id"], "role": "original"})
                if isinstance(result, CallToolResult) or not result.ok:
                    evidence["read_error"] = True
                else:
                    try:
                        receipt, image = original_image_context(result.data, item["id"])
                        if receipt["artifact_sha256"] == item["sha256"]:
                            remaining -= receipt["byte_size"]
                            images.append(ImageContent(**image))
                            evidence["included"].append({"image_number": len(images), "role": "original",
                                                         "content_sha256": receipt["content_sha256"]})
                            evidence["next_action"] = "review_source_project_and_decisions"
                        else:
                            evidence["next_action"] = "refresh_changed_identity"
                    except BrainStoreError as exc:
                        evidence["read_error"] = exc.code
        while pending:
            if len(images) >= 3:
                evidence["next_action"] = "get_artifact_preview_page"
                break
            page = pending[0]
            result = call("get_artifact_preview_page", {"artifact_id": item["id"], "page_index": page})
            if isinstance(result, CallToolResult) or not result.ok:
                evidence["next_action"] = "get_artifact_preview_page"
                evidence["read_error"] = True
                break
            file = result.data
            if (file["artifact_id"], file["project_id"], file["artifact_sha256"], file["page_index"]) != (
                    item["id"], item["project_id"], item["sha256"], page):
                evidence["next_action"] = "refresh_changed_identity"
                break
            if file["byte_size"] > remaining:
                evidence["next_action"] = "get_artifact_preview_page"
                break
            remaining -= file["byte_size"]
            images.append(ImageContent(type="image", mimeType=file["mime_type"], data=file["content_base64"]))
            evidence["included"].append({"image_number": len(images), "page": pending.pop(0),
                                         "preview_sha256": file["preview_sha256"], "role": "display_preview"})
    data["campaign_review"] = {
        "status": "inspection_required" if data["items"] else "no_matching_candidate",
        "more_candidates": data["next_offset"] is not None,
        "production_authorized": False,
        "instructions": "Review actual pages, source briefs, decisions and rejection history. Separate master, adaptations, current copy and stale dates. Check production inputs independently."
    }
    body = {"ok": True, "data": data}
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(body)), *images],
                          structuredContent=body)
