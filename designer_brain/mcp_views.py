# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Workspace panel resources."""

from __future__ import annotations

from .panel import (
    LEGACY_WORKSPACE_URI,
    PANEL_MIME,
    WORKSPACE_URI,
    resource_meta,
    workspace_html,
)


def register_views(*, panel_domain, server):
    @server.resource(
        WORKSPACE_URI,
        name="Idemind creative workspace",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain, preferred_display_mode="inline"),
    )
    @server.resource(
        LEGACY_WORKSPACE_URI,
        name="Idemind creative workspace legacy",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain, preferred_display_mode="inline"),
    )
    def creative_workspace_resource() -> str:
        return workspace_html()
