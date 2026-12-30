from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.brain.planner_tools import (
    _deepseek_native_excluded_names,
    execute_tool_calls,
    extract_fn_names,
    resolve_tool_schemas,
)
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import LLMToolCall
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.vault import MemoryVault
from app.plugins.memory_tools import register_memory_tools
from app.plugins.memory_tools.history import build_history_handlers
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec


def _ctx(**kw: Any) -> ToolContext:
    base = dict(
        stream_id="qq:group:80001234", platform="qq", chat_type="group",
        sender_uid="10001234", person_id="p_guest", is_owner=False, trust_tier="group_social",
    )
    base.update(kw)
    return ToolContext(**base)


async def test_memory_search_person_days_ago_readable_time_and_quotes(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    cm.app.memory.strict_group_privacy = False
    cm.app.memory.unified_memory_pool = True
    db = Database(tmp_path / "m.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "vault")
        persons = PersonStore(db, vault)
        indexer = MemoryIndexer(db)
        p = await persons.upsert_seen("qq", "10001234", "阿星")
        now = int(time.time() * 1000)
        old_ts = now - 60 * 86_400_000
        await db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at) "
            "VALUES (?,?,?,?,0,0,?, '{}', 1, ?)",
            ("ob_raw_1", "qq:group:80001234", p.person_id, "阿星", "最近想换一张新显卡，预算五千", now - 3600_000),
        )
        await db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at) "
            "VALUES (?,?,?,?,0,0,?, '{}', 1, ?)",
            ("ob_raw_2", "qq:group:80001234", p.person_id, "阿星", "旧显卡打游戏掉帧很烦", old_ts),
        )
        new_id = await indexer.write_memory(
            summary="阿星最近聊到想换新显卡，预算五千。",
            category="episode", visibility="stream:qq:group:80001234", stream_id="qq:group:80001234",
            participants=[p.person_id], entities=["阿星", "显卡"], keywords_aliases="显卡 预算",
            source_msg_ids=["ob_raw_1"], event_ts=now - 3600_000,
        )
        old_id = await indexer.write_memory(
            summary="阿星很久以前说过旧显卡打游戏掉帧。",
            category="episode", visibility="stream:qq:group:80001234", stream_id="qq:group:80001234",
            participants=[p.person_id], entities=["阿星", "旧显卡"], keywords_aliases="显卡 掉帧",
            source_msg_ids=["ob_raw_2"], event_ts=old_ts,
        )
        reg = ToolRegistry()
        register_memory_tools(reg, config=cm, vault=vault, indexer=indexer, persons=persons)
        ctx = _ctx(person_id=str(p.person_id))
        res = await reg.execute(
            "memory_search",
            {"query": "显卡", "person": "阿星", "days_ago": 7, "limit": 5, "include_quotes": True},
            ctx,
        )
        assert res["ok"] is True
        assert "hot_episodes" not in res and "pointers" not in res
        summaries = [m["summary"] for m in res["memories"]]
        assert any("新显卡" in s for s in summaries)
        assert all("旧显卡" not in s for s in summaries)
        recent = next(m for m in res["memories"] if m["memory_id"] == new_id)
        assert len(recent["time"]) == 16 and recent["time"][4] == "-" and recent["time"][10] == " "
        assert recent["quotes"] and any("新显卡" in q["text"] for q in recent["quotes"])
        assert all(isinstance(q.get("who"), str) and q.get("text") for q in recent["quotes"])
        assert recent["category"] == "episode" and len(recent["entities"]) <= 6
        # Without days_ago the older memory is still reachable.
        res_all = await reg.execute("memory_search", {"query": "显卡", "person_id": p.person_id, "limit": 10}, ctx)
        assert res_all["ok"] and any(m["memory_id"] == old_id for m in res_all["memories"])
        # include_quotes=False returns no quote payloads.
        res_noq = await reg.execute("memory_search", {"query": "显卡", "include_quotes": False}, ctx)
        assert all(m["quotes"] == [] for m in res_noq["memories"])
    finally:
        await db.close()


async def test_chat_history_read_resolves_short_hash_index_in_current_stream_only(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    cm.app.memory.strict_group_privacy = False
    cm.app.memory.unified_memory_pool = True
    db = Database(tmp_path / "h.sqlite")
    await db.connect()
    try:
        cur = "qq:group:80001234"
        other = "qq:group:90001122"
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name, enabled, last_msg_at) VALUES (?,?,?,?,1,?)",
            (cur, "qq", "group", "当前测试群", 30),
        )
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name, enabled, last_msg_at) VALUES (?,?,?,?,1,?)",
            (other, "qq", "group", "别的群", 20),
        )
        now = int(time.time() * 1000)
        rows = [
            ("ob_cur_1", cur, "当前窗口更早一条", now - 3000),
            ("ob_cur_98", cur, "当前窗口第九十八条", now - 1000),
            ("ob_other_98", other, "别的窗口第九十八条", now - 1000),
        ]
        for mid, sid, text, ts in rows:
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at) "
                "VALUES (?,?,?,?,0,0,?,'{}',1,?)",
                (mid, sid, "p_guest", "群友", text, ts),
            )
        env = SimpleNamespace(
            config=cm, vault=None, indexer=SimpleNamespace(db=db), self_notes=None, artifacts=None,
            persons=None, persona_store=None, self_timeline=None, self_model=None, proposal_store=None,
            compaction=None, get_onebot=None, firewall=None, router=None, intentions=None,
            on_memory_mutated=None,
            _notify_memory_mutated=None, _v2_memory_enabled=lambda: False,
            _private_self_policy=lambda: "blocked", _known_person_names=None, _bot_self_name=lambda: "bot",
            _private_self_write_check=None, _write_knowledge_memory=None,
            _memory_visible_here=None, _legacy_visible_here=None, _try_write_knowledge_memory=None,
        )
        handlers = build_history_handlers(env)
        read = handlers["handle_chat_history_read"]
        ctx = _ctx(stream_id=cur, msg_index_map={98: "ob_cur_98"})
        for raw in ("#98", "98"):
            res = await read({"msg_id": raw}, ctx)
            assert res["ok"] is True and res["mode"] == "single_message"
            assert res["msg_id"] == "ob_cur_98"
            assert "当前窗口第九十八条" in res["content"]
        # Cross-window: current window's #98 mapping must never be applied to another stream.
        res_other = await read({"stream_hint": "别的群", "msg_id": "#98"}, ctx)
        assert res_other["ok"] is False
        assert "ob_cur_98" not in json.dumps(res_other, ensure_ascii=False)
        # before_msg_id also resolves #98 in the current stream.
        res_before = await read({"before_msg_id": "#98"}, ctx)
        assert res_before["ok"] is True and res_before["mode"] == "window"
        assert [m["msg_id"] for m in res_before["messages"]] == ["ob_cur_1"]
        # around_msg_id uses the same current-window resolution.
        res_around = await read({"around_msg_id": "#98"}, ctx)
        assert res_around["ok"] is True and res_around["mode"] == "around"
        assert "ob_cur_98" in [m["msg_id"] for m in res_around["messages"]]
    finally:
        await db.close()


async def test_tool_registry_timeout_returns_error_without_hanging():
    reg = ToolRegistry()

    async def slow_handler(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        await asyncio.sleep(2.0)
        return {"ok": True}

    reg.register(
        ToolSpec(
            name="slow_tool", description="测试超时", parameters={"type": "object", "properties": {}},
            handler=slow_handler, category="core", read_only=True, timeout_sec=0.1,
        )
    )
    ctx = _ctx()
    t0 = time.monotonic()
    res = await reg.execute("slow_tool", {}, ctx)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, "timeout must not wait for the full 2s handler"
    assert res["ok"] is False
    assert "超时" in res["error"]
    assert any(t.get("tool") == "slow_tool" and t.get("error") == "timeout" for t in ctx.trace_calls)


async def test_malformed_tool_args_json_returns_explicit_error_and_allows_retry(tmp_path: Path):
    class _FakeTools:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute(self, name: str, args: dict[str, Any], ctx: ToolContext, **_kw: Any) -> dict[str, Any]:
            self.calls.append(name)
            return {"ok": True}

        def is_read_only(self, name: str) -> bool:
            return True

    tools = _FakeTools()
    ctx = _ctx()
    seen: set[str] = set()
    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)
    bad = LLMToolCall(
        id="tc_bad", name="memory_search", arguments={}, raw_arguments="{bad",
        args_parse_error="JSONDecodeError: Expecting property name",
    )
    msgs, _schemas, _allowed = await execute_tool_calls(
        [bad], tools=tools, ctx=ctx, config=cm, router=router, tool_schemas=[],
        allowed_tool_names={"memory_search"}, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert tools.calls == []
    assert seen == set(), "malformed call must not be locked into seen_tool_sigs"
    body = json.dumps(msgs, ensure_ascii=False)
    assert "不是合法 JSON 对象" in body and "修正 arguments" in body
    assert any(t.get("tool") == "memory_search" and "args_parse_error" in str(t.get("error")) for t in ctx.trace_calls)

    good = LLMToolCall(
        id="tc_good", name="memory_search", arguments={"query": "显卡"},
        raw_arguments='{"query":"显卡"}',
    )
    msgs2, _s2, _a2 = await execute_tool_calls(
        [good], tools=tools, ctx=ctx, config=cm, router=router, tool_schemas=[],
        allowed_tool_names={"memory_search"}, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert tools.calls == ["memory_search"]
    assert any(t.get("tool") == "memory_search" for t in ctx.trace_calls)


def test_tool_discover_chinese_short_labels_and_matching():
    reg = ToolRegistry()

    async def _noop(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    def _add(name: str, description: str, short_label: str) -> None:
        reg.register(
            ToolSpec(
                name=name, description=description, parameters={"type": "object", "properties": {}},
                handler=_noop, category="qq", deferred=True, read_only=True, public_safe=False,
                short_label=short_label,
            )
        )

    _add("qq_inspect_avatar", "查看头像", "看QQ头像")
    _add("qq_read_profile", "查资料", "查QQ资料")
    _add("qq_group_info", "只读查询群概览/群主/管理/成员/禁言/荣誉/精华/群文件。", "查群管理/成员/文件")
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    disc = next(s for s in schemas if s["function"]["name"] == "tool_discover")
    desc = disc["function"]["description"]
    assert "qq_inspect_avatar(看QQ头像)" in desc
    assert "qq_read_profile(查QQ资料)" in desc
    assert "qq_group_info(查群管理/成员/文件)" in desc
    matched, info = reg.discover_tools(ctx, query="头像")
    assert matched == ["qq_inspect_avatar"] and info["ok"] is True
    matched2, _ = reg.discover_tools(ctx, query="群管理")
    assert matched2 == ["qq_group_info"]
    matched3, _ = reg.discover_tools(ctx, query="头像，群管理")
    assert set(matched3) == {"qq_inspect_avatar", "qq_group_info"}


def _test_tool_spec(name: str, handler, **overrides: Any) -> ToolSpec:
    base: dict[str, Any] = dict(
        name=name,
        description=f"{name} test tool",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        category="test",
        deferred=True,
        read_only=True,
    )
    base.update(overrides)
    return ToolSpec(**base)


def _registry_with_helper(target: ToolSpec, *, helper_public_safe: bool = False) -> ToolRegistry:
    reg = ToolRegistry()

    async def _helper(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg.register(_test_tool_spec("helper_tool", _helper, public_safe=helper_public_safe))
    reg.register(target)
    return reg


async def test_execute_tool_calls_auto_unlocks_deferred_tool_and_traces(tmp_path: Path):
    calls: list[dict[str, Any]] = []

    async def _hidden(args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "value": 7}

    async def _core(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _core, deferred=False))
    reg.register(_test_tool_spec("hidden_tool", _hidden, timeout_sec=5))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    allowed = extract_fn_names(schemas)
    assert "hidden_tool" not in allowed and "tool_discover" in allowed
    unlocked: set[str] = set()
    seen: set[str] = set()
    tc = LLMToolCall(id="tc_auto", name="hidden_tool", arguments={"q": "x"}, raw_arguments='{"q": "x"}')
    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)
    messages, new_schemas, new_allowed = await execute_tool_calls(
        [tc], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=unlocked, seen_tool_sigs=seen,
    )
    assert calls == [{"q": "x"}]
    assert unlocked == {"hidden_tool"} and "hidden_tool" in new_allowed
    assert [s["function"]["name"] for s in new_schemas][-1] == "hidden_tool"
    assert any(
        t.get("tool") == "tool_discover" and t.get("args") == {"names": ["hidden_tool"], "auto": True}
        and t.get("ok") is True
        for t in ctx.trace_calls
    )
    assert any(t.get("tool") == "hidden_tool" and t.get("ok") is True for t in ctx.trace_calls)
    assert len(seen) == 1 and "value" in messages[0]["content"]


async def _assert_not_allowed_traced(
    reg: ToolRegistry, ctx: ToolContext, cm: ConfigManager, router: Any, name: str,
    *, schemas: list[dict[str, Any]] | None = None, allowed: set[str] | None = None,
) -> None:
    if schemas is None:
        schemas = reg.openai_tools_for(ctx)
    if allowed is None:
        allowed = extract_fn_names(schemas)
    unlocked: set[str] = set()
    seen: set[str] = set()
    tc = LLMToolCall(id="tc_denied", name=name, arguments={"x": 1}, raw_arguments='{"x": 1}')
    await execute_tool_calls(
        [tc], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=unlocked, seen_tool_sigs=seen,
    )
    assert name not in unlocked
    assert {"tool": name, "args": {"x": 1}, "ok": False, "error": "not_allowed"} in ctx.trace_calls


async def test_execute_tool_calls_rejects_and_traces_permission_and_filter_boundaries(tmp_path: Path):
    async def _never(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        raise AssertionError("denied deferred tool must not execute")

    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)

    group_ctx = _ctx()
    reg_owner = _registry_with_helper(_test_tool_spec("owner_tool", _never, owner_private_only=True))
    await _assert_not_allowed_traced(reg_owner, group_ctx, cm, router, "owner_tool")

    public_ctx = _ctx(
        stream_id="bilibili:comment:1:2:3", platform="bilibili", chat_type="public_thread",
        trust_tier="public_square", is_owner=False,
    )
    reg_public = _registry_with_helper(
        _test_tool_spec("non_public_tool", _never, public_safe=False), helper_public_safe=True,
    )
    await _assert_not_allowed_traced(reg_public, public_ctx, cm, router, "non_public_tool")

    reg_disabled = _registry_with_helper(
        _test_tool_spec("disabled_tool", _never, is_enabled=lambda: False)
    )
    await _assert_not_allowed_traced(reg_disabled, group_ctx, cm, router, "disabled_tool")

    reg_filtered = _registry_with_helper(
        _test_tool_spec("filtered_tool", _never, context_filter=lambda _ctx: False)
    )
    await _assert_not_allowed_traced(reg_filtered, group_ctx, cm, router, "filtered_tool")

    reg_no_discover = _registry_with_helper(_test_tool_spec("folded_tool", _never))
    await _assert_not_allowed_traced(
        reg_no_discover, group_ctx, cm, router, "folded_tool", schemas=[], allowed={"helper_tool"},
    )


async def test_execute_tool_calls_native_search_exclusions_cannot_be_auto_unlocked(tmp_path: Path):
    async def _never(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        raise AssertionError("native-excluded tool must not execute")

    cm = ConfigManager(tmp_path)
    cm.app.plugins.surf.enabled = True
    cm.app.plugins.surf.use_deepseek_native_search = True
    provider = SimpleNamespace(base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    router = SimpleNamespace(
        resolve_provider=lambda role: provider if role == "planner" else None,
        supports_multimodal_tool_output=lambda _role: None,
    )
    ctx = _ctx(stream_id="web:main", platform="web", chat_type="web", trust_tier="owner_private")
    reg = _registry_with_helper(_test_tool_spec("image_search", _never))
    schemas = resolve_tool_schemas(reg, ctx, config=cm, router=router, unlocked_tools=set())
    names = extract_fn_names(schemas)
    assert "image_search" not in names and "tool_discover" in names
    await _assert_not_allowed_traced(
        reg, ctx, cm, router, "image_search", schemas=schemas, allowed=names,
    )
    matched, info = reg.discover_tools(ctx, names=["image_search"], exclude_names={"image_search"})
    assert matched == [] and info["ok"] is False and "image_search" not in info["available_deferred"]


def test_deepseek_native_excluded_names_helper(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    normal = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)
    assert _deepseek_native_excluded_names(cm, normal) == set()
    cm.app.plugins.surf.enabled = True
    cm.app.plugins.surf.use_deepseek_native_search = True
    provider = SimpleNamespace(base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    native = SimpleNamespace(resolve_provider=lambda _role: provider)
    assert _deepseek_native_excluded_names(cm, native) == {
        "web_search", "web_read", "image_search", "deepseek_web_search",
        "deepseek_read_url", "safety_check", "title",
    }


async def test_bad_json_deferred_tool_does_not_auto_unlock_or_lock_seen(tmp_path: Path):
    calls: list[dict[str, Any]] = []

    async def _hidden(args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True}

    async def _core(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _core, deferred=False))
    reg.register(_test_tool_spec("hidden_tool", _hidden))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    allowed = extract_fn_names(schemas)
    unlocked: set[str] = set()
    seen: set[str] = set()
    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)
    bad = LLMToolCall(
        id="tc_bad_auto", name="hidden_tool", arguments={}, raw_arguments="{bad",
        args_parse_error="JSONDecodeError: Expecting property name",
    )
    await execute_tool_calls(
        [bad], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=unlocked, seen_tool_sigs=seen,
    )
    assert calls == [] and unlocked == set() and seen == set()
    assert not any(t.get("tool") == "tool_discover" for t in ctx.trace_calls)
    assert any(t.get("tool") == "hidden_tool" and "args_parse_error" in str(t.get("error")) for t in ctx.trace_calls)

    good = LLMToolCall(
        id="tc_good_auto", name="hidden_tool", arguments={"q": 1}, raw_arguments='{"q": 1}',
    )
    await execute_tool_calls(
        [good], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=unlocked, seen_tool_sigs=seen,
    )
    assert calls == [{"q": 1}] and unlocked == {"hidden_tool"} and len(seen) == 1


def _invoke_call(call_id: str, target: str, arguments: Any = None) -> LLMToolCall:
    outer: dict[str, Any] = {"name": target}
    if arguments is not None:
        outer["arguments"] = arguments
    return LLMToolCall(id=call_id, name="tool_invoke", arguments=outer)


async def test_tool_discover_returns_parameters_and_never_mutates_schemas(tmp_path: Path):
    async def _noop(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _noop, deferred=False))
    hidden_params = {
        "type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"],
    }
    reg.register(_test_tool_spec("hidden_tool", _noop, parameters=hidden_params))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    allowed = extract_fn_names(schemas)
    assert {"tool_discover", "tool_invoke"} <= allowed
    invoke = next(s for s in schemas if s["function"]["name"] == "tool_invoke")
    assert invoke["function"]["description"] == "按名称调用低频工具（配合 tool_discover 查看参数后使用，保持对话缓存稳定）。"
    assert invoke["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "要调用的目标工具名"},
            "arguments": {"type": "object", "description": "传给目标工具的参数对象"},
        },
        "required": ["name"],
    }
    matched, guide = reg.discover_tools(ctx, names=["hidden_tool"])
    assert matched == ["hidden_tool"] and guide["ok"] is True
    assert guide["tools"][0]["parameters"] == hidden_params
    assert "tool_invoke" in guide["hint"]
    before = json.loads(json.dumps(schemas, ensure_ascii=False))
    unlocked: set[str] = set()
    _msgs, after_schemas, after_allowed = await execute_tool_calls(
        [LLMToolCall(id="disc", name="tool_discover", arguments={"names": ["hidden_tool"]})],
        tools=reg, ctx=ctx, config=ConfigManager(tmp_path),
        router=SimpleNamespace(supports_multimodal_tool_output=lambda _role: None),
        tool_schemas=schemas, allowed_tool_names=allowed,
        unlocked_tools=unlocked, seen_tool_sigs=set(),
    )
    assert after_schemas == before and after_allowed == allowed
    assert unlocked == {"hidden_tool"} and "hidden_tool" not in after_allowed


async def test_tool_invoke_runs_same_turn_and_cross_turn_without_schema_drift(tmp_path: Path):
    calls: list[dict[str, Any]] = []

    async def _lookup(args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "value": args.get("q")}

    async def _see(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True, "items": [1], "_attach_images": ["data:image/png;base64,AAAA"]}

    async def _core(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _core, deferred=False))
    reg.register(_test_tool_spec("lookup_tool", _lookup))
    reg.register(_test_tool_spec("see_tool", _see))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    allowed = extract_fn_names(schemas)
    before = json.loads(json.dumps(schemas, ensure_ascii=False))
    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: True)
    unlocked: set[str] = set()
    seen: set[str] = set()
    msgs, after_schemas, after_allowed = await execute_tool_calls(
        [
            LLMToolCall(id="disc", name="tool_discover", arguments={"names": ["lookup_tool"]}),
            _invoke_call("inv_str", "lookup_tool", json.dumps({"q": "hello"})),
        ],
        tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=unlocked, seen_tool_sigs=seen,
    )
    assert calls == [{"q": "hello"}]
    assert after_schemas == before and after_allowed == allowed
    assert unlocked == {"lookup_tool"}
    first_msg = next(m for m in msgs if m["tool_call_id"] == "inv_str")
    assert "name=lookup_tool" in first_msg["content"] and "hello" in first_msg["content"]

    ctx2 = _ctx()
    schemas2 = reg.openai_tools_for(ctx2)
    before2 = json.loads(json.dumps(schemas2, ensure_ascii=False))
    msgs2, after_schemas2, after_allowed2 = await execute_tool_calls(
        [_invoke_call("inv_cross", "lookup_tool", {"q": "cross"}), _invoke_call("inv_see", "see_tool", {})],
        tools=reg, ctx=ctx2, config=cm, router=router, tool_schemas=schemas2,
        allowed_tool_names=extract_fn_names(schemas2), unlocked_tools=set(), seen_tool_sigs=set(),
    )
    assert calls[-1] == {"q": "cross"}
    assert after_schemas2 == before2 and after_allowed2 == extract_fn_names(schemas2)
    cross_msg = next(m for m in msgs2 if m["tool_call_id"] == "inv_cross")
    assert "cross" in cross_msg["content"] and "name=lookup_tool" in cross_msg["content"]
    see_msg = next(m for m in msgs2 if m["tool_call_id"] == "inv_see")
    assert isinstance(see_msg["content"], list)
    assert "name=see_tool" in see_msg["content"][0]["text"]
    assert see_msg["content"][1]["image_url"]["url"] == "data:image/png;base64,AAAA"


async def test_tool_invoke_batches_read_only_calls_and_dedupes_seen_signatures(tmp_path: Path):
    active = 0
    max_active = 0
    calls: list[dict[str, Any]] = []

    async def _slow(args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        calls.append(dict(args))
        try:
            await asyncio.sleep(0.05)
        finally:
            active -= 1
        return {"ok": True, "q": args.get("q")}

    async def _core(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _core, deferred=False))
    reg.register(_test_tool_spec("slow_tool", _slow, read_only=True))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    before = json.loads(json.dumps(schemas, ensure_ascii=False))
    seen: set[str] = set()
    msgs, after_schemas, _allowed = await execute_tool_calls(
        [
            _invoke_call("inv_a", "slow_tool", {"q": 1}),
            _invoke_call("inv_b", "slow_tool", {"q": 2}),
            _invoke_call("inv_dup", "slow_tool", {"q": 1}),
        ],
        tools=reg, ctx=ctx, config=ConfigManager(tmp_path),
        router=SimpleNamespace(supports_multimodal_tool_output=lambda _role: None),
        tool_schemas=schemas, allowed_tool_names=extract_fn_names(schemas),
        unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert sorted(c["q"] for c in calls) == [1, 2]
    assert max_active == 2
    assert after_schemas == before
    dup_msg = next(m for m in msgs if m["tool_call_id"] == "inv_dup")
    assert "刚以完全相同" in dup_msg["content"]


async def test_tool_invoke_enforces_permissions_exclusions_and_traces_denials(tmp_path: Path):
    async def _never(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        raise AssertionError("denied tool_invoke target must not execute")

    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)

    async def _deny(reg: ToolRegistry, ctx: ToolContext, target: str, *, config: ConfigManager = cm, rtr: Any = router):
        schemas = resolve_tool_schemas(reg, ctx, config=config, router=rtr, unlocked_tools=set())
        allowed = extract_fn_names(schemas)
        before = json.loads(json.dumps(schemas, ensure_ascii=False))
        msgs, after_schemas, _ = await execute_tool_calls(
            [_invoke_call("inv_denied", target, {"x": 1})],
            tools=reg, ctx=ctx, config=config, router=rtr, tool_schemas=schemas,
            allowed_tool_names=allowed, unlocked_tools=set(), seen_tool_sigs=set(),
        )
        assert after_schemas == before
        assert {"tool": target, "args": {"x": 1}, "ok": False, "error": "not_allowed"} in ctx.trace_calls
        assert "不可用" in msgs[0]["content"]

    await _deny(_registry_with_helper(_test_tool_spec("owner_tool", _never, owner_private_only=True)), _ctx(), "owner_tool")
    public_ctx = _ctx(
        stream_id="bilibili:comment:1:2:3", platform="bilibili", chat_type="public_thread",
        trust_tier="public_square", is_owner=False,
    )
    await _deny(_registry_with_helper(
        _test_tool_spec("non_public_tool", _never, public_safe=False), helper_public_safe=True,
    ), public_ctx, "non_public_tool")
    await _deny(_registry_with_helper(
        _test_tool_spec("filtered_tool", _never, context_filter=lambda _ctx: False),
    ), _ctx(), "filtered_tool")

    cm.app.plugins.surf.enabled = True
    cm.app.plugins.surf.use_deepseek_native_search = True
    provider = SimpleNamespace(base_url="https://api.deepseek.com/v1", model="deepseek-chat")
    native_router = SimpleNamespace(
        resolve_provider=lambda role: provider if role == "planner" else None,
        supports_multimodal_tool_output=lambda _role: None,
    )
    native_ctx = _ctx(stream_id="web:main", platform="web", chat_type="web", trust_tier="owner_private")
    await _deny(_registry_with_helper(_test_tool_spec("image_search", _never)), native_ctx, "image_search", rtr=native_router)

    # Recursive meta-tools and an empty target are rejected and traced.
    reg = _registry_with_helper(_test_tool_spec("lookup_tool", _never))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    for call, traced in (
        (_invoke_call("inv_rec_1", "tool_discover", {}), "tool_discover"),
        (_invoke_call("inv_rec_2", "tool_invoke", {}), "tool_invoke"),
        (LLMToolCall(id="inv_empty", name="tool_invoke", arguments={"name": "  "}), "tool_invoke"),
    ):
        ctx.trace_calls.clear()
        msgs, after_schemas, _ = await execute_tool_calls(
            [call], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
            allowed_tool_names=extract_fn_names(schemas), unlocked_tools=set(), seen_tool_sigs=set(),
        )
        assert after_schemas == schemas
        assert any(t.get("tool") == traced and t.get("ok") is False and t.get("error") == "not_allowed" for t in ctx.trace_calls)
        assert "不可" in msgs[0]["content"] or "必须" in msgs[0]["content"]


async def test_tool_invoke_malformed_arguments_do_not_lock_seen_and_allow_retry(tmp_path: Path):
    calls: list[dict[str, Any]] = []

    async def _lookup(args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        calls.append(dict(args))
        return {"ok": True, "value": args.get("q")}

    async def _core(_args: dict[str, Any], _ctx: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(_test_tool_spec("core_tool", _core, deferred=False))
    reg.register(_test_tool_spec("lookup_tool", _lookup))
    ctx = _ctx()
    schemas = reg.openai_tools_for(ctx)
    allowed = extract_fn_names(schemas)
    cm = ConfigManager(tmp_path)
    router = SimpleNamespace(supports_multimodal_tool_output=lambda _role: None)
    seen: set[str] = set()
    bad = _invoke_call("inv_bad", "lookup_tool", "{bad")
    msgs, after_schemas, _ = await execute_tool_calls(
        [bad], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert calls == [] and seen == set() and after_schemas == schemas
    assert "可重试" in msgs[0]["content"] or "请修正" in msgs[0]["content"]
    bad_outer = LLMToolCall(
        id="inv_bad_outer", name="tool_invoke", arguments={"name": "lookup_tool", "arguments": {"q": 1}},
        raw_arguments="{bad", args_parse_error="JSONDecodeError: Expecting property name",
    )
    await execute_tool_calls(
        [bad_outer], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert calls == [] and seen == set()
    good = _invoke_call("inv_good", "lookup_tool", {"q": 1})
    await execute_tool_calls(
        [good], tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert calls == [{"q": 1}] and len(seen) == 1
    await execute_tool_calls(
        [_invoke_call("inv_again", "lookup_tool", {"q": 1})],
        tools=reg, ctx=ctx, config=cm, router=router, tool_schemas=schemas,
        allowed_tool_names=allowed, unlocked_tools=set(), seen_tool_sigs=seen,
    )
    assert calls == [{"q": 1}] and len(seen) == 1
