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

def register_health_desktop_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "name": runtime.config.app.persona.name,
            "version": os.environ.get("SOULFLOW_APP_VERSION", "dev"),
            "desktop": os.environ.get("SOULFLOW_DESKTOP") == "1",
            "pid": os.getpid(),
            "ts": int(time.time() * 1000),
        }

    @app.get("/api/desktop/info")
    async def desktop_info() -> dict[str, Any]:
        app_root_raw = str(os.environ.get("SOULFLOW_APP_ROOT") or "").strip()
        slot_state: dict[str, Any] = {}
        if app_root_raw:
            cur_json = Path(app_root_raw) / "versions" / "current.json"
            if cur_json.is_file():
                try:
                    slot_state = json.loads(cur_json.read_text(encoding="utf-8"))
                except Exception:
                    slot_state = {}
        settings_path = runtime.config.root_dir / "desktop_settings.json"
        settings_data: dict[str, Any] = {}
        if settings_path.is_file():
            try:
                loaded = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    settings_data = loaded
            except Exception:
                settings_data = {}
        close_behavior = str(settings_data.get("close_behavior") or "ask").strip().lower()
        if close_behavior not in ("ask", "minimize", "quit"):
            close_behavior = "ask"
        return {
            "ok": True,
            "desktop": os.environ.get("SOULFLOW_DESKTOP") == "1",
            "bridge_ready": bool(os.environ.get("SOULFLOW_DESKTOP_CTL_URL") and os.environ.get("SOULFLOW_DESKTOP_CTL_TOKEN")),
            "version": os.environ.get("SOULFLOW_APP_VERSION", "dev"),
            "host": eff_host,
            "port": eff_port,
            "pid": os.getpid(),
            "code_dir": str(runtime.config.code_dir),
            "data_dir": str(runtime.config.root_dir),
            "anchor_dir": str(runtime.config.anchor_dir),
            "napuketto_dir": str(getattr(runtime.config, "napuketto_dir", runtime.config.root_dir / "napuketto")),
            "qq_engine_mode": str(getattr(runtime.config.app.onebot, "engine_mode", "anchor") or "anchor"),
            "anchor_launched_by_us": bool(getattr(runtime, "_anchor_launched_by_us", False)),
            "qq_engine_launched_by_us": str(getattr(runtime, "_qq_engine_launched_by_us", "") or ""),
            "slots": slot_state,
            "update_manifest_url": str(settings_data.get("update_manifest_url") or ""),
            "default_update_manifest_url": "https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json",
            "close_behavior": close_behavior,
        }

    @app.put("/api/desktop/settings")
    async def put_desktop_settings(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        settings_path = runtime.config.root_dir / "desktop_settings.json"
        data: dict[str, Any] = {}
        if settings_path.is_file():
            try:
                loaded = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        if "update_manifest_url" in payload:
            url = str(payload.get("update_manifest_url") or "").strip()
            if url:
                from urllib.parse import urlparse

                parsed = urlparse(url)
                scheme = parsed.scheme.lower()
                host = (parsed.hostname or "").lower()
                is_loopback = host in ("localhost", "127.0.0.1", "::1")
                if scheme != "https" and not (scheme == "http" and is_loopback):
                    raise HTTPException(status_code=400, detail="更新清单地址必须使用 https://（仅本机回环调试允许 http://）")
            data["update_manifest_url"] = url[:512]
        if "close_behavior" in payload:
            cb = str(payload.get("close_behavior") or "ask").strip().lower()
            if cb not in ("ask", "minimize", "quit"):
                raise HTTPException(status_code=400, detail="close_behavior 仅支持 ask / minimize / quit")
            data["close_behavior"] = cb
        _atomic_write_text(settings_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return {
            "ok": True,
            "update_manifest_url": str(data.get("update_manifest_url") or ""),
            "close_behavior": str(data.get("close_behavior") or "ask"),
        }

    def _read_ui_prefs_raw() -> dict[str, Any]:
        prefs_path = runtime.config.root_dir / "ui_prefs.json"
        if not prefs_path.is_file():
            return {}
        try:
            loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    def _serialize_ui_prefs(raw: dict[str, Any]) -> dict[str, Any]:
        dismissed = bool(raw.get("onboarding_dismissed", False))
        try:
            ver = max(0, min(999, int(raw.get("onboarding_version") or 0)))
        except (TypeError, ValueError):
            ver = 0
        try:
            step = max(0, min(20, int(raw.get("onboarding_last_step") or 0)))
        except (TypeError, ValueError):
            step = 0
        return {
            "ok": True,
            "onboarding_dismissed": dismissed,
            "onboarding_version": ver,
            "onboarding_last_step": step,
        }

    @app.get("/api/ui/prefs")
    async def get_ui_prefs() -> dict[str, Any]:
        # 独立存放于 user_data/ui_prefs.json，不改 brain.sqlite 或 app.yaml，热更新/回滚零风险。
        return _serialize_ui_prefs(_read_ui_prefs_raw())

    @app.put("/api/ui/prefs")
    async def put_ui_prefs(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        prefs_path = runtime.config.root_dir / "ui_prefs.json"
        data = _read_ui_prefs_raw()
        if "onboarding_dismissed" in payload:
            data["onboarding_dismissed"] = bool(payload.get("onboarding_dismissed"))
        if "onboarding_version" in payload:
            try:
                data["onboarding_version"] = max(0, min(999, int(payload.get("onboarding_version") or 0)))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="onboarding_version 必须为整数")
        if "onboarding_last_step" in payload:
            try:
                data["onboarding_last_step"] = max(0, min(20, int(payload.get("onboarding_last_step") or 0)))
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="onboarding_last_step 必须为整数")
        _atomic_write_text(prefs_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return _serialize_ui_prefs(data)

    @app.post("/api/desktop/action")
    async def desktop_action(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        ctl_url = str(os.environ.get("SOULFLOW_DESKTOP_CTL_URL") or "").strip().rstrip("/")
        ctl_tok = str(os.environ.get("SOULFLOW_DESKTOP_CTL_TOKEN") or "").strip()
        if not ctl_url or not ctl_tok:
            raise HTTPException(status_code=400, detail="当前未运行在 SoulFlow 桌面端托管环境中")
        action = str(payload.get("action") or "").strip()
        allowed = {
            "open_data_dir",
            "open_logs_dir",
            "pick_local_update",
            "check_remote_update",
            "rollback_version",
            "restart_backend",
            "hide_window",
            "quit_app",
        }
        if action not in allowed:
            raise HTTPException(status_code=400, detail=f"不支持的桌面操作: {action}")
        target_endpoint = "quit" if action == "quit_app" else action
        forward_payload: dict[str, Any] = {"action": action}
        if action == "quit_app":
            forward_payload["stop_anchor"] = True
        if os.environ.get("SOULFLOW_ALLOW_EXPLICIT_UPDATE_PATH") == "1":
            for k in ("zip_path", "manifest_url"):
                if k in payload and payload[k] is not None:
                    forward_payload[k] = str(payload[k])
        import httpx

        try:
            async with httpx.AsyncClient(trust_env=False, timeout=180.0) as client:
                resp = await client.post(
                    f"{ctl_url}/ctl/{target_endpoint}",
                    headers={"X-SF-Desktop-Token": ctl_tok},
                    json=forward_payload,
                )
            try:
                body = resp.json()
            except Exception:
                body = {"ok": resp.status_code < 400, "message": resp.text[:300]}
            if resp.status_code >= 400:
                raise HTTPException(status_code=resp.status_code, detail=str(body.get("detail") or body.get("message") or "桌面操作失败"))
            return body if isinstance(body, dict) else {"ok": True}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"连接桌面外壳控制桥失败: {exc}") from exc

    @app.post("/api/desktop/shutdown")
    async def desktop_shutdown(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
        if os.environ.get("SOULFLOW_DESKTOP") != "1":
            raise HTTPException(status_code=400, detail="仅桌面托管模式支持此接口")
        stop_anchor = payload.get("stop_anchor")
        if isinstance(stop_anchor, bool):
            app.state.stop_anchor_on_exit = stop_anchor
        cb = getattr(app.state, "request_shutdown", None)
        if callable(cb):
            asyncio.get_running_loop().call_later(0.05, cb)
            return {"ok": True, "shutting_down": True}
        return {"ok": False, "detail": "shutdown hook not attached"}

    @app.websocket("/ws/live")
    async def ws_live(ws: WebSocket) -> None:
        if not auth.host_allowed(ws.headers.get("host", "")):
            await ws.close(code=4403)
            return
        if not origin_allowed(ws.headers.get("origin", ""), eff_cors):
            await ws.close(code=4403)
            return
        token = ConsoleAuth.token_from_request(dict(ws.headers), ws.query_params.get("token", ""))
        if not auth.token_matches(token):
            await ws.close(code=4401)
            return
        await runtime.ws_hub.connect(ws)
        try:
            await ws.send_json({"type": "hello", "data": {"state": runtime.self_core.effective_state().model_dump()}})
            while True:
                await ws.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            # 取消（服务关闭）/任何退出路径都要摘掉连接，否则会留在 _clients 里吃广播
            runtime.ws_hub.disconnect(ws)

    @app.websocket("/ws/onebot")
    @app.websocket("/onebot/v11/ws")
    async def ws_onebot_reverse(ws: WebSocket) -> None:
        if not auth.host_allowed(ws.headers.get("host", "")):
            await ws.close(code=4003)
            return
        await runtime.qq_adapter.accept_reverse_ws(ws)
