"""标准 MCP Client（stdio / Streamable HTTP）与 `/api/mcp/*` 路由端到端单测。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

from app.config import MCPServerConfig
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime as SolivagaRuntime
from app.server.api import create_app


async def test_mcp_client_stdio_and_streamable_http_bridge(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        server_script = tmp_path / "mini_mcp_server.py"
        server_script.write_text(
            """
import json, sys
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "serverInfo": {"name": "mini-math", "version": "0.1"}}}
    elif method == "tools/list":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "add_nums", "description": "Add two numbers", "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}}]}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        ans = int(args.get("a", 0)) + int(args.get("b", 0))
        out = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"sum={ans}"}]}}
    else:
        continue
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
""",
            encoding="utf-8",
        )
        cfg = rt.config.app.model_copy(deep=True)
        cfg.mcp.enabled = True
        cfg.mcp.servers = [
            MCPServerConfig(
                server_id="localmath",
                name="本地算术 MCP",
                enabled=True,
                transport="stdio",
                command=sys.executable,
                args=[str(server_script)],
                allowed_tiers=["owner_private"],
                read_only=True,
                deferred=True,
            ),
            MCPServerConfig(
                server_id="remotehttp",
                name="远端 HTTP MCP",
                enabled=True,
                transport="http",
                url="https://mcp.example.test/rpc",
                allowed_tiers=["owner_private", "public_square"],
                read_only=True,
                deferred=False,
            ),
        ]
        rt.config.save_app(cfg)

        def _http_mcp_handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            m = body.get("method")
            mid = body.get("id")
            if m == "initialize":
                return httpx.Response(
                    200,
                    headers={"Mcp-Session-Id": "sess_xyz", "Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": mid, "result": {"serverInfo": {"name": "http-demo"}}},
                )
            if m == "notifications/initialized":
                return httpx.Response(202, headers={"Mcp-Session-Id": "sess_xyz"})
            if m == "tools/list":
                assert req.headers.get("mcp-session-id") == "sess_xyz"
                sse = "event: message\ndata: " + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "tools": [
                                {
                                    "name": "ping_check",
                                    "description": "Public health ping",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    }
                ) + "\n\n"
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode("utf-8"))
            if m == "tools/call":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "pong_ok"}]}},
                )
            return httpx.Response(404)

        rt.mcp_manager._http_client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_http_mcp_handler)
        )

        r_start = await rt.mcp_manager.start_all()
        assert r_start["connected"] == 2

        owner_ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_o", is_owner=True)
        pub_ctx = ToolContext(stream_id="bilibili:comment:1:1:1", platform="bilibili", chat_type="public_thread", sender_uid="99", person_id="guest:b:99", is_owner=False)

        owner_tools = {s.name for s in rt.tools.available_for(owner_ctx)}
        pub_tools = {s.name for s in rt.tools.available_for(pub_ctx)}
        assert "mcp_localmath__add_nums" in owner_tools
        assert "mcp_localmath__add_nums" not in pub_tools
        assert "mcp_remotehttp__ping_check" in pub_tools

        res_add = await rt.tools.execute("mcp_localmath__add_nums", {"a": 19, "b": 23}, owner_ctx)
        assert res_add["ok"] is True and res_add["output"] == "sum=42"
        res_ping = await rt.tools.execute("mcp_remotehttp__ping_check", {}, pub_ctx)
        assert res_ping["ok"] is True and res_ping["output"] == "pong_ok"
    finally:
        await rt.stop()


async def test_mcp_rest_apis_end_to_end(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            r_mcp = await client.post(
                "/api/mcp/servers",
                json={
                    "server_id": "demo_http",
                    "name": "Demo MCP",
                    "transport": "http",
                    "url": "https://example.invalid/mcp",
                    "enabled": False,
                    "allowed_tiers": ["owner_private"],
                },
            )
            assert r_mcp.status_code == 200
            assert any(s["server_id"] == "demo_http" for s in r_mcp.json()["servers"])
            r_del = await client.delete("/api/mcp/servers/demo_http")
            assert r_del.status_code == 200
            assert not any(s["server_id"] == "demo_http" for s in r_del.json()["servers"])
    finally:
        await rt.stop()
