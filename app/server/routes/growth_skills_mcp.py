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

def register_growth_skills_mcp_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/growth/config")
    async def get_growth_config() -> dict[str, Any]:
        return {"ok": True, "config": runtime.config.app.growth.model_dump()}

    @app.put("/api/growth/config")
    async def put_growth_config(payload: dict[str, Any]) -> dict[str, Any]:
        next_cfg = runtime.config.app.model_copy(deep=True)
        g = next_cfg.growth
        for bk in ("proposal_review_required", "critic_enabled", "skills_enabled"):
            if bk in payload:
                setattr(g, bk, bool(payload[bk]))
        for ik, lo, hi in (
            ("min_evidence_count", 0, 20),
            ("min_distinct_days", 0, 14),
            ("skill_max_index_items", 1, 40),
            ("skill_auto_demote_corrections", 1, 20),
        ):
            if ik in payload and payload[ik] is not None:
                try:
                    setattr(g, ik, max(lo, min(hi, int(payload[ik]))))
                except (TypeError, ValueError):
                    pass
        runtime.config.save_app(next_cfg)
        return {"ok": True, "config": next_cfg.growth.model_dump()}

    @app.get("/api/growth/proposals")
    async def list_growth_proposals(status: str = "pending", kind: str = "", limit: int = 50) -> dict[str, Any]:
        items = await runtime.growth_proposals.list_proposals(status=status, kind=kind, limit=limit)
        pending = await runtime.growth_proposals.count_pending()
        return {
            "ok": True,
            "items": items,
            "pending_count": pending,
            "config": runtime.config.app.growth.model_dump(),
        }

    @app.post("/api/growth/proposals")
    async def create_growth_proposal(payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or "self_belief").strip()
        if kind not in ("self_belief", "skill_create", "skill_update"):
            raise HTTPException(status_code=400, detail="kind 仅支持 self_belief / skill_create / skill_update")
        res = await runtime.growth_proposals.submit_proposal(
            kind=kind,
            title=str(payload.get("title") or "手动成长提案"),
            summary=str(payload.get("summary") or ""),
            payload=dict(payload.get("payload") or {}),
            evidence_msg_ids=[str(x) for x in (payload.get("evidence_msg_ids") or []) if str(x).strip()],
            source=str(payload.get("source") or "owner_webui"),
            source_scope=str(payload.get("source_scope") or ""),
            current_self_md=runtime.self_model.render_markdown(),
        )
        return res

    @app.post("/api/growth/proposals/{proposal_id}/approve")
    async def approve_growth_proposal(proposal_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        edited = payload.get("payload") if isinstance(payload, dict) and isinstance(payload.get("payload"), dict) else None
        res = await runtime.growth_proposals.approve_proposal(
            proposal_id,
            self_model=runtime.self_model,
            skill_store=runtime.skill_store,
            self_notes_store=runtime.self_notes,
            edited_payload=edited,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "批准失败"))
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="growth_proposal_approved")
        return res

    @app.post("/api/growth/proposals/{proposal_id}/reject")
    async def reject_growth_proposal(proposal_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        reason = str(payload.get("reason") or "") if isinstance(payload, dict) else ""
        res = await runtime.growth_proposals.reject_proposal(proposal_id, reason=reason)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "提案不存在"))
        return res

    @app.get("/api/skills")
    async def list_skills_api(include_archived: bool = True) -> dict[str, Any]:
        items = await runtime.skill_store.list_skills(include_archived=include_archived)
        return {
            "ok": True,
            "skills_dir": str(runtime.skill_store.skills_dir),
            "enabled": bool(runtime.config.app.growth.skills_enabled),
            "items": [
                {**s.to_dict(include_body=True), "history_versions": runtime.skill_store.list_history(s.skill_id)}
                for s in items
            ],
        }

    @app.post("/api/skills")
    async def save_skill_api(payload: dict[str, Any]) -> dict[str, Any]:
        res = await runtime.skill_store.save_skill(
            skill_id=str(payload.get("skill_id") or ""),
            name=str(payload.get("name") or ""),
            description=str(payload.get("description") or ""),
            when_to_use=str(payload.get("when_to_use") or ""),
            body=str(payload.get("body") or ""),
            allowed_tiers=payload.get("allowed_tiers") if isinstance(payload.get("allowed_tiers"), list) else None,
            status=str(payload.get("status") or "active"),
            source="owner_webui",
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "保存技能失败"))
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="skill_updated")
        return res

    @app.post("/api/skills/seed_templates")
    async def seed_starter_skills_api() -> dict[str, Any]:
        res = await runtime.skill_store.seed_starter_templates()
        if res.get("created") and getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="skill_templates_seeded")
        return res

    @app.post("/api/skills/{skill_id}/status")
    async def set_skill_status_api(skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        res = await runtime.skill_store.set_status(skill_id, str(payload.get("status") or "active"))
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "更新失败"))
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="skill_status_changed")
        return res

    @app.post("/api/skills/{skill_id}/feedback")
    async def feedback_skill_api(skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        res = await runtime.skill_store.record_feedback(
            skill_id,
            helpful=bool(payload.get("helpful", True)),
            auto_archive=bool(payload.get("auto_archive", False)),
        )
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "记录反馈失败"))
        return res

    @app.post("/api/skills/{skill_id}/rollback")
    async def rollback_skill_api(skill_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            ver = int(payload.get("version") or 0)
        except (TypeError, ValueError):
            ver = 0
        if ver <= 0:
            raise HTTPException(status_code=400, detail="请指定有效版本号")
        res = await runtime.skill_store.rollback(skill_id, ver)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "回滚失败"))
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="skill_rolled_back")
        return res

    @app.get("/api/mcp/servers")
    async def list_mcp_servers_api() -> dict[str, Any]:
        return {"ok": True, **runtime.mcp_manager.snapshot()}

    @app.put("/api/mcp/enabled")
    async def toggle_mcp_global_api(payload: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(payload.get("enabled", True))
        next_cfg = runtime.config.app.model_copy(deep=True)
        next_cfg.mcp.enabled = enabled
        runtime.config.save_app(next_cfg)
        if enabled:
            await runtime.mcp_manager.start_all()
        else:
            await runtime.mcp_manager.stop_all()
        return {"ok": True, **runtime.mcp_manager.snapshot()}

    @app.post("/api/mcp/servers")
    async def upsert_mcp_server_api(payload: dict[str, Any]) -> dict[str, Any]:
        sid = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(payload.get("server_id") or "").strip()).strip("_")[:36]
        if not sid:
            raise HTTPException(status_code=400, detail="server_id 不能为空")
        next_cfg = runtime.config.app.model_copy(deep=True)
        existing = next((s for s in next_cfg.mcp.servers if s.server_id == sid), None)
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        if existing is not None:
            old_headers = dict(existing.headers or {})
            rebuilt_headers: dict[str, str] = {}
            for k, v in raw_headers.items():
                sk = str(k)
                sv = str(v)
                if _is_masked(sv):
                    if sk in old_headers:
                        rebuilt_headers[sk] = old_headers[sk]
                else:
                    rebuilt_headers[sk] = sv
            raw_headers = rebuilt_headers
        raw_env = payload.get("env") if isinstance(payload.get("env"), dict) else {}
        if existing is not None:
            old_env = dict(existing.env or {})
            rebuilt_env: dict[str, str] = {}
            for k, v in raw_env.items():
                sk = str(k)
                sv = str(v)
                if _is_masked(sv):
                    if sk in old_env:
                        rebuilt_env[sk] = old_env[sk]
                else:
                    rebuilt_env[sk] = sv
            raw_env = rebuilt_env

        args_val = payload.get("args")
        if isinstance(args_val, str):
            args_list = [x for x in args_val.split() if x]
        elif isinstance(args_val, list):
            args_list = [str(x) for x in args_val if str(x)]
        else:
            args_list = list(existing.args) if existing is not None else []

        tiers_val = payload.get("allowed_tiers")
        if not isinstance(tiers_val, list) or not tiers_val:
            tiers_val = list(existing.allowed_tiers) if existing is not None else ["owner_private"]

        srv_cfg = MCPServerConfig(
            server_id=sid,
            name=str(payload.get("name") or sid).strip()[:64],
            enabled=bool(payload.get("enabled", True)),
            transport=str(payload.get("transport") or "stdio"),
            command=str(payload.get("command") or "").strip(),
            args=args_list,
            env=raw_env,
            url=str(payload.get("url") or "").strip(),
            headers=raw_headers,
            timeout_sec=max(2.0, min(120.0, float(payload.get("timeout_sec") or 20.0))),
            allowed_tiers=[str(x) for x in tiers_val if str(x)],
            read_only=bool(payload.get("read_only", False)),
            deferred=bool(payload.get("deferred", True)),
        )
        next_cfg.mcp.servers = [s for s in next_cfg.mcp.servers if s.server_id != sid] + [srv_cfg]
        runtime.config.save_app(next_cfg)
        conn_res: dict[str, Any] = {"ok": True}
        if srv_cfg.enabled and next_cfg.mcp.enabled:
            conn_res = await runtime.mcp_manager.connect_server(sid)
        else:
            await runtime.mcp_manager.disconnect_server(sid)
        return {"ok": True, "connect": conn_res, **runtime.mcp_manager.snapshot()}

    @app.delete("/api/mcp/servers/{server_id}")
    async def delete_mcp_server_api(server_id: str) -> dict[str, Any]:
        await runtime.mcp_manager.disconnect_server(server_id)
        next_cfg = runtime.config.app.model_copy(deep=True)
        next_cfg.mcp.servers = [s for s in next_cfg.mcp.servers if s.server_id != server_id]
        runtime.config.save_app(next_cfg)
        return {"ok": True, **runtime.mcp_manager.snapshot()}

    @app.post("/api/mcp/servers/{server_id}/connect")
    async def connect_mcp_server_api(server_id: str) -> dict[str, Any]:
        res = await runtime.mcp_manager.connect_server(server_id)
        return {**res, **runtime.mcp_manager.snapshot()}

    @app.post("/api/mcp/servers/{server_id}/disconnect")
    async def disconnect_mcp_server_api(server_id: str) -> dict[str, Any]:
        await runtime.mcp_manager.disconnect_server(server_id)
        return {"ok": True, **runtime.mcp_manager.snapshot()}
