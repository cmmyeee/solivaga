from __future__ import annotations

import asyncio
import base64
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
from app.plugins.surf_tools import resolve_deepseek_search_creds
from app.schemas import UnifiedMessageEvent
from app.server.auth import TOKEN_COOKIE, ConsoleAuth, install_access_log_redaction, origin_allowed


def _has_deepseek_image_search(config: Any) -> bool:
    try:
        return resolve_deepseek_search_creds(config) is not None
    except Exception:
        return False

if TYPE_CHECKING:
    from app.runtime import SoulFlowRuntime

from app.server.deps import RouterContext, _mask_deep, _safe_json_list, _like_escape, _is_masked
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate

INSTALL_ZIP_MAX_BODY_BYTES = 14 * 1024 * 1024
INSTALL_ZIP_MAX_DECODED_BYTES = 10 * 1024 * 1024

def register_plugins_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/plugins")
    async def list_plugins() -> dict[str, Any]:
        specs = runtime.tools.list_specs()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for s in specs:
            grouped.setdefault(s.category, []).append(
                {
                    "name": s.name,
                    "description": s.description,
                    "enabled": s.is_enabled(),
                    "owner_private_only": s.owner_private_only,
                    "deferred": bool(getattr(s, "deferred", False)),
                    "autonomy_core": bool(getattr(s, "autonomy_core", False)),
                    "autonomy_deferred": bool(getattr(s, "autonomy_deferred", False)),
                }
            )
        return {
            "plugins": [
                {
                    "id": "stream_vision",
                    "name": "StreamVision 连续视觉",
                    "description": "32×18 块差分 + 三带稳定 OCR + 场景峰值与视觉工作记忆，看不清时才按需 sv_frame 识图，自主选择调用。",
                    "enabled": runtime.config.app.plugins.stream_vision.enabled,
                    "can_toggle": True,
                    "armed": runtime.stream_vision.armed,
                    "tools": grouped.get("stream_vision", []),
                },
                {
                    "id": "vision",
                    "name": "聊天图片理解与高精度再读",
                    "description": "近期聊图主脑同窗直看，历史/未附图片按需批量速记（长截图与偷图候选即时速记）；细节看不清时可主动 vision_read 放大、按区域或逐字 OCR；不认识角色/出处时可配合 DeepSeek 官方搜图 (search_image) 以图搜图。",
                    "enabled": runtime.config.app.plugins.vision.enabled,
                    "can_toggle": True,
                    "cache": runtime.image_cache.status(),
                    "config": runtime.config.app.plugins.vision.model_dump(),
                    "tools": grouped.get("vision", []),
                },
                {
                    "id": "memory",
                    "name": "记忆检索与人格槽位",
                    "description": "统一记忆池检索与追溯、按 ref 读档案和经历日记、翻更早聊天现场；写知识事实与事件、更正或遗忘记忆、更新人物槽位与性格；另含 L3 主人私密产物、L4 自我叙事与上下文压缩。",
                    "enabled": True,
                    "can_toggle": False,
                    "tools": grouped.get("memory", []),
                },
                {
                    "id": "surf",
                    "name": "联网搜索、官方搜图与安全读网页",
                    "description": "DeepSeek / Bing / Brave / 搜狗 / 360 多引擎联网检索，支持 DeepSeek 官方以图搜图/以文搜图 (search_image) 与带安全防火墙的网页正文阅读。",
                    "enabled": runtime.config.app.plugins.surf.enabled,
                    "can_toggle": True,
                    "image_search_ready": bool(
                        runtime.config.app.plugins.surf.enabled
                        and _has_deepseek_image_search(runtime.config)
                    ),
                    "tools": grouped.get("surf", []),
                },
                {
                    "id": "bilibili",
                    "name": "B 站刷视频与账号",
                    "description": "支持扫码/Cookie 登录 B 站（工具与互动通道共享同一账号）、刷热门与关注动态、搜索视频/UP 主、看 UP 主主页、读字幕和热评，长视频可丢后台异步看。",
                    "enabled": runtime.config.app.plugins.bilibili.enabled,
                    "can_toggle": True,
                    "account": runtime.bili_auth.status_dict(),
                    "tools": grouped.get("bilibili", []),
                },
                {
                    "id": "qq",
                    "name": "受控 QQ 历史与资料工具",
                    "description": "按需补拉当前会话更早历史（剥离链接）、读当前窗口旧消息、展开合并转发记录，并查看群信息/头像、经确认查 QQ 公开资料或执行受控社交动作（转发/点赞）。",
                    "enabled": runtime.config.app.onebot.enabled,
                    "can_toggle": True,
                    "tools": grouped.get("qq", []),
                },
                {
                    "id": "memes",
                    "name": "QQ/网页 表情包图库与自动偷图",
                    "description": "表情包/梗图库：聊天时按气氛配图、自动偷群友表情、控制台上传管理；内置首发表情包为可选项（seed_builtin）。",
                    "enabled": runtime.config.app.plugins.memes.enabled,
                    "can_toggle": True,
                    "vault": runtime.meme_vault.status_dict(),
                    "tools": grouped.get("memes", []),
                },
                {
                    "id": "memewiki",
                    "name": "梗百科 / 黑话词典 (dsh-memewiki)",
                    "description": "离线 6,792 条网络梗/黑话库，支持问梗预查自动注入与主动检索，不再硬猜新词。",
                    "enabled": runtime.config.app.plugins.memewiki.enabled,
                    "can_toggle": True,
                    "memewiki": runtime.memewiki.status_dict(),
                    "tools": grouped.get("memewiki", []),
                },
                {
                    "id": "autonomy",
                    "name": "自主意识与未完成念头",
                    "description": "没人叫时自己醒来逛 B 站/查新闻学新东西，用 intention_manage 记下未完成念头，挑合适窗口冒泡。",
                    "enabled": runtime.config.app.autonomy.enabled,
                    "can_toggle": True,
                    "tools": grouped.get("autonomy", []),
                },
            ],
            "external_plugins": runtime.external_plugins.list_plugins(),
            "plugins_dir": str(runtime.external_plugins.plugins_dir),
        }

    @app.post("/api/plugins/external/rescan")
    async def rescan_external_plugins() -> dict[str, Any]:
        items = await runtime.external_plugins.scan_and_load_all()
        return {"ok": True, "plugins_dir": str(runtime.external_plugins.plugins_dir), "external_plugins": items}

    @app.post("/api/plugins/external/install_zip")
    async def install_external_plugin_zip(request: Request) -> JSONResponse:
        """Install a base64 ZIP as disabled arbitrary-code plugin without executing it."""
        def _fail(status_code: int, message: str) -> JSONResponse:
            return JSONResponse(status_code=status_code, content={"ok": False, "error": message, "detail": message})

        declared_len = str(request.headers.get("content-length") or "").strip()
        if declared_len.isdigit() and int(declared_len) > INSTALL_ZIP_MAX_BODY_BYTES:
            return _fail(413, "请求体超过 14 MiB 上限")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > INSTALL_ZIP_MAX_BODY_BYTES:
                return _fail(413, "请求体超过 14 MiB 上限")
            body.extend(chunk)
        try:
            payload = json.loads(bytes(body).decode("utf-8"))
        except Exception:
            return _fail(400, "请求体必须是合法 JSON")
        if not isinstance(payload, dict):
            return _fail(400, "请求体必须是 JSON 对象")
        filename = payload.get("filename")
        content_b64 = payload.get("content_base64")
        overwrite = payload.get("overwrite", False)
        if not isinstance(filename, str) or not isinstance(content_b64, str) or not isinstance(overwrite, bool):
            return _fail(400, "filename/content_base64 必须是字符串，overwrite 必须是布尔值")
        try:
            raw = base64.b64decode(content_b64, validate=True)
        except Exception:
            return _fail(400, "content_base64 不是合法的 base64")
        if not raw or len(raw) > INSTALL_ZIP_MAX_DECODED_BYTES:
            status = 413 if len(raw) > INSTALL_ZIP_MAX_DECODED_BYTES else 400
            return _fail(status, "ZIP 大小无效或超过 10 MiB 上限")
        res = await runtime.external_plugins.install_zip_bytes(
            raw,
            filename=filename,
            overwrite=overwrite,
        )
        if res.get("ok"):
            return JSONResponse(status_code=200, content=res)
        status = 409 if res.get("exists") else 400
        return _fail(status, str(res.get("error") or "安装失败"))

    @app.post("/api/plugins/external/{plugin_id}/reload")
    async def reload_external_plugin(plugin_id: str) -> dict[str, Any]:
        res = await runtime.external_plugins.reload_plugin(plugin_id)
        if not res.get("ok") and not runtime.external_plugins.has_plugin(plugin_id):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "未找到该外部插件"))
        return res

    @app.post("/api/plugins/external/{plugin_id}/unload")
    async def unload_external_plugin(plugin_id: str) -> dict[str, Any]:
        res = await runtime.external_plugins.unload_plugin(plugin_id)
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "卸载失败"))
        return res

    @app.get("/api/plugins/external/{plugin_id}/config")
    async def get_external_plugin_config(plugin_id: str) -> dict[str, Any]:
        try:
            return {"ok": True, "plugin_id": plugin_id, "config": runtime.external_plugins.get_plugin_config(plugin_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"未知外部插件: {plugin_id}") from exc

    @app.put("/api/plugins/external/{plugin_id}/config")
    async def save_external_plugin_config(plugin_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            saved = runtime.external_plugins.save_plugin_config(plugin_id, payload.get("config", payload))
            return {"ok": True, "plugin_id": plugin_id, "config": saved}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"未知外部插件: {plugin_id}") from exc

    @app.api_route(
        "/api/plugins/external/{plugin_id}/ext/{subpath:path}",
        methods=["GET", "POST", "PUT", "DELETE"],
    )
    async def dispatch_external_plugin_route(plugin_id: str, subpath: str, request: Request) -> JSONResponse:
        payload: dict[str, Any] = {}
        if request.method in ("POST", "PUT", "DELETE"):
            raw = await request.body()
            if len(raw) > 2 * 1024 * 1024:
                return JSONResponse(status_code=413, content={"ok": False, "detail": "请求体超过 2 MB 上限"})
            if raw.strip():
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    payload = parsed if isinstance(parsed, dict) else {"value": parsed}
                except Exception:
                    return JSONResponse(status_code=400, content={"ok": False, "detail": "请求体必须是合法 JSON"})
        status_code, body = await runtime.external_plugins.dispatch_route(
            plugin_id,
            request.method,
            subpath,
            payload=payload,
            query=dict(request.query_params),
        )
        return JSONResponse(status_code=status_code, content=body)

    @app.post("/api/plugins/{plugin_id}/toggle")
    async def toggle_plugin(plugin_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        enabled = bool(payload.get("enabled"))
        if runtime.external_plugins.has_plugin(plugin_id):
            res = await runtime.external_plugins.set_enabled(plugin_id, enabled)
            return {"ok": bool(res.get("ok")), "plugin_id": plugin_id, "enabled": enabled, "plugin": res.get("plugin"), "error": res.get("error", "")}
        cfg = runtime.config.app
        if plugin_id == "stream_vision":
            cfg.plugins.stream_vision.enabled = enabled
            runtime.config.save_app(cfg)
            if not enabled:
                await runtime.stream_vision.disarm()
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "surf":
            cfg.plugins.surf.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "vision":
            cfg.plugins.vision.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "bilibili":
            cfg.plugins.bilibili.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "memes":
            cfg.plugins.memes.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "memewiki":
            cfg.plugins.memewiki.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "autonomy":
            cfg.autonomy.enabled = enabled
            runtime.config.save_app(cfg)
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "qq":
            cfg.onebot.enabled = enabled
            runtime.config.save_app(cfg)
            await runtime.qq_adapter.stop()
            if enabled:
                await runtime.qq_adapter.start()
            return {"ok": True, "plugin_id": plugin_id, "enabled": enabled}
        if plugin_id == "memory":
            raise HTTPException(status_code=400, detail="统一记忆引擎为大脑核心底座，始终保持开启")
        raise HTTPException(status_code=404, detail=f"未知插件: {plugin_id}")

    @app.get("/api/plugins/bilibili/status")
    async def bilibili_status() -> dict[str, Any]:
        return {"ok": True, "status": runtime.bili_auth.status_dict()}

    @app.post("/api/plugins/bilibili/login/start")
    async def bilibili_qr_start() -> dict[str, Any]:
        try:
            return await runtime.bili_auth.start_qr_login()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)[:200]) from exc

    @app.post("/api/plugins/bilibili/login/poll")
    async def bilibili_qr_poll(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            res = await runtime.bili_auth.poll_qr_login(str(payload.get("qrcode_key") or ""))
            if res.get("state") == "logged_in":
                runtime.bilibili_session.invalidate_auth_cache()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:200]) from exc

    @app.post("/api/plugins/bilibili/login/import")
    async def bilibili_cookie_import(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            st = await runtime.bili_auth.import_cookie(str(payload.get("cookie") or ""))
            runtime.bilibili_session.invalidate_auth_cache()
            return {"ok": True, "status": st}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:200]) from exc

    @app.post("/api/plugins/bilibili/logout")
    async def bilibili_logout() -> dict[str, Any]:
        st = runtime.bili_auth.logout()
        runtime.bilibili_session.invalidate_auth_cache()
        return {"ok": True, "status": st}

    # --- MemeWiki (dsh-memewiki) ---
    @app.get("/api/plugins/memewiki/state")
    async def memewiki_state() -> dict[str, Any]:
        return {"ok": True, **runtime.memewiki.status_dict()}

    @app.post("/api/plugins/memewiki/config")
    async def memewiki_config(payload: dict[str, Any]) -> dict[str, Any]:
        cfg = runtime.config.app
        mw = cfg.plugins.memewiki
        if "enabled" in payload:
            mw.enabled = bool(payload["enabled"])
        if "auto_prefetch" in payload:
            mw.auto_prefetch = bool(payload["auto_prefetch"])
        if "troll_override" in payload:
            mw.troll_override = bool(payload["troll_override"])
        if "troll_level" in payload:
            mw.troll_level = max(0, min(100, int(payload["troll_level"])))
        if "submit_nickname" in payload and str(payload["submit_nickname"]).strip():
            mw.submit_nickname = str(payload["submit_nickname"]).strip()[:40]
        if "feedback_contact" in payload:
            mw.feedback_contact = str(payload["feedback_contact"] or "").strip()[:200]
        runtime.config.save_app(cfg)
        return {"ok": True, **runtime.memewiki.status_dict()}

    @app.post("/api/plugins/memewiki/update")
    async def memewiki_update() -> dict[str, Any]:
        result = await runtime.memewiki.pull_official_update()
        if not result.get("ok"):
            return result
        return {**result, "state": runtime.memewiki.status_dict()}

    @app.get("/api/plugins/memewiki/entries")
    async def memewiki_entries(q: str = "", limit: int = 30, offset: int = 0) -> dict[str, Any]:
        total, items = runtime.memewiki.list_entries(query=q, limit=limit, offset=offset)
        return {"ok": True, "total": total, "items": items}

    @app.post("/api/plugins/memewiki/entries")
    async def memewiki_save_entry(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            item = runtime.memewiki.save_entry(payload)
            return {"ok": True, "item": item}
        except (ValueError, LookupError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/plugins/memewiki/entries/delete")
    async def memewiki_delete_entry(payload: dict[str, Any]) -> dict[str, Any]:
        ok = runtime.memewiki.delete_entry(str(payload.get("title") or ""))
        if not ok:
            raise HTTPException(status_code=404, detail="词条不存在")
        return {"ok": True}

    @app.post("/api/plugins/memewiki/feedback/claim")
    async def memewiki_feedback_claim() -> dict[str, Any]:
        return await runtime.memewiki.claim_feedback_credential()

    @app.get("/api/memory/routes")
    async def list_memory_routes(limit: int = 40, pool: str = "") -> dict[str, Any]:
        """模型自己选池的理由与证据：审计分池质量，不再让 reason 只留在一次工具回执里。"""
        lim = max(1, min(200, limit))
        where = "WHERE pool = ?" if pool else ""
        params: tuple[Any, ...] = (pool, lim) if pool else (lim,)
        rows = await runtime.db.fetchall(
            f"SELECT route_id, trace_id, pool, reason, content, source_stream, target_ref, evidence_json, created_at "
            f"FROM memory_routes {where} ORDER BY created_at DESC LIMIT ?",
            params,
        )
        return {"ok": True, "items": [dict(r) for r in rows]}

    @app.get("/api/memory/self_notes")
    async def list_self_notes() -> dict[str, Any]:
        return {
            "active": await runtime.self_notes.list_active(limit=30),
            "archived": await runtime.self_notes.list_archived(limit=30),
        }

    @app.post("/api/memory/self_notes")
    async def add_self_note(payload: dict[str, Any]) -> dict[str, Any]:
        txt = str(payload.get("narrative") or "").strip()
        if not txt:
            raise HTTPException(status_code=400, detail="narrative 不能为空")
        item = await runtime.self_notes.add_note(
            txt,
            weight=float(payload.get("weight") or 1.0),
            source_stream="web_manual",
            max_active=runtime.config.app.memory.max_active_self_notes,
            trigger=str(payload.get("trigger") or "").strip(),
        )
        return {"ok": True, "item": item}

    @app.delete("/api/memory/self_notes/{note_id}")
    async def delete_self_note(note_id: str) -> dict[str, Any]:
        ok = await runtime.self_notes.delete_note(note_id)
        if not ok:
            raise HTTPException(status_code=404, detail="SelfNote 不存在")
        return {"ok": True}

def register_media_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/visual_entities")
    async def list_visual_entities() -> dict[str, Any]:
        store = getattr(runtime, "visual_entities", None)
        if store is None:
            raise HTTPException(status_code=503, detail="视觉图鉴未初始化")
        return {
            "items": list(store._items.values()),
            "cheatsheet": store.render_cheatsheet(limit=12),
        }

    @app.post("/api/visual_entities")
    async def upsert_visual_entity(body: dict[str, Any]) -> dict[str, Any]:
        store = getattr(runtime, "visual_entities", None)
        if store is None:
            raise HTTPException(status_code=503, detail="视觉图鉴未初始化")
        image_bytes = None
        image_id = str((body or {}).get("image_id") or "")
        if image_id and getattr(runtime, "image_cache", None) is not None:
            got = runtime.image_cache.get(image_id)
            if got is not None:
                image_bytes = got[1]
        res = store.learn(
            str((body or {}).get("name") or ""),
            appearance=str((body or {}).get("appearance") or ""),
            meme=str((body or {}).get("meme") or ""),
            search_query=str((body or {}).get("search_query") or ""),
            image_bytes=image_bytes,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "写入失败"))
        return res

    @app.delete("/api/visual_entities/{entity_id}")
    async def delete_visual_entity(entity_id: str) -> dict[str, Any]:
        store = getattr(runtime, "visual_entities", None)
        if store is None:
            raise HTTPException(status_code=503, detail="视觉图鉴未初始化")
        removed = store._items.pop(str(entity_id), None)
        if removed is None:
            raise HTTPException(status_code=404, detail="角色不存在")
        store._save()
        return {"ok": True, "removed": removed.get("entity_id")}

    @app.get("/api/memes")
    async def list_memes(q: str = "", limit: int = 120) -> dict[str, Any]:
        return {
            "ok": True,
            "status": runtime.meme_vault.status_dict(),
            "items": runtime.meme_vault.list_all(query=q, limit=min(200, max(1, limit))),
        }

    @app.get("/api/memes/{meme_id}/raw")
    async def get_meme_raw(meme_id: str) -> Response:
        loaded = runtime.meme_vault.read_bytes(meme_id)
        if loaded is None:
            raise HTTPException(status_code=404, detail="表情包不存在")
        raw_bytes, rec = loaded
        return Response(content=raw_bytes, media_type=rec.mime)

    @app.post("/api/memes/upload")
    async def upload_meme(payload: dict[str, Any]) -> dict[str, Any]:
        import base64

        b64 = str(payload.get("content_base64") or "").strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        if not b64:
            raise HTTPException(status_code=400, detail="缺少图片数据 content_base64")
        # 先按编码长度估算原始体积：base64 解码约 1.33x 内存放大，超大请求不该先完整解码。
        if (len(b64) * 3) // 4 > 6 * 1024 * 1024 + 4096:
            raise HTTPException(status_code=400, detail="图片过大（上限 6MB）")
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Base64 图片格式无效") from exc
        tags_raw = payload.get("tags") or []
        if isinstance(tags_raw, str):
            tags = [t.strip() for t in tags_raw.replace("，", ",").split(",") if t.strip()]
        else:
            tags = [str(t).strip() for t in tags_raw if str(t).strip()]
        try:
            rec, created = runtime.meme_vault.save_meme_bytes(
                raw_bytes,
                description=str(payload.get("description") or "").strip(),
                tags=tags,
                source="uploaded",
            )
            return {"ok": True, "created": created, "item": rec.to_public_dict()}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:180]) from exc

    @app.patch("/api/memes/{meme_id}")
    async def patch_meme(meme_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        tags_raw = payload.get("tags")
        tags = None
        if isinstance(tags_raw, str):
            tags = [t.strip() for t in tags_raw.replace("，", ",").split(",") if t.strip()]
        elif isinstance(tags_raw, list):
            tags = [str(t).strip() for t in tags_raw if str(t).strip()]
        rec = runtime.meme_vault.update_metadata(
            meme_id,
            description=payload.get("description"),
            tags=tags,
        )
        if rec is None:
            raise HTTPException(status_code=404, detail="表情包不存在")
        return {"ok": True, "item": rec.to_public_dict()}

    @app.delete("/api/memes/{meme_id}")
    async def delete_meme(meme_id: str) -> dict[str, Any]:
        if not runtime.meme_vault.delete(meme_id):
            raise HTTPException(status_code=404, detail="表情包不存在")
        return {"ok": True}

    @app.post("/api/memes/{meme_id}/send")
    async def send_meme_to_stream(meme_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        sid = str((payload or {}).get("stream_id") or WebChatAdapter.STREAM_ID).strip()
        res = await runtime.heartflow.deliver_meme_direct(sid, meme_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "发送失败"))
        return res

    # --- Customizable Console Branding & Avatar/Banner Assets ---
    _BRANDING_EXT_MIME = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "gif": "image/gif",
    }
    _BRANDING_FMT_EXT = {
        "PNG": "png",
        "JPEG": "jpg",
        "WEBP": "webp",
        "GIF": "gif",
    }

    def _branding_dir() -> Path:
        return runtime.config.data_dir / "branding"

    def _find_branding_asset(slot: str) -> Path | None:
        bdir = _branding_dir()
        if not bdir.exists():
            return None
        for ext in ("png", "jpg", "jpeg", "webp", "gif"):
            p = bdir / f"{slot}.{ext}"
            if p.is_file():
                return p
        return None

    def _branding_payload() -> dict[str, Any]:
        br = runtime.config.app.branding.model_dump(mode="json")
        av_file = _find_branding_asset("avatar")
        bn_file = _find_branding_asset("banner")
        resolved_av = br.get("avatar_url") or (f"/api/branding/asset/avatar?v={int(av_file.stat().st_mtime * 1000)}" if av_file else "")
        resolved_bn = br.get("banner_url") or (f"/api/branding/asset/banner?v={int(bn_file.stat().st_mtime * 1000)}" if bn_file else "")
        assets_dir = runtime.config.web_dir / "assets"
        local_assets: list[dict[str, str]] = []
        if assets_dir.is_dir():
            for fp in sorted(assets_dir.iterdir()):
                if fp.is_file() and fp.suffix.lower().lstrip(".") in _BRANDING_EXT_MIME:
                    local_assets.append({"name": fp.name, "url": f"/static/assets/{fp.name}"})
        return {
            "ok": True,
            "bot_name": str(runtime.config.app.persona.name or "").strip(),
            "born_date": str(runtime.config.app.persona.born_date or "").strip(),
            "branding": br,
            "has_custom_avatar": av_file is not None,
            "has_custom_banner": bn_file is not None,
            "resolved_avatar_url": resolved_av,
            "resolved_banner_url": resolved_bn,
            "local_assets": local_assets,
        }

    @app.get("/api/branding")
    async def get_branding() -> dict[str, Any]:
        return _branding_payload()

    @app.put("/api/branding")
    async def put_branding(payload: dict[str, Any]) -> dict[str, Any]:
        from app.config import BrandingConfig

        next_cfg = runtime.config.app.model_copy(deep=True)
        raw_br = payload.get("branding") if isinstance(payload.get("branding"), dict) else payload
        merged_br = next_cfg.branding.model_dump(mode="json")
        for key in (
            "console_title",
            "subtitle",
            "tagline",
            "hero_badge",
            "hero_description",
            "avatar_url",
            "banner_url",
            "avatar_focus",
            "banner_focus",
            "accent_preset",
        ):
            if key in raw_br and raw_br[key] is not None:
                val = str(raw_br[key]).strip()
                if key in ("avatar_url", "banner_url") and val:
                    low_v = val.lower()
                    if not (low_v.startswith(("https://", "http://")) or (val.startswith("/") and not val.startswith("//"))):
                        val = ""
                if key in ("avatar_focus", "banner_focus") and val:
                    if not re.fullmatch(r"\d{1,3}%\s+\d{1,3}%", val):
                        val = "50% 50%"
                merged_br[key] = val
        next_cfg.branding = BrandingConfig.model_validate(merged_br)
        if isinstance(payload.get("bot_name"), str) and payload["bot_name"].strip():
            next_cfg.persona.name = payload["bot_name"].strip()[:40]
        if isinstance(payload.get("born_date"), str) and payload["born_date"].strip():
            next_cfg.persona.born_date = payload["born_date"].strip()[:20]
        runtime.config.save_app(next_cfg)
        return _branding_payload()

    @app.get("/api/branding/asset/{slot}")
    async def get_branding_asset(slot: str) -> Response:
        if slot not in {"avatar", "banner"}:
            raise HTTPException(status_code=404, detail="无效的图像槽位")
        fp = _find_branding_asset(slot)
        if fp is None:
            raise HTTPException(status_code=404, detail="未上传自定义图像")
        ext = fp.suffix.lower().lstrip(".")
        return Response(
            content=fp.read_bytes(),
            media_type=_BRANDING_EXT_MIME.get(ext, "application/octet-stream"),
            headers={"Cache-Control": "no-cache"},
        )

    @app.post("/api/branding/asset/{slot}")
    async def upload_branding_asset(slot: str, payload: dict[str, Any]) -> dict[str, Any]:
        import base64
        import io
        from PIL import Image

        if slot not in {"avatar", "banner"}:
            raise HTTPException(status_code=400, detail="slot 仅支持 avatar 或 banner")
        b64 = str(payload.get("content_base64") or "").strip()
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        if not b64:
            raise HTTPException(status_code=400, detail="缺少图片数据 content_base64")
        # 先按编码长度估算原始体积：base64 解码约 1.33x 内存放大，超大请求不该先完整解码。
        if (len(b64) * 3) // 4 > 6 * 1024 * 1024 + 4096:
            raise HTTPException(status_code=400, detail="图片过大（上限 6MB）")
        try:
            raw_bytes = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Base64 图片格式无效") from exc
        if len(raw_bytes) > 6 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="图片过大（上限 6MB）")
        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                fmt = str(img.format or "").upper()
                img.verify()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="无法识别的图片文件") from exc
        ext = _BRANDING_FMT_EXT.get(fmt)
        if not ext:
            raise HTTPException(status_code=400, detail=f"仅支持 PNG / JPEG / WebP / GIF（当前: {fmt or '未知'}）")

        bdir = _branding_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        for old_ext in ("png", "jpg", "jpeg", "webp", "gif"):
            old_p = bdir / f"{slot}.{old_ext}"
            if old_p.exists() and old_ext != ext:
                try:
                    old_p.unlink()
                except OSError:
                    pass
        target = bdir / f"{slot}.{ext}"
        tmp = bdir / f".{slot}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_bytes(raw_bytes)
        tmp.replace(target)

        ts = int(time.time() * 1000)
        next_cfg = runtime.config.app.model_copy(deep=True)
        if slot == "avatar":
            next_cfg.branding.avatar_url = f"/api/branding/asset/avatar?v={ts}"
        else:
            next_cfg.branding.banner_url = f"/api/branding/asset/banner?v={ts}"
        runtime.config.save_app(next_cfg)
        return _branding_payload()

    @app.delete("/api/branding/asset/{slot}")
    async def delete_branding_asset(slot: str) -> dict[str, Any]:
        if slot not in {"avatar", "banner"}:
            raise HTTPException(status_code=400, detail="slot 仅支持 avatar 或 banner")
        bdir = _branding_dir()
        if bdir.exists():
            for ext in ("png", "jpg", "jpeg", "webp", "gif"):
                p = bdir / f"{slot}.{ext}"
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        next_cfg = runtime.config.app.model_copy(deep=True)
        if slot == "avatar":
            next_cfg.branding.avatar_url = ""
        else:
            next_cfg.branding.banner_url = ""
        runtime.config.save_app(next_cfg)
        return _branding_payload()
