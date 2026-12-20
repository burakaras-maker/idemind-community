# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Display-derived intent, separate from model-authored implementation context.

These are app-reported inputs, not host-verified evidence of a human click.
Stored instruction/payload identities deliberately remain outside this module.
"""
from __future__ import annotations

import math
from pydantic import ValidationError
from .workspace_models import InteractionDocument
from .workspace import canonical, digest, error, text


def resolve_selection(document, action_id, value):
    """Resolve exactly one input, including options nested inside groups.

    Read compatibility permits legacy text-only options, but never ambiguous
    mappings, invalid schema, or guessed control values.
    """
    try:
        if len(canonical(document).encode()) > 24000:
            raise ValueError("budget")
        doc = InteractionDocument.model_validate(document).model_dump(exclude_none=True)
    except (ValidationError, TypeError, ValueError, UnicodeError):
        raise error("validation_error", "Stored interaction does not match the declarative schema") from None
    actions = {action["id"]: action for action in doc["actions"]}
    if len(actions) != len(doc["actions"]):
        raise error("validation_error", "Action IDs must be unique")
    inputs, ids, sliders = {}, set(), []

    def visit(nodes, groups=()):
        if len(groups) >= 4:
            raise error("validation_error", "Interaction nesting exceeds four levels")
        for node in nodes:
            if node["id"] in ids or len(ids) >= 32:
                raise error("validation_error", "Interaction node IDs must be unique and bounded")
            ids.add(node["id"])
            kind = node["kind"]
            if kind == "group":
                visit(node["children"], groups + ({"id": node["id"], "title": node["title"]},))
            candidates = node["options"] if kind == "options" else [node] if kind in {"slider", "question"} else []
            option_ids = set()
            for candidate in candidates:
                if kind == "options":
                    if candidate["id"] in option_ids or (candidate.get("artifact_id") and candidate.get("thumbnail")):
                        raise error("validation_error", "Option IDs and visuals must be unambiguous")
                    option_ids.add(candidate["id"])
                ident = candidate["action_id"]
                if ident in inputs:
                    raise error("validation_error", "One input per action")
                inputs[ident] = (node, candidate, groups)
            if kind == "slider":
                sliders.append(node)
                if not node["minimum"] <= node["initial"] <= node["maximum"]:
                    raise error("validation_error", "Slider bounds differ")
    visit(doc["nodes"])
    if set(inputs) != set(actions) or len(sliders) > 1:
        raise error("validation_error", "All actions must have exactly one input; at most one bounded slider")
    if action_id not in inputs:
        raise error("not_found", "Action was not found in this interaction")
    node, selected, groups = inputs[action_id]
    action = actions[action_id]
    selection = {"kind": node["kind"], "node_id": node["id"], "title": node["title"],
                 "group_path": list(groups), "action_id": action_id, "action_label": action["label"]}
    if node["kind"] == "slider":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not node["minimum"] <= value <= node["maximum"] or not math.isclose((value-node["minimum"])/node["step"], round((value-node["minimum"])/node["step"]), abs_tol=1e-7):
            raise error("validation_error", "Control value differs from its stored range")
        selection.update(value=value, unit=node["unit"])
    elif node["kind"] == "question":
        text(value, 1000)  # Validate without rewriting the stored literal answer.
        selection["answer"] = value
    else:
        if value is not None:
            raise error("validation_error", "This action has no free control value")
        selection.update(option_id=selected["id"], option_label=selected["label"], option_detail=selected["detail"])
        if selected.get("artifact_id"):
            selection["visual"] = {"kind": "artifact", "artifact_id": selected["artifact_id"]}
        elif selected.get("thumbnail"):
            scene = selected["thumbnail"]
            selection["visual"] = {"kind": "direction_scene", "sha256": digest(scene), "alt": scene["alt"],
                                   "artifact_ids": sorted({item["artifact_id"] for item in scene["elements"] if item["kind"] == "artifact"})}
        else:
            selection["visual"] = None  # Legacy stored text-only option.
    return action, selection


def selection_summary(selection):
    """Only displayed labels and literal input, with newlines quoted as data."""
    lines = ["Uygulamada bildirilen seçim (görünen model etiketleri):"]
    for group in selection["group_path"]:
        lines.append("Grup: " + canonical(group["title"]))
    lines.extend(["Başlık: " + canonical(selection["title"]), "Düğme: " + canonical(selection["action_label"])])
    if selection["kind"] == "options":
        lines.extend(["Seçenek: " + canonical(selection["option_label"]), "Açıklama: " + canonical(selection["option_detail"])])
    elif selection["kind"] == "slider":
        lines.append("Seçilen değer: " + canonical(selection["value"]) + " " + canonical(selection["unit"]))
    else:
        lines.append("Kullanıcının yazdığı yanıt (uygulama bildirimi): " + canonical(selection["answer"]))
    return "\n".join(lines)


def handoff_text(view):
    """No model action instruction or fixed production workflow in role=user."""
    # The reference travels in the same message as the literal intent. Mutable,
    # last-write-wins host context is helpful but cannot bind this message.
    return view["instruction"] + "\n\nIdemind isteği: " + view["id"]
