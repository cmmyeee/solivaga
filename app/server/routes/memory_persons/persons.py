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

class PersonPatchBody(BaseModel):
    display_name: str | None = None
    relationship: str | None = None
    short_gist: str | None = None

def register_persons_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/persons")
    async def list_persons() -> dict[str, Any]:
        items = await runtime.persons.list_all(limit=100)
        stream_name_map: dict[str, str] = {}
        try:
            st_rows = await runtime.db.fetchall("SELECT stream_id, chat_name FROM chat_streams")
            for sr in st_rows or []:
                sid_k = str(sr.get("stream_id") or "").strip()
                cname = str(sr.get("chat_name") or "").strip()
                if sid_k and cname:
                    stream_name_map[sid_k] = cname
        except Exception:
            pass
        safe_items = []
        for p in items:
            d = p.model_dump()
            uid = str(d.pop("platform_uid", ""))
            d["uid_masked"] = f"{uid[:2]}***{uid[-2:]}" if len(uid) > 4 else "***"
            raw_cards = dict(d.get("group_cards") or {})
            masked_cards: dict[str, str] = {}
            card_entries: list[dict[str, str]] = []
            for gk, gv in raw_cards.items():
                card_txt = str(gv or "").strip()
                if not card_txt:
                    continue
                masked_k = _QQ_DIGITS_RE.sub("***", str(gk or ""))
                masked_cards[masked_k] = card_txt
                g_label = stream_name_map.get(str(gk or "")) or masked_k
                card_entries.append({"group_name": _QQ_DIGITS_RE.sub("***", g_label), "card": card_txt})
            d["group_cards"] = masked_cards
            d["group_card_entries"] = card_entries
            # V2：多端身份映射 + 细粒度槽位事实（含可见域/置信度/失效态）
            try:
                idents = await runtime.persons.list_identities(p.person_id)
            except Exception:
                idents = []
            d["identities"] = [
                {
                    "platform": i.get("platform"),
                    "uid_masked": mask_account(str(i.get("platform_uid") or "")),
                    "latest_nickname": i.get("latest_nickname") or "",
                    "is_primary": bool(i.get("is_primary")),
                    "aliases": _safe_json_list(i.get("aliases_json")),
                    "last_seen_at": i.get("last_seen_at") or 0,
                }
                for i in idents
            ]
            try:
                fact_rows = await runtime.db.fetchall(
                    "SELECT fact_id, category, slot_key, content, visibility, status, confidence, "
                    "expires_at, superseded_by FROM person_facts WHERE person_id = ? AND legacy = 0 "
                    "ORDER BY CASE status WHEN 'confirmed' THEN 0 WHEN 'tentative' THEN 1 ELSE 2 END, "
                    "updated_at DESC LIMIT 40",
                    (p.person_id,),
                )
            except Exception:
                fact_rows = []
            d["facts_v2"] = fact_rows
            # A008 新增的性格槽单独拎出来，前端才画得出「【性格】」那一行
            d["personality_facts"] = [
                {"slot_key": f.get("slot_key"), "content": f.get("content"), "confidence": f.get("confidence")}
                for f in fact_rows
                if str(f.get("category") or "") == "personality" and str(f.get("status")) == "confirmed"
            ]
            d["facts_long_term"] = [
                f for f in fact_rows if str(f.get("category") or "") != "temporary_state"
            ]
            # P2 轻量关系态：每个窗口各自一行，按最近更新取 3 条给人物卡画徽章；
            # 读路径实时走半衰期衰减，保证控制台徽章与主脑提示词口径 100% 一致（不展示过期红牌）。
            try:
                from app.memory.rel_state import decay_rel_values, render_rel_stance_hint

                rel_rows = await runtime.db.fetchall(
                    "SELECT stream_id, warmth, friction, stance_hint, recent_turns, "
                    "last_outcome_label, last_interaction_at, updated_at FROM person_rel_state "
                    "WHERE person_id = ? ORDER BY updated_at DESC LIMIT 3",
                    (p.person_id,),
                )
            except Exception:
                rel_rows = []
                decay_rel_values = None  # type: ignore[assignment]
                render_rel_stance_hint = None  # type: ignore[assignment]
            now_rel_ms = int(time.time() * 1000)
            rel_out: list[dict[str, Any]] = []
            for r in rel_rows:
                w_raw = float(r.get("warmth") or 0.0)
                f_raw = float(r.get("friction") or 0.0)
                if decay_rel_values is not None and render_rel_stance_hint is not None:
                    w_val, f_val = decay_rel_values(
                        warmth=w_raw,
                        friction=f_raw,
                        last_interaction_at=int(r.get("last_interaction_at") or r.get("updated_at") or 0),
                        now_ms=now_rel_ms,
                    )
                    hint_val = render_rel_stance_hint(
                        relationship=str(p.relationship or ""),
                        warmth=w_val,
                        friction=f_val,
                        recent_turns=int(r.get("recent_turns") or 0),
                        last_outcome_label=str(r.get("last_outcome_label") or "neutral"),
                    )
                else:
                    w_val, f_val, hint_val = w_raw, f_raw, str(r.get("stance_hint") or "")
                rel_out.append(
                    {
                        "stream_id": _QQ_DIGITS_RE.sub("***", str(r.get("stream_id") or "")),
                        "warmth": round(w_val, 3),
                        "friction": round(f_val, 3),
                        "stance_hint": hint_val,
                        "recent_turns": int(r.get("recent_turns") or 0),
                        "last_outcome_label": str(r.get("last_outcome_label") or "neutral"),
                    }
                )
            d["rel_states"] = rel_out
            safe_items.append(d)
        return {"items": safe_items}

    @app.post("/api/persons/facts/{fact_id}/confirm")
    async def confirm_person_fact(fact_id: str) -> dict[str, Any]:
        res = await runtime.persons.confirm_fact(fact_id)
        if not res:
            raise HTTPException(status_code=404, detail="人物槽位事实不存在")
        return {"ok": True, "fact": res}

    @app.delete("/api/persons/facts/{fact_id}")
    async def forget_person_fact(fact_id: str) -> dict[str, Any]:
        ok = await runtime.persons.forget_fact(fact_id, reason="owner_webui")
        if not ok:
            raise HTTPException(status_code=404, detail="人物槽位事实不存在")
        return {"ok": True, "fact_id": fact_id}

    @app.post("/api/persons/forget_decay")
    async def trigger_persons_forget_decay() -> dict[str, Any]:
        res = await runtime.persons.apply_forgetting_decay()
        return {"ok": True, **res}

    @app.get("/api/persons/{person_id}")
    async def get_person(person_id: str) -> dict[str, Any]:
        p = await runtime.persons.get(person_id)
        if p is not None:
            item = p.model_dump() if hasattr(p, "model_dump") else dict(p)
            try:
                facts = await runtime.persons.list_facts(person_id, include_legacy=True)
                item["facts"] = [f.model_dump() if hasattr(f, "model_dump") else dict(f) for f in facts]
            except Exception:
                pass
            return item
        raise HTTPException(status_code=404, detail="人物不存在")

    @app.patch("/api/persons/{person_id}")
    async def patch_person(person_id: str, body: PersonPatchBody) -> dict[str, Any]:
        updated = await runtime.persons.update_impression(
            person_id,
            display_name=body.display_name,
            relationship=body.relationship,
            short_gist=body.short_gist,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="人物档案不存在")
        d = updated.model_dump()
        d.pop("platform_uid", None)
        return {"ok": True, "person": d}

    @app.get("/api/persons/{person_id}/identities")
    async def get_person_identities(person_id: str) -> dict[str, Any]:
        rec = await runtime.persons.get(person_id)
        if not rec:
            raise HTTPException(status_code=404, detail="人物不存在")
        idents = await runtime.persons.list_identities(person_id)
        return {
            "ok": True,
            "person_id": person_id,
            "identities": [
                {
                    "platform": str(i.get("platform") or ""),
                    "uid_masked": mask_account(str(i.get("platform_uid") or "")),
                    "latest_nickname": str(i.get("latest_nickname") or ""),
                    "is_primary": bool(i.get("is_primary")),
                    "last_seen_at": int(i.get("last_seen_at") or 0),
                }
                for i in idents
            ],
        }

    @app.post("/api/persons/{person_id}/identities/link")
    async def link_person_identity(person_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform") or "").strip().lower()
        platform_uid = str(payload.get("platform_uid") or "").strip()
        nickname = str(payload.get("nickname") or "").strip()
        res = await runtime.persons.link_identity(person_id, platform, platform_uid, nickname=nickname)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "关联失败"))
        return {
            "ok": True,
            "person_id": person_id,
            "identities": [
                {
                    "platform": str(i.get("platform") or ""),
                    "uid_masked": mask_account(str(i.get("platform_uid") or "")),
                    "latest_nickname": str(i.get("latest_nickname") or ""),
                    "is_primary": bool(i.get("is_primary")),
                }
                for i in (res.get("identities") or [])
            ],
        }

    @app.post("/api/persons/{person_id}/identities/unlink")
    async def unlink_person_identity(person_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        platform = str(payload.get("platform") or "").strip().lower()
        platform_uid = str(payload.get("platform_uid") or "").strip()
        res = await runtime.persons.unlink_identity(person_id, platform, platform_uid)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "解绑失败"))
        return {"ok": True, "person_id": person_id}

    @app.post("/api/persons/merge")
    async def merge_persons_api(payload: dict[str, Any]) -> dict[str, Any]:
        target_id = str(payload.get("target_person_id") or "").strip()
        source_id = str(payload.get("source_person_id") or "").strip()
        res = await runtime.persons.merge_persons(target_id, source_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "合并失败"))
        return {
            "ok": True,
            "target_person_id": target_id,
            "merged_from": source_id,
            "identities": [
                {
                    "platform": str(i.get("platform") or ""),
                    "uid_masked": mask_account(str(i.get("platform_uid") or "")),
                    "latest_nickname": str(i.get("latest_nickname") or ""),
                    "is_primary": bool(i.get("is_primary")),
                }
                for i in (res.get("identities") or [])
            ],
        }
