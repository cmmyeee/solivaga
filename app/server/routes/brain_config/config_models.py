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

class PersonaSaveBody(BaseModel):
    content: str

class PromptSaveBody(BaseModel):
    content: str

class ModelTestBody(BaseModel):
    role: str = "planner"

class ModelFetchBody(BaseModel):
    provider_id: str = ""
    base_url: str
    api_key: str = ""
    proxy_url: str = ""

def register_config_models_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/config/app")
    async def get_app_config() -> dict[str, Any]:
        return runtime.config.masked_app_dict()

    @app.put("/api/config/app")
    async def put_app_config(payload: dict[str, Any]) -> dict[str, Any]:
        old = runtime.config.app
        # Preserve masked OneBot secrets/IDs when UI submits masked strings
        if isinstance(payload.get("onebot"), dict):
            ob_in = payload["onebot"]
            if _is_masked(ob_in.get("access_token", "")):
                ob_in["access_token"] = old.onebot.access_token
            if _is_masked(ob_in.get("account_id", "")):
                ob_in["account_id"] = old.onebot.account_id
            # 逐元素回填：GET 会把这三张名单逐项掩码后下发，UI 原样提交回来时不能"看到掩码就整表回滚"
            # （那样用户在面板里永远改不动白名单）。
            # 还原顺序很重要：**先按位置对齐**（前端原样回存是最常见的情况），位置对不上才按掩码反查；
            # 反查到多个候选（首尾相同的两个号掩码后一模一样）就整条拒绝，绝不猜、更绝不能退化成清空。
            for list_key in ("owner_ids", "bot_ids", "allowed_private_users", "allowed_groups"):
                if not isinstance(ob_in.get(list_key), list):
                    continue
                old_list = [str(x).strip() for x in (getattr(old.onebot, list_key) or []) if str(x).strip()]
                submitted = [str(i or "").strip() for i in (ob_in[list_key] or []) if str(i or "").strip()]
                rebuilt: list[str] = []
                ambiguous = False
                same_len = len(submitted) == len(old_list)
                for idx, s in enumerate(submitted):
                    if not _is_masked(s):
                        rebuilt.append(s)
                        continue
                    if same_len and mask_account(old_list[idx]) == s:
                        rebuilt.append(old_list[idx])
                        continue
                    cands = [x for x in old_list if mask_account(x) == s]
                    if len(cands) == 1:
                        rebuilt.append(cands[0])
                    elif len(cands) > 1:
                        ambiguous = True
                if ambiguous:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{list_key} 里有掩码撞车的条目（两个号首尾数字相同、掩码后不可区分）。"
                        f"请先在该列表里删掉其中一条并保存，或直接改 config/app.yaml。",
                    )
                ob_in[list_key] = list(dict.fromkeys(rebuilt))
        if isinstance(payload.get("plugins"), dict):
            plg_in = payload["plugins"]
            if isinstance(plg_in.get("surf"), dict):
                if _is_masked(plg_in["surf"].get("brave_api_key", "")):
                    plg_in["surf"]["brave_api_key"] = old.plugins.surf.brave_api_key
                if _is_masked(plg_in["surf"].get("deepseek_api_key", "")):
                    plg_in["surf"]["deepseek_api_key"] = old.plugins.surf.deepseek_api_key
            if isinstance(plg_in.get("bilibili"), dict) and _is_masked(plg_in["bilibili"].get("sessdata", "")):
                plg_in["bilibili"]["sessdata"] = old.plugins.bilibili.sessdata
            if isinstance(plg_in.get("napuketto"), dict):
                if _is_masked(plg_in["napuketto"].get("token", "")):
                    plg_in["napuketto"]["token"] = old.plugins.napuketto.token
                if _is_masked(plg_in["napuketto"].get("qq_uin", "")):
                    plg_in["napuketto"]["qq_uin"] = old.plugins.napuketto.qq_uin
        if isinstance(payload.get("channels"), dict) and isinstance(payload["channels"].get("bilibili"), dict):
            bc_in = payload["channels"]["bilibili"]
            old_bc = old.channels.bilibili
            if _is_masked(bc_in.get("owner_uid", "")):
                bc_in["owner_uid"] = old_bc.owner_uid
            for list_key in ("allowed_dm_uids", "auto_send_whitelist_uids"):
                if not isinstance(bc_in.get(list_key), list):
                    continue
                old_list = [str(x).strip() for x in (getattr(old_bc, list_key) or []) if str(x).strip()]
                submitted = [str(i or "").strip() for i in (bc_in[list_key] or []) if str(i or "").strip()]
                rebuilt_b: list[str] = []
                same_len = len(submitted) == len(old_list)
                for idx, s in enumerate(submitted):
                    if not _is_masked(s):
                        rebuilt_b.append(s)
                        continue
                    if same_len and mask_account(old_list[idx]) == s:
                        rebuilt_b.append(old_list[idx])
                        continue
                    cands = [x for x in old_list if mask_account(x) == s]
                    if len(cands) == 1:
                        rebuilt_b.append(cands[0])
                    elif len(cands) > 1:
                        raise HTTPException(
                            status_code=409,
                            detail=f"channels.bilibili.{list_key} 存在掩码冲突（{s}），请逐项重新输入完整 UID 后再保存。",
                        )
                bc_in[list_key] = list(dict.fromkeys(rebuilt_b))
        if isinstance(payload.get("memory"), dict):
            mem_in = payload["memory"]
            if _is_masked(mem_in.get("embedding_api_key", "")):
                mem_in["embedding_api_key"] = old.memory.embedding_api_key
        next_cfg = AppConfig.model_validate(payload)
        bili_ch_changed = old.channels.bilibili.enabled != next_cfg.channels.bilibili.enabled
        onebot_changed = (
            old.onebot.enabled != next_cfg.onebot.enabled
            or old.onebot.engine_mode != next_cfg.onebot.engine_mode
            or old.onebot.connection_mode != next_cfg.onebot.connection_mode
            or old.onebot.ws_url != next_cfg.onebot.ws_url
            or old.onebot.access_token != next_cfg.onebot.access_token
            or old.onebot.account_id != next_cfg.onebot.account_id
        )
        runtime.config.save_app(next_cfg)
        # Hot windows embed the old <history>/<context>. A config change (especially
        # memory.strict_group_privacy / private_self_policy) must rebuild them instead
        # of replaying context assembled under the previous privacy policy.
        try:
            hs = getattr(getattr(runtime, "heartflow", None), "hot_sessions", None)
            if hs is not None:
                hs.invalidate_all(reason="app_config_updated")
        except Exception:
            pass
        # 配置写操作留痕：隐私档位/白名单这类"削弱防护"的改动必须事后可查（值仍按掩码打印）
        try:
            _audit: list[str] = []
            _pairs = [
                ("memory.private_self_policy", old.memory.private_self_policy, next_cfg.memory.private_self_policy),
                ("memory.strict_group_privacy", old.memory.strict_group_privacy, next_cfg.memory.strict_group_privacy),
                ("memory.unified_memory_pool", old.memory.unified_memory_pool, next_cfg.memory.unified_memory_pool),
                ("onebot.enabled", old.onebot.enabled, next_cfg.onebot.enabled),
                ("onebot.engine_mode", old.onebot.engine_mode, next_cfg.onebot.engine_mode),
                ("onebot.connection_mode", old.onebot.connection_mode, next_cfg.onebot.connection_mode),
                ("onebot.allowed_groups(条数)", len(old.onebot.allowed_groups), len(next_cfg.onebot.allowed_groups)),
                ("onebot.allowed_private_users(条数)", len(old.onebot.allowed_private_users), len(next_cfg.onebot.allowed_private_users)),
                ("onebot.owner_ids(条数)", len(old.onebot.owner_ids), len(next_cfg.onebot.owner_ids)),
                ("guard.paused_speaking", old.guard.paused_speaking, next_cfg.guard.paused_speaking),
            ]
            for _name, _before, _after in _pairs:
                if _before != _after:
                    _audit.append(f"{_name}: {_before} → {_after}")
            if old.onebot.access_token != next_cfg.onebot.access_token:
                _audit.append("onebot.access_token: （已变更）")
            if _audit:
                runtime.add_log("warn", "config", "配置变更：" + "；".join(_audit)[:400])
        except Exception:
            pass
        if onebot_changed:
            if not next_cfg.onebot.enabled:
                await runtime.qq_adapter.stop()
            else:
                await runtime.qq_adapter.stop()
                await runtime.qq_adapter.start()
        if bili_ch_changed and hasattr(runtime, "bilibili_channel"):
            if not next_cfg.channels.bilibili.enabled:
                await runtime.bilibili_channel.stop()
            else:
                await runtime.bilibili_channel.stop()
                await runtime.bilibili_channel.start()
        return {"ok": True, "config": runtime.config.masked_app_dict()}

    @app.get("/api/config/models")
    async def get_models_config() -> dict[str, Any]:
        return runtime.config.masked_models_dict()

    @app.put("/api/config/models")
    async def put_models_config(payload: dict[str, Any]) -> dict[str, Any]:
        from urllib.parse import urlparse

        def _origin_of(raw_url: str) -> tuple[str, str, int]:
            pu = urlparse((raw_url or "").strip())
            sch = pu.scheme.lower()
            return (sch, (pu.hostname or "").lower(), pu.port or (443 if sch == "https" else 80))

        old_providers = {p.id: p for p in runtime.config.models.providers}
        for p in payload.get("providers") or []:
            if isinstance(p, dict) and _is_masked(p.get("api_key", "")):
                pid = str(p.get("id") or "")
                old_p = old_providers.get(pid)
                if old_p is None:
                    p["api_key"] = ""
                    continue
                new_origin = _origin_of(str(p.get("base_url") or ""))
                old_origin = _origin_of(str(old_p.base_url or ""))
                if old_p.api_key and (not new_origin[1] or new_origin != old_origin):
                    raise HTTPException(
                        status_code=400,
                        detail=f"服务商「{pid}」的 base_url 已变更，禁止复用旧 API Key，请重新填写。",
                    )
                p["api_key"] = old_p.api_key
        next_m = ModelsConfig.model_validate(payload)
        runtime.config.save_models(next_m)
        try:
            planner_p = runtime.router.resolve_provider("planner")
            if planner_p and getattr(planner_p, "model", "") and getattr(runtime, "self_timeline", None) is not None:
                runtime.self_timeline.record_model_if_changed(str(planner_p.model))
        except Exception:
            pass
        return {"ok": True, "config": runtime.config.masked_models_dict()}

    @app.post("/api/config/models/fetch")
    async def fetch_available_models(body: ModelFetchBody) -> dict[str, Any]:
        key = body.api_key.strip()
        if _is_masked(key) or not key:
            from urllib.parse import urlparse

            req_p = urlparse(body.base_url.strip())
            req_origin = (req_p.scheme.lower(), (req_p.hostname or "").lower(), req_p.port or (443 if req_p.scheme.lower() == "https" else 80))
            for p in runtime.config.models.providers:
                if p.id == body.provider_id and p.api_key:
                    sp = urlparse((p.base_url or "").strip())
                    stored_origin = (sp.scheme.lower(), (sp.hostname or "").lower(), sp.port or (443 if sp.scheme.lower() == "https" else 80))
                    if req_origin[1] and req_origin == stored_origin:
                        key = p.api_key
                    else:
                        return {
                            "ok": False,
                            "error": "目标地址与已保存服务商不一致，禁止复用已保存 API Key，请手动输入 Key 后再拉取。",
                            "models": [],
                        }
                    break
        try:
            models = await runtime.gateway.list_models(
                body.base_url,
                api_key=key,
                proxy_url=body.proxy_url.strip(),
            )
            return {"ok": True, "models": models}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200], "models": []}

    @app.post("/api/config/models/test")
    async def test_model_role(body: ModelTestBody) -> dict[str, Any]:
        if str(body.role or "").strip().lower() == "embedding":
            return {
                "ok": False,
                "error": "向量检索已迁移至「记忆设置」（支持本地 fastembed / OpenAI 兼容 Embedding API，未就绪时自动降级 FTS5），无需在此配置 embedding 模型角色",
            }
        try:
            resp = await runtime.router.complete(
                body.role,  # type: ignore[arg-type]
                [{"role": "user", "content": "回复 ok 两个字母即可"}],
                max_tokens=128,
                temperature=None,
                reasoning_effort="none",
            )
            reply_txt = (resp.content or "").strip()
            if not reply_txt and resp.reasoning_content:
                reply_txt = "(思考模式已连通)"
            return {"ok": True, "reply": reply_txt[:60], "latency_ms": resp.latency_ms}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}

    @app.get("/api/config/persona")
    async def get_persona() -> dict[str, Any]:
        tl = getattr(runtime, "self_timeline", None)
        return {
            "ok": True,
            "content": runtime.config.read_core_persona_text(),
            "merged_preview": runtime.config.read_persona_text(),
            "voice_style_preview": runtime.config.read_voice_style_text(),
            "evolution": runtime.persona_store.state_dict(),
            "born_date": str(
                getattr(runtime.config.app.persona, "born_date", "")
                or (getattr(tl, "born_date", "") if tl is not None else "")
                or ""
            ),
            "timeline": tl.read_raw() if tl is not None else "",
        }

    @app.put("/api/config/persona")
    async def put_persona(body: PersonaSaveBody) -> dict[str, Any]:
        try:
            runtime.config.write_persona_text(body.content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="persona_updated")
        return {"ok": True}

    @app.put("/api/config/persona/timeline")
    async def put_persona_timeline(body: PersonaSaveBody) -> dict[str, Any]:
        tl = getattr(runtime, "self_timeline", None)
        if tl is None:
            raise HTTPException(status_code=500, detail="timeline store unavailable")
        saved = tl.write_raw(body.content)
        return {"ok": True, "timeline": saved}

    @app.post("/api/config/persona/timeline/append")
    async def append_persona_timeline(payload: dict[str, Any]) -> dict[str, Any]:
        tl = getattr(runtime, "self_timeline", None)
        if tl is None:
            raise HTTPException(status_code=500, detail="timeline store unavailable")
        txt = str(payload.get("text") or "").strip()
        d_str = str(payload.get("date") or "").strip()
        if not txt:
            raise HTTPException(status_code=400, detail="里程碑内容不能为空")
        added = tl.append_milestone(txt, date_str=d_str)
        return {"ok": True, "added": added, "timeline": tl.read_raw()}

    # --- Full Prompt Studio & Live LLM Call Flow Inspector ---
    @app.get("/api/config/prompts")
    async def list_prompts() -> dict[str, Any]:
        items = [
            it
            for it in runtime.config.prompts.list_all(
                persona_text=runtime.config.read_core_persona_text(),
            )
        ]
        return {
            "ok": True,
            "path": str(runtime.config.prompts_path),
            "overridden_count": sum(1 for it in items if it.get("overridden")),
            "items": items,
        }

    @app.put("/api/config/prompts/{prompt_key}")
    async def put_prompt(prompt_key: str, body: PromptSaveBody) -> dict[str, Any]:
        key = str(prompt_key or "").strip()
        if key == "persona_core":
            try:
                runtime.config.write_persona_text(body.content)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
                runtime.heartflow.hot_sessions.invalidate_all(reason="persona_updated")
            return {
                "ok": True,
                "item": runtime.config.prompts.describe(
                    "persona_core",
                    persona_text=runtime.config.read_core_persona_text(),
                        ),
            }
        try:
            item = runtime.config.prompts.set(key, body.content)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="prompt_updated")
        return {"ok": True, "item": item}

    @app.delete("/api/config/prompts/{prompt_key}")
    async def reset_prompt(prompt_key: str) -> dict[str, Any]:
        key = str(prompt_key or "").strip()
        if key == "persona_core":
            raise HTTPException(status_code=400, detail="核心人设文件 config/persona.md 请直接编辑保存，不支持清空重置")
        try:
            item = runtime.config.prompts.reset(key)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="prompt_reset")
        return {"ok": True, "item": item}

    @app.post("/api/config/prompts/reset_all")
    async def reset_all_prompts() -> dict[str, Any]:
        cleared = runtime.config.prompts.reset_all()
        if getattr(getattr(runtime, "heartflow", None), "hot_sessions", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_all(reason="prompts_reset_all")
        return {"ok": True, "cleared": cleared}
