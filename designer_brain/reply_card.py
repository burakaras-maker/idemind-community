# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Small, read-only conversation receipt for an existing panel update.

The server owns authorization and live-view receipts. This resource never owns
presence, changes a selection, or publishes active-workspace model context.
"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path


REPLY_CARD_MIME = "text/html;profile=mcp-app"
_ASSETS = Path(__file__).with_name("static") / "reply-card"


def _build_html():
    template = (_ASSETS / "card.html").read_text(encoding="utf-8")
    for token, name in (("__CARD_CSS__", "card.css"), ("__CARD_JS__", "card.js")):
        template = template.replace(token, (_ASSETS / name).read_text(encoding="utf-8"))
    return template


_HTML = _build_html()
REPLY_CARD_URI = f"ui://idemind/reply-card/{sha256(_HTML.encode('utf-8')).hexdigest()}.html"


def reply_card_html():
    return _HTML


def reply_card_resource_meta(domain=None):
    meta = {
        "ui": {"prefersBorder": True, "csp": {"connectDomains": [], "resourceDomains": []}},
        "openai/ui": {"availableDisplayModes": ["inline"], "preferredDisplayMode": "inline"},
    }
    if domain:
        meta["ui"]["domain"] = domain
    return meta


def reply_card_tool_meta():
    return {"ui": {"resourceUri": REPLY_CARD_URI, "visibility": ["model"]},
            "openai/outputTemplate": REPLY_CARD_URI}


def _label(value, fallback):
    if not isinstance(value, str):
        return fallback
    # Labels remain plain text; HTML escaping is the renderer's textContent job.
    value = " ".join("".join(c for c in value if c.isprintable()).split())
    return value[:100] or fallback


def compact_reply_data(receipt, *, project_label=None, artifact_label=None):
    """Add only bounded labels from the caller's freshly authorized records.

    The actual receipt is copied intact, including non-success/unknown states.
    Missing labels use generic prose rather than exposing internal record IDs.
    """
    result = deepcopy(receipt)
    result["reply_card"] = {"project_label": _label(project_label, "Tasarım"),
                            "artifact_label": _label(artifact_label, "Görsel")}
    return result
