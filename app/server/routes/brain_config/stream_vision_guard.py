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

from app.server.deps import RouterContext, _mask_deep, _safe_json_list, _like_escape, _is_masked
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate

class StreamVisionControlBody(BaseModel):
    action: str  # enable | disable | arm | disarm | sample_once | scan_text | update_settings
    window: str = ""
    fps: float | None = None
    allow_in_public_groups: bool | None = None
    blacklist_window_keywords: list[str] | None = None

def register_stream_vision_guard_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/plugins/stream_vision")
    async def get_stream_vision() -> dict[str, Any]:
        return {
            "info": runtime.stream_vision.info(),
            "config": runtime.config.app.plugins.stream_vision.model_dump(),
            "recent_events": runtime.stream_vision.read_events(limit=15),
            "recent_text": runtime.stream_vision.read_text_stream(limit=15),
            "last_svg": runtime.stream_vision.last_svg,
        }

    @app.post("/api/plugins/stream_vision/control")
    async def control_stream_vision(body: StreamVisionControlBody) -> dict[str, Any]:
        act = body.action
        sv = runtime.config.app.plugins.stream_vision
        if act == "enable":
            sv.enabled = True
            runtime.config.save_app(runtime.config.app)
            return {"ok": True, "enabled": True}
        if act == "disable":
            sv.enabled = False
            runtime.config.save_app(runtime.config.app)
            await runtime.stream_vision.disarm()
            return {"ok": True, "enabled": False}
        if act == "arm":
            sv.enabled = True
            runtime.config.save_app(runtime.config.app)
            return await runtime.stream_vision.arm(window=body.window, fps=body.fps)
        if act == "disarm":
            return await runtime.stream_vision.disarm()
        if act == "sample_once":
            return await runtime.stream_vision.sample_once(force_record=True)
        if act == "scan_text":
            return await runtime.stream_vision.scan_text_once()
        if act == "update_settings":
            if body.allow_in_public_groups is not None:
                sv.allow_in_public_groups = body.allow_in_public_groups
            if body.blacklist_window_keywords is not None:
                sv.blacklist_window_keywords = [str(k).strip() for k in body.blacklist_window_keywords if str(k).strip()]
            runtime.config.save_app(runtime.config.app)
            return {"ok": True, "config": sv.model_dump()}
        raise HTTPException(status_code=400, detail=f"未知 StreamVision 操作: {act}")

    # --- Guard & Config ---
    @app.get("/api/guard/status")
    async def guard_status() -> dict[str, Any]:
        return {
            "guard": runtime.config.app.guard.model_dump(),
            "risk_breaker": runtime.breaker.status_dict(),
            "onebot": runtime.qq_adapter.status_dict(),
            "pending_profile_approvals": [
                {k: v for k, v in item.items() if k != "target_uid"}
                | {"approval_id": uid}
                for uid, item in runtime.pending_profile_approvals.items()
            ],
        }

    @app.post("/api/guard/approvals/{approval_id}/approve")
    async def approve_profile(approval_id: str) -> dict[str, Any]:
        ok = runtime.approve_profile_lookup(approval_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到待审批请求")
        return {"ok": True}

    @app.post("/api/guard/approvals/{approval_id}/reject")
    async def reject_profile(approval_id: str) -> dict[str, Any]:
        if not runtime.reject_profile_lookup(approval_id):
            raise HTTPException(status_code=404, detail="未找到待审批请求")
        return {"ok": True}
