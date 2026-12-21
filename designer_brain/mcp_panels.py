# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Artwork panel resources."""

from __future__ import annotations


def register_panels(*, panel_domain, server):
    from .panel import (
        LEGACY_PANEL_URI,
        PANEL_MIME,
        PANEL_URI,
        PREVIOUS_PANEL_URI,
        PRIOR_PANEL_URI,
        V4_PANEL_URI,
        panel_html,
        resource_meta,
    )

    @server.resource(
        PANEL_URI,
        name="design-panel",
        title="Tasarım",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain),
    )
    @server.resource(
        LEGACY_PANEL_URI,
        name="design-panel-legacy",
        title="Tasarım",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain),
    )
    @server.resource(
        PREVIOUS_PANEL_URI,
        name="design-panel-v2",
        title="Tasarım",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain),
    )
    @server.resource(
        PRIOR_PANEL_URI,
        name="design-panel-v3",
        title="Tasarım",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain),
    )
    @server.resource(
        V4_PANEL_URI,
        name="design-panel-v4",
        title="Tasarım",
        mime_type=PANEL_MIME,
        meta=resource_meta(panel_domain),
    )
    def design_panel_resource() -> str:
        return panel_html()
