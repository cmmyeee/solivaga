from __future__ import annotations

import json

import pytest

from app.brain.heartflow import should_force_must_reply
from app.brain.planner import CognitivePlanner, planner_step_effort
from app.brain.planner_parser import (
    ParseEnvironment,
    parse_autonomy_json_output,
    parse_plain_chat_output,
)
from app.config import ConfigManager
from app.llm.gateway import LLMResponse
from app.plugins.registry import ToolContext, ToolRegistry


def _env(**overrides):
    base = dict(
        platform="qq",
        msg_index_map={1: "ob_a", 2: "ob_b"},
        person_refs={"甲": "p_a"},
        injected_memory_ids=frozenset({"mem_1"}),
        memory_index={1: "mem_1"},
    )
    base.update(overrides)
    return ParseEnvironment(**base)


def _ctx(**overrides):
    base = dict(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="u1",
        person_id="p1",
        trigger_type="at_mention",
    )
    base.update(overrides)
    return ToolContext(**base)


class _SeqRouter:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def is_ready(self, role: str) -> bool:
        return True

    def resolve_provider(self, role: str):
        return None

    async def complete(self, role, messages, **kwargs):
        self.calls.append([dict(m) for m in messages])
        return LLMResponse(content=self.payloads.pop(0))


def _cm(tmp_path, steps: int = 1) -> ConfigManager:
    cm = ConfigManager(tmp_path)
    cm.app.heartflow.max_planner_tool_steps = steps
    return cm


@pytest.mark.parametrize(
    "raw",
    [
        '{"reply": ["嗯"]}',
        '{"silent": true}',
        '{"action":"speak","speech_plan":{"bubbles":["旧版"]}}',
        '{"reply": ["嗯"], "replies": [{"reply": ["x"]}]}',
        '{"reply": ',
    ],
)
def test_normal_chat_plain_parser_rejects_json_and_malformed_structured_output(raw):
    res = parse_plain_chat_output(raw, _env())
    assert res.decision.action == "silent"
    assert res.decision.speech_plan is None
    assert res.retryable is True


def test_plain_parser_keeps_actual_plain_speech_and_utf8_json_like_text():
    res = parse_plain_chat_output("[to:#1] [@甲] 哈哈收到 [meme:m_abc123] [mem:1] [mood:松弛]", _env())
    assert res.decision.action == "speak"
    assert res.decision.speech_plan is not None
    assert res.decision.speech_plan.bubbles == ["哈哈收到"]
    assert res.decision.speech_plan.reply_to_msg_id == "ob_a"
    assert res.decision.speech_plan.mention_person_id == "p_a"
    assert res.decision.speech_plan.meme_id == "m_abc123"
    assert res.decision.used_memory_ids == ["mem_1"]
    assert res.decision.mood_delta is not None and res.decision.mood_delta.label == "松弛"
    # A JSON-looking fragment inside ordinary text stays a normal bubble.
    res2 = parse_plain_chat_output('他刚发了 {"x":1} 看着挺怪', _env())
    assert res2.decision.action == "speak"
    assert res2.decision.speech_plan is not None
    assert '{"x":1}' in res2.decision.speech_plan.bubbles[0]


def test_parse_plain_fullwidth_meme_and_meta_tags():
    res = parse_plain_chat_output("不瞎也能看出来【meme:m_d0cb0a67a5a3】\n【mood:无奈】【mem:1】", _env())
    assert res.decision.action == "speak"
    sp = res.decision.speech_plan
    assert sp is not None
    assert sp.bubbles == ["不瞎也能看出来"]
    assert "【" not in sp.bubbles[0] and "meme" not in sp.bubbles[0]
    assert sp.meme_id == "m_d0cb0a67a5a3"
    assert res.decision.mood_delta is not None and res.decision.mood_delta.label == "无奈"
    assert res.decision.used_memory_ids == ["mem_1"]

    single = parse_plain_chat_output("【meme:流汗黄豆】", _env())
    assert single.decision.action == "speak" and single.decision.speech_plan is not None
    assert single.decision.speech_plan.meme_only is True
    assert single.decision.speech_plan.meme_query == "流汗黄豆"
    assert single.decision.speech_plan.bubbles == []

    refs = parse_plain_chat_output(
        "【to:#12】【@某群友】收到",
        _env(msg_index_map={12: "ob_xyz"}, person_refs={"某群友": "p_a"}),
    )
    assert refs.decision.action == "speak" and refs.decision.speech_plan is not None
    assert refs.decision.speech_plan.reply_to_msg_id == "ob_xyz"
    assert refs.decision.speech_plan.mention_person_id == "p_a"
    assert refs.decision.speech_plan.bubbles == ["收到"]

    # Fullwidth SILENT / 沉默 behave like their halfwidth forms.
    assert parse_plain_chat_output("【SILENT】", _env()).decision.action == "silent"
    assert parse_plain_chat_output("【沉默】", _env()).decision.action == "silent"


def test_autonomy_compact_json_accepts_string_and_list_reply():
    env = _env()
    r1 = parse_autonomy_json_output(
        '{"reply":"只说一句", "to_stream":"qq:group:1", "thought":"顺手分享", "mood":"松弛", "mem":[1]}',
        env,
    )
    assert r1.decision.action == "speak"
    assert r1.decision.speech_plan is not None
    assert r1.decision.speech_plan.bubbles == ["只说一句"]
    assert r1.decision.speech_plan.target_stream_id == "qq:group:1"
    assert r1.decision.thought == "顺手分享"
    assert r1.decision.mood_delta is not None and r1.decision.mood_delta.label == "松弛"
    assert r1.decision.used_memory_ids == ["mem_1"]

    r2 = parse_autonomy_json_output('{"reply":["第一句","第二句"],"silent":false}', env)
    assert r2.decision.action == "speak" and r2.decision.speech_plan is not None
    assert r2.decision.speech_plan.bubbles == ["第一句", "第二句"]

    r3 = parse_autonomy_json_output('{"silent":true,"thought":"没想发的"}', env)
    assert r3.decision.action == "silent"
    assert r3.decision.thought == "没想发的"


@pytest.mark.parametrize(
    "raw",
    [
        "这是普通聊天文本，不是 JSON",
        '{"action":"speak","speech_plan":{"bubbles":["旧版嵌套"]}}',
        '{"reply":["嗯"],"replies":[{"reply":["旧"]}]}',
        '{"reply":["嗯"],"to":1}',
        '{"reply":["嗯"],"meme":"m_1234"}',
        '{"reply":["嗯"],"extra":1}',
        '{"silent":"true","reply":"嗯"}',
        '{"reply": 7}',
        '{"reply": [',
    ],
)
def test_autonomy_parser_rejects_plain_legacy_unknown_or_malformed(raw):
    res = parse_autonomy_json_output(raw, _env())
    assert res.decision.action == "silent"
    assert res.decision.speech_plan is None


@pytest.mark.asyncio
async def test_decide_dispatches_plain_chat_and_autonomy_modes_without_fallback(tmp_path):
    cm = _cm(tmp_path, steps=1)
    normal_router = _SeqRouter(['{"reply":["json不该被说出口"]}', "[SILENT]"])
    planner = CognitivePlanner(cm, normal_router, ToolRegistry())
    decision, _ = await planner.decide([{"role": "user", "content": "hi"}], _ctx())
    assert decision.action == "silent"
    assert len(normal_router.calls) == 2, "normal JSON is retried while tools are available, then final silent"

    auto_router = _SeqRouter(["普通聊天文本", "[SILENT]"])
    planner2 = CognitivePlanner(cm, auto_router, ToolRegistry())
    auto_ctx = _ctx(stream_id="autonomy:self", chat_type="web", trigger_type="proactive")
    decision2, _ = await planner2.decide([{"role": "user", "content": "hi"}], auto_ctx)
    assert decision2.action == "silent"
    assert len(auto_router.calls) == 2, "autonomy never falls back to plain chat"


@pytest.mark.parametrize(
    "trigger,expected",
    [
        ("web_chat", True),
        ("private_dm", False),
        ("channel_dm", False),
        ("at_mention", False),
        ("followup", False),
    ],
)
def test_must_reply_policy_is_web_chat_only(trigger, expected):
    assert should_force_must_reply(trigger, False) is expected
    assert should_force_must_reply(trigger, True) is False


@pytest.mark.asyncio
async def test_force_must_reply_nudges_a_silent_web_reply_once(tmp_path):
    cm = _cm(tmp_path, steps=4)
    router = _SeqRouter(["[SILENT]", "在的"])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    decision, _ = await planner.decide(
        [{"role": "user", "content": "hi"}], _ctx(trigger_type="web_chat", chat_type="web"), force_must_reply=True
    )
    assert decision.action == "speak"
    assert len(router.calls) == 2
    assert any("不能无声跳过" in str(m.get("content") or "") for m in router.calls[1])

    router2 = _SeqRouter(["[SILENT]"])
    planner2 = CognitivePlanner(cm, router2, ToolRegistry())
    silent, _ = await planner2.decide(
        [{"role": "user", "content": "hi"}], _ctx(trigger_type="web_chat", chat_type="web"), force_must_reply=False
    )
    assert silent.action == "silent" and len(router2.calls) == 1


def test_effort_contract_remains_config_driven_without_step_downgrade(tmp_path):
    cm = _cm(tmp_path)
    cm.app.heartflow.planner_reasoning_effort = "high"
    cm.app.autonomy.explore_reasoning_effort = "max"
    ctx = _ctx(trigger_type="at_mention", chat_type="group")
    assert planner_step_effort(ctx, 0, None, config=cm) == "high"
    assert planner_step_effort(ctx, 9, None, config=cm) == "high"
    auto_ctx = _ctx(stream_id="autonomy:self", chat_type="web", trigger_type="proactive")
    assert planner_step_effort(auto_ctx, 0, None, config=cm) == "max"
    assert planner_step_effort(auto_ctx, 9, None, config=cm) == "max"
