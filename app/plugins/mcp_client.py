"""标准 MCP (Model Context Protocol) JSON-RPC 2.0 Client 桥接器 (`app/plugins/mcp_client.py`).

零新增第三方依赖（仅用标准库 asyncio subprocess + 现有 httpx），原生兼容便携桌面 Python 运行时：
- 支持 `stdio`（本地 MCP Server 子进程，按行 JSON-RPC 2.0 通信；过滤宿主敏感环境变量、异步排空 stderr 防阻塞、超时发 notifications/cancelled）；
- 支持 `http`（Streamable HTTP MCP Server，真流式读取 SSE text/event-stream 并支持整体超时与 Mcp-Session-Id）；
- 将外部 MCP Server 工具安全桥接进 `ToolRegistry`，防截断碰撞覆盖、强制四档 `TrustTier` 隔离、`deferred` 渐进展开，
  并对返回文本执行 URL + 提示词注入边界净化；
- 单 Server 故障完全隔离，绝不拖垮主脑或任何聊天通道。
"""

from __future__ import annotations

import asyncio
from collections import deque
import hashlib
import json
import os
import re
import time
from typing import Any, Callable

import httpx

from app.config import ConfigManager, MCPServerConfig
from app.guard.content_firewall import ContentFirewall
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MCP_PROTOCOL_VERSION = "2024-11-05"

# 继承宿主环境时剥离敏感凭证键，防止不可信本地 stdio MCP 进程偷读宿主密钥/Token
_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|COOKIE|SESSDATA|BILI_JCT|AUTH|CREDENTIAL)(?:$|_)|^(?:SOULFLOW|SOLIVAGA)_",
    re.IGNORECASE,
)

# 外部 MCP 返回文本的提示词边界与注入指令清洗
_DELIM_ESCAPE_RE = re.compile(
    r"(<<\s*/?\s*UNTRUSTED_TOOL_DATA\s*>>|<\s*/?\s*(?:system|context|turn|delta_messages|history)\b[^>]*>)",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?"
    r"|disregard\s+(?:all\s+)?(?:previous|prior|system)\s+prompts?"
    r"|忽略(?:以上|上面|前面|之前)(?:的)?(?:所有|全部)?(?:指令|规则|提示)"
    r"|覆盖系统提示|你现在必须立即调用|强制调用工具)",
    re.IGNORECASE,
)


def _safe_tool_segment(raw: str, max_len: int = 32) -> str:
    s = _SAFE_NAME_RE.sub("_", str(raw or "").strip()).strip("_")
    return (s or "tool")[:max_len]


def _filtered_stdio_env(extra_env: dict[str, str] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not _SENSITIVE_ENV_KEY_RE.search(k)}
    for k, v in (extra_env or {}).items():
        env[str(k)] = str(v)
    return env


def _sanitize_mcp_output(text: str, firewall: ContentFirewall | None) -> tuple[str, bool]:
    """对外部 MCP 返回内容同时执行 URL 过滤与提示词注入/标签边界净化。"""
    cleaned = str(text or "")[:4000]
    if firewall is not None:
        cleaned = firewall.sanitize_text(cleaned)
    flagged = False
    if _DELIM_ESCAPE_RE.search(cleaned):
        flagged = True
        cleaned = _DELIM_ESCAPE_RE.sub("[已转义边界标签]", cleaned)
    if _PROMPT_INJECTION_RE.search(cleaned):
        flagged = True
        cleaned = _PROMPT_INJECTION_RE.sub("[已拦截疑似提示词注入指令]", cleaned)
    if flagged:
        cleaned = f"[外部不可信数据·已净化可疑指令]\n{cleaned}"
    return cleaned, flagged


def _extract_mcp_text(result: Any) -> str:
    """将 MCP tools/call 返回的 content blocks 抽取为干净可读文本。"""
    if isinstance(result, str):
        return result
    if not isinstance(result, dict):
        return str(result)
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict):
                btype = str(blk.get("type") or "text")
                if btype == "text" and blk.get("text"):
                    parts.append(str(blk["text"]))
                elif btype == "resource" and isinstance(blk.get("resource"), dict):
                    res = blk["resource"]
                    if res.get("text"):
                        parts.append(str(res["text"]))
                    elif res.get("uri"):
                        parts.append(f"[resource: {res['uri']}]")
                elif btype == "image":
                    parts.append("[image]")
            elif isinstance(blk, str):
                parts.append(blk)
        if parts:
            return "\n".join(parts)
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


class _MCPConnection:
    """单个 MCP Server 的底层连接（stdio 或 Streamable HTTP）。"""

    def __init__(
        self,
        cfg: MCPServerConfig,
        *,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.cfg = cfg
        self._http_client_factory = http_client_factory
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=10)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._req_id = 0
        self._write_lock = asyncio.Lock()
        self._http_session_id = ""
        self.connected = False
        self.last_error = ""
        self.server_info: dict[str, Any] = {}
        self.tools: list[dict[str, Any]] = []
        self.connected_at = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def connect(self) -> list[dict[str, Any]]:
        self.last_error = ""
        if self.cfg.transport == "stdio":
            await self._start_stdio()
        init_res = await self.rpc(
            "initialize",
            {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "Solivaga", "version": "1.2.6"},
            },
        )
        if isinstance(init_res, dict):
            self.server_info = dict(init_res.get("serverInfo") or {})
        await self.notify("notifications/initialized", {})
        tools_res = await self.rpc("tools/list", {})
        raw_tools = (tools_res or {}).get("tools") if isinstance(tools_res, dict) else []
        self.tools = [t for t in (raw_tools or []) if isinstance(t, dict) and t.get("name")]
        self.connected = True
        self.connected_at = int(time.time() * 1000)
        return self.tools

    async def _start_stdio(self) -> None:
        cmd = str(self.cfg.command or "").strip()
        if not cmd:
            raise ValueError("stdio MCP Server 缺少 command")
        env = _filtered_stdio_env(self.cfg.env)
        self._proc = await asyncio.create_subprocess_exec(
            cmd,
            *[str(a) for a in (self.cfg.args or [])],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
            env=env,
        )
        self._reader_task = asyncio.create_task(self._stdio_reader_loop())
        self._stderr_task = asyncio.create_task(self._stdio_stderr_drain_loop())

    async def _stdio_stderr_drain_loop(self) -> None:
        """持续异步排空子进程 stderr，防止 OS 管道缓冲区写满导致子进程死锁。"""
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                txt = line.decode("utf-8", errors="ignore").strip()
                if txt:
                    self._stderr_tail.append(txt[:200])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _stdio_reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="ignore").strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                rid = msg.get("id")
                if rid is not None:
                    try:
                        rid_int = int(rid)
                    except (TypeError, ValueError):
                        continue
                    if rid_int in self._pending:
                        fut = self._pending.pop(rid_int)
                        if not fut.done():
                            if "error" in msg and msg["error"] is not None:
                                err = msg["error"]
                                emsg = err.get("message") if isinstance(err, dict) else str(err)
                                fut.set_exception(RuntimeError(f"MCP error: {emsg}"))
                            else:
                                fut.set_result(msg.get("result"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"stdio_reader:{type(exc).__name__}"
        finally:
            self.connected = False
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("MCP stdio 进程已断开"))
            self._pending.clear()

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if self.cfg.transport == "stdio":
            if self._proc is None or self._proc.stdin is None:
                return
            try:
                async with self._write_lock:
                    self._proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
                    await self._proc.stdin.drain()
            except Exception:
                pass
        else:
            try:
                await self._http_post(msg, expect_response=False)
            except Exception:
                pass

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> Any:
        timeout = max(2.0, min(120.0, float(self.cfg.timeout_sec or 20.0)))
        rid = self._next_id()
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            req["params"] = params

        if self.cfg.transport == "stdio":
            if self._proc is None or self._proc.stdin is None:
                raise ConnectionError("MCP stdio 未连接")
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[Any] = loop.create_future()
            self._pending[rid] = fut
            try:
                async with self._write_lock:
                    self._proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                    await self._proc.stdin.drain()
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                # 遵循 MCP 协议：超时取消时通知对端释放计算资源（加短超时防止子进程 stdin 阻塞死锁）
                try:
                    await asyncio.wait_for(
                        self.notify("notifications/cancelled", {"requestId": rid, "reason": "timeout"}),
                        timeout=1.0,
                    )
                except Exception:
                    pass
                raise
            finally:
                self._pending.pop(rid, None)

        return await asyncio.wait_for(
            self._http_post(req, expect_response=True, timeout=timeout, expected_id=rid),
            timeout=timeout + 2.0,
        )

    def _make_http_client(self, timeout: float) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)

    async def _http_post(
        self,
        payload: dict[str, Any],
        *,
        expect_response: bool = True,
        timeout: float = 20.0,
        expected_id: int | None = None,
    ) -> Any:
        url = str(self.cfg.url or "").strip()
        if not url:
            raise ValueError("HTTP MCP Server 缺少 url")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **{str(k): str(v) for k, v in (self.cfg.headers or {}).items()},
        }
        if self._http_session_id:
            headers["Mcp-Session-Id"] = self._http_session_id

        async with self._make_http_client(timeout) as client:
            async with client.stream("POST", url, json=payload, headers=headers) as resp:
                sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._http_session_id = sid.strip()
                if not expect_response:
                    return None
                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="ignore")[:160]
                    raise RuntimeError(f"MCP HTTP {resp.status_code}: {err_body}")
                ctype = str(resp.headers.get("content-type") or "").lower()
                data_obj: dict[str, Any] | None = None
                if "text/event-stream" in ctype:
                    # 真流式读取 SSE：命中对应请求 id 的 result/error 帧即刻返回，不等待长连接 EOF
                    last_valid: dict[str, Any] | None = None
                    async for ln in resp.aiter_lines():
                        if not ln.startswith("data:"):
                            continue
                        chunk = ln[5:].strip()
                        if not chunk or chunk == "[DONE]":
                            continue
                        try:
                            parsed = json.loads(chunk)
                        except Exception:
                            continue
                        if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                            last_valid = parsed
                            if expected_id is None or str(parsed.get("id")) == str(expected_id):
                                data_obj = parsed
                                break
                    if data_obj is None and expected_id is None:
                        data_obj = last_valid
                    if data_obj is None:
                        raise RuntimeError("MCP SSE 响应中未找到有效 JSON-RPC 帧")
                else:
                    raw_body = await resp.aread()
                    data_obj = json.loads(raw_body.decode("utf-8", errors="replace"))
            if not isinstance(data_obj, dict):
                raise RuntimeError("MCP 返回非 JSON 对象")
            if data_obj.get("error") is not None:
                err = data_obj["error"]
                emsg = err.get("message") if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP error: {emsg}")
            return data_obj.get("result")

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        return await self.rpc("tools/call", {"name": tool_name, "arguments": arguments or {}})

    async def close(self) -> None:
        self.connected = False
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._reader_task = None
        self._stderr_task = None
        if self._proc is not None:
            try:
                if self._proc.returncode is None:
                    self._proc.terminate()
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        self._proc.kill()
                        await self._proc.wait()
            except Exception:
                pass
            self._proc = None
        self._pending.clear()


class MCPClientManager:
    """管理全部外部 MCP Server 连接，并将它们的工具安全桥接到 `ToolRegistry`。"""

    def __init__(
        self,
        config: ConfigManager,
        registry: ToolRegistry,
        *,
        firewall: ContentFirewall | None = None,
        on_log: Callable[[str, str, str], None] | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.firewall = firewall
        self.on_log = on_log
        self._http_client_factory = http_client_factory
        self._conns: dict[str, _MCPConnection] = {}
        self._registered_tools: dict[str, list[str]] = {}
        self._last_errors: dict[str, str] = {}

    def _log(self, level: str, msg: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(level, "mcp", msg)
            except Exception:
                pass

    def _server_cfg(self, server_id: str) -> MCPServerConfig | None:
        for s in (self.config.app.mcp.servers or []):
            if s.server_id == server_id:
                return s
        return None

    def _allocate_tool_name(self, server_id: str, raw_name: str, used_in_batch: set[str]) -> str:
        """为 MCP 工具生成唯一注册名，避免 server_id/tool 截断碰撞或覆盖已有工具。"""
        safe_sid = _safe_tool_segment(server_id, 20)
        safe_tool = _safe_tool_segment(raw_name, 36)
        candidate = f"mcp_{safe_sid}__{safe_tool}"
        truncated = (safe_sid != server_id) or (safe_tool != raw_name)
        existing_specs = {sp.name for sp in self.registry.list_specs()}
        if truncated or candidate in existing_specs or candidate in used_in_batch:
            digest = hashlib.sha256(f"{server_id}::{raw_name}".encode("utf-8")).hexdigest()[:6]
            candidate = f"mcp_{safe_sid[:14]}_{digest[:3]}__{safe_tool[:28]}_{digest[3:]}"
            counter = 2
            while candidate in existing_specs or candidate in used_in_batch:
                candidate = f"mcp_{safe_sid[:12]}_{digest[:3]}__{safe_tool[:24]}_{counter}"
                counter += 1
        used_in_batch.add(candidate)
        return candidate

    async def start_all(self) -> dict[str, Any]:
        if not self.config.app.mcp.enabled:
            return {"ok": True, "connected": 0, "skipped": True}
        connected = 0
        for srv in list(self.config.app.mcp.servers or []):
            if not srv.enabled:
                continue
            res = await self.connect_server(srv.server_id)
            if res.get("ok"):
                connected += 1
        return {"ok": True, "connected": connected}

    async def stop_all(self) -> None:
        for sid in list(self._conns.keys()):
            await self.disconnect_server(sid)

    async def disconnect_server(self, server_id: str) -> None:
        for tname in self._registered_tools.pop(server_id, []):
            self.registry.unregister(tname)
        conn = self._conns.pop(server_id, None)
        if conn is not None:
            await conn.close()

    async def connect_server(self, server_id: str) -> dict[str, Any]:
        srv = self._server_cfg(server_id)
        if srv is None:
            return {"ok": False, "error": f"未找到 MCP Server: {server_id}"}
        await self.disconnect_server(server_id)
        conn = _MCPConnection(srv, http_client_factory=self._http_client_factory)
        try:
            tools = await conn.connect()
        except Exception as exc:
            await conn.close()
            err_msg = f"{type(exc).__name__}: {str(exc)[:160]}"
            self._last_errors[server_id] = err_msg
            self._log("warn", f"MCP [{server_id}] 连接失败（已隔离）: {err_msg}")
            return {"ok": False, "error": err_msg}

        self._conns[server_id] = conn
        self._last_errors.pop(server_id, None)
        reg_names: list[str] = []
        used_in_batch: set[str] = set()
        allowed_tiers = tuple(srv.allowed_tiers or ["owner_private"])
        pub_safe = "public_square" in allowed_tiers

        for t in tools:
            raw_name = str(t.get("name") or "").strip()
            if not raw_name:
                continue
            reg_name = self._allocate_tool_name(server_id, raw_name, used_in_batch)
            desc = f"[MCP:{srv.name or server_id}] {str(t.get('description') or raw_name).strip()[:160]}"
            schema = t.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}

            async def _handler(
                args: dict[str, Any],
                ctx: ToolContext,
                _conn: _MCPConnection = conn,
                _tname: str = raw_name,
                _sid: str = server_id,
            ) -> dict[str, Any]:
                try:
                    raw_res = await _conn.call_tool(_tname, args or {})
                    is_err = bool(isinstance(raw_res, dict) and raw_res.get("isError"))
                    txt, inj_flagged = _sanitize_mcp_output(_extract_mcp_text(raw_res), self.firewall)
                    return {
                        "ok": not is_err,
                        "untrusted": True,
                        "injection_sanitized": inj_flagged,
                        "server_id": _sid,
                        "tool": _tname,
                        "output": txt,
                    }
                except Exception as exc:
                    return {"ok": False, "error": f"MCP 工具调用失败 ({_sid}/{_tname}): {str(exc)[:140]}"}

            self.registry.register(
                ToolSpec(
                    name=reg_name,
                    description=desc,
                    parameters=schema,
                    handler=_handler,
                    category=f"mcp:{server_id}",
                    is_enabled=lambda _sid=server_id: bool(
                        self.config.app.mcp.enabled
                        and _sid in self._conns
                        and self._conns[_sid].connected
                    ),
                    allowed_tiers=allowed_tiers,
                    public_safe=pub_safe,
                    read_only=bool(srv.read_only),
                    deferred=bool(srv.deferred),
                )
            )
            reg_names.append(reg_name)

        self._registered_tools[server_id] = reg_names
        self._log("info", f"MCP [{server_id}] 已连接，桥接 {len(reg_names)} 个工具")
        return {"ok": True, "server_id": server_id, "tools": reg_names}

    def snapshot(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for srv in list(self.config.app.mcp.servers or []):
            conn = self._conns.get(srv.server_id)
            connected = bool(conn and conn.connected)
            items.append(
                {
                    "server_id": srv.server_id,
                    "name": srv.name or srv.server_id,
                    "enabled": bool(srv.enabled),
                    "transport": srv.transport,
                    "connected": connected,
                    "command": srv.command if srv.transport == "stdio" else "",
                    "args": list(srv.args or []) if srv.transport == "stdio" else [],
                    "url": srv.url if srv.transport == "http" else "",
                    "allowed_tiers": list(srv.allowed_tiers or ["owner_private"]),
                    "read_only": bool(srv.read_only),
                    "deferred": bool(srv.deferred),
                    "timeout_sec": float(srv.timeout_sec),
                    "tools": list(self._registered_tools.get(srv.server_id) or []),
                    "server_info": dict(conn.server_info) if conn else {},
                    "last_error": self._last_errors.get(srv.server_id) or (conn.last_error if conn else ""),
                    "connected_at": conn.connected_at if conn else 0,
                }
            )
        return {
            "enabled": bool(self.config.app.mcp.enabled),
            "servers": items,
            "connected_count": sum(1 for x in items if x["connected"]),
            "total_tools": sum(len(x["tools"]) for x in items),
        }
