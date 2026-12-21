# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Local development entry point and configured OAuth resource-server runner."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(prog="designer-brain")
    parser.add_argument("command", nargs="?", choices=["serve", "call", "capture", "export", "delete-account"], default="serve")
    parser.add_argument("tool", nargs="?")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--db", type=Path, default=Path(os.getenv("DESIGNER_DB", "data/brain.sqlite3")))
    parser.add_argument("--local-user", default=None, help="Explicit local account; never accepted by HTTP")
    parser.add_argument("--arguments-file", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--confirm-user", help="Repeat local account label to delete that account's product records")
    parser.add_argument("--host", default=os.getenv("DESIGNER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8780")))
    parser.add_argument("--project-id", help="Existing local project for capture")
    parser.add_argument("--expected-revision", type=int, help="Current project revision")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file", action="append", type=Path, help="Selected PNG or JPEG, repeat up to 20 times")
    source.add_argument("--folder", type=Path, help="Review up to 20 direct PNG or JPEG children")
    parser.add_argument("--confirm-manifest", help="Confirm the exact folder fingerprint returned by capture")
    parser.add_argument("--artifact-id", help="Attach to this existing output only if the bytes match")
    args = parser.parse_args(argv)
    if args.transport == "streamable-http" and args.local_user:
        parser.error("HTTP does not accept --local-user; configure OAuth instead")
    if args.command != "serve" and args.transport != "stdio":
        parser.error("Management commands run locally only")
    if args.transport == "stdio" and not args.local_user:
        parser.error("Local operations require an explicit --local-user")
    try:
        from .auth import AuthConfig, SCOPES, tenant_for
        from .service import Principal, dispatch
        if args.command == "capture":
            from .local_capture import capture, capture_many
            if not (args.project_id and (args.file or args.folder) and args.expected_revision) or args.tool:
                parser.error("capture needs --file or --folder, --project-id and --expected-revision")
            if args.confirm_manifest is not None and not args.folder:
                parser.error("--confirm-manifest requires --folder")
            common = (args.db, args.local_user, args.project_id, args.expected_revision)
            if args.file and len(args.file) == 1:
                receipt = capture(*common, args.file[0], existing=args.artifact_id)
            else:
                if args.artifact_id is not None:
                    parser.error("--artifact-id needs exactly one --file")
                receipt = capture_many(*common, args.file or [], folder=args.folder, confirm=args.confirm_manifest)
            print(json.dumps({"ok": True, "data": receipt}, ensure_ascii=False))
            return 0
        if (args.project_id or args.file or args.folder or args.confirm_manifest is not None
                or args.artifact_id is not None or args.expected_revision is not None):
            parser.error("File capture arguments are accepted only for the local capture command")
        if args.command == "call":
            if not args.tool:
                parser.error("call requires a tool name")
            arguments = {}
            if args.arguments_file:
                if args.arguments_file.stat().st_size > 262144:
                    parser.error("Arguments file exceeds 256 KiB")
                arguments = json.loads(args.arguments_file.read_text(encoding="utf-8-sig"))
            result = dispatch(args.db, Principal(tenant_for("local", args.local_user), frozenset(SCOPES)), args.tool, arguments)
            print(json.dumps({"ok": True, "data": result}, ensure_ascii=False, indent=2))
            return 0
        if args.command in {"export", "delete-account"}:
            from .store import BrainStore
            with BrainStore(args.db, tenant_for("local", args.local_user)) as store:
                if args.command == "export":
                    if not args.output:
                        parser.error("export requires --output; account data is not printed to the terminal")
                    with args.output.open("x", encoding="utf-8") as output:
                        json.dump(store.export_tenant(), output, ensure_ascii=False, indent=2)
                    print(json.dumps({"ok": True, "exported": True}))
                else:
                    if args.confirm_user != args.local_user:
                        parser.error("Deletion requires --confirm-user matching --local-user")
                    print(json.dumps({"ok": True, "data": store.delete_tenant()}))
            return 0
        from .server import create_server, http_app
        if args.transport == "stdio":
            from .store import BrainStore
            from .preview_retention import PreviewMaintenance
            with BrainStore(args.db,"_service_initialization_"):pass
            with PreviewMaintenance(args.db):
                create_server(args.db, local_user=args.local_user).run(transport="stdio")
        else:
            needed = ["DESIGNER_OAUTH_ISSUER", "DESIGNER_RESOURCE_URL", "DESIGNER_JWKS_URL"]
            if any(not os.getenv(name) for name in needed):
                parser.error("HTTP requires DESIGNER_OAUTH_ISSUER, DESIGNER_RESOURCE_URL and DESIGNER_JWKS_URL")
            auth = AuthConfig(*(os.environ[name] for name in needed))
            from .proxy import login_proxy_configuration
            try:
                login_rate_mode, trusted_proxies = login_proxy_configuration(
                    os.getenv("DESIGNER_LOGIN_RATE_MODE"), os.getenv("DESIGNER_TRUSTED_PROXY_CIDRS"))
            except ValueError:
                parser.error("Invalid login/proxy configuration: use global with no trusted proxies, or verified-peer with explicit verified IPs/CIDRs")
            web_fields = ["DESIGNER_WEB_ORIGIN", "DESIGNER_WEB_CLIENT_ID", "DESIGNER_WEB_CLIENT_SECRET"]
            web_config = None
            if any(os.getenv(name) for name in web_fields):
                if not all(os.getenv(name) for name in web_fields):
                    parser.error("Browser account UI requires DESIGNER_WEB_ORIGIN, DESIGNER_WEB_CLIENT_ID and DESIGNER_WEB_CLIENT_SECRET together")
                from .web import WebConfig
                from .policies import load_policy_pages
                policy_file = os.environ.get("DESIGNER_POLICY_FILE")
                web_config = WebConfig(*(os.environ[name] for name in web_fields), login_rate_mode=login_rate_mode,
                                       review_connection=os.environ.get("DESIGNER_REVIEW_CONNECTION") or None,
                                       policies=load_policy_pages(policy_file) if policy_file else None)
            server = create_server(args.db, auth=auth, host=args.host, port=args.port)
            import uvicorn
            uvicorn.run(http_app(server, auth, args.db, web_config=web_config,
                                 domain_challenge=os.getenv("DESIGNER_DOMAIN_CHALLENGE")), host=args.host, port=args.port, access_log=False,
                        proxy_headers=bool(trusted_proxies), forwarded_allow_ips=trusted_proxies, server_header=False)
        return 0
    except ImportError as exc:
        print(json.dumps({"ok": False, "error": "Install project server dependencies: python -m pip install --require-hashes --only-binary=:all: -r requirements.lock"}), file=sys.stderr)
        return 2
    except Exception as exc:
        # Operational errors do not include raw source text, paths or credentials.
        code = getattr(exc, "code", "operation_failed")
        print(json.dumps({"ok": False, "error": {"code": code, "message": "Operation failed; check arguments and configuration"}}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
