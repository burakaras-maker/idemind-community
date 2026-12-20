# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Bounded, canonical design-trace input. This module performs no model work."""

import hashlib
import json


class TraceInputError(ValueError):
    pass


def canonical(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        encoded.encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise TraceInputError("Trace must contain valid JSON and Unicode") from exc
    if len(encoded.encode("utf-8")) > 32768:
        raise TraceInputError("Trace snapshot exceeds 32 KiB")
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def exact_object(value, keys, required=()):
    if not isinstance(value, dict) or set(value) - set(keys) or set(required) - set(value):
        raise TraceInputError("Trace object has missing or unknown fields")
    return value


def identifiers(value, maximum, name):
    if not isinstance(value, list) or len(value) > maximum or len(value) != len(set(map(str, value))):
        raise TraceInputError(f"{name} must contain at most {maximum} unique IDs")
    if any(not isinstance(item, str) or not item or len(item) > 200 or item != item.strip() for item in value):
        raise TraceInputError(f"{name} contains an invalid ID")
    return value


def observations(value):
    if not isinstance(value, list) or len(value) > 8:
        raise TraceInputError("At most eight observations are supported")
    result = []
    for item in value:
        exact_object(item, {"axis", "basis", "text", "evidence_artifact_ids"},
                     {"axis", "basis", "text", "evidence_artifact_ids"})
        if not isinstance(item["axis"], str) or item["axis"] not in {"composition", "typography", "color_contrast", "asset_preservation", "delivery"}:
            raise TraceInputError("Unsupported observation axis")
        if not isinstance(item["basis"], str) or item["basis"] not in {"model_visual", "local_file_check", "user_statement"}:
            raise TraceInputError("Unsupported observation basis")
        if not isinstance(item["text"], str) or not item["text"].strip() or len(item["text"]) > 1000:
            raise TraceInputError("Observation text must be bounded")
        identifiers(item["evidence_artifact_ids"], 8, "evidence_artifact_ids")
        if item["basis"] == "local_file_check" and not item["evidence_artifact_ids"]:
            raise TraceInputError("Local file checks need a registered report artifact")
        result.append(item)
    return result


def configuration(value):
    exact_object(value, {"model_id", "tool_versions", "creation_skill_sha256", "format", "budget", "observed_usage"})
    if value.get("model_id") is not None and (not isinstance(value["model_id"], str) or len(value["model_id"]) > 200):
        raise TraceInputError("Invalid model_id")
    tools = value.get("tool_versions")
    if tools is not None and (not isinstance(tools, dict) or len(tools) > 20 or any(
        not isinstance(key, str) or not isinstance(version, str) or not key or not version or
        len(key) > 100 or len(version) > 100 for key, version in tools.items())):
        raise TraceInputError("Invalid tool_versions")
    digest = value.get("creation_skill_sha256")
    if digest is not None and (not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdefABCDEF" for c in digest)):
        raise TraceInputError("Invalid creation_skill_sha256")
    for key in ("format", "budget", "observed_usage"):
        if value.get(key) is not None:
            if key == "format":
                exact_object(value[key], {"width", "height", "unit"}, {"width", "height", "unit"})
                if (not isinstance(value[key]["width"], int) or isinstance(value[key]["width"], bool) or
                    not isinstance(value[key]["height"], int) or isinstance(value[key]["height"], bool) or
                    not 1 <= value[key]["width"] <= 100000 or not 1 <= value[key]["height"] <= 100000 or
                    not isinstance(value[key]["unit"], str) or value[key]["unit"] not in {"px", "mm", "in"}):
                    raise TraceInputError("Invalid format")
            else:
                exact_object(value[key], {"calls", "rounds", "seconds"})
                if any(not isinstance(number, int) or isinstance(number, bool) or number < 0 or number > 1000000
                       for number in value[key].values()):
                    raise TraceInputError(f"Invalid {key}")
    canonical(value)
    return value
