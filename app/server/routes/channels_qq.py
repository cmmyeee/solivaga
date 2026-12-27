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

class AnchorActionBody(BaseModel):
    confirm: bool = False
    stop_desktop_qq: bool = False


class QQEngineActionBody(BaseModel):
    confirm: bool = False
    stop_desktop_qq: bool = False
    qr_only: bool = False
    mode: str = ""


class QQArtifactUpdateBody(BaseModel):
    enable_after: bool = True
    mode: str = "napuketto"

def register_channels_qq_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.post("/api/onebot/reconnect")
    async def onebot_reconnect() -> dict[str, Any]:
        await runtime.qq_adapter.stop()
        if runtime.config.app.onebot.enabled:
            await runtime.qq_adapter.start()
        return {"ok": True, "status": runtime.qq_adapter.status_dict()}

    async def _apply_managed_forward(*, backend: str, port: int, ws_url: str = "", token: str = "") -> None:
        """Point SoulFlow's forward OneBot client at a managed engine (napuketto or anchor)."""
        ob = runtime.config.app.onebot
        ob.enabled = True
        ob.engine_mode = backend
        ob.connection_mode = "forward"
        ob.ws_url = ws_url or f"ws://127.0.0.1:{int(port or 3001)}"
        ob.access_token = token
        runtime.config.save_app(runtime.config.app)
        await runtime.qq_adapter.stop()
        await runtime.qq_adapter.start()
        if getattr(runtime.qq_adapter, "_task", None) is not None:
            for _ in range(12):
                if runtime.qq_adapter.online:
                    break
                await asyncio.sleep(0.15)

    async def _apply_anchor_forward(*, port: int, ws_url: str = "") -> None:
        """Point SoulFlow's forward OneBot client at Anchor without leaking tokens."""
        await _apply_managed_forward(
            backend="anchor",
            port=port,
            ws_url=ws_url,
            token=runtime.anchor.read_token(),
        )

    def _resolve_qq_mode(requested: str = "") -> str:
        req = str(requested or "").strip().lower()
        if req in ("napuketto", "external", "anchor"):
            return req
        if hasattr(runtime, "active_qq_engine_mode"):
            return runtime.active_qq_engine_mode()
        cur = str(getattr(runtime.config.app.onebot, "engine_mode", "anchor") or "anchor").strip().lower()
        return cur if cur in ("napuketto", "external", "anchor") else "anchor"

    def _external_engine_info() -> dict[str, Any]:
        ob = runtime.config.app.onebot
        st = runtime.qq_adapter.status_dict()
        issues: list[str] = []
        if not st.get("online"):
            if ob.connection_mode == "reverse" and not (ob.access_token or "").strip():
                issues.append("反向 WS 模式必须配置 Access Token，未配置前会拒绝外部协议端连入。")
            else:
                issues.append(
                    "外部自备 OneBot v11 模式：由你自行启动任意兼容协议端（如 Napuketto / NapCat / Lagrange / LLOneBot），"
                    "SoulFlow 仅通过标准 OneBot v11 WebSocket 通信，不托管外部进程。"
                )
        return {
            "installed": True,
            "managed": False,
            "backend": "external",
            "version": "OneBot v11",
            "engine_online": bool(st.get("online")),
            "connection_mode": ob.connection_mode,
            "ws_url": ob.ws_url,
            "reverse_ws_endpoint": st.get("reverse_ws_endpoint", ""),
            "token_present": bool((ob.access_token or "").strip()),
            "login_phase": "online" if st.get("online") else "external_waiting",
            "qr_available": False,
            "qr_stale": False,
            "serve_alive": False,
            "engine": (
                {
                    "online": True,
                    "self": {
                        "nickname": st.get("self_nickname") or "",
                        "user_id_masked": st.get("account_id_masked") or "",
                    },
                }
                if st.get("online")
                else None
            ),
            "issues": issues,
        }

    @app.get("/api/qq/engine")
    async def qq_engine_state(mode: str = "") -> dict[str, Any]:
        active = _resolve_qq_mode("")
        target = _resolve_qq_mode(mode)
        if target == "external":
            info = _external_engine_info()
        elif target == "napuketto":
            info = await runtime.napuketto.detect_async()
        else:
            info = await runtime.anchor.detect_async()
        return {"ok": True, "active_mode": active, "mode": target, **info}

    @app.get("/api/qq/engine/qr")
    async def qq_engine_qr(mode: str = "") -> Response:
        target = _resolve_qq_mode(mode)
        if target == "external":
            raise HTTPException(status_code=400, detail="外部自备 OneBot v11 模式不托管扫码二维码，请在你的外部协议端扫码登录")
        engine = runtime.napuketto if target == "napuketto" else runtime.anchor
        qr = engine.qr_info()
        p = Path(str(qr.get("qr_path") or "")) if qr.get("qr_available") else None
        if p is None or not p.is_file():
            if qr.get("qr_stale"):
                raise HTTPException(
                    status_code=404,
                    detail=f"二维码已过期（{qr.get('qr_age_sec', 0)} 秒前生成），请稍候换码或重新启动引擎",
                )
            raise HTTPException(status_code=404, detail="当前没有待扫描的二维码")
        return Response(content=p.read_bytes(), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.get("/api/qq/engine/doctor")
    async def qq_engine_doctor(mode: str = "") -> dict[str, Any]:
        target = _resolve_qq_mode(mode)
        if target == "napuketto":
            res = await runtime.napuketto.doctor_async()
            return {"mode": target, **res}
        if target == "anchor":
            info = await runtime.anchor.detect_async()
            checks = [
                {
                    "group": "install",
                    "id": "anchor-root",
                    "status": "pass" if info.get("installed") else "fail",
                    "message": f"Anchor 目录：{info.get('install_dir') or '未找到'}",
                },
                {
                    "group": "runtime",
                    "id": "anchor-online",
                    "status": "pass" if info.get("engine_online") else "warn",
                    "message": "Anchor 已在线" if info.get("engine_online") else f"当前状态：{info.get('login_phase')}",
                },
            ]
            for idx, msg in enumerate(info.get("issues") or []):
                checks.append({"group": "issue", "id": f"issue-{idx}", "status": "warn", "message": str(msg)})
            n_fail = sum(1 for c in checks if c["status"] == "fail")
            n_warn = sum(1 for c in checks if c["status"] == "warn")
            n_pass = sum(1 for c in checks if c["status"] == "pass")
            return {
                "ok": n_fail == 0,
                "mode": target,
                "status": "fail" if n_fail else ("warn" if n_warn else "pass"),
                "summary": {"pass": n_pass, "warn": n_warn, "fail": n_fail},
                "checks": checks,
            }
        # external mode doctor
        ob = runtime.config.app.onebot
        st = runtime.qq_adapter.status_dict()
        checks = [
            {
                "group": "config",
                "id": "connection-mode",
                "status": "pass",
                "message": f"外部 OneBot v11 模式：{ob.connection_mode} ({ob.ws_url if ob.connection_mode == 'forward' else st.get('reverse_ws_endpoint')})",
            },
            {
                "group": "auth",
                "id": "token",
                "status": "fail" if (ob.connection_mode == "reverse" and not (ob.access_token or "").strip()) else "pass",
                "message": "已配置 Access Token" if (ob.access_token or "").strip() else ("反向 WS 缺少必填 Access Token" if ob.connection_mode == "reverse" else "正向 WS 未配置 Token（本地无鉴权服务可留空）"),
            },
            {
                "group": "connection",
                "id": "ws-online",
                "status": "pass" if st.get("online") else "warn",
                "message": "OneBot WS 已连线" if st.get("online") else f"尚未连线：{st.get('last_error') or st.get('status')}",
            },
        ]
        n_fail = sum(1 for c in checks if c["status"] == "fail")
        n_warn = sum(1 for c in checks if c["status"] == "warn")
        n_pass = sum(1 for c in checks if c["status"] == "pass")
        return {
            "ok": n_fail == 0,
            "mode": target,
            "status": "fail" if n_fail else ("warn" if n_warn else "pass"),
            "summary": {"pass": n_pass, "warn": n_warn, "fail": n_fail},
            "checks": checks,
        }

    @app.post("/api/qq/engine/stop")
    async def qq_engine_stop(body: QQEngineActionBody | None = None) -> dict[str, Any]:
        target = _resolve_qq_mode(body.mode if body is not None else "")
        if target == "external":
            return {"ok": True, "backend": "external", "stopped": False, "detail": "外部自备协议端不由 SoulFlow 托管停止"}
        engine = runtime.napuketto if target == "napuketto" else runtime.anchor
        res = await engine.stop_async()
        label = "Napuketto" if target == "napuketto" else "锚 Anchor"
        if res.get("ok", True):
            runtime.add_log("info", "onebot", f"已停止 {label} 协议引擎")
        else:
            runtime.add_log("warn", "onebot", f"停止 {label} 协议引擎失败：{res.get('error') or 'unknown'}")
        return {"ok": True, **res}

    @app.post("/api/qq/engine/connect")
    async def qq_engine_connect(body: QQEngineActionBody | None = None) -> dict[str, Any]:
        target = _resolve_qq_mode(body.mode if body is not None else "")
        if target == "external":
            next_cfg = runtime.config.app.model_copy(deep=True)
            next_cfg.onebot.engine_mode = "external"
            next_cfg.onebot.enabled = True
            runtime.config.save_app(next_cfg)
            await runtime.qq_adapter.stop()
            await runtime.qq_adapter.start()
            return {"ok": True, "backend": "external", "status": runtime.qq_adapter.status_dict()}

        engine = runtime.napuketto if target == "napuketto" else runtime.anchor
        label = "Napuketto" if target == "napuketto" else "锚 Anchor"
        info = await engine.detect_async()
        if not info.get("installed"):
            raise HTTPException(status_code=400, detail=f"未找到 {label} 安装目录，请先安装或指定 install_dir")
        if not info.get("engine_online"):
            port = int(info.get("port") or 3001)
            raise HTTPException(
                status_code=400,
                detail=f"{label} 引擎（:{port}）尚未响应：若刚启动请先扫码或稍候再连接",
            )
        port = int(info.get("port") or 3001)
        await _apply_managed_forward(
            backend=target,
            port=port,
            ws_url=str(info.get("ws_url") or ""),
            token=engine.read_token(),
        )
        runtime.add_log("info", "onebot", f"已切换到 {label} 正向 WS (:{port})")
        return {
            "ok": True,
            "backend": target,
            "engine": info.get("engine") or {},
            "status": runtime.qq_adapter.status_dict(),
        }

    @app.post("/api/qq/engine/launch")
    async def qq_engine_launch(body: QQEngineActionBody) -> dict[str, Any]:
        target = _resolve_qq_mode(body.mode)
        if target == "external":
            raise HTTPException(
                status_code=400,
                detail="当前为「外部自备 OneBot v11」模式，请直接启动你的外部协议端并填好 WS 地址与 Token。",
            )
        label = "Napuketto (MIT)" if target == "napuketto" else "锚 Anchor"
        if not body.confirm:
            raise HTTPException(
                status_code=409,
                detail=f"启动 {label} 协议端并托管接入，确认后请传 confirm=true。",
            )
        engine = runtime.napuketto if target == "napuketto" else runtime.anchor
        info = await engine.detect_async()
        try:
            launch_kwargs: dict[str, Any] = {}
            if body.stop_desktop_qq:
                launch_kwargs["stop_desktop_qq"] = True
            if target == "napuketto" and body.qr_only:
                launch_kwargs["qr_only"] = True
            res = await engine.launch_async(**launch_kwargs)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:300]) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc

        if hasattr(runtime, "_qq_engine_launched_by_us"):
            runtime._qq_engine_launched_by_us = target
        if target == "anchor" and hasattr(runtime, "_anchor_launched_by_us"):
            runtime._anchor_launched_by_us = True

        port = int(res.get("port") or info.get("port") or getattr(engine.cfg, "ws_port", 3001) or 3001)
        if not res.get("qr_needed"):
            await _apply_managed_forward(backend=target, port=port, token=engine.read_token())
        elif runtime.config.app.onebot.engine_mode != target:
            next_cfg = runtime.config.app.model_copy(deep=True)
            next_cfg.onebot.engine_mode = target
            runtime.config.save_app(next_cfg)

        raw_self = dict(((res.get("health") or {}).get("self")) or {})
        raw_uid = str(raw_self.pop("user_id", "") or "")
        safe_self = {
            **raw_self,
            **({"user_id_masked": mask_account(raw_uid)} if raw_uid else {}),
        }
        runtime.add_log(
            "info",
            "onebot",
            f"已启动 {label} 引擎 (PID {res.get('pid')})" + ("，等待扫码登录" if res.get("qr_needed") else ""),
        )
        return {
            "ok": True,
            "backend": target,
            "qr_needed": bool(res.get("qr_needed")),
            "qr_fallback_used": bool(res.get("qr_fallback_used")),
            "qr_url": str(res.get("qr_url") or ""),
            "pid": res.get("pid"),
            "engine": {"pid": res.get("pid"), "self": safe_self},
            "status": runtime.qq_adapter.status_dict(),
        }

    @app.post("/api/qq/engine/qq-update")
    async def qq_engine_qq_update(body: QQArtifactUpdateBody | None = None) -> dict[str, Any]:
        target = _resolve_qq_mode(body.mode if body is not None else "napuketto")
        if target != "napuketto":
            raise HTTPException(status_code=400, detail="仅 Napuketto 模式支持下载受管 QQ 构件")
        enable_after = True if body is None else bool(body.enable_after)
        try:
            res = await runtime.napuketto.start_qq_update_async(enable_after=enable_after)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:300]) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc
        if not res.get("already_running"):
            runtime.add_log("info", "onebot", "已启动 Napuketto 受管推荐 QQ 构件下载任务")
        return {"ok": True, "backend": "napuketto", **res}

    @app.get("/api/backends/anchor")
    async def anchor_state() -> dict[str, Any]:
        return {"ok": True, **(await runtime.anchor.detect_async())}

    @app.get("/api/backends/anchor/qr")
    async def anchor_qr_image() -> Response:
        qr = runtime.anchor.qr_info()
        p = Path(str(qr.get("qr_path") or "")) if qr.get("qr_available") else None
        if p is None or not p.is_file():
            if qr.get("qr_stale"):
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"二维码已过期（{qr.get('qr_age_sec', 0)} 秒前生成）：等锚换下一张，"
                        "或点「启动锚引擎」重新出码"
                    ),
                )
            raise HTTPException(status_code=404, detail="当前没有待扫描的二维码")
        return Response(content=p.read_bytes(), media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/backends/anchor/stop")
    async def anchor_stop() -> dict[str, Any]:
        res = await runtime.anchor.stop_async()
        runtime.add_log("info", "onebot", "已停止锚 Anchor 协议引擎")
        return {"ok": True, **res}

    @app.post("/api/backends/anchor/connect")
    async def anchor_connect() -> dict[str, Any]:
        info = await runtime.anchor.detect_async()
        if not info.get("installed"):
            raise HTTPException(status_code=400, detail="未找到锚 Anchor 安装目录：请先安装或指定 install_dir")
        if not info.get("engine_online"):
            port = int(info.get("port") or 3001)
            raise HTTPException(
                status_code=400,
                detail=f"锚 Anchor 引擎（:{port}）尚未响应：若刚启动请先扫码或稍候再连接",
            )
        port = int(info.get("port") or 3001)
        await _apply_anchor_forward(port=port, ws_url=str(info.get("ws_url") or ""))
        runtime.add_log("info", "onebot", f"已切换到锚 Anchor 正向 WS (:{port})")
        return {
            "ok": True,
            "backend": "anchor",
            "engine": info.get("engine") or {},
            "status": runtime.qq_adapter.status_dict(),
        }

    @app.post("/api/backends/anchor/launch")
    async def anchor_launch(body: AnchorActionBody) -> dict[str, Any]:
        info = await runtime.anchor.detect_async()
        if not body.confirm:
            raise HTTPException(
                status_code=409,
                detail="启动锚（Anchor）协议端并托管接入，确认后请传 confirm=true。",
            )
        try:
            res = (
                await runtime.anchor.launch_async(stop_desktop_qq=True)
                if body.stop_desktop_qq
                else await runtime.anchor.launch_async()
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)[:300]) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)[:300]) from exc

        port = int(res.get("port") or info.get("port") or getattr(runtime.anchor.cfg, "ws_port", 3001) or 3001)
        if not res.get("qr_needed"):
            await _apply_anchor_forward(port=port)
        raw_self = dict(((res.get("health") or {}).get("self")) or {})
        raw_uid = str(raw_self.pop("user_id", "") or "")
        safe_self = {
            **raw_self,
            **({"user_id_masked": mask_account(raw_uid)} if raw_uid else {}),
        }
        runtime.add_log(
            "info",
            "onebot",
            f"已启动锚 Anchor 引擎 (PID {res.get('pid')})" + ("，等待扫码登录" if res.get("qr_needed") else ""),
        )
        return {
            "ok": True,
            "backend": "anchor",
            "qr_needed": bool(res.get("qr_needed")),
            "qr_url": str(res.get("qr_url") or ""),
            "pid": res.get("pid"),
            "engine": {"pid": res.get("pid"), "self": safe_self},
            "status": runtime.qq_adapter.status_dict(),
        }


    @app.post("/api/onebot/probe")
    async def probe_onebot() -> dict[str, Any]:
        import asyncio
        import socket
        import subprocess
        from urllib.parse import urlparse

        ob = runtime.config.app.onebot
        parsed = urlparse(ob.ws_url)
        target_host = parsed.hostname or "127.0.0.1"
        target_port = parsed.port or (443 if parsed.scheme == "wss" else 80)

        def _check_port(host: str, port: int) -> bool:
            try:
                with socket.create_connection((host, port), timeout=0.25):
                    return True
            except Exception:
                return False

        ports_to_scan = sorted({3000, 3001, 5700, 6185, 6700, 8080, target_port})
        open_ports = []
        for p in ports_to_scan:
            if await asyncio.to_thread(_check_port, "127.0.0.1", p):
                open_ports.append(p)

        qq_running = False
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["tasklist", "/FI", "IMAGENAME eq QQ.exe"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2,
            )
            qq_running = "QQ.exe" in (proc.stdout or "")
        except Exception:
            pass

        target_open = await asyncio.to_thread(_check_port, target_host, target_port)
        advice: list[str] = []
        if ob.connection_mode == "reverse":
            advice.append(f"当前处于反向 WS 模式，请在 Napuketto / NapCat / LLOneBot / Lagrange 中新增「WebSocket 客户端」指向 {runtime.qq_adapter.status_dict()['reverse_ws_endpoint']}。")
        elif not target_open:
            advice.append(f"配置的端口 {target_host}:{target_port} 未开启服务。")
            if ob.connection_mode == "forward":
                advice.append(
                    "正向 WS 需要一个运行中的 OneBot v11 协议端来监听这个端口："
                    "若使用内置托管的 Napuketto (MIT)，请在上方点击「启动 Napuketto」并扫码；"
                    "若使用外部自备协议端（Lagrange.OneBot / NapCat / LLOneBot），请确认其 ForwardWebSocket 已监听 "
                    f"{target_host}:{target_port}。"
                )
                if qq_running:
                    advice.append("注意：QQ.exe 正在运行并不代表有 OneBot 服务；官方客户端本身不提供 OneBot 接口，必须另起一个实现（Lagrange 不需要桌面 QQ）。")
            elif qq_running:
                advice.append("检测到桌面端 QQ.exe 正在运行，但尚未探测到 OneBot 正向 WS 端口。原生 QQ 不自带 OneBot 接口，需通过 NapCat / LLOneBot 启动并在其网络配置中启用「WebSocket 服务器」或改用反向 WS。")
            else:
                advice.append("未检测到 QQ.exe 进程，请先启动带 NapCat / LLOneBot 的 QQ。")
        else:
            advice.append(f"端口 {target_host}:{target_port} 已开放，如仍未连上请核对 Access Token 与 Bot QQ 号设置。")
            if ob.connection_mode == "forward":
                advice.append("服务在监听但握手上不去时，多半是 Access Token 不一致（服务端 appsettings.json / NapCat 配置里的 token 必须和这里完全相同）。")

        return {
            "ok": True,
            "connection_mode": ob.connection_mode,
            "target_host": target_host,
            "target_port": target_port,
            "target_open": target_open,
            "open_local_ports": open_ports,
            "qq_process_running": qq_running,
            "advice": advice,
        }

    # --- Autonomy & Intentions ---
    @app.get("/api/autonomy/state")
    async def autonomy_state() -> dict[str, Any]:
        return {
            "ok": True,
            "config": runtime.config.app.autonomy.model_dump(),
            "intentions": runtime.intentions.list_all(limit=30),
        }

    @app.post("/api/autonomy/trigger")
    async def autonomy_trigger(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        mode = str(body.get("mode") or "auto")
        res = await runtime.heartflow.run_autonomy_tick_once(force=True, mode=mode)
        return {"ok": True, "result": res}

    @app.post("/api/autonomy/intentions")
    async def autonomy_add_intention(payload: dict[str, Any]) -> dict[str, Any]:
        txt = str(payload.get("content") or "").strip()
        if not txt:
            raise HTTPException(status_code=400, detail="content 不能为空")
        item = runtime.intentions.add(
            content=txt,
            kind=str(payload.get("kind") or "explore"),
            target_stream_id=str(payload.get("target_stream_id") or ""),
            due_minutes=int(payload.get("due_minutes") or 0),
        )
        return {"ok": True, "item": item}

    @app.delete("/api/autonomy/intentions/{intention_id}")
    async def autonomy_delete_intention(intention_id: str) -> dict[str, Any]:
        ok = runtime.intentions.delete(intention_id)
        if not ok:
            raise HTTPException(status_code=404, detail="念头不存在")
        return {"ok": True}

def register_channels_hub_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/channels")
    async def list_channels_hub() -> dict[str, Any]:
        snap = await runtime.channels.snapshot_all()
        masked_app = runtime.config.masked_app_dict()
        return {
            "ok": True,
            **snap,
            "bilibili_config": (masked_app.get("channels") or {}).get("bilibili") or {},
        }

    @app.post("/api/channels/{platform_id}/toggle")
    async def toggle_channel(platform_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        pid = str(platform_id or "").strip().lower()
        enabled = bool(payload.get("enabled", False))
        if pid == "qq":
            next_cfg = runtime.config.app.model_copy(deep=True)
            next_cfg.onebot.enabled = enabled
            runtime.config.save_app(next_cfg)
            if enabled:
                await runtime.qq_adapter.start()
            else:
                await runtime.qq_adapter.stop()
            return {"ok": True, "channel": runtime.channels.snapshot_one("qq")}
        if pid == "bilibili":
            next_cfg = runtime.config.app.model_copy(deep=True)
            next_cfg.channels.bilibili.enabled = enabled
            runtime.config.save_app(next_cfg)
            if enabled:
                await runtime.bilibili_channel.start()
            else:
                await runtime.bilibili_channel.stop()
            return {"ok": True, "channel": runtime.channels.snapshot_one("bilibili")}
        raise HTTPException(status_code=400, detail=f"通道 {pid} 不支持切换")

    @app.put("/api/channels/bilibili/config")
    async def update_bilibili_channel_config(payload: dict[str, Any]) -> dict[str, Any]:
        next_cfg = runtime.config.app.model_copy(deep=True)
        bc = next_cfg.channels.bilibili
        old_enabled = bool(bc.enabled)

        def _parse_uid_list(raw_val: Any, old_list: list[str]) -> list[str]:
            if isinstance(raw_val, str):
                submitted = [x.strip() for x in raw_val.replace("，", ",").replace("\n", ",").split(",") if x.strip()]
            elif isinstance(raw_val, list):
                submitted = [str(x or "").strip() for x in raw_val if str(x or "").strip()]
            else:
                return list(old_list)
            out: list[str] = []
            same_len = len(submitted) == len(old_list)
            for idx, s in enumerate(submitted):
                if not _is_masked(s):
                    out.append(s)
                    continue
                if same_len and mask_account(old_list[idx]) == s:
                    out.append(old_list[idx])
                    continue
                cands = [x for x in old_list if mask_account(x) == s]
                if len(cands) == 1:
                    out.append(cands[0])
            return list(dict.fromkeys(out))

        for bool_k in ("enabled", "comments_enabled", "dm_enabled", "review_before_send", "dm_mutual_only", "push_highlights_to_day_stream"):
            if bool_k in payload:
                setattr(bc, bool_k, bool(payload[bool_k]))
        for int_k, lo, hi in (
            ("poll_interval_sec", 30, 600),
            ("max_replies_per_hour", 1, 30),
            ("max_replies_per_day", 1, 100),
            ("max_turns_per_thread", 1, 5),
            ("reply_delay_min_sec", 0, 120),
            ("reply_delay_max_sec", 0, 180),
        ):
            if int_k in payload and payload[int_k] is not None:
                try:
                    setattr(bc, int_k, max(lo, min(hi, int(payload[int_k]))))
                except (TypeError, ValueError):
                    pass
        if bc.reply_delay_max_sec < bc.reply_delay_min_sec:
            bc.reply_delay_max_sec = bc.reply_delay_min_sec
        if "owner_uid" in payload:
            raw_owner = str(payload.get("owner_uid") or "").strip()
            if not _is_masked(raw_owner):
                bc.owner_uid = raw_owner
        if "allowed_dm_uids" in payload:
            bc.allowed_dm_uids = _parse_uid_list(payload.get("allowed_dm_uids"), list(bc.allowed_dm_uids or []))
        if "auto_send_whitelist_uids" in payload:
            bc.auto_send_whitelist_uids = _parse_uid_list(
                payload.get("auto_send_whitelist_uids"),
                list(bc.auto_send_whitelist_uids or []),
            )
        if "allowed_comment_oids" in payload:
            raw_oids = payload.get("allowed_comment_oids")
            if isinstance(raw_oids, str):
                bc.allowed_comment_oids = [x.strip() for x in raw_oids.replace("，", ",").replace("\n", ",").split(",") if x.strip()]
            elif isinstance(raw_oids, list):
                bc.allowed_comment_oids = [str(x or "").strip() for x in raw_oids if str(x or "").strip()]
        if "comment_style_hint" in payload:
            bc.comment_style_hint = str(payload.get("comment_style_hint") or "").strip()[:300]

        runtime.config.save_app(next_cfg)
        if bc.enabled:
            await runtime.bilibili_channel.stop()
            await runtime.bilibili_channel.start()
        elif old_enabled and not bc.enabled:
            await runtime.bilibili_channel.stop()
        return {
            "ok": True,
            "channel": runtime.channels.snapshot_one("bilibili"),
            "bilibili_config": (runtime.config.masked_app_dict().get("channels") or {}).get("bilibili") or {},
        }

    @app.post("/api/channels/bilibili/poll")
    async def poll_bilibili_channel_now() -> dict[str, Any]:
        res = await runtime.bilibili_channel.poll_once()
        return {"ok": bool(res.get("ok", False)), **res, "channel": runtime.channels.snapshot_one("bilibili")}

    @app.get("/api/channels/outbox")
    async def list_channel_outbox(status: str = "pending", platform: str = "", limit: int = 50) -> dict[str, Any]:
        if runtime.channels.outbox is None:
            return {"ok": True, "items": [], "pending_count": 0}
        items = await runtime.channels.outbox.list_items(status=status, platform=platform, limit=limit)
        pending = await runtime.channels.outbox.count_pending(platform=platform)
        return {
            "ok": True,
            "items": [d.to_dict() for d in items],
            "pending_count": pending,
        }

    @app.post("/api/channels/outbox/{draft_id}/approve")
    async def approve_channel_outbox(draft_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        edited = payload.get("text") if isinstance(payload, dict) and "text" in payload else None
        res = await runtime.channels.approve_draft(draft_id, edited_text=edited)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "发送失败"))
        return res

    @app.post("/api/channels/outbox/{draft_id}/discard")
    async def discard_channel_outbox(draft_id: str) -> dict[str, Any]:
        res = await runtime.channels.discard_draft(draft_id)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "丢弃失败"))
        return res
