# -*- coding: utf-8 -*-
"""Local HTTP Facade serving the identical Prepare for Speech UI for DSH Right Sidebar & Browser/CLI fallback.

Respects DIY host/port configured via Advanced Mode (`config.json -> server_defaults`) as well as
CLI flags (`--host`, `--port`) and env vars (`PREPARE_FOR_SPEECH_HOST`, `PREPARE_FOR_SPEECH_PORT`).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from core import __version__
from core.state_store import StateStore, UI_DIST_HTML
from server.studio_service import StudioService

LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", re.IGNORECASE)
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}


def _extract_host_without_port(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end != -1 else h
    return h.split(":", 1)[0]


class ToolCallReq(BaseModel):
    tool: str
    args: dict[str, Any] = {}


def create_http_app(data_dir: str | None = None) -> FastAPI:
    svc = StudioService(data_dir)
    app = FastAPI(title="Prepare for Speech Local Web Panel", docs_url=None, redoc_url=None)
    allow_lan = os.environ.get("PREPARE_FOR_SPEECH_ALLOW_LAN", "").strip() == "1"
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r".*" if allow_lan else LOOPBACK_ORIGIN_RE.pattern,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
    )

    @app.middleware("http")
    async def loopback_security_guard(request: Request, call_next):
        if not allow_lan:
            req_host = _extract_host_without_port(request.headers.get("host", ""))
            if req_host and req_host not in ALLOWED_LOOPBACK_HOSTS:
                return JSONResponse({"ok": False, "error": "forbidden_host_header"}, status_code=403)
            origin = (request.headers.get("origin") or "").strip()
            if origin and not LOOPBACK_ORIGIN_RE.match(origin):
                return JSONResponse({"ok": False, "error": "forbidden_cross_origin"}, status_code=403)
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors 'self' http://127.0.0.1:* http://localhost:* http://[::1]:*",
        )
        return resp

    @app.get("/api/health")
    def health():
        srv = (svc.store.get_config().get("server_defaults") or {})
        return JSONResponse({
            "ok": True,
            "service": "prepare-for-speech-web",
            "version": __version__,
            "data_dir": str(svc.store.data_dir),
            "configured_host": srv.get("local_web_host", "127.0.0.1"),
            "configured_port": srv.get("local_web_port", 18560),
        })

    @app.post("/api/call")
    def call_tool(req: ToolCallReq):
        try:
            res = svc.dispatch_app_call(req.tool, req.args)
            return JSONResponse(res)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.get("/")
    def index():
        override = os.environ.get("PREPARE_FOR_SPEECH_APP_HTML") or os.environ.get("PPT_SPEECH_APP_HTML")
        html_path = Path(override) if override else UI_DIST_HTML
        if not html_path.exists():
            return HTMLResponse("<h3>Prepare for Speech UI not built yet.</h3>", status_code=503)
        return HTMLResponse(html_path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare for Speech Local HTTP Server")
    parser.add_argument("--host", default=None, help="Bind host (defaults to Advanced Mode server_defaults.local_web_host)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (defaults to Advanced Mode server_defaults.local_web_port)")
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args()

    store = StateStore(args.data_dir)
    srv = store.get_config().get("server_defaults") or {}
    host = args.host or os.environ.get("PREPARE_FOR_SPEECH_HOST") or str(srv.get("local_web_host") or "127.0.0.1")
    env_port = os.environ.get("PREPARE_FOR_SPEECH_PORT") or os.environ.get("PPT_SPEECH_STUDIO_PORT")
    port = args.port or (int(env_port) if env_port else int(srv.get("local_web_port") or 18560))

    app = create_http_app(args.data_dir)
    print(f"[prepare-for-speech] Listening on http://{host}:{port}/", flush=True)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
