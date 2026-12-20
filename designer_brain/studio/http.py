# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
import json
import secrets
from pathlib import Path

from starlette.responses import JSONResponse, HTMLResponse, Response
from starlette.routing import Route

from ..web import HEADERS
from ..account import RequestBudget, run_blocking
from . import library
from .meter import reserve

ROOT = Path(__file__).parent
SAFE = {
    **HEADERS,
    "Content-Security-Policy": HEADERS["Content-Security-Policy"]
    .replace("style-src 'unsafe-inline'", "style-src 'self' 'unsafe-inline'")
    .replace("img-src 'self'", "img-src 'self' blob:")
    + "; script-src 'self'; connect-src 'self'; object-src 'none'",
}


async def body(request, limit):
    data = bytearray()
    async for part in request.stream():
        if len(data) + len(part) > limit:
            raise ValueError("Too large")
        data.extend(part)
    return bytes(data)


def routes(web):
    if not library.enabled():
        return []
    db = web.db_path
    per_user = RequestBudget(120)
    external = RequestBudget(180)
    def deny(status=403):
        return JSONResponse({"error": "Request unavailable"}, status_code=status, headers=SAFE)

    async def asset(req):
        file = req.path_params["file"]
        if file not in ("studio.js", "studio.css"):
            return deny(404)
        return Response(
            (ROOT / file).read_bytes(),
            media_type="text/javascript" if file.endswith("js") else "text/css",
            headers=SAFE,
        )

    async def screen(req):
        if not web._host_ok(req):
            return deny()
        mode = req.url.path[1:]
        csrf = ""
        if mode == "studio":
            session, token = await web._session(req)
            if session:
                csrf = session["csrf"]
        html = (ROOT / "studio.html").read_text(encoding="utf8")
        return HTMLResponse(html.replace("{{csrf}}", csrf).replace("{{mode}}", mode), headers=SAFE)

    async def api(req):
        if (
            not web._host_ok(req)
            or req.headers.get("origin") != web.config.origin
            or req.headers.get("content-type") != "application/json"
        ):
            return deny()
        guest = req.url.path == "/review/actions"
        actor = None
        if guest:
            if not external.allow("guest"):
                return deny(429)
        else:
            session, token = await web._session(req)
            if (
                not session
                or session["subject"] != token.subject
                or not secrets.compare_digest(
                    session["csrf"].encode(), req.headers.get("x-csrf-token", "").encode()
                )
            ):
                return deny()
            actor = token.subject
            if not per_user.allow(actor):
                return deny(429)
        try:
            d = json.loads(await body(req, 4096 if guest else 160000))
            op = d["op"]
            if type(d) is not dict or type(op) is not str:
                return deny(400)
            def execute():
                if not reserve(db, actor or "guest", interactive=1):
                    return deny(429)
                if op == "image":
                    from ..storage import guarded_preview, PreviewBusy
                    def image(recheck):
                        if actor:
                            state = web.registry.access_state(actor)
                            if state["status"] != "active" or state["revision"] != session["access_revision"]:
                                return deny()
                        result = library.run(db, web.registry, actor, d, image_recheck=recheck)
                        return JSONResponse(result, headers=SAFE)
                    allowed = None if guest else lambda: web.preview_session_valid(req, session)
                    try:
                        return guarded_preview(web.registry, image, actor=actor, valid=allowed)
                    except PreviewBusy:
                        response = deny(429)
                        response.headers["Retry-After"] = "2"
                        return response
                with web.registry.admission():
                    if actor:
                        state = web.registry.access_state(actor)
                        if state["status"] != "active" or state["revision"] != session["access_revision"]:
                            return deny()
                    value = library.run(db, web.registry, actor, d)
                    return JSONResponse(value, status_code=409 if value.get("conflict") else 200, headers=SAFE)

            return await run_blocking(execute)
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError, AttributeError):
            return deny()
        except Exception:
            return deny(503)

    return [Route("/" + mode, screen) for mode in ("studio", "review")] + [
        Route("/studio/assets/{file}", asset),
        Route("/studio/actions", api, methods=["POST"]),
        Route("/review/actions", api, methods=["POST"]),
    ]
