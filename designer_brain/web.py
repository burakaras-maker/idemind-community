# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Small server-side OAuth account interface; no browser-visible bearer tokens."""
from __future__ import annotations

import asyncio
from html import escape
import base64
from dataclasses import dataclass, field
import hashlib
import json
import re
from pathlib import Path
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .account import AccessHoldError, AuthRegistry, RequestBudget, run_blocking
from .auth import AuthConfig, https_url
from .proxy import DEFAULT_LOGIN_RATE_MODE, validated_login_rate_mode
from .duo_theme import theme, home
from .policies import PolicyPages, render_policy_page

SESSION_COOKIE = "__Host-idemind-session"
LOGIN_COOKIE = "__Host-idemind-login"
WEB_SCOPES = {"design:read", "design:memory"}
HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; font-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
}


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class WebConfig:
    origin: str
    client_id: str
    client_secret: str = field(repr=False)
    login_rate_mode: str = DEFAULT_LOGIN_RATE_MODE
    review_connection: str | None = None
    policies: PolicyPages | None = None

    def __post_init__(self):
        https_url(self.origin, "Web origin")
        if origin_of(self.origin) != self.origin:
            raise ValueError("Web origin must not include a path")
        if not isinstance(self.client_id, str) or not 1 <= len(self.client_id) <= 512:
            raise ValueError("Web client ID is required")
        if not isinstance(self.client_secret, str) or not 16 <= len(self.client_secret) <= 4096:
            raise ValueError("Confidential web client secret is required")
        if self.login_rate_mode != validated_login_rate_mode(self.login_rate_mode):
            raise ValueError("Web login rate mode must be explicit")
        if self.review_connection is not None and (not isinstance(self.review_connection, str)
                or not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,33}[A-Za-z0-9])?', self.review_connection)):
            raise ValueError("Review connection must be an operator-configured connection name")

    @property
    def callback(self):
        return self.origin + "/account/callback"


class AccountWeb:
    """One-replica BFF. In-memory sessions expire on restart or within 30 minutes."""

    def __init__(self, db_path: Path, auth: AuthConfig, config: WebConfig, verifier, *, transport=None):
        if config.origin != origin_of(auth.audience):
            raise ValueError("Account UI and MCP must share their canonical origin")
        self.db_path, self.auth, self.config = db_path, auth, config
        self.verifier, self.transport = verifier, transport
        self.registry = AuthRegistry(db_path)
        self.preview_budget = RequestBudget(limit=48)
        self.sessions: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.budget = RequestBudget(limit=10)
        self.login_budget = RequestBudget(limit=30, capacity=2000)
        self.discovery = None
        self.discovery_expiry = 0.0
        self.discovery_lock = asyncio.Lock()

    def _prune(self):
        now = time.time()
        for collection in (self.sessions, self.pending):
            for key in list(collection):
                if collection[key]["expires"] <= now:
                    del collection[key]

    def _html(self, *, signed_in=False, csrf_token=None, message=None, status=200,
              referrer_policy="strict-origin", access_state=None):
        from .webui import render_account_page
        # Native HTML POSTs use Origin:null under no-referrer. Keep the strict
        # Origin/CSRF checks and send only the origin from account form pages.
        from .studio.library import enabled
        body=theme(render_account_page(signed_in=signed_in, csrf_token=csrf_token,
                                               status_message=message, referrer_policy=referrer_policy,
                                               access_state=access_state, policies_available=self.config.policies is not None))
        if enabled() and signed_in:
            body=body.replace('href="/account/activity"', 'href="/studio">Studio ↗</a><a class="nav-link" href="/account/activity"',1)
        return HTMLResponse(body,status_code=status, headers={**HEADERS, "Referrer-Policy": referrer_policy})

    def _redirect(self, target="/account"):
        return RedirectResponse(target, status_code=303, headers=HEADERS)

    @staticmethod
    def _cookie(response, name, value, age):
        response.set_cookie(name, value, max_age=age, secure=True, httponly=True, samesite="lax", path="/")

    @staticmethod
    def _clear(response, name):
        response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")

    def _host_ok(self, request):
        return request.headers.get("host") == urlsplit(self.config.origin).netloc

    async def _request_json(self, method, url, **kwargs):
        async with httpx.AsyncClient(transport=self.transport, timeout=10, follow_redirects=False, trust_env=False) as client:
            async with client.stream(method, url, **kwargs) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 131072:
                        raise ValueError("Provider response too large")
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError("Invalid provider response")
        return document

    async def _provider(self):
        async with self.discovery_lock:
            if self.discovery and time.monotonic() < self.discovery_expiry:
                return self.discovery
            document = await self._request_json("GET", self.auth.issuer.rstrip("/") + "/.well-known/openid-configuration")
            if document.get("issuer") != self.auth.issuer or document.get("jwks_uri") != self.auth.jwks_url:
                raise ValueError("Provider identity does not match pinned configuration")
            for key in ("authorization_endpoint", "token_endpoint"):
                value = document.get(key)
                if not isinstance(value, str):
                    raise ValueError("Provider endpoint missing")
                https_url(value, key)
                if origin_of(value) != origin_of(self.auth.issuer):
                    raise ValueError("Provider endpoints must share the configured issuer origin")
            if "S256" not in document.get("code_challenge_methods_supported", []):
                raise ValueError("Provider must advertise PKCE S256")
            if "client_secret_post" not in document.get("token_endpoint_auth_methods_supported", []):
                raise ValueError("Provider must support configured confidential client authentication")
            if type(document.get("authorization_response_iss_parameter_supported", False)) is not bool:
                raise ValueError("Provider issuer-response support must be boolean")
            self.discovery, self.discovery_expiry = document, time.monotonic() + 300
            return document

    async def _session(self, request):
        self._prune()
        sid = request.cookies.get(SESSION_COOKIE, "")
        session = self.sessions.get(sid)
        if not session:
            return None, None
        token = await self.verifier.verify_token(session["token"])
        if not token or not token.subject or not WEB_SCOPES.issubset(token.scopes):
            self.sessions.pop(sid, None)
            return None, None
        return session, token

    async def landing(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)

        return HTMLResponse(home(self.config.policies is not None).replace("__COMMUNITY_MCP__", escape(self.config.origin)+"/mcp"), headers={**HEADERS, "Content-Security-Policy":HEADERS["Content-Security-Policy"]+"; script-src 'self'"})

    async def support(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)
        from .webui import render_support_page
        return HTMLResponse(theme(render_support_page(policies_available=self.config.policies is not None)), headers=HEADERS)

    async def policy(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)
        kind = request.url.path.lstrip('/')
        if self.config.policies is None or kind not in ('privacy', 'terms'):
            return HTMLResponse('Not found', status_code=404, headers=HEADERS)
        page=render_policy_page(self.config.policies,kind)
        return HTMLResponse(theme(page), headers=HEADERS)

    async def identity_asset(self, request):
        name = request.path_params["filename"]
        files = {"idemind.png":"image/png","inter.ttf":"font/ttf"}
        if name not in files:
            return Response(status_code=404, headers=HEADERS)
        return FileResponse(Path(__file__).with_name("static") / name, media_type=files[name], headers={**HEADERS,"Cache-Control":"public, max-age=3600"})

    async def brand_art(self, request):
        image = Path(__file__).with_name("static") / "idemind-typographic-head.webp"
        return FileResponse(image, media_type="image/webp", headers={**HEADERS, "Cache-Control": "public, max-age=3600"})

    async def brand_logo(self, request):
        from .webui import IDEMIND_LOGO_SVG
        return Response(IDEMIND_LOGO_SVG, media_type="image/svg+xml",
                        headers={**HEADERS, "Cache-Control": "public, max-age=3600"})

    async def account(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)
        session, token = await self._session(request)
        return self._html(signed_in=bool(session), csrf_token=session["csrf"] if session else None,
                          access_state=await run_blocking(self.registry.access_state, token.subject) if session else None)

    def preview_session_valid(self, request, session):
        return (self.sessions.get(request.cookies.get(SESSION_COOKIE, "")) is session
                and session["expires"] > time.time())

    async def preview(self,request):
        from .service import Principal, ServiceError, dispatch
        from .store import BrainStoreError
        import base64,hashlib
        deny=lambda:Response(status_code=404,headers=HEADERS)
        key=request.query_params.get("id","")
        if not self._host_ok(request) or not re.fullmatch("artifact_[a-f0-9]{32}",key):return deny()
        session,token=await self._session(request)
        if not session or token.subject!=session["subject"]:return deny()
        if not self.preview_budget.allow(token.subject):return Response(status_code=429,headers=HEADERS)
        def read():
            from .storage import guarded_preview
            def admitted(recheck):
                access=self.registry.access_state(token.subject)
                if access["status"]!="active" or access["revision"]!=session["access_revision"]:return deny()
                result=dispatch(self.db_path,Principal(token.subject,frozenset(token.scopes)),"get_artifact_preview_page",{"artifact_id":key,"page_index":1})
                if result["artifact_id"]!=key or result["mime_type"] not in ("image/png","image/jpeg"):return deny()
                raw=base64.b64decode(result["content_base64"],validate=True)
                if len(raw)!=result["byte_size"] or hashlib.sha256(raw).hexdigest()!=result["preview_sha256"]:return deny()
                from .spending import traffic
                if not traffic.allow("preview",token.subject,len(raw),db=self.db_path):return Response(status_code=429,headers=HEADERS)
                return Response(raw,media_type=result["mime_type"],headers={**HEADERS,"Cross-Origin-Resource-Policy":"same-origin"})
            return guarded_preview(self.registry, admitted, actor=token.subject,
                                   valid=lambda: self.preview_session_valid(request, session))
        from .storage import PreviewBusy
        try:return await run_blocking(read)
        except PreviewBusy:return Response(status_code=429,headers={**HEADERS,"Retry-After":"2"})
        except (ValueError,KeyError,BrainStoreError,ServiceError):return deny()

    async def activity(self, request):
        from .activity_page import render_activity
        from .service import Principal, ServiceError, dispatch
        from .store import BrainStoreError, connection_identifiers
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)
        query = request.query_params
        lang = "en"
        days = query.get("days", "30")
        zone = query.get("tz", "UTC")
        if (lang not in {"en", "tr"} or days not in {"7", "14", "30"}
                or not re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", zone)):
            return self._html(message="Choose a supported period, language and IANA time zone.", status=400)
        try:
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            return self._html(message="Unknown time zone. Choose an IANA name such as Europe/Istanbul.", status=400)
        session, token = await self._session(request)
        if not session:
            return self._redirect("/account/login?" + urlencode({"view":"activity", "lang":lang, "days":days, "tz":zone}))

        def read():
            with self.registry.admission():
                access = self.registry.access_state(token.subject)
                if access["status"] != "active" or access["revision"] != session["access_revision"]:
                    return None
                principal = Principal(token.subject, frozenset(token.scopes))
                report = dispatch(self.db_path, principal, "get_process_metrics", {"days": int(days), "timezone_name": zone})
                recent=[]
                try:
                    artifacts=dispatch(self.db_path,principal,"list_artworks",{"limit":16})
                    recent=[{"id":a["id"],"name":a["name"]} for a in artifacts["items"] if a.get("saved_preview_available")][:4]
                except (BrainStoreError,ServiceError):
                    pass
                return report, connection_identifiers(principal.tenant_id)[1],recent

        if not self.budget.allow("activity:" + token.subject):
            return self._html(message="Please wait a minute before refreshing activity.", status=429)
        try:
            activity = await run_blocking(read)
        except (BrainStoreError, ServiceError):
            return self._html(message="Activity could not be read. Try again from your account.", status=503)
        if activity is None:
            return self._html(message="Activity is unavailable for this session. Open your account to check access.", status=403)
        report, account_code, recent = activity
        from .studio.library import enabled
        page=theme(render_activity(report, lang=lang, account_code=account_code,recent=recent))
        if enabled():page=page.replace('<a href="/support">','<a href="/studio">Review designs ↗</a><a href="/support">',1)
        return HTMLResponse(page, headers={
            **HEADERS, "Content-Security-Policy": HEADERS["Content-Security-Policy"] + "; script-src 'self'; connect-src 'none'"})

    async def login(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400)
        review = request.query_params.getlist("review")
        if review and review != ["1"]:
            return self._html(message="Invalid sign-in option.", status=400)
        if review and not self.config.review_connection:
            return self._html(message="Review sign-in is not configured.", status=404)
        self._prune()
        # Global mode deliberately makes no claim about the client's IP. A single
        # process-wide bucket cannot be reset with a new peer or forwarded header.
        login_key = "global" if self.config.login_rate_mode == "global" else (
            request.client.host if request.client else "unknown")
        if not self.login_budget.allow(login_key) or len(self.pending) >= 2000:
            return self._html(message="Please wait a minute before signing in again.", status=429)
        try:
            provider = await self._provider()
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return self._html(message="Sign-in is temporarily unavailable. Please try again later.", status=503)
        old = request.cookies.get(LOGIN_COOKIE, "")
        self.pending.pop(old, None)
        login_id, state, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.pending[login_id] = {"state": state, "verifier": verifier, "expires": time.time() + 600,
                                  "require_issuer": provider.get("authorization_response_iss_parameter_supported", False)}
        if request.query_params.get("view") == "studio":
            self.pending[login_id]["after_login"] = "/studio"
        if request.query_params.get("view") == "activity":
            options = {key: request.query_params[key][:64] for key in ("lang", "days", "tz") if key in request.query_params}
            self.pending[login_id]["after_login"] = "/account/activity?" + urlencode(options)
        parameters = {"response_type": "code", "client_id": self.config.client_id,
                      "redirect_uri": self.config.callback, "scope": "design:read design:memory",
                      "resource": self.auth.audience, "audience": self.auth.audience,
                      "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
        if review:
            parameters.update(connection=self.config.review_connection, prompt="login")
        response = self._redirect(provider["authorization_endpoint"] + "?" + urlencode(parameters))
        self._cookie(response, LOGIN_COOKIE, login_id, 600)
        return response

    async def callback(self, request):
        if not self._host_ok(request):
            return self._html(message="Open the configured Idemind address.", status=400,
                              referrer_policy="no-referrer")
        self._prune()
        pending = self.pending.pop(request.cookies.get(LOGIN_COOKIE, ""), None)
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        issuers = request.query_params.getlist("iss")
        issuer_valid = (issuers == [self.auth.issuer] if issuers else not (pending or {}).get("require_issuer", False))
        valid = (pending and len(request.query_params.getlist("state")) == 1
                 and len(request.query_params.getlist("code")) == 1
                 and isinstance(state, str) and secrets.compare_digest(state.encode(), pending["state"].encode())
                 and 1 <= len(code) <= 4096 and "error" not in request.query_params and issuer_valid)
        if not valid:
            response = self._html(message="Sign-in expired or could not be verified. Please start again.", status=400,
                                  referrer_policy="no-referrer")
            self._clear(response, LOGIN_COOKIE)
            return response
        try:
            provider = await self._provider()
            document = await self._request_json("POST", provider["token_endpoint"], data={
                "grant_type": "authorization_code", "client_id": self.config.client_id,
                "client_secret": self.config.client_secret, "code": code,
                "code_verifier": pending["verifier"], "redirect_uri": self.config.callback})
            raw_token = document.get("access_token")
            if not isinstance(document.get("token_type"), str) or document["token_type"].lower() != "bearer" or not isinstance(raw_token, str):
                raise ValueError("Provider did not issue a bearer token")
            token = await self.verifier.verify_token(raw_token)
            if (not token or not token.subject or not WEB_SCOPES.issubset(token.scopes)
                    or not token.expires_at or token.expires_at <= time.time()):
                raise ValueError("Provider token invalid or scopes missing")
            access_state = await run_blocking(self.registry.access_state, token.subject)
            if len(self.sessions) >= 2000:
                raise ValueError("Session capacity reached")
            self.sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
            sid = secrets.token_urlsafe(32)
            expiry = min(token.expires_at, time.time() + 1800)
            self.sessions[sid] = {"token": raw_token, "csrf": secrets.token_urlsafe(32), "expires": expiry,
                                  "subject": token.subject,
                                  "access_revision": access_state["revision"]}
            response = self._redirect(pending.get("after_login", "/account"))
            self._cookie(response, SESSION_COOKIE, sid, max(1, int(expiry - time.time())))
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            response = self._html(message="Sign-in could not finish. Please try again.", status=400,
                                  referrer_policy="no-referrer")
        self._clear(response, LOGIN_COOKIE)
        return response

    async def action(self, request):
        if not self._host_ok(request) or request.headers.get("origin") != self.config.origin:
            return self._html(message="This action must start from your Idemind account page.", status=403)
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
            return self._html(message="Unsupported form submission.", status=415)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 8192:
                return self._html(message="Form is too large.", status=413)
        try:
            form = parse_qs(raw.decode("utf-8"), strict_parsing=True, max_num_fields=8)
        except (UnicodeError, ValueError):
            return self._html(message="Invalid form submission.", status=400)
        session, token = await self._session(request)
        if not session:
            return self._html(message="Please sign in again before continuing.", status=401)
        csrf = form.get("csrf", [])
        if len(csrf) != 1 or not secrets.compare_digest(csrf[0].encode(), session["csrf"].encode()):
            return self._html(message="This form expired. Open your account page and try again.", status=403)
        action = request.url.path.rsplit("/", 1)[-1]
        if action not in {"logout", "disconnect"} and not self.budget.allow(token.subject):
            return self._html(message="Please wait a minute before trying again.", status=429)
        if action == "export":
            from .store import BrainStoreError
            try:
                data = await run_blocking(self.registry.export_tenant, token.subject)
            except BrainStoreError as exc:
                status, message = {
                    "access_deleted": (403, "Account access remains closed."),
                    "export_requires_file_paging": (409, "This archive requires a full verified media backup."),
                }.get(exc.code, (503, "Could not verify the complete archive. Try again after storage access is restored."))
                return self._html(signed_in=True, csrf_token=session["csrf"], status=status,
                                  message=message, access_state=await run_blocking(self.registry.access_state, token.subject))
            return await run_blocking(JSONResponse, data, headers={**HEADERS, "Content-Disposition": 'attachment; filename="idemind-export.json"'})
        if action == "resume":
            revisions = form.get("access_revision", [])
            if len(revisions) != 1 or not revisions[0].isascii() or not revisions[0].isdigit() or len(revisions[0]) > 18:
                return self._html(message="Open your account page before resuming access.", status=400)
            if session.get("access_revision") != int(revisions[0]):
                return self._html(message="Sign in again after access was paused before resuming it.", status=409)
            try:
                state = await run_blocking(self.registry.resume, token.subject, int(revisions[0]))
            except AccessHoldError as exc:
                return self._html(signed_in=True, csrf_token=session["csrf"], message=str(exc), status=409,
                                  access_state=await run_blocking(self.registry.access_state, token.subject))
            session["access_revision"] = state["revision"]
            return self._html(signed_in=True, csrf_token=session["csrf"], access_state=state,
                              message="MCP access resumed. Existing authorized connections can continue.")
        if action == "delete":
            if form.get("confirmation") != ["DELETE"]:
                return self._html(signed_in=True, csrf_token=session["csrf"],
                                  message="Type DELETE to confirm deleting your Idemind records.", status=400)
            from .store import BrainStoreError
            try:
                await run_blocking(self.registry.delete_tenant, token.subject)
            except BrainStoreError as exc:
                if exc.code != "media_erasure_pending":
                    raise
                return self._html(signed_in=True, csrf_token=session["csrf"], status=503,
                                  message="Access remains closed. Archive deletion is pending. Retry after archive access is restored.",
                                  access_state=await run_blocking(self.registry.access_state, token.subject))
            message = "Your Idemind records were deleted and MCP access stays closed for this account. Local files, provider accounts and external backups are separate."
        elif action == "disconnect":
            await run_blocking(self.registry.hold, token.subject, "paused")
            message = "MCP access is paused. Sign in to your account and choose Resume access to allow existing connections again."
        else:
            message = "You signed out of this browser session."
        if action in {"delete", "disconnect"}:
            for sid in list(self.sessions):
                if self.sessions[sid]["subject"] == token.subject:
                    del self.sessions[sid]
        else:
            self.sessions.pop(request.cookies.get(SESSION_COOKIE, ""), None)
        response = self._html(message=message)
        self._clear(response, SESSION_COOKIE)
        return response

    def routes(self):
        from .studio.http import routes as studio_routes
        routes = studio_routes(self) + [Route("/account/preview",self.preview),Route("/", self.landing), Route("/support", self.support), Route("/assets/idemind-typographic-head.webp", self.brand_art),
                  Route("/assets/idemind-logo.svg", self.brand_logo), Route("/account", self.account),
                  Route("/account/activity", self.activity),
                  Route("/account/login", self.login), Route("/account/callback", self.callback), Route("/assets/{filename}", self.identity_asset)]
        if self.config.policies is not None:
            routes.extend([Route('/privacy', self.policy), Route('/terms', self.policy)])
        return routes + [Route("/account/" + action, self.action, methods=["POST"])
                         for action in ("export", "delete", "disconnect", "resume", "logout")]
