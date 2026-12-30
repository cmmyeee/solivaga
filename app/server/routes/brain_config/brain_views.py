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

from app.server.deps import RouterContext, _QQ_DIGITS_RE, _mask_deep, _safe_json_list, _like_escape, _is_masked
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate

def register_brain_views_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/brain/social_outcomes")
    async def social_outcomes(limit: int = 30, days: int = 7) -> dict[str, Any]:
        """社交预测误差闭环：我每次发言 3 分钟后，被真实人类后续动作打的分。

        只读接口。summary 走聚合 SQL（不受 limit 影响），items 才是最近的明细。
        """
        lim = max(1, min(200, int(limit)))
        span = max(1, min(90, int(days)))
        since = int(time.time() * 1000) - span * 86_400_000
        agg = await runtime.db.fetchall(
            """SELECT outcome_label AS label, COUNT(*) AS c, AVG(outcome_score) AS avg_s
               FROM turn_outcomes WHERE created_at >= ? GROUP BY outcome_label""",
            (since,),
        )
        counts = {str(r["label"] or "neutral"): int(r["c"] or 0) for r in agg}
        total = sum(counts.values())
        weighted = sum(float(r["avg_s"] or 0.0) * int(r["c"] or 0) for r in agg)
        rows = await runtime.db.fetchall(
            """SELECT trace_id, stream_id, target_person_id, trigger_type, outcome_score,
                      outcome_label, signals_json, followup_count, evaluated_at, created_at
               FROM turn_outcomes WHERE created_at >= ?
               ORDER BY created_at DESC LIMIT ?""",
            (since, lim),
        )
        items = [
            {
                "trace_id": r["trace_id"],
                "stream_id": _QQ_DIGITS_RE.sub("***", str(r["stream_id"] or "")),
                "target_person_id": r.get("target_person_id") or "",
                "trigger_type": r.get("trigger_type") or "",
                "score": round(float(r.get("outcome_score") or 0.0), 3),
                "label": str(r.get("outcome_label") or "neutral"),
                "signals": _safe_json_list(r.get("signals_json")),
                "followup_count": int(r.get("followup_count") or 0),
                "created_at": int(r.get("created_at") or 0),
            }
            for r in rows
        ]
        return {
            "ok": True,
            "days": span,
            "summary": {
                "total": total,
                "positive": counts.get("warm", 0) + counts.get("engaged", 0),
                "friction": counts.get("friction", 0),
                "confused": counts.get("confused", 0),
                "cold_drop": counts.get("cold_drop", 0),
                "neutral": counts.get("neutral", 0),
                "avg_score": round(weighted / total, 3) if total else 0.0,
            },
            "items": items,
        }

    @app.get("/api/brain/day_stream")
    async def day_stream_list(limit: int = 6) -> dict[str, Any]:
        """P2A 内在意识流：24h 滚动的「今天挂在心上的事」（只读）。

        source_stream 里的群号/私聊号按既有 _mask_stream_id 风格脱敏；preview 是真正
        会进提示词的那段极精简文本，方便在控制台上核对「模型到底看到了什么」。
        """
        store = getattr(runtime, "day_stream", None)
        lim = max(1, min(20, int(limit)))
        entries: list[dict[str, Any]] = []
        preview = ""
        if store is not None:
            try:
                rows = store.list_active(limit=lim)
            except Exception:
                rows = []
            for r in rows:
                entries.append(
                    {
                        "id": str(r.get("id") or ""),
                        "ts": int(r.get("ts") or 0),
                        "kind": str(r.get("kind") or ""),
                        "text": str(r.get("text") or ""),
                        "tags": [str(x) for x in (r.get("tags") or [])][:5],
                        "source_stream": _QQ_DIGITS_RE.sub("***", str(r.get("source_stream") or "")),
                        "visibility": str(r.get("visibility") or "public_safe"),
                    }
                )
            try:
                preview = _QQ_DIGITS_RE.sub("***", str(store.render_prompt_block() or ""))
            except Exception:
                preview = ""
        return {"ok": True, "entries": entries, "count": len(entries), "preview": preview}

    @app.delete("/api/brain/day_stream/{entry_id}")
    async def day_stream_delete(entry_id: str) -> dict[str, Any]:
        """删掉一条不该留在意识流里的条目（比如事后觉得太私人）。"""
        store = getattr(runtime, "day_stream", None)
        eid = str(entry_id or "").strip()
        if store is None or not eid:
            return {"ok": False, "id": eid}
        try:
            ok = bool(store.delete(eid))
        except Exception:
            ok = False
        return {"ok": ok, "id": eid}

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

    @app.get("/api/config/dialogue_demos")
    async def get_dialogue_demos() -> dict[str, Any]:
        from app.brain.dialogue_demos import DEFAULT_DIALOGUE_DEMOS, load_custom_dialogue_demos

        custom_path = runtime.config.root_dir / "config" / "dialogue_demos.json"
        custom_items = load_custom_dialogue_demos(custom_path)
        return {
            "ok": True,
            "path": str(custom_path),
            "custom": [
                {
                    "category": d.category,
                    "keywords": list(d.keywords),
                    "situation": d.situation,
                    "user_line": d.user_line,
                    "bot_bubbles": list(d.bot_bubbles),
                }
                for d in custom_items
            ],
            "builtin_count": len(DEFAULT_DIALOGUE_DEMOS),
        }

    @app.put("/api/config/dialogue_demos")
    async def put_dialogue_demos(payload: Any = Body(...)) -> dict[str, Any]:
        from app.brain.dialogue_demos import parse_dialogue_demos_payload

        try:
            cleaned = parse_dialogue_demos_payload(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        custom_path = runtime.config.root_dir / "config" / "dialogue_demos.json"
        custom_path.parent.mkdir(parents=True, exist_ok=True)
        custom_path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "count": len(cleaned), "items": cleaned}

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
