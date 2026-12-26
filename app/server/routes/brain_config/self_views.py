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

def register_self_views_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    def _self_model_schedule_dict() -> dict[str, Any]:
        ac = runtime.config.app.autonomy
        return {
            "enabled": bool(getattr(ac, "sleep_consolidate_enabled", True)),
            "mode": str(getattr(ac, "sleep_consolidate_mode", "interval") or "interval"),
            "interval_hours": float(getattr(ac, "sleep_consolidate_interval_hours", 6.0) or 6.0),
            "daily_time": str(getattr(ac, "sleep_consolidate_time", "03:30") or "03:30"),
        }

    @app.get("/api/self_model")
    async def get_self_model() -> dict[str, Any]:
        return {"ok": True, **runtime.self_model.state_dict(), "schedule": _self_model_schedule_dict()}

    @app.put("/api/self_model")
    async def put_self_model(payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "save_markdown").strip().lower()
        try:
            if action == "save_markdown":
                st = runtime.self_model.save_markdown(str(payload.get("content") or ""), source="owner_webui")
            elif action in ("lock", "unlock"):
                st = runtime.self_model.set_section_lock(str(payload.get("section") or ""), action == "lock")
            elif action == "update_schedule":
                next_cfg = runtime.config.app.model_copy(deep=True)
                if "enabled" in payload:
                    next_cfg.autonomy.sleep_consolidate_enabled = bool(payload["enabled"])
                if "mode" in payload:
                    next_cfg.autonomy.sleep_consolidate_mode = str(payload["mode"] or "interval")
                if "interval_hours" in payload:
                    next_cfg.autonomy.sleep_consolidate_interval_hours = float(payload["interval_hours"] or 6.0)
                if "daily_time" in payload:
                    next_cfg.autonomy.sleep_consolidate_time = str(payload["daily_time"] or "03:30")
                next_cfg = AppConfig.model_validate(next_cfg.model_dump(mode="json"))
                runtime.config.save_app(next_cfg)
                st = runtime.self_model.state_dict()
            elif action == "add_belief":
                res = runtime.self_model.apply_deltas(
                    [
                        {
                            "op": "add",
                            "section": str(payload.get("section") or "identity"),
                            "statement": str(payload.get("statement") or ""),
                            "trigger": str(payload.get("trigger") or ""),
                        }
                    ],
                    summary="主人手动新增自我信念",
                    source="owner_webui",
                )
                if not res.get("changed"):
                    raise HTTPException(status_code=400, detail="内容被安全护栏拦截或为空")
                st = runtime.self_model.state_dict()
            else:
                raise HTTPException(status_code=400, detail=f"不支持的操作: {action}")
        except HTTPException:
            raise
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="self_model_updated")
        return {"ok": True, **st, "schedule": _self_model_schedule_dict()}

    @app.post("/api/self_model/consolidate")
    async def consolidate_self_model(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        from app.llm.router import llm_flow_scope

        body = payload or {}
        mode = str(body.get("mode") or "sleep").strip().lower()
        if mode == "resync":
            res = await runtime.self_model.ensure_bootstrapped(
                persona_store=runtime.persona_store,
                self_notes=runtime.self_notes,
                self_timeline=runtime.self_timeline,
                force=True,
            )
            return {"ok": True, "result": res, "self_model": runtime.self_model.state_dict()}
        engine = getattr(runtime, "heartflow", None)
        if engine is None:
            raise HTTPException(status_code=503, detail="引擎尚未启动，无法执行睡眠整合")
        tid = f"sleep_{uuid.uuid4().hex[:8]}"
        # 走串行化入口：与定时循环共用一把锁，避免两路同时写 SELF.md。
        with llm_flow_scope(tid, stream_id="autonomy:self", stream_name="睡眠期 SELF.md 整合", trigger_type="sleep_consolidate"):
            res = await engine.run_sleep_consolidate(force_compile=True)
        return {"ok": True, "result": res, "self_model": runtime.self_model.state_dict()}

    @app.post("/api/self_model/rollback")
    async def rollback_self_model(payload: dict[str, Any]) -> dict[str, Any]:
        ver = int(payload.get("version") or 0)
        if ver <= 0:
            raise HTTPException(status_code=400, detail="请指定有效版本号")
        try:
            st = runtime.self_model.rollback(ver, source="owner_webui")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="self_model_rollback")
        return {"ok": True, **st}

    @app.delete("/api/self_model/beliefs/{belief_id}")
    async def delete_self_model_belief(belief_id: str) -> dict[str, Any]:
        ok = runtime.self_model.delete_belief(belief_id, source="owner_webui")
        if not ok:
            raise HTTPException(status_code=404, detail="自我信念不存在")
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="self_model_belief_deleted")
        return {"ok": True, **runtime.self_model.state_dict()}

    @app.post("/api/self_model/beliefs/{belief_id}/restore")
    async def restore_self_model_belief(belief_id: str) -> dict[str, Any]:
        ok = runtime.self_model.restore_belief(belief_id, source="owner_webui")
        if not ok:
            raise HTTPException(status_code=404, detail="未找到可恢复的已退役自我信念")
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="self_model_belief_restored")
        return {"ok": True, **runtime.self_model.state_dict()}

    @app.get("/api/brain/expressions")
    async def list_expression_patterns(limit: int = 80) -> dict[str, Any]:
        rows = await runtime.db.fetchall(
            """
            SELECT pattern_id, situation, style_sample, scope_stream_id, score, created_at
            FROM expression_patterns
            ORDER BY score DESC, created_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        )
        return {"ok": True, "items": rows}

    @app.post("/api/brain/expressions")
    async def add_expression_pattern(payload: dict[str, Any]) -> dict[str, Any]:
        import time as _time
        import uuid as _uuid

        sit = str(payload.get("situation") or "").strip()[:48]
        smp = str(payload.get("style_sample") or "").strip()[:60]
        scope = str(payload.get("scope_stream_id") or "global").strip()[:64] or "global"
        score = max(0.1, min(1.0, float(payload.get("score") or 0.85)))
        if not sit or not smp:
            raise HTTPException(status_code=400, detail="情境/黑话词条与回复内容不能为空")
        pid = f"exp_{_uuid.uuid4().hex[:10]}"
        await runtime.db.execute(
            """
            INSERT INTO expression_patterns (pattern_id, situation, style_sample, scope_stream_id, score, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (pid, sit, smp, scope, score, int(_time.time() * 1000)),
        )
        return {"ok": True, "pattern_id": pid}

    @app.delete("/api/brain/expressions/{pattern_id}")
    async def delete_expression_pattern(pattern_id: str) -> dict[str, Any]:
        await runtime.db.execute("DELETE FROM expression_patterns WHERE pattern_id = ?", (pattern_id,))
        return {"ok": True}

    @app.get("/api/usage")
    async def get_usage(hours: int = 24) -> dict[str, Any]:
        return {"items": await runtime.usage.summary(hours=hours)}

    @app.get("/api/logs")
    async def get_logs(limit: int = 200) -> dict[str, Any]:
        # 日志不再砍到一行十几个字：前端要能看清完整报错与时序
        items = list(runtime.logs)[-max(1, min(500, limit)) :]
        items.reverse()
        return {"items": items}

    @app.post("/api/logs/clear")
    async def clear_logs() -> dict[str, Any]:
        runtime.logs.clear()
        return {"ok": True}
