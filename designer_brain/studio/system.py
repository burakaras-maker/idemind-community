# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""A deliberately bounded DTCG 2025.10 subset and portable design tree."""

import math
import re


def check(test):
    if not test:
        raise ValueError("Invalid design data")


def label(v, n=96):
    check(type(v) is str and 0 < len(v.strip()) <= len(v) <= n and v.isprintable())
    return v.strip()


def number(v, low=-100000, high=100000):
    check(type(v) in (int, float) and low <= v <= high and math.isfinite(v))
    return v


def key(v):
    check(re.fullmatch(r"[A-Za-z0-9_-]{1,72}", v) and v not in ("__proto__", "prototype", "constructor"))
    return v


def color(v):
    check(re.fullmatch(r"#[\da-fA-F]{6}", v))
    return v.lower()


def tokens(tree):
    flat = {}

    def visit(group, path):
        check(type(group) is dict and len(path) <= 5)
        for k, item in group.items():
            name = path + [key(k)]
            check(type(item) is dict and item)
            if "$value" not in item:
                visit(item, name)
                continue
            check(set(item) == {"$value", "$type"} and len(flat) < 100)
            t, x = item["$type"], item["$value"]
            if t == "dimension":
                check(set(x) == {"value", "unit"} and x["unit"] == "px")
                value = number(x["value"], 0, 4096)
            elif t == "color":
                check(
                    set(x) == {"colorSpace", "components"}
                    and x["colorSpace"] == "srgb"
                    and type(x["components"]) is list
                    and len(x["components"]) == 3
                )
                value = "#" + "".join("%02x" % round(255 * number(c, 0, 1)) for c in x["components"])
            elif t == "fontFamily":
                value = label(x)
            elif t == "number":
                value = number(x, 0, 100)
            else:
                raise ValueError("Unsupported token")
            flat[".".join(name)] = (t, value)

    visit(tree, [])
    return flat


FIELDS = {
    "fontSize": "dimension",
    "fontFamily": "fontFamily",
    "lineHeight": "number",
    "fill": "color",
    "width": "dimension",
    "height": "dimension",
}


def inspect(system):
    check(set(system) == {"tokens", "nodes", "components"})
    palette = tokens(system["tokens"])
    nodes, components = system["nodes"], system["components"]
    check(type(nodes) is list and len(nodes) <= 500 and type(components) is dict and len(components) <= 60)
    seen = set()
    changes = []
    for row in nodes:
        check(set(row) == {"id", "name", "kind", "parent", "properties", "bindings"})
        ident = key(row["id"])
        label(row["name"])
        key(row["kind"])
        check(ident not in seen and (row["parent"] is None or row["parent"] in seen))
        seen.add(ident)
        properties = row["properties"]
        check(type(properties) is dict and type(row["bindings"]) is dict)
        for field, val in properties.items():
            if field == "fill":
                color(val)
            elif field == "fontFamily":
                label(val)
            else:
                check(field in ("width", "height", "fontSize", "lineHeight", "x", "y"))
                number(val)
        for field, ref in row["bindings"].items():
            check(field in properties and field in FIELDS and type(ref) is str)
            typ, v = palette[ref]
            check(FIELDS[field] == typ)
            current = properties[field]
            # Apply the editor's sub-pixel tolerance only to shape dimensions.
            if field in ("width", "height") and abs(current - v) < 0.001:
                continue
            if current != v and not (field == "fill" and current.lower() == v):
                changes.append(dict(node=ident, field=field, expected=v, actual=current, token=ref))
    for name, root in components.items():
        key(name)
        check(root in seen)
    return changes


def component(system, name):
    wanted = {system["components"][key(name)]}
    nodes = []
    for node in system["nodes"]:
        if node["id"] in wanted or node["parent"] in wanted:
            nodes.append({**node, "parent": node["parent"] if node["parent"] in wanted else None})
            wanted.add(node["id"])
    return dict(tokens=system["tokens"], nodes=nodes, components={name: nodes[0]["id"]})


def empty():
    return dict(tokens={}, nodes=[], components={})
