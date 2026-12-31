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

class ControlActionBody(BaseModel):
    action: str  # pause_speaking | resume | consolidate_now | clear_risk_breaker | reset_hot_sessions
    stream_id: str = ""

class StreamPatchBody(BaseModel):
    enabled: bool

class InterveneBody(BaseModel):
    mode: str = "speak_as_bot"  # speak_as_bot | owner_chat
    text: str

def register_chat_streams_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/brain/state")
    async def get_brain_state() -> dict[str, Any]:
        heart_stats: dict[str, Any] = {}
        try:
            heart_stats = runtime.heartflow.stats()
        except Exception:
            heart_stats = {}
        hf_cfg = runtime.config.app.heartflow
        mem_cfg = runtime.config.app.memory
        planner_p = runtime.router.resolve_provider("planner")
        planner_params = dict(getattr(planner_p, "parameters", None) or {}) if planner_p is not None else {}
        return {
            "self_state": _mask_deep(runtime.self_core.effective_state().model_dump()),
            "planner": {
                "ready": runtime.router.is_ready("planner"),
                "model": str(getattr(planner_p, "model", "") or ""),
                "reasoning_effort": str(planner_params.get("reasoning_effort") or "默认"),
                "temperature": float(getattr(hf_cfg, "planner_temperature", 1.0)),
                "max_tool_steps": int(getattr(hf_cfg, "max_planner_tool_steps", 8)),
            },
            "memory": {
                "engine": str(getattr(mem_cfg, "engine", "v2") or "v2"),
                "max_v2_recall": int(getattr(mem_cfg, "max_v2_recall", 5)),
                "context_budget_tokens": int(getattr(mem_cfg, "context_budget_tokens", 10000)),
                "unified_memory_pool": bool(getattr(mem_cfg, "unified_memory_pool", True)),
                "strict_group_privacy": bool(getattr(mem_cfg, "strict_group_privacy", False)),
                "embedding_provider": str(getattr(mem_cfg, "embedding_provider", "local") or "off"),
                "max_active_self_notes": int(getattr(mem_cfg, "max_active_self_notes", 6)),
            },
            "recent_thoughts": await _recent_thoughts(runtime),
            "qq_chat_tool_rate": await _qq_chat_tool_rate(runtime),
            "heartflow": {
                **heart_stats,
                "enabled": bool(getattr(getattr(runtime, "heartflow", None), "_running", False)),
                "private_debounce_ms": int(getattr(hf_cfg, "private_debounce_ms", 1000)),
                "fast_debounce_ms": int(getattr(hf_cfg, "fast_debounce_ms", 2000)),
                "focus_followup_sec": int(getattr(hf_cfg, "focus_followup_sec", 40)),
                "repeater_enabled": bool(getattr(hf_cfg, "repeater_enabled", True)),
                "repeater_probability": float(getattr(hf_cfg, "repeater_probability", 0.3)),
                "repeater_cooldown_sec": int(getattr(hf_cfg, "repeater_cooldown_sec", 120)),
                "hot_session_enabled": bool(getattr(hf_cfg, "hot_session_enabled", True)),
            },
            "hot_sessions": (
                runtime.heartflow.hot_sessions.status_dict()
                if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None
                else {"enabled": False, "active_count": 0, "sessions": []}
            ),
            "onebot": runtime.qq_adapter.status_dict(),
            "guard": {
                "paused_speaking": runtime.config.app.guard.paused_speaking,
                "replies_last_hour": runtime.limiter.count_last_hour(),
                "max_replies_per_hour": runtime.config.app.guard.max_replies_per_hour,
                "risk_breaker": runtime.breaker.status_dict(),
            },
        }

    @app.post("/api/brain/control")
    async def brain_control(body: ControlActionBody) -> dict[str, Any]:
        act = body.action
        if act == "pause_speaking":
            runtime.config.app.guard.paused_speaking = True
            runtime.config.save_app(runtime.config.app)
            await runtime.self_core.set_paused(True)
            st = runtime.self_core.effective_state()
            await runtime.ws_hub.broadcast("self_state_updated", st.model_dump())
            return {"ok": True, "self_state": _mask_deep(st.model_dump())}
        if act in ("resume", "resume_speaking"):
            runtime.config.app.guard.paused_speaking = False
            runtime.config.save_app(runtime.config.app)
            await runtime.self_core.set_paused(False)
            st = runtime.self_core.effective_state()
            await runtime.ws_hub.broadcast("self_state_updated", st.model_dump())
            return {"ok": True, "self_state": _mask_deep(st.model_dump())}
        if act == "clear_risk_breaker":
            runtime.breaker.clear()
            await runtime.ws_hub.broadcast("onebot_status", runtime.qq_adapter.status_dict())
            return {"ok": True, "risk_breaker": runtime.breaker.status_dict()}
        if act == "consolidate_now":
            res = await runtime.consolidator.run_cycle(min_idle_sec=0)
            await runtime.ws_hub.broadcast("memory_consolidated", res)
            return {"ok": True, **res}
        if act == "reset_hot_sessions":
            hs = getattr(getattr(runtime, "heartflow", None), "hot_sessions", None)
            if hs is None:
                return {"ok": True, "cleared": 0, "hot_sessions": {}}
            target_sid = str(body.stream_id or "").strip()
            if target_sid:
                existed = hs.invalidate(target_sid, reason="manual_reset_stream")
                return {"ok": True, "cleared": 1 if existed else 0, "stream_id": target_sid, "hot_sessions": hs.status_dict()}
            cleared = runtime.invalidate_hot_sessions("manual_reset")
            return {"ok": True, "cleared": cleared, "hot_sessions": hs.status_dict()}
        if act == "autonomy_tick_now":
            res = await runtime.heartflow.run_autonomy_tick_once(force=True, mode="auto")
            return {"ok": True, "result": res}
        raise HTTPException(status_code=400, detail=f"未知控制动作: {act}")

    # --- Streams & Timeline ---
    @app.get("/api/streams")
    async def list_streams() -> dict[str, Any]:
        items = await runtime.streams.list_streams()
        return {"items": [s.model_dump() for s in items]}

    @app.patch("/api/streams/{stream_id:path}")
    async def patch_stream(stream_id: str, body: StreamPatchBody) -> dict[str, Any]:
        ok = await runtime.streams.set_enabled(stream_id, body.enabled)
        if not ok:
            raise HTTPException(status_code=404, detail="窗口不存在")
        return {"ok": True, "stream_id": stream_id, "enabled": body.enabled}

    @app.get("/api/images/{image_id}/raw")
    async def get_cached_image_raw(image_id: str) -> Response:
        clean_id = str(image_id or "").strip()
        if not re.fullmatch(r"img_[0-9a-f]{8,16}", clean_id):
            raise HTTPException(status_code=400, detail="无效的图片 ID")
        got = runtime.image_cache.get(clean_id)
        if got is None:
            raise HTTPException(status_code=404, detail="图片已过期或不在本地缓存")
        rec, raw_bytes = got
        return Response(content=raw_bytes, media_type=rec.mime or "image/jpeg")

    @app.get("/api/streams/{stream_id:path}/timeline")
    async def stream_timeline(stream_id: str, limit: int = 80) -> dict[str, Any]:
        st = await runtime.streams.get_stream(stream_id)
        if not st:
            raise HTTPException(status_code=404, detail="窗口不存在")
        msgs = await runtime.streams.recent_messages(stream_id, limit=min(200, max(1, limit)))
        traces = await runtime.streams.list_traces(stream_id, limit=30)
        diaries = await runtime.compaction.list_diaries(stream_id=stream_id, limit=20)

        image_meta: dict[str, dict[str, Any]] = {}
        for m in msgs:
            scan_blob = f"{m.get('content_text') or ''} {m.get('raw_meta_json') or ''}"
            for iid in re.findall(r"\b(img_[0-9a-f]{8,16})\b", scan_blob):
                if iid in image_meta:
                    continue
                meta_rec = runtime.image_cache.get_meta(iid)
                if meta_rec is not None:
                    image_meta[iid] = {
                        "mime": meta_rec.mime,
                        "summary": meta_rec.summary,
                        "size": meta_rec.size,
                        "media_kind": getattr(meta_rec, "media_kind", "image"),
                        "is_animated": bool(getattr(meta_rec, "is_animated", False)),
                        "n_frames": int(getattr(meta_rec, "n_frames", 1) or 1),
                        "duration_sec": float(getattr(meta_rec, "duration_sec", 0.0) or 0.0),
                    }

        thread_lines: list[str] = []
        try:
            from app.brain.thread_graph import extract_quote_ids, format_causal_group_dialogue

            present_ids = {str(m.get("msg_id") or "") for m in msgs if m.get("msg_id")}
            qids = [q for q in extract_quote_ids(str(m.get("content_text") or "") for m in msgs) if q not in present_ids][:24]
            qmap: dict[str, dict[str, Any]] = {}
            if qids:
                phs = ",".join("?" for _ in qids)
                for qr in await runtime.db.fetchall(
                    f"SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, created_at FROM raw_messages WHERE msg_id IN ({phs})",
                    tuple(qids),
                ):
                    qmap[str(qr["msg_id"])] = qr
            thread_lines, _ = format_causal_group_dialogue(
                msgs[-35:],
                quote_map=qmap,
                last_spoke_at=st.last_spoke_at,
            )
        except Exception:
            thread_lines = []

        return {
            "stream": st.model_dump(),
            "messages": msgs,
            "traces": traces,
            "diaries": diaries,
            "image_meta": image_meta,
            "thread_lines": thread_lines,
        }

    @app.post("/api/streams/{stream_id:path}/intervene")
    async def intervene_stream(stream_id: str, body: InterveneBody) -> dict[str, Any]:
        txt = body.text.strip()
        if not txt:
            raise HTTPException(status_code=400, detail="内容不能为空")

        if body.mode == "owner_chat" or stream_id == WebChatAdapter.STREAM_ID:
            ev = WebChatAdapter.make_incoming_event(txt)
            await runtime.heartflow.on_incoming_event(ev, schedule_turn=False)
            try:
                res = await runtime.heartflow.process_stream_turn(
                    WebChatAdapter.STREAM_ID,
                    trigger_type="web_chat",
                    direct_sender_uid=ev.sender_uid,
                    direct_person_id=ev.person_id,
                    direct_is_owner=True,
                    focus_msg_id=ev.msg_id,
                )
            except Exception as exc:
                # 模型/网络炸了要让人看得见，而不是转圈圈
                runtime.add_log("error", "heartflow", f"网页直聊回合失败：{type(exc).__name__}: {exc}")
                raise HTTPException(status_code=502, detail=f"主脑回合失败：{str(exc)[:200]}") from exc
            return {"ok": True, "result": res}

        st = await runtime.streams.get_stream(stream_id)
        if not st:
            raise HTTPException(status_code=404, detail="窗口不存在")
        handler = runtime.heartflow.send_handlers.get(st.platform)
        if not handler:
            raise HTTPException(status_code=400, detail="不支持该平台发送")
        receipt = await handler(stream_id, txt, "")
        if not receipt.ok:
            raise HTTPException(status_code=502, detail=f"发送失败: {receipt.error}")
        self_ev = UnifiedMessageEvent(
            msg_id=receipt.message_id or f"manual_{uuid.uuid4().hex[:10]}",
            stream_id=stream_id,
            platform=st.platform,  # type: ignore[arg-type]
            chat_type=st.chat_type,  # type: ignore[arg-type]
            chat_name=st.chat_name,
            sender_uid="SELF",
            sender_name=runtime.config.app.persona.name,
            person_id="SELF",
            is_self=True,
            content_text=txt,
            created_at=int(time.time() * 1000),
        )
        await runtime.streams.ingest_message(self_ev)
        await runtime.ws_hub.broadcast("message_sent", {"stream_id": stream_id, "text": txt, "created_at": self_ev.created_at})
        return {"ok": True, "message_id": receipt.message_id}

    @app.delete("/api/messages/{msg_id:path}")
    async def delete_raw_message(msg_id: str) -> dict[str, Any]:
        """G13: 主人控制台彻底删除单条原始消息，同时清理 memories.source_msg_ids 引用与关联缓存图。"""
        clean_id = str(msg_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=400, detail="msg_id 不能为空")
        row = await runtime.db.fetchone(
            "SELECT msg_id, stream_id FROM raw_messages WHERE msg_id = ?",
            (clean_id,),
        )
        if not row:
            raise HTTPException(status_code=404, detail="消息不存在")
        await runtime.db.execute("DELETE FROM raw_messages WHERE msg_id = ?", (clean_id,))
        mem_rows = await runtime.db.fetchall(
            "SELECT memory_id, source_msg_ids_json FROM memories WHERE source_msg_ids_json LIKE ?",
            (f"%{clean_id}%",),
        )
        scrubbed_memories = 0
        for mr in mem_rows:
            try:
                ids = json.loads(mr.get("source_msg_ids_json") or "[]")
            except Exception:
                ids = []
            if isinstance(ids, list) and clean_id in ids:
                new_ids = [x for x in ids if str(x) != clean_id]
                await runtime.db.execute(
                    "UPDATE memories SET source_msg_ids_json = ? WHERE memory_id = ?",
                    (json.dumps(new_ids, ensure_ascii=False), mr["memory_id"]),
                )
                scrubbed_memories += 1
        removed_images = 0
        if getattr(runtime, "image_cache", None) is not None and hasattr(runtime.image_cache, "delete_by_msg_id"):
            try:
                removed_images = runtime.image_cache.delete_by_msg_id(clean_id)
            except Exception:
                removed_images = 0
        hs = getattr(getattr(runtime, "heartflow", None), "hot_sessions", None)
        if hs is not None:
            hs.invalidate(row["stream_id"], reason="msg_deleted")
        return {
            "ok": True,
            "msg_id": clean_id,
            "stream_id": row["stream_id"],
            "scrubbed_memories": scrubbed_memories,
            "removed_images": removed_images,
        }
