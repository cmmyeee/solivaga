from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.adapters.web_chat import WebChatAdapter
from app.config import AppConfig, MCPServerConfig, ModelsConfig, _atomic_write_text, mask_account
from app.memory.vault import VaultSecurityError
from app.schemas import UnifiedMessageEvent
from app.server.auth import TOKEN_COOKIE, ConsoleAuth, install_access_log_redaction, origin_allowed

if TYPE_CHECKING:
    from app.runtime import SoulFlowRuntime

from app.server.deps import RouterContext, _is_masked, _mask_deep, _safe_json_list, _like_escape
from app.server.routes import register_all_routes
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate
from app.server.routes.chat_streams import ControlActionBody, StreamPatchBody, InterveneBody
from app.server.routes.memory_persons.memory import MemoryUnitPatchBody, MemoryFileSaveBody, PointerPatchBody, HotEpisodePatchBody
from app.server.routes.memory_persons.persons import PersonPatchBody
from app.server.routes.brain_config.stream_vision_guard import StreamVisionControlBody
from app.server.routes.brain_config.config_models import PersonaSaveBody, PromptSaveBody, ModelTestBody, ModelFetchBody
from app.server.routes.channels_qq import AnchorActionBody


def create_app(runtime: SoulFlowRuntime) -> FastAPI:
    # 文档页(/docs /redoc /openapi.json)不在 /api/ 前缀下、会被令牌中间件放行，
    # 等于把内部接口面公开成一个免令牌客户端；本地自用直接关掉。
    app = FastAPI(
        title="SoulFlow Brain Server",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    eff_host, eff_port, eff_cors = runtime.config.effective_server_bind()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=eff_cors,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Loopback console guard: every /api/* call needs the per-install token, and a foreign
    # Host header is refused so a rebound DNS name cannot act as a first-party origin.
    auth = ConsoleAuth(runtime.config.data_dir, host=eff_host, port=eff_port)
    install_access_log_redaction(auth.token)
    app.state.console_token = auth.token
    app.state.stop_anchor_on_exit = None
    _PUBLIC_PATHS = {"/", "/favicon.ico", "/api/health"}

    @app.middleware("http")
    async def console_guard(request: Request, call_next):
        if not auth.host_allowed(request.headers.get("host", "")):
            return JSONResponse({"detail": "Host 不在回环白名单内，已拒绝（防 DNS rebinding）"}, status_code=403)
        path = request.url.path
        if request.method == "OPTIONS" or path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        if path.startswith("/ws/") or path.startswith("/onebot/"):
            # WebSocket upgrades authenticate themselves (OneBot bearer token / /ws/live token).
            return await call_next(request)
        if not path.startswith("/api/"):
            return await call_next(request)

        if request.method not in ("GET", "HEAD") and not origin_allowed(request.headers.get("origin", ""), eff_cors):
            return JSONResponse({"detail": "跨域来源被拒绝"}, status_code=403)

        token = ConsoleAuth.token_from_request(dict(request.headers), request.query_params.get("token", ""))
        if not auth.token_matches(token):
            return JSONResponse({"detail": "缺少或无效的控制台令牌（X-SF-Token）"}, status_code=401)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        # 后注册的中间件在外层：401/403 这类提前返回的响应也会带上这些头。
        # 首页 `/` 免鉴权就把全权令牌交给页面，一旦被别的站点 iframe 套住，用户每次点击
        # 都会被代理成真实控制台操作（删记忆/杀 QQ/触发委派），所以必须拒绝被嵌入。
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            # 子模块的 import URL 里没有版本号，浏览器缓存住旧 js 就会和新入口错配；
            # 用 no-cache 让每次都用协商缓存（304），代价只有一次条件请求。
            response.headers.setdefault("Cache-Control", "no-cache, must-revalidate")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Content-Security-Policy",
            "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'",
        )
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        # 令牌可能出现 ?token= 里，别让它经 Referer 流向站外。
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    from app.server.deps import RouterContext
    from app.server.routes import register_all_routes

    register_all_routes(RouterContext(
        app=app,
        runtime=runtime,
        auth=auth,
        eff_host=eff_host,
        eff_port=eff_port,
        eff_cors=eff_cors,
    ))


    # --- Static WebUI Hosting ---
    web_dir = runtime.config.web_dir
    if web_dir.exists():
        @app.get("/")
        async def web_index() -> Response:
            html = (web_dir / "index.html").read_text(encoding="utf-8")
            # Hand the per-install console token to the SPA; no other path exposes it.
            inject = f'<script>window.__SF_TOKEN__ = "{auth.token}";</script>\n'
            if "</head>" in html:
                html = html.replace("</head>", inject + "</head>", 1)
            else:
                html = inject + html
            response = HTMLResponse(html, headers={"Cache-Control": "no-store"})
            # 同一来源的 <img src="/api/memes/.../raw"> 之类标签请求带不了自定义头，
            # 所以首屏同时下发 HttpOnly cookie，让图片/下载走 cookie 认领。
            response.set_cookie(
                TOKEN_COOKIE,
                auth.token,
                max_age=7 * 24 * 3600,
                path="/",
                httponly=True,
                samesite="strict",
            )
            return response

        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    return app
