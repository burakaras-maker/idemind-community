# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Compare reference selection or independent discovery with fixed production inputs."""

import hashlib
import re
from urllib.parse import urlsplit

from .traces import TraceInputError, exact_object, identifiers


def reference_catalog(pool, frozen_input, budget):
    if type(pool) is not list or not 2 <= len(pool) <= 12:
        raise TraceInputError("Reference research requires 2–12 frozen options")
    if not budget or not budget.get("calls"):
        raise TraceInputError("Freeze a positive search call budget before reference research")
    assets = {item["id"]: item for item in frozen_input["inputs"]}
    sources = {item["id"]: item for item in frozen_input["sources"]}
    seen_assets, seen_sources, hashes = set(), set(), set()
    for option in pool:
        exact_object(option, {"artifact_id", "source_id"}, {"artifact_id"})
        asset_id = option["artifact_id"]
        if type(asset_id) is not str or asset_id not in assets or assets[asset_id]["sha256"] in hashes:
            raise TraceInputError("Each reference must have distinct bytes in the frozen input trace")
        seen_assets.add(asset_id)
        hashes.add(assets[asset_id]["sha256"])
        if "source_id" in option:
            source_id = option["source_id"]
            if (type(source_id) is not str or source_id in seen_sources or
                    sources.get(source_id, {}).get("kind") != "design_note"):
                raise TraceInputError("A reference source must be a distinct frozen design note")
            seen_sources.add(source_id)
    if (frozen_input["output"]["sha256"] in hashes or
            any(item["sha256"] in hashes for item in frozen_input["inputs"] if item["id"] not in seen_assets)):
        raise TraceInputError("Required inputs and research references cannot alias the same bytes")
    return seen_assets, seen_sources


def selected_reference(pool, frozen_input, production):
    assets, sources = reference_catalog(pool, frozen_input, production["configuration"].get("budget"))
    production_ids = {item["id"] for item in production["inputs"]}
    selected = [option for option in pool if option["artifact_id"] in production_ids]
    if len(selected) != 1:
        raise TraceInputError("Each research arm must use exactly one frozen reference")
    selected = selected[0]
    if production["brief"] != frozen_input["brief"] or production["memories"] != frozen_input["memories"]:
        raise TraceInputError("Research arms require the frozen brief and memories")
    expected_assets = {item["id"]: item for item in [*frozen_input["inputs"], frozen_input["output"]]
                       if item["id"] not in assets or item["id"] == selected["artifact_id"]}
    expected_sources = {item["id"]: item for item in frozen_input["sources"]
                        if item["id"] not in sources or item["id"] == selected.get("source_id")}
    if (expected_assets != {item["id"]: item for item in production["inputs"]} or
            expected_sources != {item["id"]: item for item in production["sources"]}):
        raise TraceInputError("Research arms require the exact selected reference and all frozen mandatory sources and assets")
    return selected["artifact_id"]


def discovery_policy(policy, budget):
    exact_object(policy, {"source_domains"}, {"source_domains"})
    domains = policy["source_domains"]
    if (type(domains) is not list or not 1 <= len(domains) <= 12 or
            any(not isinstance(domain, str) or len(domain) > 253 or not
                re.fullmatch(r"(?:[a-z0-9]+(?:-[a-z0-9]+)*[.])+[a-z]{2,63}", domain) for domain in domains)
            or len(set(domains)) != len(domains)):
        raise TraceInputError("Freeze the same allowed public source domains for both discovery arms")
    if not budget or not budget.get("calls"):
        raise TraceInputError("Freeze a positive search call budget before reference discovery")
    return domains


def discovered_reference(frozen_input, production):
    mandatory = {item["id"]: item for item in [*frozen_input["inputs"], frozen_input["output"]]}
    actual = {item["id"]: item for item in production["inputs"]}
    added = actual.keys() - mandatory.keys()
    if (len(added) != 1 or any(actual.get(key) != item for key, item in mandatory.items()) or
            production["brief"] != frozen_input["brief"] or production["memories"] != frozen_input["memories"]):
        raise TraceInputError("Independent discovery changes only the selected reference, keeping the frozen brief, memories and required assets")
    selected = actual[next(iter(added))]
    if selected["sha256"] in {item["sha256"] for item in mandatory.values()}:
        raise TraceInputError("A mandatory input cannot double as the discovered reference")
    required_sources = {item["id"]: item for item in frozen_input["sources"]}
    all_sources = {item["id"]: item for item in production["sources"]}
    new_sources = all_sources.keys() - required_sources.keys()
    if len(new_sources) != 1 or any(all_sources.get(key) != item for key, item in required_sources.items()):
        raise TraceInputError("Independent discovery requires one additional selected reference source")
    selected_source = all_sources[next(iter(new_sources))]
    if selected_source.get("kind") != "design_note":
        raise TraceInputError("The selected discovered reference requires its design-note source")
    return selected, selected_source


def validate_discovery_url(uri, domains):
    parsed = urlsplit(uri)
    if (parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname or
            not any(parsed.hostname == domain or parsed.hostname.endswith("." + domain) for domain in domains)):
        raise TraceInputError("Selected reference source is outside the frozen discovery routes")


def presentation_orders(evaluation_id, cases):
    ids = [case["id"] for case in cases if "reference_pool" in case or "reference_discovery" in case]
    orders = {case_id: {} for case_id in ids}
    for axis in ("reference", "draft"):
        def rank(case_id):
            return hashlib.sha256(f"{evaluation_id}/{axis}/{case_id}".encode()).digest()
        for i, case_id in enumerate(sorted(ids, key=rank)):
            orders[case_id][axis] = ["baseline", "candidate"] if i % 2 == 0 else ["candidate", "baseline"]
    return orders


def study_outcome(pool, frozen_input, baseline, candidate, comparison, order, assessment_excerpt, *,
                  discovery=None, inspect_discovery=None):
    fields = {"baseline", "candidate", "reference_choice", "draft_choice", "blinded_review"}
    exact_object(comparison, fields, fields)
    choices = ("A", "B", "tie", "both_weak")
    if (comparison["reference_choice"] not in choices or comparison["draft_choice"] not in choices
            or type(comparison["blinded_review"]) is not bool):
        raise TraceInputError("Research needs separate reference and first-draft judgments and reported blinding")
    available = {option["artifact_id"] for option in pool} if pool else set()
    selected, selected_hashes = {}, {}
    for arm, production in (("baseline", baseline), ("candidate", candidate)):
        report = comparison[arm]
        exact_object(report, {"queries", "inspected_artifact_ids"}, {"queries", "inspected_artifact_ids"})
        queries = report["queries"]
        inspected = identifiers(report["inspected_artifact_ids"], len(pool) if pool else 12, "inspected")
        if (type(queries) is not list or not 1 <= len(queries) <= 12 or
                any(type(q) is not str or not q.strip() or len(q) > 160 for q in queries)):
            raise TraceInputError("Record the bounded actual research queries")
        if discovery is not None:
            artifact, note = discovered_reference(frozen_input, production)
            selected[arm], selected_hashes[arm] = artifact["id"], artifact["sha256"]
            domains = discovery_policy(discovery, production["configuration"].get("budget"))
            if len(queries) > production["configuration"]["observed_usage"]["calls"] or artifact["id"] not in inspected:
                raise TraceInputError("Report the selected inspected reference and actual search usage")
            inspect_discovery(inspected, note, domains)
        else:
            selected[arm] = selected_reference(pool, frozen_input, production)
            selected_hashes[arm] = selected[arm]
            if selected[arm] not in inspected or not set(inspected) <= available:
                raise TraceInputError("The selected reference must have been inspected in the frozen pool")
    result = {"selected_artifact_ids": selected, "blinded_review": comparison["blinded_review"]}
    if discovery is not None:
        result["mode"] = "independent_discovery"
        result["research_independently_verified"] = False
    lines = assessment_excerpt.splitlines()
    if len(lines) < 3 or not any(line.strip() for line in lines[2:]):
        raise TraceInputError("The assessment must retain both neutral ballots and the actual review observation")
    draft_ids = {"baseline": baseline["output"]["id"], "candidate": candidate["output"]["id"]}
    for index, (axis, artifacts, identical) in enumerate((
            ("reference", selected, selected_hashes["baseline"] == selected_hashes["candidate"]),
            ("draft", draft_ids, baseline["output"]["sha256"] == candidate["output"]["sha256"]))):
        first, second = order[axis]
        vote = comparison[axis + "_choice"]
        if lines[index] != f"{axis} A={artifacts[first]} B={artifacts[second]} vote={vote}":
            raise TraceInputError("Reported vote or presented artifacts differ from the retained neutral ballot")
        if identical and vote in ("A", "B"):
            raise TraceInputError("Identical " + axis + " bytes cannot support a preference for one arm")
        result[axis + "_preference"] = {"A": first, "B": second}.get(vote, vote)
    return result
