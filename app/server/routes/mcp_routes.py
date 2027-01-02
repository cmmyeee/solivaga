from __future__ import annotations

import re
from typing import Any
from fastapi import HTTPException

from app.config import MCPServerConfig
from app.server.deps import RouterContext, _is_masked


def register_mcp_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime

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
