from __future__ import annotations

import asyncio
import os
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.adapters.web_chat import WebChatAdapter
from app.config import AppConfig, MCPServerConfig, ModelsConfig, _atomic_write_text, mask_account
from app.memory.vault import VaultSecurityError
from app.schemas import UnifiedMessageEvent
from app.server.auth import TOKEN_COOKIE, ConsoleAuth, install_access_log_redaction, origin_allowed

if TYPE_CHECKING:
    from app.runtime import SoulFlowRuntime

from app.server.deps import RouterContext, _QQ_DIGITS_RE, _mask_deep, _like_escape, _is_masked
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate

def register_brain_views_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/brain/llm_flows")
    async def get_llm_flows(limit: int = 80, stage: str = "", turn_id: str = "") -> dict[str, Any]:
        hf_cfg = runtime.config.app.heartflow
        auto_cfg = runtime.config.app.autonomy
        vis_cfg = runtime.config.app.plugins.vision

        all_calls = runtime.router.list_flow_records(limit=100)
        stage_counts: dict[str, int] = {}
        for c in all_calls:
            st = str(c.get("stage") or "")
            stage_counts[st] = stage_counts.get(st, 0) + 1

        def _role_model(role_name: str) -> tuple[str, str]:
            p = runtime.router.resolve_provider(role_name)  # type: ignore[arg-type]
            if p is None:
                return "", ""
            return str(p.model or ""), str(p.name or p.id or "")

        p_mod, p_prov = _role_model("planner")
        c_mod, c_prov = _role_model("consolidator")
        v_mod, v_prov = _role_model("vision")

        pipeline = [
            {
                "id": "planner",
                "group": "chat",
                "step": "① 主脑 Planner 直出 + 工具",
                "name": "CognitivePlanner",
                "role": "planner",
                "enabled": bool(p_mod),
                "model": p_mod,
                "provider": p_prov,
                "prompt_keys": ["persona_core", "planner_rules", "planner_format"],
                "summary": (
                    f"T={float(getattr(hf_cfg, 'planner_temperature', 1.0))} · "
                    f"XML 分区 + 节奏色板/防回声自检 + 核心工具直发/tool_discover 按需展开 · "
                    f"工具循环(配置≤{hf_cfg.max_planner_tool_steps}步，普通群聊≤5步)直出最终气泡"
                ),
                "recent_count": stage_counts.get("planner", 0),
            },
            {
                "id": "vision_first_pass",
                "group": "side",
                "step": "② 入站看图",
                "name": "ImageCache Vision",
                "role": "vision",
                "enabled": bool(vis_cfg.enabled),
                "model": v_mod or p_mod,
                "provider": v_prov or p_prov,
                "prompt_keys": ["vision_first_pass"],
                "summary": "图片/GIF 入站后台生成客观视觉速记；角色/出处由主脑按需用 search_image 识别",
                "recent_count": stage_counts.get("vision_first_pass", 0),
            },
            {
                "id": "vision_read",
                "group": "side",
                "step": "③ 放大重读",
                "name": "vision_read 工具",
                "role": "vision",
                "enabled": bool(vis_cfg.enabled),
                "model": v_mod or p_mod,
                "provider": v_prov or p_prov,
                "prompt_keys": ["vision_detail_scene", "vision_ocr"],
                "summary": "Planner 按需放大/裁切/OCR 重读任意历史图片",
                "recent_count": stage_counts.get("vision_read", 0),
            },
            {
                "id": "consolidator",
                "group": "side",
                "step": "④ 记忆整编",
                "name": "MemoryConsolidator",
                "role": "consolidator",
                "enabled": bool(c_mod),
                "model": c_mod,
                "provider": c_prov,
                "prompt_keys": ["consolidator_side_products"],
                "summary": "后台按线程抽取原子事件、人物事实并纠正长期记忆",
                "recent_count": stage_counts.get("consolidator", 0),
            },
            {
                "id": "compaction_diary",
                "group": "side",
                "step": "⑤ 日记压缩",
                "name": "ContextCompaction",
                "role": "consolidator",
                "enabled": bool(c_mod or p_mod),
                "model": c_mod or p_mod,
                "provider": c_prov or p_prov,
                "prompt_keys": ["compaction_diary"],
                "summary": "超预算滑出窗口的旧消息压成第一人称经历日记",
                "recent_count": stage_counts.get("compaction_diary", 0),
            },
            {
                "id": "autonomy",
                "group": "side",
                "step": "⑥ 自主探索",
                "name": "Autonomy Loop",
                "role": "planner",
                "enabled": bool(auto_cfg.enabled),
                "model": p_mod,
                "provider": p_prov,
                "prompt_keys": ["persona_core", "autonomy_system"],
                "summary": "空闲时刷网学习新梗/硬新闻、证据复盘与沉淀自我笔记",
                "recent_count": stage_counts.get("autonomy", 0),
            },
            {
                "id": "constitution_gate",
                "group": "side",
                "step": "⑦ 宪法审校",
                "name": "Constitution Gate",
                "role": "consolidator",
                "enabled": bool(c_mod),
                "model": c_mod,
                "provider": c_prov,
                "prompt_keys": ["constitution_gate"],
                "summary": "审校人格演化改动是否冲突核心主干或引入 SOP/AI 腔",
                "recent_count": stage_counts.get("constitution_gate", 0),
            },
        ]

        filtered = runtime.router.list_flow_records(limit=limit, stage=stage, turn_id=turn_id)
        turns_map: dict[str, dict[str, Any]] = {}
        turn_order: list[str] = []
        for rec in filtered:
            tid = str(rec.get("turn_id") or rec.get("call_id") or "")
            masked_sid = _QQ_DIGITS_RE.sub("***", str(rec.get("stream_id") or ""))
            step_item = {**rec, "stream_id": masked_sid}
            if tid not in turns_map:
                turn_order.append(tid)
                turns_map[tid] = {
                    "turn_id": tid,
                    "stream_id": masked_sid,
                    "stream_name": str(rec.get("stream_name") or masked_sid or "后台任务"),
                    "trigger_type": str(rec.get("trigger_type") or rec.get("stage") or ""),
                    "started_at": int(rec.get("ts") or 0),
                    "total_latency_ms": 0,
                    "total_prompt_tokens": 0,
                    "total_cached_tokens": 0,
                    "total_completion_tokens": 0,
                    "all_ok": True,
                    "stages": [],
                    "offload_tags": [],
                    "steps": [],
                }
            tb = turns_map[tid]
            tb["steps"].append(step_item)
            st_lbl = str(rec.get("stage") or "")
            if st_lbl and st_lbl not in tb["stages"]:
                tb["stages"].append(st_lbl)
            for tag in (rec.get("params") or {}).get("offload_tags") or []:
                if tag and tag not in tb["offload_tags"]:
                    tb["offload_tags"].append(tag)
            m = rec.get("metrics") or {}
            tb["total_latency_ms"] += int(m.get("latency_ms") or 0)
            tb["total_prompt_tokens"] += int(m.get("prompt_tokens") or 0)
            tb["total_cached_tokens"] += int(m.get("cached_tokens") or 0)
            tb["total_completion_tokens"] += int(m.get("completion_tokens") or 0)
            if not m.get("ok"):
                tb["all_ok"] = False

        chat_triggers = {"at_mention", "name_mention", "private_dm", "web_chat", "followup", "heartflow_tick"}
        for tb in turns_map.values():
            st_set = set(tb.get("stages") or [])
            if "planner" in st_set and str(tb.get("trigger_type") or "") in chat_triggers:
                if "单脑直出" not in tb["offload_tags"]:
                    tb["offload_tags"].append("单脑直出")

        turns = [turns_map[tid] for tid in reversed(turn_order)]
        masked_calls = [{**c, "stream_id": _QQ_DIGITS_RE.sub("***", str(c.get("stream_id") or ""))} for c in reversed(filtered)]
        warnings: list[dict[str, str]] = []
        p_store = getattr(runtime.config, "prompts", None)
        fmt_overridden = bool(p_store is not None and hasattr(p_store, "is_overridden") and p_store.is_overridden("planner_format"))
        if fmt_overridden:
            warnings.append(
                {
                    "code": "planner_format_override",
                    "prompt_key": "planner_format",
                    "message": "当前使用自定义 planner_format；内置默认已切换为纯文本直出协议（支持 [SILENT] / [to:#N] / [meme:词]），建议确认兼容或恢复默认。",
                }
            )
        return {
            "ok": True,
            "pipeline": pipeline,
            "turns": turns,
            "calls": masked_calls,
            "total_buffered": len(all_calls),
            "warnings": warnings,
            "planner_format_override_warn": bool(warnings),
        }
    @app.post("/api/brain/llm_flows/clear")
    async def clear_llm_flows() -> dict[str, Any]:
        cleared = runtime.router.clear_flow_records()
        return {"ok": True, "cleared": cleared}

    @app.post("/api/persona/evolution")
    async def mutate_persona_evolution(payload: dict[str, Any]) -> dict[str, Any]:
        """Legacy persona evolution endpoint now routes into unified SELF.md (or growth PR)."""
        act = str(payload.get("action") or "add").strip().lower()
        sm = getattr(runtime, "self_model", None)
        if sm is None:
            raise HTTPException(status_code=503, detail="self_model 未初始化")
        if act == "rollback":
            try:
                ver = int(payload.get("version") or 0)
            except Exception as exc:
                raise HTTPException(status_code=400, detail="请提供有效的版本号") from exc
            st = sm.rollback(ver, source="owner_webui")
            return {"ok": True, "evolution": st, "result": {"ok": True, "version": ver}, "routed_to": "self_model"}
        if act in ("add", "update"):
            trait = str(payload.get("trait") or "").strip()
            cat = str(payload.get("category") or "identity")
            sec_map = {
                "self_understanding": "identity",
                "attitude_notes": "identity",
                "interests": "interests_and_life",
                "self_boundaries": "social_resonance",
                "speaking_habits": "voice_awareness",
                "voice_demos": "voice_awareness",
                "avoid_tics": "voice_awareness",
            }
            sec = sec_map.get(cat, "identity")
            pr_req = bool(getattr(getattr(runtime.config.app, "growth", None), "proposal_review_required", True))
            if pr_req and getattr(runtime, "growth_proposals", None) is not None:
                sub = await runtime.growth_proposals.submit_proposal(
                    kind="self_belief",
                    title=f"人格调整提案：{trait[:40]}",
                    summary=str(payload.get("reason") or "主人网页调整")[:200],
                    payload={"deltas": [{"op": "add", "section": sec, "statement": trait, "trigger": str(payload.get("reason") or "")}]},
                    evidence_msg_ids=[],
                    source="owner_webui_persona_evolution",
                    source_scope="web",
                    current_self_md=sm.render_markdown(),
                )
                return {"ok": True, "staged": True, "proposal": sub, "routed_to": "growth_proposals"}
            res = sm.apply_deltas(
                [{"op": "add", "section": sec, "statement": trait, "trigger": str(payload.get("reason") or "")}],
                summary="owner_webui 人格调整",
                source="self_model_edit",
                source_scope="web",
            )
            return {"ok": bool(res.get("ok", True)), "evolution": sm.state_dict(), "result": res, "routed_to": "self_model"}
        raise HTTPException(status_code=400, detail=f"旧 persona_store 分支操作 {act} 已收拢，请使用 self_model 或 growth_proposals API")
