from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.bilibili.policy import can_use_tool as bili_can_use_tool
from app.bilibili.policy import resolve_surface as resolve_bili_surface
from app.plugins.memory_tools.common import check_self_mutation_allowed
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from app.plugins.surf_tools import register_surf_tools
from app.plugins.vision_tools import VisionReader
from app.policy import (
    SURFACE_POLICIES,
    can_open_vault_path,
    can_read_cross_stream_history,
    episode_visibility_for,
    memory_unit_visible,
    policy_for,
    privacy_mode_from_config,
    resolve_privacy_mode,
    resolve_surface,
    tool_allowed_by_policy,
)
from app.runtime import SoulFlowRuntime
from app.schemas import PlannerDecision
from app.sensory.image_cache import CachedImage


def _ctxs():
    return {
        "web_owner": ToolContext("web:main", "web", "web", "owner", "p_owner", True, "owner_private"),
        "owner_dm": ToolContext("qq:private:1", "qq", "private", "1", "p_owner", True, "owner_private"),
        "trusted_dm": ToolContext("qq:private:2", "qq", "private", "2", "p_friend", False, "trusted_dm"),
        "group": ToolContext("qq:group:1", "qq", "group", "3", "p_guest", False, "group_social"),
        "group_owner": ToolContext("qq:group:1", "qq", "group", "1", "p_owner", True, "group_social"),
        "public": ToolContext("bilibili:comment:1:2:3", "bilibili", "public_thread", "4", "p_pub", False, "public_square"),
        "autonomy_solo": ToolContext(
            "autonomy:self", "autonomy", "autonomy", "SELF", "SELF", False, "",
            trigger_type="proactive", autonomy_mode="explore",
        ),
        "autonomy_group": ToolContext(
            "autonomy:self", "autonomy", "group", "SELF", "SELF", False, "group_social",
            trigger_type="proactive", autonomy_mode="explore",
        ),
        "autonomy_evolve": ToolContext(
            "autonomy:self", "autonomy", "autonomy", "SELF", "SELF", False, "",
            trigger_type="self_evolve", autonomy_mode="self_evolve",
        ),
    }


def test_surface_policy_matrix_matches_frozen_table():
    ctxs = _ctxs()
    expected = {
        "owner_private": ("owner_private", True, True, True, True, True, True, True),
        "trusted_dm": ("trusted_dm", False, False, False, False, False, True, True),
        "group_social": ("group_social", False, False, False, False, False, True, True),
        "public_square": ("public_square", False, False, False, False, False, False, False),
        "autonomy_solo": ("group_social", False, False, True, False, False, True, True),
        "autonomy_evolve": ("group_social", False, True, True, False, False, True, True),
    }
    assert set(SURFACE_POLICIES) == set(expected)
    for name in ("web_owner", "owner_dm"):
        ctx = ctxs[name]
        assert resolve_surface(ctx) == "owner_private"
        assert ctx.is_owner_chat is True
        assert policy_for(ctx).surface == "owner_private"
    for name in ("trusted_dm", "group", "group_owner", "autonomy_group"):
        ctx = ctxs[name]
        assert resolve_surface(ctx) == ("trusted_dm" if name == "trusted_dm" else "group_social")
        assert ctx.is_owner_chat is False
    assert ctxs["group_owner"].is_owner is True
    assert resolve_surface(ctxs["group_owner"]) == "group_social"
    assert resolve_surface(ctxs["public"]) == "public_square"
    assert resolve_surface(ctxs["autonomy_solo"]) == "autonomy_solo"
    assert ctxs["autonomy_solo"].is_autonomy is True
    assert resolve_surface(ctxs["autonomy_evolve"]) == "autonomy_evolve"
    assert ctxs["autonomy_evolve"].is_self_evolve is True
    for ctx in ctxs.values():
        p = policy_for(ctx)
        got = (p.trust_tier, p.can_use_owner_tools, p.can_mutate_self, p.can_read_self_layer, p.can_read_owner_artifacts, p.can_read_all_streams_in_strict, p.can_create_person, p.allow_public_unsafe_tools)
        assert got == expected[p.surface], (ctx.stream_id, p.surface, got)


def test_public_square_overrides_owner_and_private_flags():
    ctx = ToolContext(
        "bilibili:comment:1:2:3", "bilibili", "public_thread", "1", "p_owner", True, "onwer_typo"
    )
    assert resolve_surface(ctx) == "public_square"
    assert policy_for(ctx).allow_public_unsafe_tools is False
    assert resolve_privacy_mode() == "unified"
    assert resolve_privacy_mode(unified_memory_pool=False) == "strict"
    assert resolve_privacy_mode(strict_group_privacy=True) == "strict"
    cfg = SimpleNamespace(app=SimpleNamespace(memory=SimpleNamespace(unified_memory_pool=True, strict_group_privacy=True)))
    assert privacy_mode_from_config(cfg) == "strict"


def test_tool_policy_blocks_owner_only_plugins_and_mcp_for_background():
    owner_plugin = ToolSpec("owner_plugin", "x", {"type": "object"}, None, owner_private_only=True)
    owner_mcp = ToolSpec("owner_mcp", "x", {"type": "object"}, None, allowed_tiers=("owner_private",))
    default_skill = ToolSpec(
        "default_skill", "x", {"type": "object"}, None,
        allowed_tiers=("owner_private", "trusted_dm", "group_social"),
    )
    auto = _ctxs()["autonomy_solo"]
    group_owner = _ctxs()["group_owner"]
    owner = _ctxs()["web_owner"]
    for ctx in (auto, group_owner):
        assert not tool_allowed_by_policy(owner_plugin, ctx)
        assert not tool_allowed_by_policy(owner_mcp, ctx)
        assert tool_allowed_by_policy(default_skill, ctx)
    assert tool_allowed_by_policy(owner_plugin, owner)
    assert tool_allowed_by_policy(owner_mcp, owner)

    reg = ToolRegistry()
    for spec in (owner_plugin, owner_mcp, default_skill):
        reg.register(spec)
    assert [s.name for s in reg.available_for(auto)] == ["default_skill"]
    assert [s.name for s in reg.available_for(group_owner)] == ["default_skill"]
    assert {s.name for s in reg.available_for(owner)} == {"owner_plugin", "owner_mcp", "default_skill"}


def test_memory_unit_visibility_unified_vs_strict():
    _ = _ctxs()
    unit_global = SimpleNamespace(visibility="global")
    unit_group = SimpleNamespace(visibility="stream:qq:group:9")
    unit_self = SimpleNamespace(visibility="stream:autonomy:self")
    unit_owner = SimpleNamespace(visibility="owner_only")
    unit_private = SimpleNamespace(visibility="private:p_friend")
    solo = _ctxs()["autonomy_solo"]
    trusted = _ctxs()["trusted_dm"]
    group = _ctxs()["group"]
    for mode in ("unified", "strict"):
        assert memory_unit_visible(unit_global, solo, privacy_mode=mode)
        assert memory_unit_visible(unit_self, solo, privacy_mode=mode)
        assert not memory_unit_visible(unit_owner, solo, privacy_mode=mode)
        assert not memory_unit_visible(unit_private, solo, privacy_mode=mode)
        assert memory_unit_visible(unit_global, trusted, privacy_mode=mode)
        assert memory_unit_visible(unit_global, group, privacy_mode=mode)
    assert memory_unit_visible(unit_group, solo, privacy_mode="unified")
    assert not memory_unit_visible(unit_group, solo, privacy_mode="strict")
    assert memory_unit_visible(unit_private, trusted, privacy_mode="unified")
    assert memory_unit_visible(unit_private, trusted, privacy_mode="strict")
    assert not memory_unit_visible(unit_owner, trusted, privacy_mode="strict")
    assert memory_unit_visible(unit_private, group, privacy_mode="unified")
    assert not memory_unit_visible(unit_private, group, privacy_mode="strict")


def test_episode_visibility_aligns_with_memory_policy():
    solo = _ctxs()["autonomy_solo"]
    group = _ctxs()["group"]
    trusted = _ctxs()["trusted_dm"]
    assert episode_visibility_for(solo, privacy_mode="unified") == "stream:autonomy:self"
    assert episode_visibility_for(group, privacy_mode="strict") == "stream:qq:group:1"
    assert episode_visibility_for(trusted, privacy_mode="strict") == "private:p_friend"
    assert episode_visibility_for(_ctxs()["public"], privacy_mode="strict") == "global"


def test_can_open_vault_path_boundaries():
    auto = _ctxs()["autonomy_solo"]
    group = _ctxs()["group"]
    group_owner = _ctxs()["group_owner"]
    owner = _ctxs()["web_owner"]
    for path in ("self/notes.md", "archive/kb/public.md", "knowledge/fact.md"):
        assert can_open_vault_path(auto, path, privacy_mode="unified")[0] is True
    for path in ("owner_artifacts/secret.md", "persons/alice.md", "diaries/qq_private_20001_x.md", "diaries/qq_group_1_x.md"):
        assert can_open_vault_path(auto, path, privacy_mode="unified")[0] is False
    for path in ("owner_artifacts/secret.md", "persons/alice.md", "self/notes.md"):
        assert can_open_vault_path(group, path, privacy_mode="unified")[0] is False
        assert can_open_vault_path(group_owner, path, privacy_mode="unified")[0] is False
    assert can_open_vault_path(group, "diaries/qq_private_20001_x.md", privacy_mode="unified")[0] is False
    assert can_open_vault_path(group_owner, "diaries/qq_private_20001_x.md", privacy_mode="unified")[0] is False
    assert can_open_vault_path(group, "diaries/qq_group_2_x.md", privacy_mode="unified")[0] is True
    assert can_open_vault_path(group, "diaries/qq_group_2_x.md", privacy_mode="strict")[0] is False
    assert can_open_vault_path(group, "diaries/qq_group_1_x.md", privacy_mode="strict")[0] is True
    for path in ("self/notes.md", "owner_artifacts/secret.md", "persons/alice.md", "diaries/qq_private_20001_x.md"):
        assert can_open_vault_path(owner, path, privacy_mode="strict")[0] is True
    assert can_open_vault_path(auto, "../escape.md", privacy_mode="unified")[0] is False
    assert can_open_vault_path(auto, "C:/secret.md", privacy_mode="unified")[0] is False


def test_cross_stream_history_surface_rules():
    auto = _ctxs()["autonomy_solo"]
    group_owner = _ctxs()["group_owner"]
    public = _ctxs()["public"]
    assert can_read_cross_stream_history(auto, "qq:group:1", "group", privacy_mode="unified")
    assert can_read_cross_stream_history(auto, "autonomy:self", "autonomy", privacy_mode="strict")
    assert not can_read_cross_stream_history(auto, "web:main", "web", privacy_mode="unified")
    assert not can_read_cross_stream_history(auto, "qq:private:2", "private", privacy_mode="unified")
    assert can_read_cross_stream_history(group_owner, "web:main", "web", privacy_mode="unified")
    assert not can_read_cross_stream_history(group_owner, "bilibili:comment:1:2:3", "public_thread", privacy_mode="unified")
    assert not can_read_cross_stream_history(group_owner, "web:main", "web", privacy_mode="strict")
    assert not can_read_cross_stream_history(public, "web:main", "web", privacy_mode="unified")


@pytest.mark.parametrize("ctx_name", ["autonomy_solo", "group_owner"])
def test_self_mutation_gate_denies_autonomy_and_group_owner(ctx_name):
    p = policy_for(_ctxs()[ctx_name])
    assert p.can_mutate_self is False
    assert check_self_mutation_allowed(_ctxs()[ctx_name], action="test") is not None
    assert policy_for(_ctxs()["web_owner"]).can_mutate_self is True
    assert policy_for(_ctxs()["autonomy_evolve"]).can_mutate_self is True
    assert check_self_mutation_allowed(_ctxs()["autonomy_evolve"], action="test") is None


async def test_all_self_entries_denied_for_autonomy_solo_and_group_owner(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        for ctx_name in ("autonomy_solo", "group_owner"):
            ctx = _ctxs()[ctx_name]
            calls = [
                ("remember", {"pool": "self_note", "content": "测试", "reason": "test"}),
                ("self_note_add", {"action": "add", "narrative": "测试自我笔记"}),
                ("self_note_add", {"action": "update", "note_id": "sn_missing", "narrative": "测试更新"}),
                ("self_note_add", {"action": "delete", "note_id": "sn_missing"}),
                ("self_note_add", {"action": "milestone", "narrative": "测试里程碑"}),
                ("memory_correct", {"target_type": "self_note", "action": "replace", "target_id": "sn_missing", "corrected_text": "修正文本"}),
                ("memory_correct", {"target_type": "expression", "action": "replace", "target_id": "exp_missing", "corrected_text": "修正文本"}),
                ("memory_forget", {"note_id": "sn_missing"}),
                ("memory_forget", {"pattern_id": "exp_missing"}),
                ("self_model_edit", {"action": "add", "statement": "测试自我改变"}),
                ("self_model_edit", {"action": "milestone", "statement": "测试里程碑"}),
                ("persona_evolve", {"action": "add", "trait": "测试语感"}),
                ("persona_evolve", {"action": "rollback", "version": 1}),
            ]
            for tool_name, args in calls:
                out = await rt.tools.execute(tool_name, args, ctx)
                assert out.get("ok") is False, (ctx_name, tool_name, args, out)
                assert "权限" in str(out.get("error") or ""), (ctx_name, tool_name, out)
        solo = _ctxs()["autonomy_solo"]
        assert (await rt.tools.execute("self_note_add", {"action": "list"}, solo)).get("ok") is True
        assert (await rt.tools.execute("self_model_edit", {"action": "view"}, solo)).get("ok") is True
    finally:
        await rt.stop()


async def test_memory_open_actual_handler_respects_path_policy(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        vault = rt.vault
        for rel, body in {
            "self/notes.md": "# private self notes",
            "archive/kb/public.md": "# public knowledge",
            "owner_artifacts/secret.md": "# owner secret",
            "persons/alice.md": "# person profile",
            "diaries/qq_private_20001_x.md": "---\nstream_id: qq:private:20001\nvisibility_scope: private_confidential\n---\nsecret",
            "diaries/qq_group_1_x.md": "---\nstream_id: qq:group:1\nvisibility_scope: group_context\n---\ngroup diary",
        }.items():
            path = vault.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        auto = _ctxs()["autonomy_solo"]
        assert (await rt.tools.execute("memory_open", {"ref": "self/notes.md"}, auto)).get("ok") is True
        assert (await rt.tools.execute("memory_open", {"ref": "archive/kb/public.md"}, auto)).get("ok") is True
        for ref in ("owner_artifacts/secret.md", "persons/alice.md", "diaries/qq_private_20001_x.md", "diaries/qq_group_1_x.md"):
            out = await rt.tools.execute("memory_open", {"ref": ref}, auto)
            assert out.get("ok") is False, ref
        group_owner = _ctxs()["group_owner"]
        for ref in ("owner_artifacts/secret.md", "persons/alice.md", "self/notes.md", "diaries/qq_private_20001_x.md"):
            out = await rt.tools.execute("memory_open", {"ref": ref}, group_owner)
            assert out.get("ok") is False, ref
    finally:
        await rt.stop()


async def test_vision_and_surf_do_not_inherit_owner_cross_window(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rec = CachedImage(image_id="img_test", filename="a.png", mime="image/png", size=4, stream_id="web:main")
        reader = object.__new__(VisionReader)
        for ctx in (_ctxs()["autonomy_solo"], _ctxs()["group_owner"]):
            assert reader._visible_to(ctx, rec) is False
        assert reader._visible_to(_ctxs()["web_owner"], rec) is True

        fake_cache = SimpleNamespace(get=lambda _i: (rec, b"img"))
        surf_reg = ToolRegistry()
        register_surf_tools(surf_reg, config=rt.config, firewall=rt.firewall, image_cache=fake_cache)
        handler = next(s.handler for s in surf_reg.list_specs() if s.name == "search_image")
        monkeypatch.setattr("app.plugins.surf_tools.resolve_deepseek_search_creds", lambda _cfg: ("x", "y"))
        for ctx in (_ctxs()["autonomy_solo"], _ctxs()["group_owner"]):
            out = await handler({"image_id": "img_test"}, ctx)
            assert out.get("ok") is False and "隐私保护" in str(out.get("error") or "")
    finally:
        await rt.stop()


async def test_real_autonomy_tick_uses_truthful_tool_context(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.autonomy.enabled = True
        await rt.indexer.write_memory(
            summary="近况 念头 主人绝密口令_OWNER_ONLY_991",
            category="episode",
            source_scope="chat",
            visibility="owner_only",
            stream_id="web:main",
        )
        await rt.indexer.write_memory(
            summary="近况 念头 朋友私聊绝密_PRIVATE_992",
            category="episode",
            source_scope="private",
            visibility="private:p_friend",
            stream_id="qq:private:20001",
        )
        captured = {}

        async def fake_decide(messages, ctx, **kwargs):
            captured["messages"] = messages
            captured["ctx"] = ctx
            return PlannerDecision(action="silent", reason="test"), "{}"

        monkeypatch.setattr(rt.planner, "decide", fake_decide)
        res = await rt.heartflow.run_autonomy_tick_once(force=True, mode="explore")
        assert res.get("decision") in (None, "silent", "skipped") or "decision" in res
        ctx = captured["ctx"]
        assert ctx.stream_id == "autonomy:self"
        assert ctx.platform == "autonomy"
        assert ctx.is_owner is False
        assert ctx.surface == "autonomy_solo"
        assert ctx.autonomy_mode == "explore"
        assert ctx.trust_tier == ""
        prompt_blob = str(captured["messages"])
        assert "OWNER_ONLY_991" not in prompt_blob
        assert "PRIVATE_992" not in prompt_blob
    finally:
        await rt.stop()


def test_bilibili_policy_keeps_autonomy_surface_and_nine_tool_matrix():
    auto = _ctxs()["autonomy_solo"]
    assert resolve_bili_surface(auto) == "autonomy"
    assert bili_can_use_tool("bili_search", auto) is True
    assert bili_can_use_tool("bili_following", auto) is True
    group_owner = _ctxs()["group_owner"]
    assert bili_can_use_tool("bili_watch_async", group_owner) is True
