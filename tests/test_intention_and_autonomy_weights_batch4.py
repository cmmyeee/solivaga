from __future__ import annotations

from pathlib import Path
import time
from types import SimpleNamespace

import httpx
import pytest

from app.brain.autonomy import INTENTION_KINDS, IntentionStore
from app.brain.autonomy_runner import choose_autonomy_mode
from app.config import AppConfig
from app.runtime import SoulFlowRuntime
from app.schemas import PlannerDecision
from app.server.api import create_app


ROOT = Path(__file__).resolve().parents[1]


def test_intention_kinds_aliases_and_invalid_value(tmp_path):
    assert INTENTION_KINDS == ("explore", "chat_followup", "reminder", "evolution_idea")
    store = IntentionStore(tmp_path)
    follow = store.add(content="跟进群聊", kind="followup")
    reflect = store.add(content="自我想法", kind="reflect")
    assert follow["kind"] == "chat_followup"
    assert reflect["kind"] == "evolution_idea"
    with pytest.raises(ValueError, match="非法小念头类型"):
        store.add(content="坏值", kind="not-a-kind")


async def test_intention_http_route_rejects_invalid_kind_with_400(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            bad = await client.post("/api/autonomy/intentions", json={"content": "x", "kind": "bogus"})
            assert bad.status_code == 400
            good = await client.post("/api/autonomy/intentions", json={"content": "x", "kind": "followup"})
            assert good.status_code == 200
            assert good.json()["item"]["kind"] == "chat_followup"
    finally:
        await rt.stop()


def test_choose_autonomy_mode_zero_weights_disable_modes():
    rng = __import__("random").Random(7)
    only_explore_disabled = SimpleNamespace(explore_prob=0.0, proactive_chat_prob=0.8)
    assert all(
        choose_autonomy_mode(only_explore_disabled, quiet_active=False, rng=rng) != "explore"
        for _ in range(100)
    )
    only_proactive_disabled = SimpleNamespace(explore_prob=0.9, proactive_chat_prob=0.0)
    assert all(
        choose_autonomy_mode(only_proactive_disabled, quiet_active=False, rng=rng) != "proactive"
        for _ in range(100)
    )
    quiet = SimpleNamespace(explore_prob=0.0, proactive_chat_prob=1.0)
    assert choose_autonomy_mode(quiet, quiet_active=True, rng=rng) == "incubate"
    both_zero = SimpleNamespace(explore_prob=0.0, proactive_chat_prob=0.0)
    assert all(choose_autonomy_mode(both_zero, quiet_active=False, rng=rng) == "incubate" for _ in range(20))


def test_autonomy_weight_config_clamps_to_unit_interval():
    cfg = AppConfig.model_validate({"autonomy": {"explore_prob": -2, "proactive_chat_prob": 3}})
    assert cfg.autonomy.explore_prob == 0.0
    assert cfg.autonomy.proactive_chat_prob == 1.0
    cfg2 = AppConfig.model_validate({"autonomy": {"explore_prob": "bad", "proactive_chat_prob": None}})
    assert cfg2.autonomy.explore_prob == 0.0
    assert cfg2.autonomy.proactive_chat_prob == 0.0


async def test_explore_clears_candidates_when_proactive_zero_unless_forced(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        await rt.streams.ensure_stream("qq:group:77", platform="qq", chat_type="group", chat_name="候选群")
        rt.config.app.autonomy.enabled = True
        rt.config.app.autonomy.allow_qq_proactive = True
        rt.config.app.autonomy.explore_prob = 1.0
        rt.config.app.autonomy.proactive_chat_prob = 0.0
        rt.config.app.guard.quiet_hours_enabled = False
        seen: list[list[dict]] = []
        original = rt.heartflow.prompt_builder.build_autonomy_messages

        def spy(*args, **kwargs):
            seen.append(list(kwargs.get("candidate_streams") or []))
            return original(*args, **kwargs)

        async def fake_decide(messages, ctx, **kwargs):
            return PlannerDecision(action="silent", reason="test"), "{}"

        monkeypatch.setattr(rt.heartflow.prompt_builder, "build_autonomy_messages", spy)
        monkeypatch.setattr(rt.heartflow.planner, "decide", fake_decide)

        await rt.heartflow.run_autonomy_tick_once(force=False, mode="explore")
        assert seen and seen[-1] == []
        forced = await rt.heartflow.run_autonomy_tick_once(force=True, mode="explore")
        assert forced.get("decision") != "skipped"
        assert any(str(c.get("stream_id")) == "qq:group:77" for c in seen[-1])
    finally:
        await rt.stop()


def test_web_cache_busting_versions_are_172():
    app_js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert "styles.css?v=81" in index
    assert "app.js?v=173" in index
    for page in (
        "brain",
        "channel_bilibili",
        "channels_hub",
        "chat",
        "debug",
        "ext_memes",
        "ext_network",
        "home",
        "mcp_hub",
        "memory",
        "persona",
        "plugins",
        "qq",
    ):
        assert f"{page}.js?v=173" in app_js, page
    # 共享无状态 UI 引擎：与页面同版本
    for rel in (
        "js/pages/brain.js",
        "js/pages/debug.js",
        "js/pages/channels_hub.js",
        "js/pages/home.js",
        "js/pages/plugins.js",
        "js/pages/prompts.js",
    ):
        text = (ROOT / "web" / rel).read_text(encoding="utf-8")
        for engine in ("ext_panel.js", "flow_viewer.js"):
            if f"../{engine}" in text:
                assert f"{engine}?v=173" in text, rel
    assert "prompts.js?v=173" in (ROOT / "web" / "js" / "pages" / "brain.js").read_text(encoding="utf-8")
    assert "prompts.js?v=173" in (ROOT / "web" / "js" / "pages" / "debug.js").read_text(encoding="utf-8")
    assert "flow_viewer.js?v=173" in (ROOT / "web" / "js" / "pages" / "prompts.js").read_text(encoding="utf-8")
    assert "flow_viewer.js?v=173" in (ROOT / "web" / "js" / "pages" / "home.js").read_text(encoding="utf-8")
    assert "ext_panel.js?v=173" in (ROOT / "web" / "js" / "pages" / "channels_hub.js").read_text(encoding="utf-8")
    # 有单例状态或核心底座的模块严禁加 ?v=（防止模块实例分裂）
    for base in ("state.js", "api.js", "md.js", "ui.js", "branding.js", "desktop.js", "onboarding.js"):
        assert f"{base}?v=" not in app_js, base


async def test_incubate_zero_token_skips_without_public_group_material(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        calls = {"n": 0}

        async def _should_not_run(*args, **kwargs):
            calls["n"] += 1
            return PlannerDecision(action="silent", reason="静一静"), "{}"

        monkeypatch.setattr(rt.heartflow.planner, "decide", _should_not_run)
        res = await rt.heartflow.run_autonomy_tick_once(mode="incubate")
        assert res["decision"] == "skipped"
        assert res["reason"] == "nothing_to_incubate"
        assert res.get("zero_token") is True
        assert res["mode"] == "incubate"
        assert calls["n"] == 0
    finally:
        await rt.stop()


async def test_incubate_digest_contains_only_enabled_public_group_messages(tmp_path):
    from app.runtime import SoulFlowRuntime

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        group = "qq:group:10002"
        private = "qq:private:10001"
        await rt.db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES (?,?,?,?)",
            (group, "qq", "group", "公开群"),
        )
        await rt.db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("m_group", group, "p_group", "乙", "群里聊到显卡价格", now - 30 * 60_000),
        )
        await rt.db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("m_private", private, "p_private", "甲", "私聊里的秘密原话", now - 30 * 60_000),
        )

        digest = await rt.heartflow._build_incubate_digest(now)
        assert "群聊到显卡价格" in digest or "群里聊到显卡价格" in digest
        assert "私聊里的秘密原话" not in digest
        assert "qq:private:" not in digest
    finally:
        await rt.stop()
