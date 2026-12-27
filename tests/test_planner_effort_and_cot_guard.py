from __future__ import annotations

from types import SimpleNamespace
import time

import pytest

from app.brain.planner import CognitivePlanner, planner_step_effort
from app.brain.bubble_text import _COT_LEAK_RE, _extract_bubbles
from app.llm.gateway import LLMGateway, LLMResponse, looks_like_cot_leak
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime
from app.schemas import PlannerDecision, SpeechPlan, UnifiedMessageEvent


def _ctx(**kw) -> ToolContext:
    base = dict(
        stream_id="stream:1",
        platform="qq",
        chat_type="group",
        sender_uid="u1",
        person_id="p1",
        trigger_type="",
    )
    base.update(kw)
    return ToolContext(**base)


def _user(text: str) -> list[dict]:
    return [{"role": "system", "content": "sys"}, {"role": "user", "content": text}]


# ---------------------------------------------------------------- gateway 截断防泄


def _install_fake_relay(monkeypatch, payload: dict) -> None:
    class _Resp:
        status_code = 200

        def json(self) -> dict:
            return payload

    class _Client:
        def __init__(self, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):  # noqa: A002
            return _Resp()

    monkeypatch.setattr("app.llm.gateway.httpx.AsyncClient", _Client)


async def _call_gateway(monkeypatch, payload: dict, provider):
    _install_fake_relay(monkeypatch, payload)
    return await LLMGateway().chat_completion(provider, [{"role": "user", "content": "hi"}], max_tokens=32)


def _provider():
    from app.config import ProviderConfig

    return ProviderConfig(id="relay", base_url="http://127.0.0.1:7864/v1", api_key="k", model="m")


async def test_truncated_cot_copy_is_blanked_and_finish_reason_recorded(monkeypatch):
    """中继在 length 截断时把 reasoning_content 复制进 content —— 必须置空，且要记下 finish_reason。"""
    cot = "我们需要回答她关于显卡的问题，先想清楚她是想买还是要问价，然后……"
    resp = await _call_gateway(
        monkeypatch,
        {
            "choices": [
                {"finish_reason": "length", "message": {"content": cot, "reasoning_content": cot}}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 9},
        },
        _provider(),
    )
    assert resp.finish_reason == "length"
    assert resp.content == ""
    assert resp.cot_guard_tripped is True
    assert resp.reasoning_content == cot  # 思考本身要留给上游/日志，只是不许进聊天


async def test_truncated_meta_narration_is_blanked(monkeypatch):
    resp = await _call_gateway(
        monkeypatch,
        {
            "choices": [
                {"finish_reason": "length", "message": {"content": "思考：对方在吐槽 5070 太贵，我先顺着骂一句"}}
            ]
        },
        _provider(),
    )
    assert resp.finish_reason == "length"
    assert resp.content == ""
    assert resp.cot_guard_tripped is True


async def test_normal_reply_survives_and_finish_reason_is_stop(monkeypatch):
    resp = await _call_gateway(
        monkeypatch,
        {
            "choices": [
                {"finish_reason": "stop", "message": {"content": "这价我劝你再等等，双十一前还得掉。", "reasoning_content": "她在问价"}}
            ]
        },
        _provider(),
    )
    assert resp.finish_reason == "stop"
    assert resp.content.startswith("这价我劝你")
    assert resp.cot_guard_tripped is False


def test_cot_leak_regex_blocks_meta_narration_only():
    assert _COT_LEAK_RE.search("我们需要回答这个问题") is not None
    assert _COT_LEAK_RE.search("思考：先看她语气") is not None
    assert looks_like_cot_leak("我们需要回答她")
    # 正常口语不能被误杀
    assert _COT_LEAK_RE.search("这图我拍过，在楼下便利店") is None
    assert looks_like_cot_leak("这图我拍过") is False


def test_extract_bubbles_drops_cot_line():
    bubbles = _extract_bubbles("我们需要回答她显卡的问题\n显卡这价我劝你再等等")
    assert bubbles == ["显卡这价我劝你再等等"]


# ---------------------------------------------------------------- Planner 思考强度


def _cfg(*, planner: str = "", explore: str = "", steps: int = 1):
    return SimpleNamespace(
        app=SimpleNamespace(
            heartflow=SimpleNamespace(
                max_planner_tool_steps=steps,
                planner_reasoning_effort=planner,
                planner_temperature=1.0,
                planner_top_p=None,
            ),
            autonomy=SimpleNamespace(explore_reasoning_effort=explore),
            memory=SimpleNamespace(
                tool_prune_threshold_chars=8000,
                tool_prune_head_chars=2000,
                tool_prune_tail_chars=2000,
            ),
        )
    )


@pytest.mark.parametrize("configured", ["high", "low", "max", "none"])
def test_explicit_config_drives_effort_without_step_downgrade(configured):
    # One test per configured level; keep the trigger/step matrix inside so pytest does not
    # collect 48 identical-looking cases for a function that simply honours the explicit knob.
    msgs = _user("【近期对话】\n[#3 14:39] 老王: https://example.com/a")
    config = _cfg(planner=configured)
    for trigger, chat_type in (
        ("at_mention", "group"), ("private_dm", "private"),
        ("web_chat", "web"), ("heartflow_tick", "group"),
    ):
        ctx = _ctx(trigger_type=trigger, chat_type=chat_type)
        for step in (0, 1, 4):
            assert planner_step_effort(ctx, step, msgs, config=config) == configured, (trigger, chat_type, step)


@pytest.mark.parametrize(
    "trigger,chat_type,msgs",
    [
        ("at_mention", "group", _user("在吗")),
        ("private_dm", "private", _user("在吗")),
        ("web_chat", "web", _user("在吗")),
        (
            "heartflow_tick",
            "group",
            [
                {"role": "system", "content": "sys"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "看看这个"},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                    ],
                },
            ],
        ),
        ("heartflow_tick", "group", _user("[#3 14:39] 老王 [@我] [引用 #1 我: “昨天说的那个”] https://example.com/a")),
        ("followup", "group", _user("[#3 14:39] 老王: [合并转发: fw_1]")),
    ],
)
def test_empty_config_returns_none_even_for_rich_or_direct_turns(trigger, chat_type, msgs):
    """留空 = 跟随 models.yaml；旧代按直呼/图片/链接/提问词猜 high 的行为已退场。"""
    ctx = _ctx(trigger_type=trigger, chat_type=chat_type)
    for step in (0, 1, 3):
        assert planner_step_effort(ctx, step, msgs, config=_cfg()) is None


def test_invalid_effort_falls_back_to_model_default():
    ctx = _ctx(trigger_type="at_mention", chat_type="group")
    assert planner_step_effort(ctx, 0, _user("在吗"), config=_cfg(planner="medium")) is None


def test_autonomy_reads_only_explore_effort_and_keeps_it_on_every_step():
    ctx = _ctx(stream_id="autonomy:self", chat_type="web", trigger_type="proactive")
    config = _cfg(planner="high", explore="max")
    for step in (0, 1, 2, 10):
        assert planner_step_effort(ctx, step, None, config=config) == "max"
    # 自主留空时跟随模型默认，绝不借用主脑对话的显式档位。
    assert planner_step_effort(ctx, 1, None, config=_cfg(planner="high", explore="")) is None
    # 常规对话读 planner 配置，不受 explore 影响。
    normal = _ctx(trigger_type="heartflow_tick", chat_type="group")
    assert planner_step_effort(normal, 2, None, config=config) == "high"


# ---------------------------------------------------------------- 端到端：decide 真正转发配置强度


class _RecordingRouter:
    def __init__(self, content: str = "[SILENT]") -> None:
        self.content = content
        self.efforts: list[str | None] = []

    def is_ready(self, role: str) -> bool:
        return True

    async def complete(self, role, messages, *, tools=None, temperature=0.7, max_tokens=512, reasoning_effort=None):
        self.efforts.append(reasoning_effort)
        return LLMResponse(content=self.content)


class _NoTools:
    def openai_tools_for(self, ctx) -> list[dict]:
        return []


async def test_decide_forwards_configured_high_effort_for_at_mention():
    router = _RecordingRouter()
    planner = CognitivePlanner(_cfg(planner="high"), router, _NoTools())
    ctx = _ctx(trigger_type="at_mention", chat_type="group")
    decision, _raw = await planner.decide(_user("老王 -> 我: 这显卡值不值"), ctx)
    assert decision.action == "silent"
    assert router.efforts == ["high"]


async def test_decide_forwards_none_when_config_empty():
    router = _RecordingRouter()
    planner = CognitivePlanner(_cfg(), router, _NoTools())
    ctx = _ctx(trigger_type="at_mention", chat_type="group")
    decision, _raw = await planner.decide(_user("老王 -> 我: 这显卡值不值"), ctx)
    assert decision.action == "silent"
    assert router.efforts == [None]


async def test_decide_forwards_autonomy_explore_effort_not_planner_effort():
    router = _RecordingRouter('{"silent": true, "thought": "先不打扰"}')
    planner = CognitivePlanner(_cfg(planner="low", explore="max"), router, _NoTools())
    ctx = _ctx(stream_id="autonomy:self", chat_type="web", trigger_type="proactive")
    decision, _raw = await planner.decide(_user("自主发条消息也行，没话说就沉默"), ctx)
    assert decision.action == "silent"
    assert router.efforts == ["max"]


# ---------------------------------------------------------------- 运行时硬约束


async def test_pre_llm_hard_guard_skips_planner(tmp_path):
    rt = SoulFlowRuntime(tmp_path / "rt_pre_llm_guard")
    await rt.start()
    try:
        sid = "qq:group:19001"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="硬护栏")
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.paused_speaking = True
        called = False

        async def _must_not_call(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("planner must not run after pre-LLM hard guard rejects")

        rt.planner.decide = _must_not_call  # type: ignore[method-assign]
        res = await rt.heartflow.process_stream_turn(
            sid, trigger_type="at_mention", direct_sender_uid="20001", direct_person_id="p_pre_guard",
        )
        assert res == {"decision": "blocked_by_guard", "reason": "paused_speaking"}
        assert called is False
    finally:
        await rt.stop()


async def test_followup_without_successor_is_not_dropped_when_same_speaker_appears(tmp_path):
    """A newer visible message alone is not a queued successor: deliver the completed draft."""
    rt = SoulFlowRuntime(tmp_path / "rt_followup_no_successor")
    await rt.start()
    try:
        sid = "qq:group:19002"
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="无后继")
        person = await rt.persons.upsert_seen("qq", "20002", "群友")
        now = int(time.time() * 1000)
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="ob_fu_origin", stream_id=sid, platform="qq", chat_type="group", chat_name="无后继",
            sender_uid="20002", sender_name="群友", person_id=person.person_id,
            content_text="刚才说到哪了", created_at=now,
        ))
        sent: list[str] = []

        async def _send_qq(stream_id, text, reply_to="", mention_uid=""):
            sent.append(text)
            return SimpleNamespace(ok=True, message_id=f"ob_sent_{len(sent)}", error="")

        rt.heartflow.send_handlers["qq"] = _send_qq

        async def _decide_during_new_message(messages, ctx, *, force_must_reply=False, trace_msgs_out=None):
            # 模拟思考期间同一个人又发了一句；只写 raw_messages，不产生排队回合/防抖后继。
            await rt.streams.ingest_message(UnifiedMessageEvent(
                msg_id="ob_fu_newer", stream_id=sid, platform="qq", chat_type="group", chat_name="无后继",
                sender_uid="20002", sender_name="群友", person_id=person.person_id,
                content_text="补一句：是显卡那个", created_at=now + 10,
            ))
            return (
                PlannerDecision(action="speak", thought="顺手接一句", speech_plan=SpeechPlan(intent="接话", bubbles=["就是刚才那个"]),),
                "就是刚才那个",
            )

        rt.planner.decide = _decide_during_new_message  # type: ignore[method-assign]
        res = await rt.heartflow.process_stream_turn(
            sid, trigger_type="followup", direct_sender_uid="20002", direct_person_id=person.person_id,
            focus_msg_id="ob_fu_origin",
        )
        assert res["decision"] == "spoke"
        assert sent == ["就是刚才那个"]
    finally:
        await rt.stop()
