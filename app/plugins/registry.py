from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, field
import re
from typing import Any, Awaitable, Callable

from app.memory.scopes import is_owner_surface, resolve_trust_tier


@dataclass
class ToolContext:
    stream_id: str
    platform: str
    chat_type: str  # group | private | web | public_thread
    sender_uid: str
    person_id: str
    is_owner: bool = False
    trust_tier: str = ""  # owner_private | trusted_dm | group_social | public_square
    trigger_type: str = ""
    focus_msg_id: str = ""
    # 本轮目标消息是否紧贴窗口末尾（后面没有他人插楼）；为 True 且模型未显式指定引用时不强挂引用框
    focus_is_adjacent: bool = False
    attached_image_ids: list[str] = field(default_factory=list)
    trace_calls: list[dict[str, Any]] = field(default_factory=list)
    trace_id: str = ""
    injected_memory_ids: list[str] = field(default_factory=list)
    # V2 memory IDs returned by `memory_search` tool calls during this turn
    searched_memory_ids: list[str] = field(default_factory=list)
    # 本轮【背景记忆】行首编号 → memory_id：模型只填编号，这里负责还原
    injected_memory_index: dict[int, str] = field(default_factory=dict)
    injected_self_note_ids: list[str] = field(default_factory=list)
    # 对话行 #N → 真实 msg_id（planner 的 "to": 12 据此还原引用）
    msg_index_map: dict[int, str] = field(default_factory=dict)
    # 昵称 / 昵称#a1 / 历史别名 → person_id（mention 等参数据此解析）
    person_refs: dict[str, str] = field(default_factory=dict)
    proactive_dedup_keys: set[str] = field(default_factory=set)
    proactive_dedup_texts: list[str] = field(default_factory=list)
    # Only HeartFlow chat turns set this. Plugin media (and the end-of-turn cooldown
    # publication) uses it to distinguish an authorized in-turn follow-up from an
    # out-of-turn send.
    in_chat_turn: bool = False
    media_sent_in_turn: int = 0


@dataclass
class _ToolExecutionScope:
    ctx: ToolContext
    active: bool = True


_CURRENT_TOOL_SCOPE: contextvars.ContextVar[_ToolExecutionScope | None] = contextvars.ContextVar(
    "soulflow_current_tool_scope", default=None
)


def get_current_tool_context() -> ToolContext | None:
    """Return the live handler's ToolContext, or None outside an active tool handler.

    A background task that inherited the context after its handler returned sees the
    same scope object with ``active=False`` and therefore cannot keep borrow-able
    in-turn permission.
    """
    scope = _CURRENT_TOOL_SCOPE.get()
    return scope.ctx if scope is not None and scope.active else None


ToolHandler = Callable[[dict[str, Any], ToolContext], Awaitable[dict[str, Any]]]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: ToolHandler
    category: str = "core"
    category_label: str = ""
    owner_private_only: bool = False
    is_enabled: Callable[[], bool] = lambda: True
    context_filter: Callable[[ToolContext], bool] | None = None
    # 工具分层（KV-Cache 稳定降噪 + 多平台信任域隔离）：
    # - deferred=True：日常聊天默认不下发完整 schema，改为通过极简 tool_discover 按需展开
    # - autonomy_core=True：自主冲浪窗口（autonomy:self）中直接作为核心工具下发
    # - autonomy_deferred=True：自主冲浪窗口中降级为按需展开
    # - read_only=True：无副作用只读工具，允许在支持并行工具调用时并发执行
    # - public_safe=True：允许在公开广场（public_square，如 B 站评论区/未来 X）暴露；默认 False（fail-closed）
    # - allowed_tiers：显式限定允许该工具的信任域集合；None 时按 owner_private_only / public_safe 自动推导
    deferred: bool = False
    autonomy_core: bool = False
    autonomy_deferred: bool = False
    read_only: bool = False
    public_safe: bool = False
    allowed_tiers: tuple[str, ...] | None = None
    timeout_sec: float = 25.0
    short_label: str = ""


_CAT_LABELS: dict[str, str] = {
    "memory": "记忆读写/纠错",
    "bilibili": "B站",
    "qq": "QQ资料/转发",
    "vision": "视觉图鉴",
    "memes": "表情包",
    "memewiki": "梗百科",
    "autonomy": "念头/计划",
    "surf": "联网",
    "stream_vision": "桌面视觉",
    "skills": "软技能库",
    "core": "其他",
}


def _resolve_category_label(spec: ToolSpec) -> str:
    return (
        str(getattr(spec, "category_label", "") or "").strip()[:12]
        or _CAT_LABELS.get(spec.category, spec.category or "其他")
    )


def _build_invoke_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "tool_invoke",
            "description": "按名称调用低频工具（配合 tool_discover 查看参数后使用，保持对话缓存稳定）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "要调用的目标工具名"},
                    "arguments": {"type": "object", "description": "传给目标工具的参数对象"},
                },
                "required": ["name"],
            },
        },
    }


class ToolRegistry:
    """Permission-aware plugin tool registry whose outputs remain transient within one Planner turn."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def unregister_category(self, category: str) -> int:
        names = [k for k, spec in self._tools.items() if spec.category == category]
        for k in names:
            self._tools.pop(k, None)
        return len(names)

    def list_specs(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def is_read_only(self, name: str) -> bool:
        spec = self._tools.get(str(name or "").strip())
        return bool(spec and spec.read_only)

    def available_for(self, ctx: ToolContext) -> list[ToolSpec]:
        tier = str(ctx.trust_tier or "").strip() or resolve_trust_tier(
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            is_owner=ctx.is_owner,
            stream_id=ctx.stream_id,
        )
        owner_ok = is_owner_surface(
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            is_owner=ctx.is_owner,
            stream_id=ctx.stream_id,
        )
        out: list[ToolSpec] = []
        for spec in self._tools.values():
            if not spec.is_enabled():
                continue
            if spec.owner_private_only and not owner_ok:
                continue
            if spec.allowed_tiers is not None:
                if tier not in spec.allowed_tiers:
                    continue
            elif tier == "public_square" and not spec.public_safe:
                # 公开广场默认 fail-closed：未显式标注 public_safe 的工具一律不暴露
                continue
            if spec.context_filter is not None and not spec.context_filter(ctx):
                continue
            out.append(spec)
        return out

    def is_deferred_for(self, spec: ToolSpec, ctx: ToolContext) -> bool:
        is_auto = str(getattr(ctx, "stream_id", "") or "") == "autonomy:self"
        if is_auto:
            if spec.autonomy_core:
                return False
            if spec.autonomy_deferred:
                return True
            return bool(spec.deferred)
        return bool(spec.deferred)

    @staticmethod
    def _spec_to_openai(spec: ToolSpec) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }

    def _build_discover_schema(self, deferred_specs: list[ToolSpec]) -> dict[str, Any]:
        by_cat: dict[str, list[str]] = {}
        for spec in deferred_specs:
            cat = _resolve_category_label(spec)
            label = self._short_label_for(spec)
            by_cat.setdefault(cat, []).append(f"{spec.name}({label})" if label else spec.name)
        catalog = "；".join(f"{cat}({','.join(names)})" for cat, names in by_cat.items())
        return {
            "type": "function",
            "function": {
                "name": "tool_discover",
                "description": f"按需展开低频工具以供下一步调用。可用目录：{catalog}。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "要展开的工具名列表",
                        },
                        "query": {
                            "type": "string",
                            "description": "或按关键词匹配",
                        },
                    },
                },
            },
        }

    @staticmethod
    def _short_label_for(spec: ToolSpec) -> str:
        label = str(getattr(spec, "short_label", "") or "").strip()
        if label:
            return label[:12]
        desc = str(getattr(spec, "description", "") or "").strip()
        if not desc:
            return ""
        head = re.split(r"[，。；;,.!?！？：:（(]", desc, maxsplit=1)[0].strip()
        return head[:10]

    def openai_tools_for(
        self,
        ctx: ToolContext,
        *,
        unlocked: set[str] | None = None,
        include_deferred: bool = False,
        exclude_names: set[str] | None = None,
        extra_fixed_tools: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        excluded = {str(x).strip() for x in (exclude_names or set()) if str(x).strip()}
        avail = [spec for spec in self.available_for(ctx) if spec.name not in excluded]
        fixed_tail = list(extra_fixed_tools or [])
        if include_deferred:
            return [self._spec_to_openai(spec) for spec in avail] + fixed_tail
        unlocked_set = {str(x).strip() for x in (unlocked or set()) if str(x).strip()}
        core_specs: list[ToolSpec] = []
        deferred_specs: list[ToolSpec] = []
        extra_unlocked: list[ToolSpec] = []
        for spec in avail:
            if self.is_deferred_for(spec, ctx):
                deferred_specs.append(spec)
                if spec.name in unlocked_set:
                    extra_unlocked.append(spec)
            else:
                core_specs.append(spec)
        if not deferred_specs:
            return [self._spec_to_openai(spec) for spec in core_specs] + fixed_tail
        # 核心工具 + 固定目录 tool_discover + 固定内置工具（如 deepseek_web_search）始终放在最前且顺序不变，
        # 保证 95%+ 常规回合与 tool_discover 后基础工具前缀 100% 锁死；新解锁低频工具严格追加在末尾。
        out = [self._spec_to_openai(spec) for spec in core_specs]
        out.append(self._build_discover_schema(deferred_specs))
        out.append(_build_invoke_schema())
        out.extend(fixed_tail)
        for spec in extra_unlocked:
            out.append(self._spec_to_openai(spec))
        return out

    def discover_tools(
        self,
        ctx: ToolContext,
        *,
        names: list[str] | None = None,
        query: str = "",
        exclude_names: set[str] | None = None,
    ) -> tuple[list[str], dict[str, Any]]:
        """在当前权限边界（available_for）内按名称或关键词展开低频工具。"""
        excluded = {str(x).strip() for x in (exclude_names or set()) if str(x).strip()}
        avail = [spec for spec in self.available_for(ctx) if spec.name not in excluded]
        by_name = {spec.name: spec for spec in avail}
        wanted: list[ToolSpec] = []
        seen: set[str] = set()
        for raw_n in (names or []):
            n = str(raw_n or "").strip()
            if n in by_name and n not in seen:
                seen.add(n)
                wanted.append(by_name[n])
        q = str(query or "").strip().lower()
        if q and len(wanted) < 4:
            q_parts = [p for p in re.split(r"[，,、\s]+", q) if p]
            for spec in avail:
                if spec.name in seen or not self.is_deferred_for(spec, ctx):
                    continue
                cat_label = _resolve_category_label(spec)
                hay = (
                    f"{spec.name} {getattr(spec, 'short_label', '')} {spec.category} "
                    f"{cat_label} {spec.description}"
                ).lower()
                if any(p in hay for p in q_parts):
                    seen.add(spec.name)
                    wanted.append(spec)
                    if len(wanted) >= 4:
                        break
        if not wanted:
            avail_def = [spec.name for spec in avail if self.is_deferred_for(spec, ctx)]
            return [], {
                "ok": False,
                "error": "未匹配到当前窗口可用的工具",
                "available_deferred": avail_def,
            }
        unlocked_names = [spec.name for spec in wanted]
        guides = [
            {
                "name": spec.name,
                "description": spec.description[:140],
                "required": list((spec.parameters or {}).get("required") or []),
                "parameters": spec.parameters,
            }
            for spec in wanted
        ]
        return unlocked_names, {
            "ok": True,
            "unlocked": unlocked_names,
            "tools": guides,
            "hint": "已展开上述工具的完整参数定义，下一步优先使用 tool_invoke(name=\"工具名\", arguments={...}) 调用，以保持上下文缓存稳定。",
        }

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        *,
        enforce_context_filter: bool = False,
    ) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return {"ok": False, "error": f"未知工具: {name}"}
        if not spec.is_enabled():
            return {"ok": False, "error": f"插件工具 {name} 当前已在控制台关闭"}
        owner_ok = is_owner_surface(
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            is_owner=ctx.is_owner,
            stream_id=ctx.stream_id,
        )
        if spec.owner_private_only and not owner_ok:
            return {"ok": False, "error": f"安全限制：工具 {name} 仅允许在网页端或主人私聊中使用"}
        tier = str(ctx.trust_tier or "").strip() or resolve_trust_tier(
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            is_owner=ctx.is_owner,
            stream_id=ctx.stream_id,
        )
        if spec.allowed_tiers is not None:
            if tier not in spec.allowed_tiers:
                return {"ok": False, "error": f"信任域限制：工具 {name} 不允许在 {tier} 中执行"}
        elif tier == "public_square" and not spec.public_safe:
            return {"ok": False, "error": f"公开广场安全限制：工具 {name} 未标注 public_safe，禁止执行"}
        if enforce_context_filter and spec.context_filter is not None and not spec.context_filter(ctx):
            return {"ok": False, "error": f"安全限制：工具 {name} 在当前会话上下文中不可用"}
        try:
            timeout = float(getattr(spec, "timeout_sec", 0) or 0)
            scope = _ToolExecutionScope(ctx=ctx)
            token = _CURRENT_TOOL_SCOPE.set(scope)
            try:
                if timeout > 0:
                    res = await asyncio.wait_for(spec.handler(args, ctx), timeout=timeout)
                else:
                    res = await spec.handler(args, ctx)
            finally:
                scope.active = False
                _CURRENT_TOOL_SCOPE.reset(token)
            entry: dict[str, Any] = {"tool": name, "args": args, "ok": res.get("ok", True)}
            if not res.get("ok", True) and res.get("error"):
                entry["error"] = str(res["error"])[:140]
            ctx.trace_calls.append(entry)
            return res
        except asyncio.TimeoutError:
            ctx.trace_calls.append({"tool": name, "args": args, "ok": False, "error": "timeout"})
            return {
                "ok": False,
                "error": f"工具 {name} 执行超时（>{float(spec.timeout_sec):.0f}s），请先跳过或换用已有信息回答",
            }
        except Exception as exc:
            ctx.trace_calls.append({"tool": name, "args": args, "ok": False, "error": str(exc)[:120]})
            return {"ok": False, "error": str(exc)[:200]}
