"""Semi-hot-pluggable external plugin SDK (v2) and runtime lifecycle manager.

Developers can drop either:
  1. A single Python file: ``user_data/plugins/<plugin_id>.py``
  2. A plugin package dir: ``user_data/plugins/<plugin_id>/plugin.py`` (plus optional ``manifest.json`` and ``lib/``)

Shared pure-Python third-party packages can be placed in ``user_data/plugins/_libs/``
(or per-plugin ``<plugin_id>/lib/`` / ``<plugin_id>/vendor/``) without modifying the bundled runtime.

SDK v2 capabilities exposed on ``api`` inside ``setup(api)``:
  - ``api.register_tool(...)``      Register Planner tools with full trust-tier / deferred / read_only controls
  - ``api.register_route(...)``     Mount scoped HTTP APIs under ``/api/plugins/external/<id>/ext/<path>``
  - ``api.register_panel(...)``     Declare safe native PRTS WebUI cards & action forms (zero custom JS needed)
  - ``api.schedule_interval(...)``  Register managed periodic background tasks (auto-cancelled on unload/reload)
  - ``api.register_channel(...)``   Register custom ``ChannelAdapter`` platforms (auto-wired into HeartFlow)
  - ``api.emit_incoming_event(...)`` Feed incoming messages from custom channels into SoulFlow's main brain
  - ``api.on_message(...)``         Subscribe to incoming platform messages (read-only advisory hook)
  - ``api.get_config()`` / ``api.save_config(...)``  Atomic per-plugin JSON configuration
  - ``api.llm_chat(...)`` / ``api.http_client(...)`` / ``api.list_streams()`` / ``api.send_message(...)``
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import importlib.util
import inspect
import json
from pathlib import Path
import re
import sys
import time
import traceback
from types import ModuleType
from typing import Any, Awaitable, Callable
import uuid

from app.channels.base import ChannelAdapter
from app.config import _atomic_write_text
from app.net import async_client
from app.schemas import UnifiedMessageEvent
from .registry import ToolContext, ToolHandler, ToolRegistry, ToolSpec

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_SAFE_CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_SAFE_PANEL_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_SAFE_ROUTE_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})
_SAFE_FIELD_TYPES = frozenset({"text", "number", "textarea", "checkbox", "select"})
_RESERVED_IDS = {
    "stream_vision",
    "vision",
    "memory",
    "surf",
    "bilibili",
    "qq",
    "memes",
    "memewiki",
    "autonomy",
    "external",
    "web",
}
_RESERVED_CHANNELS = frozenset({"web", "qq", "bilibili"})
_VALID_TRUST_TIERS = frozenset({"owner_private", "trusted_dm", "group_social", "public_square"})

MessageHook = Callable[[dict[str, Any]], Awaitable[Any] | Any]
RouteHandler = Callable[[dict[str, Any], dict[str, str], str], Awaitable[Any] | Any]
ScheduleCallback = Callable[[], Awaitable[Any] | Any]


def _normalize_subpath(raw: str) -> str:
    s = str(raw or "").strip().strip("/")
    if not s or ".." in s or "\\" in s or any(ord(ch) < 32 for ch in s):
        raise ValueError(f"非法插件路由子路径: {raw!r}")
    if not re.fullmatch(r"[a-zA-Z0-9._/\-]{1,120}", s):
        raise ValueError(f"插件路由只允许字母、数字、._-/ : {raw!r}")
    return s


@dataclass
class _ScheduledSpec:
    name: str
    interval_sec: float
    callback: Callable[[], Awaitable[None]]
    run_immediately: bool = False


@dataclass
class PluginRecord:
    """Runtime descriptor for one discovered external plugin."""

    plugin_id: str
    name: str
    version: str = "0.1.0"
    author: str = "community"
    description: str = ""
    entry_path: Path = field(default_factory=Path)
    is_package: bool = False
    enabled: bool = True
    loaded: bool = False
    status: str = "unloaded"  # loaded | disabled | error | unloaded
    last_error: str = ""
    loaded_at: int = 0
    tools: list[str] = field(default_factory=list)
    routes: list[dict[str, Any]] = field(default_factory=list)
    panels: list[dict[str, Any]] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    schedules: list[dict[str, Any]] = field(default_factory=list)
    module_name: str = ""
    module: ModuleType | None = None
    api: "PluginAPI | None" = None
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)


class PluginAPI:
    """Stable developer-facing facade passed into plugin ``setup(api)`` & ``teardown(api)``."""

    def __init__(self, manager: "ExternalPluginManager", plugin_id: str, data_dir: Path) -> None:
        self._manager = manager
        self.plugin_id = plugin_id
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "config.json"
        self._registered_tools: list[str] = []
        self._message_hooks: list[MessageHook] = []
        self._routes: dict[tuple[str, str], Callable[[dict[str, Any], dict[str, str], str], Awaitable[Any]]] = {}
        self._panels: list[dict[str, Any]] = []
        self._channels: list[ChannelAdapter] = []
        self._schedules: list[_ScheduledSpec] = []

    def log(self, level: str, message: str) -> None:
        """Write a structured entry to the SoulFlow console log under this plugin's ID."""
        if self._manager.on_log is not None:
            self._manager.on_log(level, f"ext:{self.plugin_id}", str(message)[:300])

    def get_config(self) -> dict[str, Any]:
        """Read plugin-scoped JSON config from ``user_data/data/plugins/<plugin_id>/config.json``."""
        if not self._config_path.exists():
            return {}
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def save_config(self, data: dict[str, Any]) -> dict[str, Any]:
        """Persist plugin-scoped JSON config atomically."""
        clean = dict(data) if isinstance(data, dict) else {}
        _atomic_write_text(self._config_path, json.dumps(clean, ensure_ascii=False, indent=2) + "\n")
        return clean

    def register_tool(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: ToolHandler,
        owner_private_only: bool = False,
        deferred: bool = False,
        read_only: bool = False,
        public_safe: bool = False,
        allowed_tiers: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        """Register an OpenAI-compatible Planner tool bound to this plugin's lifecycle."""
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Tool name cannot be empty")
        if clean_name == "tool_discover":
            raise ValueError("Cannot override reserved tool name 'tool_discover'")
        for existing in self._manager.tools.list_specs():
            if existing.name == clean_name and existing.category != self.plugin_id:
                raise ValueError(f"工具名冲突：{clean_name} 已被内置或其它插件 ({existing.category}) 占用")

        tiers_tuple: tuple[str, ...] | None = None
        if allowed_tiers is not None:
            cleaned_tiers = tuple(t for t in (str(x).strip() for x in allowed_tiers) if t in _VALID_TRUST_TIERS)
            tiers_tuple = cleaned_tiers

        if inspect.iscoroutinefunction(handler):
            async_handler = handler
        else:
            def _make_wrapper(fn: Callable[..., Any]) -> ToolHandler:
                async def _wrapped(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
                    out = fn(args, ctx)
                    if inspect.isawaitable(out):
                        out = await out
                    return out if isinstance(out, dict) else {"ok": True, "result": out}
                return _wrapped
            async_handler = _make_wrapper(handler)

        pid = self.plugin_id
        spec = ToolSpec(
            name=clean_name,
            description=str(description or "").strip(),
            parameters=parameters or {"type": "object", "properties": {}},
            handler=async_handler,
            category=pid,
            owner_private_only=bool(owner_private_only),
            deferred=bool(deferred),
            read_only=bool(read_only),
            public_safe=bool(public_safe),
            allowed_tiers=tiers_tuple,
            is_enabled=lambda: self._manager.is_enabled(pid),
        )
        self._manager.tools.register(spec)
        if clean_name not in self._registered_tools:
            self._registered_tools.append(clean_name)

    def register_route(
        self,
        path: str,
        handler: RouteHandler,
        *,
        methods: tuple[str, ...] | list[str] = ("GET",),
    ) -> str:
        """Mount a scoped HTTP JSON endpoint at ``/api/plugins/external/<plugin_id>/ext/<path>``.

        Automatically protected by SoulFlow's console token & origin middleware, and cleaned up on unload.
        Handler receives ``(payload: dict, query: dict[str, str], method: str)`` (fewer positional args
        are also accepted for convenience).
        """
        subpath = _normalize_subpath(path)
        norm_methods = [str(m or "").strip().upper() for m in (methods or ("GET",))]
        norm_methods = [m for m in dict.fromkeys(norm_methods) if m in _SAFE_ROUTE_METHODS]
        if not norm_methods:
            raise ValueError(f"methods 必须包含 GET/POST/PUT/DELETE 之一: {methods!r}")

        sig_params = list(inspect.signature(handler).parameters.values())
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig_params)
        pos_count = sum(
            1
            for p in sig_params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )

        async def _wrapped(payload: dict[str, Any], query: dict[str, str], method: str) -> Any:
            if accepts_varargs or pos_count >= 3:
                res = handler(payload, query, method)
            elif pos_count == 2:
                res = handler(payload, query)  # type: ignore[call-arg]
            elif pos_count == 1:
                res = handler(payload)  # type: ignore[call-arg]
            else:
                res = handler()  # type: ignore[call-arg]
            if inspect.isawaitable(res):
                res = await res
            return res

        for m in norm_methods:
            self._routes[(m, subpath)] = _wrapped
        return f"/api/plugins/external/{self.plugin_id}/ext/{subpath}"

    def register_panel(
        self,
        *,
        panel_id: str,
        title: str,
        description: str = "",
        fields: list[dict[str, Any]] | None = None,
        action_route: str = "",
        action_method: str = "POST",
        action_label: str = "执行",
        summary_route: str = "",
    ) -> dict[str, Any]:
        """Declare a safe PRTS WebUI interactive panel rendered natively in the Plugins page."""
        clean_id = str(panel_id or "").strip()
        if not _SAFE_PANEL_ID_RE.match(clean_id):
            raise ValueError(f"非法 panel_id: {panel_id!r}")
        clean_action = _normalize_subpath(action_route) if str(action_route or "").strip() else ""
        clean_summary = _normalize_subpath(summary_route) if str(summary_route or "").strip() else ""
        method = str(action_method or "POST").strip().upper()
        if method not in _SAFE_ROUTE_METHODS:
            method = "POST"

        clean_fields: list[dict[str, Any]] = []
        for raw_f in (fields or []):
            if not isinstance(raw_f, dict):
                continue
            fkey = str(raw_f.get("key") or "").strip()
            if not fkey or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", fkey):
                continue
            ftype = str(raw_f.get("type") or "text").strip().lower()
            if ftype not in _SAFE_FIELD_TYPES:
                ftype = "text"
            item: dict[str, Any] = {
                "key": fkey,
                "label": str(raw_f.get("label") or fkey)[:60],
                "type": ftype,
                "placeholder": str(raw_f.get("placeholder") or "")[:120],
                "default": raw_f.get("default", "" if ftype != "checkbox" else False),
            }
            if ftype == "select" and isinstance(raw_f.get("options"), list):
                item["options"] = [
                    {
                        "value": str(o.get("value") if isinstance(o, dict) else o)[:80],
                        "label": str(o.get("label") if isinstance(o, dict) else o)[:80],
                    }
                    for o in raw_f["options"][:30]
                ]
            clean_fields.append(item)

        panel_def = {
            "id": clean_id,
            "title": str(title or clean_id)[:80],
            "description": str(description or "")[:240],
            "fields": clean_fields,
            "action_route": clean_action,
            "action_method": method,
            "action_label": str(action_label or "执行")[:32],
            "summary_route": clean_summary,
        }
        self._panels = [p for p in self._panels if p["id"] != clean_id]
        self._panels.append(panel_def)
        return panel_def

    def schedule_interval(
        self,
        name: str,
        interval_sec: float,
        callback: ScheduleCallback,
        *,
        run_immediately: bool = False,
    ) -> None:
        """Register a managed periodic background task (auto-cancelled on unload/reload/shutdown)."""
        clean_name = str(name or "").strip()[:48] or f"job_{len(self._schedules) + 1}"
        min_sec = float(getattr(self._manager, "min_schedule_interval_sec", 5.0) or 5.0)
        eff_sec = max(min_sec, float(interval_sec or min_sec))

        async def _wrapped() -> None:
            res = callback()
            if inspect.isawaitable(res):
                await res

        self._schedules.append(
            _ScheduledSpec(
                name=clean_name,
                interval_sec=eff_sec,
                callback=_wrapped,
                run_immediately=bool(run_immediately),
            )
        )

    def register_channel(self, adapter: ChannelAdapter) -> None:
        """Register a custom platform ``ChannelAdapter`` (started after setup succeeds, stopped on unload)."""
        if not isinstance(adapter, ChannelAdapter):
            raise TypeError("adapter must inherit from app.channels.base.ChannelAdapter")
        pid = str(getattr(adapter, "platform_id", "") or "").strip().lower()
        if not _SAFE_CHANNEL_ID_RE.match(pid):
            raise ValueError(f"非法 platform_id（仅允许小写字母/数字/_/-，2~32 位）: {pid!r}")
        if pid in _RESERVED_CHANNELS:
            raise ValueError(f"不能覆盖内置核心通道: {pid}")
        if self._manager.register_channel_fn is None:
            raise RuntimeError("当前运行环境未挂载通道管理器")
        self._channels = [c for c in self._channels if str(c.platform_id).lower() != pid]
        self._channels.append(adapter)

    async def emit_incoming_event(self, event: UnifiedMessageEvent | dict[str, Any]) -> None:
        """Feed an incoming message from a custom platform adapter into SoulFlow's main brain."""
        if self._manager.emit_event_fn is None:
            raise RuntimeError("当前运行环境未挂载入站事件处理器")
        if isinstance(event, dict):
            data = dict(event)
            data.setdefault("msg_id", f"ext_{self.plugin_id}_{uuid.uuid4().hex[:10]}")
            data.setdefault("created_at", int(time.time() * 1000))
            ev = UnifiedMessageEvent.model_validate(data)
        elif isinstance(event, UnifiedMessageEvent):
            ev = event
        else:
            raise TypeError("event must be UnifiedMessageEvent or dict")
        await self._manager.emit_event_fn(ev)

    def on_message(self, callback: MessageHook) -> MessageHook:
        """Subscribe to incoming platform events (read-only advisory hook; cleaned up on unload)."""
        self._message_hooks.append(callback)
        return callback

    def http_client(self, **kwargs: Any):
        """Create an httpx.AsyncClient with ``trust_env=False`` (safe against local proxy quirks)."""
        kwargs.setdefault("timeout", 15.0)
        return async_client(**kwargs)

    async def llm_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        role: str = "planner",
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Call SoulFlow's configured LLM router cleanly without holding raw API keys."""
        if self._manager.router is None:
            raise RuntimeError("LLM router unavailable")
        resp = await self._manager.router.complete(
            role,
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return str(getattr(resp, "content", "") or "")

    async def list_streams(self) -> list[dict[str, Any]]:
        """List active chat streams (safe read-only summary)."""
        if self._manager.streams is None:
            return []
        items = await self._manager.streams.list_streams()
        return [
            {
                "stream_id": s.stream_id,
                "platform": s.platform,
                "chat_type": s.chat_type,
                "chat_name": s.chat_name,
                "enabled": s.enabled,
            }
            for s in items
        ]

    async def send_message(self, stream_id: str, text: str, reply_to_msg_id: str = "") -> dict[str, Any]:
        """Send an outbound message to a stream through SoulFlow's delivery guard & handlers."""
        if self._manager.send_fn is None:
            return {"ok": False, "error": "Outbound dispatcher not attached"}
        return await self._manager.send_fn(stream_id, text, reply_to_msg_id)


class ExternalPluginManager:
    """Discovers, loads, reloads, enables/disables, and unloads plugins under ``user_data/plugins/``."""

    min_schedule_interval_sec: float = 5.0

    def __init__(
        self,
        *,
        plugins_dir: Path,
        data_dir: Path,
        tools: ToolRegistry,
        router: Any = None,
        streams: Any = None,
        send_fn: Callable[[str, str, str], Awaitable[dict[str, Any]]] | None = None,
        on_log: Callable[[str, str, str], None] | None = None,
        register_channel_fn: Callable[[ChannelAdapter], Awaitable[None]] | None = None,
        unregister_channel_fn: Callable[[str], Awaitable[None]] | None = None,
        emit_event_fn: Callable[[UnifiedMessageEvent], Awaitable[None]] | None = None,
    ) -> None:
        self.plugins_dir = Path(plugins_dir)
        self.data_dir = Path(data_dir)
        self.tools = tools
        self.router = router
        self.streams = streams
        self.send_fn = send_fn
        self.on_log = on_log
        self.register_channel_fn = register_channel_fn
        self.unregister_channel_fn = unregister_channel_fn
        self.emit_event_fn = emit_event_fn

        self._state_path = self.data_dir / "_state.json"
        self._records: dict[str, PluginRecord] = {}
        self._lock = asyncio.Lock()

    def _ensure_shared_libs_on_path(self) -> None:
        shared_libs = self.plugins_dir / "_libs"
        if shared_libs.is_dir():
            s = str(shared_libs.resolve())
            if s not in sys.path:
                sys.path.append(s)

    def _read_persisted_state(self) -> dict[str, dict[str, Any]]:
        if not self._state_path.exists():
            return {}
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _write_persisted_state(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            pid: {"enabled": rec.enabled}
            for pid, rec in sorted(self._records.items())
        }
        _atomic_write_text(self._state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def is_enabled(self, plugin_id: str) -> bool:
        rec = self._records.get(plugin_id)
        return bool(rec and rec.enabled and rec.loaded and rec.status == "loaded")

    def has_plugin(self, plugin_id: str) -> bool:
        return plugin_id in self._records

    def _discover_entries(self) -> dict[str, tuple[Path, bool, dict[str, Any]]]:
        """Return ``{plugin_id: (entry_py_path, is_package, manifest_dict)}``."""
        found: dict[str, tuple[Path, bool, dict[str, Any]]] = {}
        if not self.plugins_dir.exists():
            return found

        for child in sorted(self.plugins_dir.iterdir(), key=lambda p: p.name.lower()):
            name = child.name
            if name.startswith("_") or name.startswith("."):
                continue
            if child.is_file() and child.suffix == ".py":
                pid = child.stem
                if _SAFE_ID_RE.match(pid) and pid not in _RESERVED_IDS:
                    found[pid] = (child, False, {})
            elif child.is_dir():
                entry = child / "plugin.py"
                if not entry.is_file():
                    continue
                pid = child.name
                if not _SAFE_ID_RE.match(pid) or pid in _RESERVED_IDS:
                    continue
                manifest: dict[str, Any] = {}
                mpath = child / "manifest.json"
                if mpath.is_file():
                    try:
                        raw_m = json.loads(mpath.read_text(encoding="utf-8"))
                        if isinstance(raw_m, dict):
                            manifest = raw_m
                    except Exception:
                        pass
                found[pid] = (entry, True, manifest)
        return found

    async def scan_and_load_all(self) -> list[dict[str, Any]]:
        """Discover all plugins in ``plugins/``; load new ones and clean up removed files."""
        async with self._lock:
            self.plugins_dir.mkdir(parents=True, exist_ok=True)
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self._ensure_shared_libs_on_path()
            persisted = self._read_persisted_state()
            discovered = self._discover_entries()

            removed_ids = [pid for pid in list(self._records) if pid not in discovered]
            for pid in removed_ids:
                await self._unload_locked(pid)
                self._records.pop(pid, None)

            for pid, (entry, is_pkg, manifest) in discovered.items():
                if pid in self._records and self._records[pid].loaded:
                    self._records[pid].entry_path = entry
                    continue
                default_enabled = bool(manifest.get("default_enabled", True))
                saved_enabled = persisted.get(pid, {}).get("enabled", default_enabled)
                rec = PluginRecord(
                    plugin_id=pid,
                    name=str(manifest.get("name") or pid),
                    version=str(manifest.get("version") or "0.1.0"),
                    author=str(manifest.get("author") or "community"),
                    description=str(manifest.get("description") or f"外部插件 ({entry.name})"),
                    entry_path=entry,
                    is_package=is_pkg,
                    enabled=bool(saved_enabled),
                    status="disabled" if not saved_enabled else "unloaded",
                )
                self._records[pid] = rec
                if rec.enabled:
                    await self._load_locked(rec, manifest)

            self._write_persisted_state()
            return self.list_plugins()

    async def reload_plugin(self, plugin_id: str) -> dict[str, Any]:
        """Hot-unload and freshly re-import a plugin from disk."""
        async with self._lock:
            self._ensure_shared_libs_on_path()
            discovered = self._discover_entries()
            if plugin_id not in discovered:
                if plugin_id in self._records:
                    await self._unload_locked(plugin_id)
                    self._records.pop(plugin_id, None)
                    self._write_persisted_state()
                return {"ok": False, "error": f"未在 plugins/ 中找到插件: {plugin_id}"}

            entry, is_pkg, manifest = discovered[plugin_id]
            prev_enabled = self._records[plugin_id].enabled if plugin_id in self._records else True
            await self._unload_locked(plugin_id)

            rec = PluginRecord(
                plugin_id=plugin_id,
                name=str(manifest.get("name") or plugin_id),
                version=str(manifest.get("version") or "0.1.0"),
                author=str(manifest.get("author") or "community"),
                description=str(manifest.get("description") or f"外部插件 ({entry.name})"),
                entry_path=entry,
                is_package=is_pkg,
                enabled=bool(prev_enabled),
            )
            self._records[plugin_id] = rec
            ok = await self._load_locked(rec, manifest)
            self._write_persisted_state()
            return {"ok": ok, "plugin": self._serialize_record(rec), "error": rec.last_error}

    async def unload_plugin(self, plugin_id: str) -> dict[str, Any]:
        """Unload a plugin from memory and mark it disabled without deleting its files."""
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                return {"ok": False, "error": f"未知外部插件: {plugin_id}"}
            await self._unload_locked(plugin_id)
            rec.enabled = False
            rec.status = "unloaded"
            self._write_persisted_state()
            return {"ok": True, "plugin": self._serialize_record(rec)}

    async def unload_all(self) -> None:
        async with self._lock:
            for pid in list(self._records):
                await self._unload_locked(pid)

    async def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        async with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                return {"ok": False, "error": f"未知外部插件: {plugin_id}"}
            rec.enabled = bool(enabled)
            if enabled:
                if not rec.loaded:
                    discovered = self._discover_entries()
                    manifest = discovered.get(plugin_id, (rec.entry_path, rec.is_package, {}))[2]
                    await self._load_locked(rec, manifest)
                else:
                    rec.status = "loaded"
            else:
                await self._unload_locked(plugin_id)
                rec.status = "disabled"
            self._write_persisted_state()
            return {"ok": rec.status != "error", "plugin": self._serialize_record(rec), "error": rec.last_error}

    def _spawn_schedule_task(self, plugin_id: str, spec: _ScheduledSpec) -> asyncio.Task[Any]:
        async def _runner() -> None:
            try:
                if not spec.run_immediately:
                    await asyncio.sleep(spec.interval_sec)
                while True:
                    try:
                        await spec.callback()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if self.on_log is not None:
                            self.on_log(
                                "warn",
                                f"ext:{plugin_id}",
                                f"定时任务 {spec.name} 异常：{type(exc).__name__}: {exc}",
                            )
                    await asyncio.sleep(spec.interval_sec)
            except asyncio.CancelledError:
                return

        return asyncio.create_task(_runner(), name=f"ext-plugin-{plugin_id}-{spec.name}")

    async def _load_locked(self, rec: PluginRecord, manifest: dict[str, Any]) -> bool:
        pid = rec.plugin_id
        mod_name = f"soulflow_ext_plugin_{pid}"
        for mkey in list(sys.modules):
            if mkey == mod_name or mkey.startswith(mod_name + "."):
                sys.modules.pop(mkey, None)

        extra_paths: list[str] = []
        if rec.is_package:
            for cand in (rec.entry_path.parent, rec.entry_path.parent / "lib", rec.entry_path.parent / "vendor"):
                if cand.is_dir():
                    s = str(cand.resolve())
                    if s not in sys.path:
                        sys.path.insert(0, s)
                        extra_paths.append(s)

        api = PluginAPI(self, pid, self.data_dir / pid)
        activated_channels: list[str] = []
        spawned_tasks: list[asyncio.Task[Any]] = []
        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(rec.entry_path))
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load module spec for {rec.entry_path}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)

            meta = getattr(module, "PLUGIN_META", None)
            if isinstance(meta, dict):
                rec.name = str(meta.get("name") or rec.name)
                rec.version = str(meta.get("version") or rec.version)
                rec.author = str(meta.get("author") or rec.author)
                rec.description = str(meta.get("description") or rec.description)
            elif manifest:
                rec.name = str(manifest.get("name") or rec.name)
                rec.version = str(manifest.get("version") or rec.version)
                rec.author = str(manifest.get("author") or rec.author)
                rec.description = str(manifest.get("description") or rec.description)

            setup_fn = getattr(module, "setup", None)
            if callable(setup_fn):
                res = setup_fn(api)
                if inspect.isawaitable(res):
                    await res

            # Activate registered custom channels after setup() completes without errors
            if api._channels and self.register_channel_fn is not None:
                for ch in api._channels:
                    ch_pid = str(ch.platform_id).strip().lower()
                    await self.register_channel_fn(ch)
                    activated_channels.append(ch_pid)

            # Start managed interval schedules
            for job in api._schedules:
                spawned_tasks.append(self._spawn_schedule_task(pid, job))

            rec.module = module
            rec.module_name = mod_name
            rec.api = api
            rec.tools = list(api._registered_tools)
            rec.routes = [
                {
                    "method": m,
                    "path": p,
                    "url": f"/api/plugins/external/{pid}/ext/{p}",
                }
                for (m, p) in sorted(api._routes.keys())
            ]
            rec.panels = list(api._panels)
            rec.channels = list(activated_channels)
            rec.schedules = [
                {"name": j.name, "interval_sec": j.interval_sec}
                for j in api._schedules
            ]
            rec.tasks = spawned_tasks
            rec.loaded = True
            rec.status = "loaded"
            rec.last_error = ""
            rec.loaded_at = int(time.time() * 1000)
            if self.on_log is not None:
                self.on_log(
                    "info",
                    "plugins",
                    f"已加载外部插件 {rec.plugin_id} v{rec.version} "
                    f"(工具 {len(rec.tools)} / 路由 {len(rec.routes)} / 通道 {len(rec.channels)} / 定时 {len(rec.schedules)})",
                )
            return True
        except Exception as exc:
            for t in spawned_tasks:
                t.cancel()
            if spawned_tasks:
                await asyncio.gather(*spawned_tasks, return_exceptions=True)
            if self.unregister_channel_fn is not None:
                for ch_pid in activated_channels:
                    try:
                        await self.unregister_channel_fn(ch_pid)
                    except Exception:
                        pass
            self.tools.unregister_category(pid)
            sys.modules.pop(mod_name, None)
            rec.module = None
            rec.api = None
            rec.tools = []
            rec.routes = []
            rec.panels = []
            rec.channels = []
            rec.schedules = []
            rec.tasks = []
            rec.loaded = False
            rec.status = "error"
            rec.last_error = f"{type(exc).__name__}: {exc}"
            tb = traceback.format_exc(limit=4)
            if self.on_log is not None:
                self.on_log("error", "plugins", f"加载外部插件 {pid} 失败：{rec.last_error} | {tb[-140:]}")
            return False
        finally:
            # Keep per-plugin lib/vendor dirs out of global sys.path only if loading failed;
            # on success keep pkg_dir out to avoid shadowing stdlib, while keeping lib/vendor if needed.
            if not rec.loaded:
                for p_str in extra_paths:
                    if p_str in sys.path:
                        sys.path.remove(p_str)
            else:
                pkg_root = str(rec.entry_path.parent.resolve())
                if pkg_root in sys.path:
                    sys.path.remove(pkg_root)

    async def _unload_locked(self, plugin_id: str) -> None:
        rec = self._records.get(plugin_id)
        if rec is None:
            self.tools.unregister_category(plugin_id)
            return

        # 1. Cancel all scheduled background tasks first
        for t in list(rec.tasks):
            if not t.done():
                t.cancel()
        if rec.tasks:
            await asyncio.gather(*rec.tasks, return_exceptions=True)
        rec.tasks = []

        # 2. Stop & unregister any custom channels registered by this plugin
        if rec.channels and self.unregister_channel_fn is not None:
            for ch_pid in list(rec.channels):
                try:
                    await self.unregister_channel_fn(ch_pid)
                except Exception as exc:
                    if self.on_log is not None:
                        self.on_log("warn", "plugins", f"卸载插件通道 {ch_pid} 异常：{exc}")
        rec.channels = []

        # 3. Call plugin teardown(api)
        if rec.module is not None and rec.api is not None:
            teardown_fn = getattr(rec.module, "teardown", None)
            if callable(teardown_fn):
                try:
                    res = teardown_fn(rec.api)
                    if inspect.isawaitable(res):
                        await res
                except Exception as exc:
                    if self.on_log is not None:
                        self.on_log("warn", "plugins", f"卸载插件 {plugin_id} teardown 异常：{exc}")
            rec.api._message_hooks.clear()
            rec.api._routes.clear()
            rec.api._panels.clear()
            rec.api._channels.clear()
            rec.api._schedules.clear()

        self.tools.unregister_category(plugin_id)
        mod_prefix = rec.module_name or f"soulflow_ext_plugin_{plugin_id}"
        for mkey in list(sys.modules):
            if mkey == mod_prefix or mkey.startswith(mod_prefix + "."):
                sys.modules.pop(mkey, None)
        rec.module = None
        rec.api = None
        rec.tools = []
        rec.routes = []
        rec.panels = []
        rec.schedules = []
        rec.loaded = False
        if rec.status == "loaded":
            rec.status = "unloaded"

    async def dispatch_route(
        self,
        plugin_id: str,
        method: str,
        subpath: str,
        *,
        payload: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        """Dispatch a scoped HTTP call to an enabled plugin's registered route."""
        rec = self._records.get(plugin_id)
        if rec is None:
            return 404, {"ok": False, "detail": f"未知外部插件: {plugin_id}"}
        if not (rec.enabled and rec.loaded and rec.api is not None):
            return 409, {"ok": False, "detail": f"外部插件 {plugin_id} 当前未启用或未加载"}
        try:
            clean_sub = _normalize_subpath(subpath)
        except ValueError as exc:
            return 400, {"ok": False, "detail": str(exc)}
        m = str(method or "GET").strip().upper()
        handler = rec.api._routes.get((m, clean_sub))
        if handler is None:
            return 404, {"ok": False, "detail": f"插件 {plugin_id} 未注册路由 {m} /{clean_sub}"}
        try:
            out = await handler(dict(payload or {}), dict(query or {}), m)
            if isinstance(out, dict):
                return 200, out
            return 200, {"ok": True, "data": out}
        except Exception as exc:
            if self.on_log is not None:
                self.on_log("error", f"ext:{plugin_id}", f"路由 {m} /{clean_sub} 异常：{type(exc).__name__}: {exc}")
            return 500, {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

    async def emit_message(self, ev: UnifiedMessageEvent) -> None:
        """Dispatch incoming platform messages to active plugin hooks without blocking core chat."""
        payload = {
            "msg_id": ev.msg_id,
            "stream_id": ev.stream_id,
            "platform": ev.platform,
            "chat_type": ev.chat_type,
            "chat_name": ev.chat_name,
            "sender_uid": ev.sender_uid,
            "sender_name": ev.sender_name,
            "person_id": ev.person_id,
            "is_self": ev.is_self,
            "is_owner": ev.is_owner,
            "is_at_bot": ev.is_at_bot,
            "content_text": ev.content_text,
            "created_at": ev.created_at,
        }
        for rec in list(self._records.values()):
            if not (rec.enabled and rec.loaded and rec.api is not None and rec.api._message_hooks):
                continue
            for hook in list(rec.api._message_hooks):
                try:
                    out = hook(payload)
                    if inspect.isawaitable(out):
                        await out
                except Exception as exc:
                    if self.on_log is not None:
                        self.on_log("warn", f"ext:{rec.plugin_id}", f"消息钩子异常：{type(exc).__name__}: {exc}")

    def _serialize_record(self, rec: PluginRecord) -> dict[str, Any]:
        specs_by_name = {s.name: s for s in self.tools.list_specs()}
        tool_items = []
        for tname in rec.tools:
            s = specs_by_name.get(tname)
            tool_items.append(
                {
                    "name": tname,
                    "description": s.description if s else "",
                    "enabled": bool(s and s.is_enabled()),
                    "owner_private_only": bool(s and s.owner_private_only),
                    "deferred": bool(s and s.deferred),
                    "public_safe": bool(s and s.public_safe),
                }
            )
        return {
            "id": rec.plugin_id,
            "name": rec.name,
            "version": rec.version,
            "author": rec.author,
            "description": rec.description,
            "entry_path": str(rec.entry_path),
            "is_package": rec.is_package,
            "enabled": rec.enabled,
            "loaded": rec.loaded,
            "status": rec.status,
            "last_error": rec.last_error,
            "loaded_at": rec.loaded_at,
            "tools": tool_items,
            "routes": list(rec.routes),
            "panels": list(rec.panels),
            "channels": list(rec.channels),
            "schedules": list(rec.schedules),
            "can_toggle": True,
        }

    def list_plugins(self) -> list[dict[str, Any]]:
        return [self._serialize_record(rec) for rec in sorted(self._records.values(), key=lambda r: r.plugin_id)]

    def get_plugin_config(self, plugin_id: str) -> dict[str, Any]:
        if plugin_id not in self._records:
            raise KeyError(plugin_id)
        api = self._records[plugin_id].api or PluginAPI(self, plugin_id, self.data_dir / plugin_id)
        return api.get_config()

    def save_plugin_config(self, plugin_id: str, data: dict[str, Any]) -> dict[str, Any]:
        if plugin_id not in self._records:
            raise KeyError(plugin_id)
        api = self._records[plugin_id].api or PluginAPI(self, plugin_id, self.data_dir / plugin_id)
        return api.save_config(data)
