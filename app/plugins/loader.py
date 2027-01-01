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
  - ``api.llm_chat(...)`` / ``api.http_client(...)`` / ``api.validate_public_url(...)``
  - ``api.fetch_public_url(...)`` (DNS/SSRF-safe, bounded streaming + redirect revalidation)
  - ``api.list_streams()`` / ``api.send_message(...)`` / ``api.send_media(...)``
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import importlib.metadata
import importlib.util
import inspect
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback
from types import ModuleType
from types import MappingProxyType
from typing import Any, Awaitable, Callable
import uuid
from collections.abc import Iterable

from app.channels.base import ChannelAdapter
from app.config import _atomic_write_text
from app.net import async_client
from app.schemas import UnifiedMessageEvent
from .registry import ToolContext, ToolHandler, ToolRegistry, ToolSpec, get_current_tool_context
from . import safe_http
from .text_safety import sanitize_untrusted_inline
from .zip_install import (
    ZIP_MAX_COMPRESSION_RATIO,
    ZIP_MAX_FILE_BYTES,
    ZIP_MAX_MEMBERS,
    ZIP_MAX_PATH_LEN,
    ZIP_MAX_TOTAL_BYTES,
    install_zip_bytes as _install_zip_bytes,
)

_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_SAFE_CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_SAFE_PANEL_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_SAFE_ROUTE_METHODS = frozenset({"GET", "POST", "PUT", "DELETE"})
_SAFE_FIELD_TYPES = frozenset({"text", "number", "textarea", "checkbox", "select", "checklist"})
_RESERVED_IDS = {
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
    "skills",
}
_RESERVED_CHANNELS = frozenset({"web", "qq", "bilibili"})
_VALID_TRUST_TIERS = frozenset({"owner_private", "trusted_dm", "group_social", "public_square"})

# Plugin SDK contract + declarative dependency resolution (manifest.json).
PLUGIN_SDK_VERSION = "2.1"
_PLUGIN_SDK_TUPLE = (2, 1, 0)
_AUTO_INSTALL_ENV = "SOULFLOW_PLUGINS_AUTO_INSTALL"
_DEP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_DEP_EXTRAS_RE = re.compile(r"^[A-Za-z0-9._,-]+$")
_DEP_SPEC_RE = re.compile(r"^(==|!=|<=|>=|<|>)([0-9]+(?:\.[0-9]+)*)$")


def _version_tuple(raw: str) -> tuple[int, int, int]:
    parts: list[int] = []
    for piece in str(raw or "").split("."):
        m = re.match(r"^(\d+)", piece)
        if not m:
            break
        parts.append(int(m.group(1)))
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


def _norm_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "")).strip("-").lower()


def _version_meets_comparators(version: str, comparators: list[tuple[str, str]]) -> bool:
    if not comparators:
        return True
    have = _version_tuple(version)
    for op, want_raw in comparators:
        want = _version_tuple(want_raw)
        if op == "==" and have != want:
            return False
        if op == "!=" and have == want:
            return False
        if op == ">=" and have < want:
            return False
        if op == "<=" and have > want:
            return False
        if op == ">" and have <= want:
            return False
        if op == "<" and have >= want:
            return False
    return True


def parse_requirement_spec(raw: Any) -> tuple[str, str, list[str], list[tuple[str, str]]] | None:
    """Parse a plain PyPI requirement (name[extras] + simple version comparators).

    Returns ``(normalized, distribution_name, extras, comparators)``; ``None`` for anything
    that is not a bare package name with version constraints — direct URLs, VCS/local paths,
    pip options, environment markers and extras with invalid characters are all rejected.
    """
    s = str(raw or "").strip().replace(" ", "")
    if not s or len(s) > 160:
        return None
    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,79})(?:\[([^\]]*)\])?(.*)$", s)
    if not m:
        return None
    name = m.group(1)
    extras_raw = m.group(2) or ""
    tail = m.group(3) or ""
    if extras_raw and not _DEP_EXTRAS_RE.match(extras_raw):
        return None
    extras = [e for e in extras_raw.split(",") if e]
    comparators: list[tuple[str, str]] = []
    if tail:
        for part in tail.split(","):
            cm = _DEP_SPEC_RE.match(part)
            if not cm:
                return None
            comparators.append((cm.group(1), cm.group(2)))
    normalized = name
    if extras:
        normalized += "[" + ",".join(extras) + "]"
    if comparators:
        normalized += ",".join(op + ver for op, ver in comparators)
    return normalized, name, extras, comparators


def _requirement_satisfied(dep: str, *, local_dir: Path | None = None) -> bool:
    """True when the distribution is importable and its version meets the constraint."""
    parsed = parse_requirement_spec(dep)
    if parsed is None:
        return True
    _, name, _extras, comparators = parsed
    version: str | None = None
    if local_dir is not None:
        version = _distribution_version_in_dir(local_dir, name)
    if version is None:
        try:
            version = importlib.metadata.version(name)
        except Exception:
            return False
    return _version_meets_comparators(version, comparators)


def _sdk_satisfied(requires: Any) -> bool:
    """Check manifest ``requires_sdk`` (e.g. ``>=2.1`` or ``>=2.1,<3``) against this SDK."""
    s = str(requires or "").strip().replace(" ", "")
    if not s:
        return True
    cur = _PLUGIN_SDK_TUPLE
    for part in s.split(","):
        m = _DEP_SPEC_RE.match(part)
        if not m:
            return False
        op, want = m.group(1), _version_tuple(m.group(2))
        if op == "==" and cur != want:
            return False
        if op == "!=" and cur == want:
            return False
        if op == ">=" and cur < want:
            return False
        if op == "<=" and cur > want:
            return False
        if op == ">" and cur <= want:
            return False
        if op == "<" and cur >= want:
            return False
    return True


def _distribution_version_in_dir(target_dir: Path, name: str) -> str | None:
    """Return installed distribution version inside ``target_dir``, or ``None``."""
    want = _norm_dist_name(name)
    if not want or not target_dir.is_dir():
        return None
    try:
        for dist in importlib.metadata.distributions(path=[str(target_dir)]):
            try:
                got = _norm_dist_name(str(dist.metadata["Name"] or ""))
            except Exception:
                continue
            if got == want:
                return str(dist.version or "")
    except Exception:
        return None
    return None


def _distribution_in_dir(target_dir: Path, name: str) -> bool:
    """True when ``target_dir`` holds a ``*.dist-info`` for distribution ``name``."""
    return _distribution_version_in_dir(target_dir, name) is not None


def _pip_install_requirements(deps: list[str], target_dir: Path, *, timeout: float = 240.0) -> tuple[bool, str]:
    """Install validated requirement strings into a plugin-local ``lib/`` directory.

    Runs the current interpreter pip with ``--target`` (never mutates the bundled runtime
    or the base site-packages). Returns ``(ok, error_summary)`` and never raises.
    """
    if not deps:
        return True, ""
    if importlib.util.find_spec("pip") is None:
        return False, "pip_unavailable: 当前 Python 环境未安装 pip，请手动安装到 user_data/plugins/_libs/"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--disable-pip-version-check",
            "--no-input",
            "--no-warn-script-location",
            "--target",
            str(target_dir),
            *deps,
        ]
        env = dict(os.environ)
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, env=env)
        if proc.returncode == 0:
            return True, ""
        lines = [ln for ln in (proc.stderr or proc.stdout or "").strip().splitlines() if ln.strip()]
        tail = lines[-1] if lines else "pip_failed"
        return False, f"pip_exit_{proc.returncode}: {tail[:200]}"
    except subprocess.TimeoutExpired:
        return False, f"pip_timeout_{int(timeout)}s"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:160]}"

# Inbound pre-ingress link preview budgets (module-level so tests can shorten them).
ENRICH_HOOK_TIMEOUT_SEC = 3.0
ENRICH_TOTAL_BUDGET_SEC = 4.5
ENRICH_MAX_HOOKS = 8
ENRICH_MAX_PREVIEWS = 3
ENRICH_MAX_PREVIEW_CHARS = 180
ENRICH_MAX_APPEND_CHARS = 500
_ENRICH_PREVIEW_PREFIX = "\n[入站预览] "
_ENRICH_LINK_RE = re.compile(
    r"(?:https?://|www\.|(?:b23\.tv|163cn\.tv|xhslink\.com|v\.douyin\.com|youtu\.be)/)",
    re.IGNORECASE,
)

MessageHook = Callable[[dict[str, Any]], Awaitable[Any] | Any]
EnrichHook = Callable[[dict[str, Any]], Awaitable[str | None] | str | None]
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
    dependencies: list[str] = field(default_factory=list)
    missing_dependencies: list[str] = field(default_factory=list)
    deps_error: str = ""
    extra_paths: list[str] = field(default_factory=list)


class PluginAPI:
    """Stable developer-facing facade passed into plugin ``setup(api)`` & ``teardown(api)``."""

    def __init__(self, manager: "ExternalPluginManager", plugin_id: str, data_dir: Path) -> None:
        self._manager = manager
        self.plugin_id = plugin_id
        self._plugin_name = plugin_id
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config_path = self.data_dir / "config.json"
        self._registered_tools: list[str] = []
        self._message_hooks: list[MessageHook] = []
        self._enrich_hooks: list[EnrichHook] = []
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
        short_label: str = "",
        category_label: str = "",
        timeout_sec: float = 25.0,
        autonomy_core: bool = False,
        autonomy_deferred: bool = False,
        context_filter: Callable[[ToolContext], bool] | None = None,
    ) -> None:
        """Register an OpenAI-compatible Planner tool bound to this plugin's lifecycle."""
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Tool name cannot be empty")
        if clean_name in ("tool_discover", "tool_invoke"):
            raise ValueError(f"Cannot override reserved tool name '{clean_name}'")
        for existing in self._manager.tools.list_specs():
            if existing.name == clean_name and (
                existing.category in _RESERVED_IDS or existing.category != self.plugin_id
            ):
                raise ValueError(f"工具名冲突：{clean_name} 已被内置或其它插件 ({existing.category}) 占用")

        tiers_tuple: tuple[str, ...] | None = None
        if allowed_tiers is not None:
            cleaned_tiers = tuple(t for t in (str(x).strip() for x in allowed_tiers) if t in _VALID_TRUST_TIERS)
            tiers_tuple = cleaned_tiers

        if context_filter is not None and not callable(context_filter):
            raise ValueError("context_filter must be callable or None")
        try:
            timeout_val = float(timeout_sec)
        except (TypeError, ValueError):
            timeout_val = 25.0
        if not math.isfinite(timeout_val):
            timeout_val = 25.0
        timeout_val = max(0.25, min(120.0, timeout_val))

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
        raw_label = category_label if str(category_label or "").strip() else getattr(self, "_plugin_name", "")
        clean_label = re.sub(r"\s+", " ", str(raw_label or "")).strip()[:12]
        spec = ToolSpec(
            name=clean_name,
            description=str(description or "").strip(),
            parameters=parameters or {"type": "object", "properties": {}},
            handler=async_handler,
            category=pid,
            category_label=clean_label,
            owner_private_only=bool(owner_private_only),
            deferred=bool(deferred),
            read_only=bool(read_only),
            public_safe=bool(public_safe),
            allowed_tiers=tiers_tuple,
            short_label=str(short_label or "").strip()[:12],
            timeout_sec=timeout_val,
            autonomy_core=bool(autonomy_core),
            autonomy_deferred=bool(autonomy_deferred),
            context_filter=context_filter,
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
            default_val = raw_f.get(
                "default",
                [] if ftype == "checklist" else (False if ftype == "checkbox" else ""),
            )
            if ftype == "checklist":
                default_val = [str(x)[:120] for x in (default_val if isinstance(default_val, list) else []) if str(x).strip()]
            item: dict[str, Any] = {
                "key": fkey,
                "label": str(raw_f.get("label") or fkey)[:60],
                "type": ftype,
                "placeholder": str(raw_f.get("placeholder") or "")[:120],
                "default": default_val,
            }
            if ftype in ("select", "checklist") and isinstance(raw_f.get("options"), list):
                item["options"] = [
                    {
                        "value": str(o.get("value") if isinstance(o, dict) else o)[:120],
                        "label": str(o.get("label") if isinstance(o, dict) else o)[:120],
                    }
                    for o in raw_f["options"][:60]
                ]
            raw_of = str(raw_f.get("options_from") or "").strip()
            if ftype in ("select", "checklist") and raw_of and re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", raw_of):
                item["options_from"] = raw_of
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

    def on_enrich_message(self, callback: EnrichHook) -> EnrichHook:
        """Register a pre-HeartFlow link-enrichment hook returning a short preview string."""
        if not callable(callback):
            raise ValueError("enrichment hook must be callable")
        if len(self._enrich_hooks) >= 2:
            raise ValueError("每个插件最多注册 2 个入站 enrichment 钩子")
        self._enrich_hooks.append(callback)
        return callback

    def http_client(self, **kwargs: Any):
        """Create an httpx.AsyncClient with ``trust_env=False`` (safe against local proxy quirks)."""
        kwargs.setdefault("timeout", 15.0)
        return async_client(**kwargs)

    def validate_public_url(self, url: str, *, resolve_dns: bool = True) -> tuple[bool, str]:
        """Validate a public HTTP(S) URL through the runtime firewall.

        ``resolve_dns=True`` additionally requires every resolved address to be global
        (use it before outbound I/O); ``False`` performs the no-DNS syntax/host check
        for display-only links and saved settings.  Plugins may wrap this in a stricter
        per-platform allowlist and pass that callable to :meth:`fetch_public_url`.
        """
        return safe_http.validate_public_url(
            str(url or ""), getattr(self._manager, "firewall", None), resolve_dns=resolve_dns
        )

    async def fetch_public_url(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: safe_http.HeadersArg | None = None,
        params: Any = None,
        data: Any = None,
        timeout: float = safe_http.DEFAULT_TIMEOUT,
        max_bytes: int = safe_http.DEFAULT_MAX_BYTES,
        max_redirects: int = safe_http.DEFAULT_MAX_REDIRECTS,
        validate: safe_http.UrlValidator | None = None,
        stop_if: Callable[[str], bool] | None = None,
        allowed_content_types: Iterable[str] | None = None,
        allow_missing_content_type: bool = False,
        tolerate_too_large: bool = False,
        client_factory: safe_http.ClientFactory | None = None,
    ) -> dict[str, Any]:
        """Fetch a public URL with SSRF validation on every redirect hop.

        The underlying httpx request always sets ``follow_redirects=False``; this
        method follows ``Location`` manually, re-running ``validate`` (default:
        :meth:`validate_public_url`) before every hop.  Responses are streamed
        with a hard ``max_bytes`` cap.  Non-GET redirects are rejected.  The
        returned mapping has ``ok``, ``status``, ``headers``, ``body``, ``url``
        and unified ``error`` keys; redirect/size/content-type failures use
        ``too_many_redirects``, ``redirect_without_location``, ``response_too_large``
        and ``bad_content_type``.  Passing a custom ``validate`` callable lets a
        plugin enforce an origin allowlist while still calling
        ``api.validate_public_url`` for DNS/private-IP checks.
        """
        factory = client_factory or (lambda timeout: self.http_client(timeout=timeout))
        return await safe_http.fetch(
            url,
            client_factory=factory,
            method=method,
            headers=headers,
            params=params,
            data=data,
            timeout=timeout,
            max_bytes=max_bytes,
            max_redirects=max_redirects,
            validate=validate or self.validate_public_url,
            stop_if=stop_if,
            allowed_content_types=allowed_content_types,
            allow_missing_content_type=allow_missing_content_type,
            tolerate_too_large=tolerate_too_large,
        )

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
        if not self._manager.is_enabled(self.plugin_id):
            return {"ok": False, "error": f"Plugin {self.plugin_id} is disabled"}
        if self._manager.send_fn is None:
            return {"ok": False, "error": "Outbound dispatcher not attached"}
        return await self._manager.send_fn(stream_id, text, reply_to_msg_id)

    async def send_media(
        self,
        stream_id: str,
        media_bytes: bytes,
        *,
        kind: str = "image",
        filename: str = "",
        mime: str = "",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> dict[str, Any]:
        """Send rich media through the attached platform bridge.

        Whether the call is an authorized in-turn follow-up is determined solely by
        the registry's active ToolContext; plugins cannot override it.
        """
        if self._manager.send_media_fn is None:
            return {"ok": False, "error": "Media outbound dispatcher not attached"}
        if not isinstance(media_bytes, (bytes, bytearray)):
            return {"ok": False, "error": "media_bytes must be bytes"}
        ctx = get_current_tool_context()
        try:
            return await self._manager.send_media_fn(
                stream_id,
                bytes(media_bytes),
                kind=kind,
                filename=filename,
                mime=mime,
                reply_to_msg_id=reply_to_msg_id,
                summary=summary,
                tool_context=ctx,
            )
        except Exception as exc:
            return {"ok": False, "error": f"媒体发送桥异常：{type(exc).__name__}"}

    async def save_image_to_cache(
        self,
        raw_bytes: bytes,
        mime: str,
        *,
        stream_id: str,
        platform: str = "",
        chat_type: str = "",
        msg_id: str = "",
        summary: str = "",
        media_kind: str = "",
    ) -> str:
        """Validate an image and save it into the runtime's existing stream-scoped cache."""
        target_stream = str(stream_id or "").strip()
        if not target_stream or not isinstance(raw_bytes, (bytes, bytearray)):
            return ""
        raw = bytes(raw_bytes)
        if not raw or len(raw) > 8 * 1024 * 1024:
            return ""
        safe_kind = str(media_kind or "").strip().lower()
        if safe_kind not in ("", "image", "gif", "video"):
            safe_kind = ""
        cache = self._manager.image_cache
        if cache is None:
            return ""
        try:
            import io as _io
            from PIL import Image as _Image

            with _Image.open(_io.BytesIO(raw)) as im:
                fmt = str(im.format or "").upper()
                width, height = int(im.size[0] or 0), int(im.size[1] or 0)
                if width <= 0 or height <= 0 or width * height > 40_000_000:
                    return ""
                im.verify()
            actual_mime = {
                "PNG": "image/png",
                "JPEG": "image/jpeg",
                "GIF": "image/gif",
                "WEBP": "image/webp",
            }.get(fmt, "")
            if not actual_mime:
                return ""
            rec = cache.save(
                raw,
                actual_mime,
                stream_id=target_stream,
                platform=str(platform or ""),
                chat_type=str(chat_type or ""),
                msg_id=str(msg_id or ""),
                summary=str(summary or ""),
                media_kind=safe_kind,
            )
            return str(rec.image_id) if rec is not None else ""
        except Exception as exc:
            self.log("debug", f"save_image_to_cache failed: {type(exc).__name__}")
            return ""


class ExternalPluginManager:
    """Discovers, loads, reloads, enables/disables, and unloads plugins under ``user_data/plugins/``."""

    min_schedule_interval_sec: float = 5.0
    # Manifest dependencies are installed into <plugin>/lib before import unless disabled
    # (set SOULFLOW_PLUGINS_AUTO_INSTALL=0 to require manual installation).
    auto_install_deps: bool = True

    def __init__(
        self,
        *,
        plugins_dir: Path,
        data_dir: Path,
        tools: ToolRegistry,
        router: Any = None,
        streams: Any = None,
        send_fn: Callable[[str, str, str], Awaitable[dict[str, Any]]] | None = None,
        send_media_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        image_cache: Any = None,
        firewall: Any = None,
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
        self.send_media_fn = send_media_fn
        self.image_cache = image_cache
        self.firewall = firewall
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

    async def _ensure_dependencies(self, rec: PluginRecord, manifest: dict[str, Any]) -> None:
        """Resolve manifest ``dependencies`` into ``<plugin>/lib`` before importing the plugin.

        Only plain PyPI requirement specifiers are accepted (no URLs, local paths, pip options
        or environment markers). Invalid specs and install failures are recorded on the record
        instead of raised, so the plugin's own ImportError still surfaces through the normal
        load-error path with a useful ``deps_error`` alongside it.
        """
        rec.dependencies = []
        rec.missing_dependencies = []
        rec.deps_error = ""
        if not rec.is_package:
            return
        raw = manifest.get("dependencies") if isinstance(manifest, dict) else None
        if raw is None:
            return
        if not isinstance(raw, list):
            rec.deps_error = "invalid_dependencies: expected a list of requirement strings"
            return
        deps: list[str] = []
        invalid: list[str] = []
        for item in raw[:40]:
            parsed = parse_requirement_spec(item)
            if parsed is None:
                invalid.append(str(item)[:80])
                continue
            if parsed[0] not in deps:
                deps.append(parsed[0])
        rec.dependencies = list(deps)
        if invalid:
            rec.deps_error = "invalid_dependency_spec: " + ", ".join(invalid[:5])
            if not deps:
                return
        if not deps:
            return
        target = rec.entry_path.parent / "lib"
        missing = [d for d in deps if not _requirement_satisfied(d, local_dir=target)]
        if not missing:
            return
        auto = bool(self.auto_install_deps)
        flag = os.environ.get(_AUTO_INSTALL_ENV, "").strip().lower()
        if flag in {"0", "false", "no", "off"}:
            auto = False
        if not auto:
            rec.missing_dependencies = missing
            rec.deps_error = "dependencies_missing: " + ", ".join(missing[:5])
            return
        ok, err = await asyncio.to_thread(_pip_install_requirements, missing, target)
        if not ok:
            rec.missing_dependencies = missing
            rec.deps_error = err or "pip_failed"
            if self.on_log is not None:
                self.on_log("warn", "plugins", f"插件 {rec.plugin_id} 依赖安装失败：{rec.deps_error}")
            return
        importlib.invalidate_caches()

        still = [d for d in deps if not _requirement_satisfied(d, local_dir=target)]
        if still:
            rec.missing_dependencies = still
            rec.deps_error = "dependencies_still_missing: " + ", ".join(still[:5])
            return
        if self.on_log is not None:
            self.on_log("info", "plugins", f"插件 {rec.plugin_id} 已自动安装依赖：{', '.join(missing[:6])}")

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
                if _SAFE_ID_RE.match(pid) and pid.lower() not in _RESERVED_IDS:
                    found[pid] = (child, False, {})
            elif child.is_dir():
                entry = child / "plugin.py"
                if not entry.is_file():
                    continue
                pid = child.name
                if not _SAFE_ID_RE.match(pid) or pid.lower() in _RESERVED_IDS:
                    continue
                manifest: dict[str, Any] = {}
                mpath = child / "manifest.json"
                if mpath.is_file():
                    try:
                        raw_m = json.loads(mpath.read_text(encoding="utf-8"))
                        if isinstance(raw_m, dict):
                            manifest = raw_m
                        else:
                            manifest = {"__manifest_error__": "manifest.json 必须是 JSON 对象"}
                    except Exception as exc:
                        manifest = {"__manifest_error__": f"manifest.json 解析失败: {type(exc).__name__}"}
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
            if not rec.enabled:
                rec.status = "disabled"
                ok = True
            else:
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

    async def install_zip_bytes(
        self, raw_bytes: bytes, *, filename: str = "", overwrite: bool = False
    ) -> dict[str, Any]:
        """Validate and atomically install a plugin archive without executing it.

        The archive is read into memory and fully vetted before any file is written.
        Installed plugins start disabled, unloaded and never run their setup during
        installation. Enabling a plugin later is an explicit arbitrary-code decision.
        """
        return await _install_zip_bytes(
            self,
            raw_bytes,
            filename=filename,
            overwrite=overwrite,
            max_members=ZIP_MAX_MEMBERS,
            max_total_bytes=ZIP_MAX_TOTAL_BYTES,
            max_file_bytes=ZIP_MAX_FILE_BYTES,
            max_compression_ratio=ZIP_MAX_COMPRESSION_RATIO,
            max_path_len=ZIP_MAX_PATH_LEN,
            os_module=os,
        )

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
        if not rec.enabled:
            rec.loaded = False
            rec.status = "disabled"
            return False
        pid = rec.plugin_id
        mod_name = f"soulflow_ext_plugin_{pid}"
        for mkey in list(sys.modules):
            if mkey == mod_name or mkey.startswith(mod_name + "."):
                sys.modules.pop(mkey, None)

        extra_paths: list[str] = []
        pkg_root_added = False
        pkg_root = str(rec.entry_path.parent.resolve())
        api = PluginAPI(self, pid, self.data_dir / pid)
        activated_channels: list[str] = []
        spawned_tasks: list[asyncio.Task[Any]] = []
        try:
            if isinstance(manifest, dict) and manifest.get("__manifest_error__"):
                raise RuntimeError(str(manifest.get("__manifest_error__")))
            if isinstance(manifest, dict) and not _sdk_satisfied(manifest.get("requires_sdk")):
                raise RuntimeError(
                    f"requires_sdk {str(manifest.get('requires_sdk'))!r} 与当前 SDK {PLUGIN_SDK_VERSION} 不兼容"
                )
            if rec.is_package:
                await self._ensure_dependencies(rec, manifest)
                if Path(pkg_root).is_dir() and pkg_root not in sys.path:
                    sys.path.insert(0, pkg_root)
                    pkg_root_added = True
                for cand in (rec.entry_path.parent / "lib", rec.entry_path.parent / "vendor"):
                    if cand.is_dir():
                        s = str(cand.resolve())
                        if s not in sys.path:
                            sys.path.append(s)
                            extra_paths.append(s)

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
            api._plugin_name = rec.name

            setup_fn = getattr(module, "setup", None)
            if callable(setup_fn):
                if inspect.iscoroutinefunction(setup_fn):
                    await asyncio.wait_for(setup_fn(api), timeout=20.0)
                else:
                    res = await asyncio.wait_for(asyncio.to_thread(setup_fn, api), timeout=20.0)
                    if inspect.isawaitable(res):
                        await asyncio.wait_for(res, timeout=20.0)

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
            rec.extra_paths = list(extra_paths)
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
            if rec.deps_error:
                rec.last_error += f" | deps: {rec.deps_error}"
            tb = traceback.format_exc(limit=4)
            if self.on_log is not None:
                self.on_log("error", "plugins", f"加载外部插件 {pid} 失败：{rec.last_error} | {tb[-140:]}")
            return False
        finally:
            if pkg_root_added and pkg_root in sys.path:
                sys.path.remove(pkg_root)
            if not rec.loaded:
                for p_str in extra_paths:
                    if p_str in sys.path:
                        sys.path.remove(p_str)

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
            try:
                await asyncio.wait_for(asyncio.gather(*rec.tasks, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                pass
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
                    if inspect.iscoroutinefunction(teardown_fn):
                        await asyncio.wait_for(teardown_fn(rec.api), timeout=10.0)
                    else:
                        res = await asyncio.wait_for(asyncio.to_thread(teardown_fn, rec.api), timeout=10.0)
                        if inspect.isawaitable(res):
                            await asyncio.wait_for(res, timeout=10.0)
                except Exception as exc:
                    if self.on_log is not None:
                        self.on_log("warn", "plugins", f"卸载插件 {plugin_id} teardown 异常：{exc}")
            rec.api._message_hooks.clear()
            rec.api._enrich_hooks.clear()
            rec.api._routes.clear()
            rec.api._panels.clear()
            rec.api._channels.clear()
            rec.api._schedules.clear()

        self.tools.unregister_category(plugin_id)
        for p_str in list(rec.extra_paths):
            still_used = any(
                other_id != plugin_id and p_str in other_rec.extra_paths
                for other_id, other_rec in self._records.items()
            )
            if not still_used and p_str in sys.path:
                sys.path.remove(p_str)
        rec.extra_paths = []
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

    async def enrich_incoming_message(self, ev: UnifiedMessageEvent) -> list[str]:
        """Run bounded, fail-open link enrichment before HeartFlow sees a message.

        Only short link-bearing group/private/web messages reach plugin hooks. Every
        hook sees a credential-free snapshot; previews are sanitized and appended with
        the single ``[入站预览]`` marker, which also makes this operation idempotent.
        """
        content = str(getattr(ev, "content_text", "") or "")
        if (
            getattr(ev, "is_self", False)
            or str(getattr(ev, "chat_type", "") or "") not in ("group", "private", "web")
            or not content.strip()
            or len(content) > 4000
            or "[入站预览]" in content
            or not _ENRICH_LINK_RE.search(content)
        ):
            return []
        snapshot = {
            "msg_id": str(getattr(ev, "msg_id", "") or ""),
            "stream_id": str(getattr(ev, "stream_id", "") or ""),
            "platform": str(getattr(ev, "platform", "") or ""),
            "chat_type": str(getattr(ev, "chat_type", "") or ""),
            "chat_name": str(getattr(ev, "chat_name", "") or ""),
            "sender_name": str(getattr(ev, "sender_name", "") or ""),
            "is_owner": bool(getattr(ev, "is_owner", False)),
            "content_text": content,
            "is_self": False,
        }
        deadline = time.monotonic() + float(ENRICH_TOTAL_BUDGET_SEC)
        calls = 0
        previews: list[str] = []
        blocks: list[str] = []
        appended_chars = 0
        records = sorted(
            (rec for rec in self._records.values() if rec.enabled and rec.loaded and rec.api is not None),
            key=lambda rec: rec.plugin_id,
        )
        for rec in records:
            api = rec.api
            if api is None or not api._enrich_hooks:
                continue
            for hook in list(api._enrich_hooks):
                if calls >= int(ENRICH_MAX_HOOKS) or len(previews) >= int(ENRICH_MAX_PREVIEWS):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                calls += 1
                timeout = max(0.01, min(float(ENRICH_HOOK_TIMEOUT_SEC), remaining))
                frozen = MappingProxyType(dict(snapshot))

                async def _invoke(cb: Any = hook, payload: Any = frozen) -> Any:
                    if inspect.iscoroutinefunction(cb):
                        return await cb(payload)
                    out = await asyncio.to_thread(cb, payload)
                    if inspect.isawaitable(out):
                        return await out
                    return out

                try:
                    raw_preview = await asyncio.wait_for(_invoke(), timeout=timeout)
                except asyncio.TimeoutError:
                    if self.on_log is not None:
                        self.on_log("warn", f"ext:{rec.plugin_id}", "入站 enrichment 超时，已丢弃该结果")
                    continue
                except Exception as exc:
                    if self.on_log is not None:
                        self.on_log(
                            "warn",
                            f"ext:{rec.plugin_id}",
                            f"入站 enrichment 异常：{type(exc).__name__}",
                        )
                    continue
                if not isinstance(raw_preview, str):
                    continue
                clean = sanitize_untrusted_inline(
                    raw_preview,
                    self.firewall,
                    max_chars=int(ENRICH_MAX_PREVIEW_CHARS),
                )
                if not clean:
                    continue
                available = int(ENRICH_MAX_APPEND_CHARS) - appended_chars - len(_ENRICH_PREVIEW_PREFIX)
                if available <= 0:
                    break
                clean = clean[:available].strip()
                if not clean:
                    break
                block = f"{_ENRICH_PREVIEW_PREFIX}{clean}"
                appended_chars += len(block)
                previews.append(clean)
                blocks.append(block)
            if calls >= int(ENRICH_MAX_HOOKS) or len(previews) >= int(ENRICH_MAX_PREVIEWS):
                break
        if blocks:
            ev.content_text = content + "".join(blocks)
        return previews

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
                    "short_label": s.short_label if s else "",
                    "autonomy_core": bool(s and s.autonomy_core),
                    "timeout_sec": float(s.timeout_sec) if s else 25.0,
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
            "dependencies": list(rec.dependencies),
            "missing_dependencies": list(rec.missing_dependencies),
            "deps_error": rec.deps_error,
            "sdk_version": PLUGIN_SDK_VERSION,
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
