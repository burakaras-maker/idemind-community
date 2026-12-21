# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""MCP discovery, dispatch and failure safety with synthetic isolated data."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

from designer_brain.auth import AuthConfig
from designer_brain.mcp_diagnostics import report_failure
from designer_brain.mcp_routing import PRIMARY
from designer_brain.server import create_server


def contract(tool):
    return tool.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"description"})


def visibility(tool):
    return (tool.meta or {}).get("ui", {}).get("visibility", ("model",))


class ToolDiscovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, IDEMIND_STUDIO="1", IDEMIND_DISPLAY_PREVIEW_WRITES="1"))
        self.path = Path(self.enterContext(TemporaryDirectory())) / "memory.db"

    def server(self, profile="standard", authenticated=False):
        options = (
            {
                "auth": AuthConfig(
                    "https://auth.example.org",
                    "https://design.example.org/mcp",
                    "https://auth.example.org/keys",
                )
            }
            if authenticated
            else {"local_user": "example"}
        )
        with patch.dict(os.environ, IDEMIND_TOOL_PROFILE=profile):
            return create_server(self.path, **options)

    async def test_catalog_preserves_schemas_and_component_permissions(self):
        before, after, small = (
            self.server("legacy", True),
            self.server(authenticated=True),
            self.server("focus", True),
        )
        original = {t.name: t for t in await before.list_tools()}
        tools = {t.name: t for t in await after.list_tools()}
        compact = {t.name: t for t in await small.list_tools()}
        self.assertEqual(tuple(tools)[: len(PRIMARY)], PRIMARY)
        self.assertEqual(
            {k: contract(v) for k, v in original.items()}, {k: contract(v) for k, v in tools.items()}
        )
        self.assertEqual(await before.list_resources(), await after.list_resources())
        self.assertEqual(await before.list_resources(), await small.list_resources())
        self.assertLess(len(after.instructions), len(before.instructions) // 2)
        self.assertLess(
            sum(len(t.description or "") for t in tools.values()),
            sum(len(t.description or "") for t in original.values()) // 2,
        )
        self.assertTrue(set(PRIMARY) <= set(compact) < set(tools))
        self.assertLess(
            sum("model" in visibility(t) for t in compact.values()),
            sum("model" in visibility(t) for t in tools.values()) // 2,
        )
        for name, tool in original.items():
            if "app" in visibility(tool):
                self.assertIn("app", visibility(compact[name]))
            if name in compact:
                self.assertLessEqual(set(visibility(compact[name])), set(visibility(tool)))
                expected = contract(tool)
                expected["_meta"]["ui"]["visibility"] = list(visibility(compact[name]))
                self.assertEqual(expected, contract(compact[name]))
        self.assertEqual(await after.list_tools(), list(tools.values()))
        self.assertIn("securitySchemes", contract(tools["register_artifact"]))
        self.assertNotIn("propose_designer_memory", compact)
        with self.assertRaises(ToolError):
            await small.call_tool("propose_designer_memory", {})
        denied = await small.call_tool("list_brands", {})
        self.assertTrue(denied.isError)
        self.assertEqual(denied.structuredContent["error"]["code"], "authentication_required")

    async def test_real_calls_and_query(self):
        host = self.server("focus")

        async def data(method, **kw):
            _, result = await host.call_tool(method, kw)
            self.assertTrue(result["ok"])
            return result["data"]

        brand = await data("create_brand", name="Example Studio")
        project = await data(
            "start_project",
            brand_id=brand["id"],
            title="Orbit 12 · Booklet",
            brief="Annual programme",
            request_key="booklet",
        )
        await data(
            "start_project",
            brand_id=brand["id"],
            title="Orbit 12 · Poster",
            brief="Annual poster",
            request_key="poster",
        )
        self.assertEqual(len(await data("list_projects", brand_id=brand["id"])), 2)
        self.assertEqual(len(await data("list_projects", brand_id=brand["id"], query="   ")), 2)
        matches = await data("list_projects", brand_id=brand["id"], query="Booklet", limit=1)
        self.assertEqual([m["id"] for m in matches], [project["id"]])
        context = await data("get_design_context", brand_id=brand["id"], project_id=project["id"])
        self.assertIs(context["continuity"]["authorizes_execution"], False)
        self.assertEqual(context["continuity"]["preview_follow_up"], [])
        for extra in [{"query": "x" * 201}, {"tenant_id": "unknown"}, {"query": True}]:
            with self.assertRaises(ToolError):
                await host.call_tool("list_projects", {"brand_id": brand["id"], **extra})

    async def test_unexpected_error_opaque_reference(self):
        host = self.server()
        private = "DEMO_PRIVATE_BODY"
        with self.assertLogs("designer_brain", level="ERROR") as records:
            with patch("designer_brain.server.dispatch", side_effect=TimeoutError(private)):
                reply = await host.call_tool("list_brands", {})
            report_failure(private, RuntimeError(private))
        self.assertTrue(reply.isError)
        error = reply.structuredContent["error"]
        self.assertEqual(error["code"], "service_unavailable")
        self.assertRegex(error["incident"], r"^[0-9a-f]{32}$")
        text = "\n".join(records.output)
        self.assertIn(error["incident"], text)
        self.assertIn("category=timeout", text)
        self.assertIn("operation=unknown", text)
        self.assertNotIn(private, text + str(reply))
        self.assertNotIn(str(self.path.parent), text)
        self.assertNotIn("Traceback", text)

    def test_invalid_profile_does_not_fall_back(self):
        with self.assertRaisesRegex(ValueError, "IDEMIND_TOOL_PROFILE"):
            self.server("mistyped")
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
