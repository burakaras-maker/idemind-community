# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Native MCP Apps presentation. Artwork stays in host-authorized local files."""
from hashlib import sha256
from html import escape
from pathlib import Path

from . import __version__

V4_PANEL_URI = "ui://idemind/design-panel/v4.html"
LEGACY_PANEL_URI = "ui://idemind/design-panel/v1.html"
PREVIOUS_PANEL_URI = "ui://idemind/design-panel/v2.html"
PRIOR_PANEL_URI = "ui://idemind/design-panel/v3.html"
PANEL_MIME = "text/html;profile=mcp-app"
LEGACY_WORKSPACE_URI = "ui://idemind/creative-workspace/v1.html"
PANEL_ASSETS = Path(__file__).with_name("static") / "design-panel"
APP_TOOLS = frozenset({"get_artifact_preview_document", "get_artifact_preview_page", "get_artifact_preview_manifest", "get_production_request", "list_artworks", "get_artwork_file", "list_brands", "list_projects", "get_project", "get_artifact", "record_feedback",
                       "get_design_context", "list_designer_memories", "get_project_source", "get_feedback", "get_designer_memory", "get_design_trace",
                       "get_design_workspace", "get_creative_presentation", "list_creative_presentations", "set_working_artifact", "create_revision_request", "begin_revision_handoff", "record_revision_handoff"})


def _build_panel_html():
    """One self-contained resource; no CDN, cookies, credentials or network fetch."""
    template = (PANEL_ASSETS / "panel.html").read_text(encoding="utf-8")
    template = template.replace("__PANEL_RUNTIME__", escape(__version__, quote=True))
    for token, filename in (("__PANEL_CSS__", "panel.css"),
                            ("__PANEL_CORE__", "core.js"), ("__PANEL_BRAIN__", "brain.js"), ("__PANEL_SETUP__", "setup.js"), ("__PANEL_APP__", "app.js")):
        template = template.replace(token, (PANEL_ASSETS / filename).read_text(encoding="utf-8"))
    return template


def resource_meta(domain=None, *, preferred_display_mode="inline"):
    meta = {
        "ui": {"prefersBorder": True, "csp": {"connectDomains": [], "resourceDomains": []}},
        "openai/ui": {"availableDisplayModes": ["inline", "fullscreen"], "preferredDisplayMode": preferred_display_mode},
    }
    if domain:
        meta["ui"]["domain"] = domain
    return meta


def _build_workspace_html():
    template=(PANEL_ASSETS / "workspace.html").read_text(encoding="utf-8")
    template=template.replace("__WORKSPACE_RUNTIME__",escape(__version__,quote=True))
    for token,name in (("__WORKSPACE_CSS__","workspace.css"),("__WORKSPACE_PRESENTATION_JS__","workspace-presentation.js"),("__WORKSPACE_MATERIALS_JS__","workspace-materials.js"),("__WORKSPACE_JS__","workspace.js")):
        template=template.replace(token,(PANEL_ASSETS/name).read_text(encoding="utf-8"))
    return template


# UI resource URIs are host cache keys. Freeze each bundle per running build so
# the advertised content hash and every read of that URI always describe the
# same bytes. Both runtime upgrades and asset-only rebuilds receive a fresh key.
_PANEL_HTML = _build_panel_html()
PANEL_URI = f"ui://idemind/design-panel/{__version__}-{sha256(_PANEL_HTML.encode('utf-8')).hexdigest()}.html"
_WORKSPACE_HTML = _build_workspace_html()
WORKSPACE_URI = f"ui://idemind/creative-workspace/{__version__}-{sha256(_WORKSPACE_HTML.encode('utf-8')).hexdigest()}.html"


def panel_html():
    return _PANEL_HTML


def workspace_html():
    return _WORKSPACE_HTML


def tool_meta(auth):
    meta = {
        "ui": {"resourceUri": PANEL_URI, "visibility": ["model", "app"]},
        "openai/ui": {"entrypoints": [{"type": "file", "extensions": [".idemind"]}]},
        "openai/fileParams": ["source_file"],
    }
    if auth:
        meta["securitySchemes"] = [{"type": "oauth2", "scopes": ["design:read"]}]
    return meta
