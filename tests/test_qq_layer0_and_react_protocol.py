from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.brain.delivery import DeliveryContext, deliver_plans
from app.brain.planner_parser import ParseEnvironment, parse_plain_chat_output
from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime
from app.schemas import DeliveryReceipt, SpeechPlan


def _adapter(tmp_path, events: list[Any] | None = None) -> QQOneBotAdapter:
    cm = ConfigManager(tmp_path)
    cm.app.onebot.account_id = "90001122"
    cm.app.onebot.owner_ids = ["10001234"]

    async def _on_ev(ev: Any) -> None:
        if events is not None:
            events.append(ev)

    adapter = QQOneBotAdapter(cm, ContentFirewall(cm), RiskBreaker(), on_event=_on_ev)
    adapter.online = True
    return adapter


def _voice_payload(message_id: int) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": "80001234",
        "user_id": "10001234",
        "message_id": message_id,
        "time": int(time.time()),
        "sender": {"user_id": "10001234", "nickname": "阿星"},
        "message": [
            {"type": "record", "data": {"file": "test.amr", "duration": 5}},
            {"type": "text", "data": {"text": "听听"}},
        ],
    }


async def test_inbound_voice_record_auto_transcribes_and_degrades_gracefully(tmp_path):
    events: list[Any] = []
    adapter = _adapter(tmp_path, events)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _req(action: str, params: dict[str, Any]) -> Any:
        calls.append((action, dict(params)))
        if action == "fetch_ptt_text":
            return {"text": "你好呀，今天吃啥"}
        return {}

    adapter.request = _req  # type: ignore[method-assign]
    await adapter.handle_raw_event_for_test(_voice_payload(555))
    await __import__("asyncio").sleep(0.05)
    assert events, "inbound message event should be emitted"
    txt = events[-1].content_text
    assert "|转写: 你好呀，今天吃啥" in txt
    assert "[语音·5秒" in txt and "听听" in txt
    fetch_calls = [p for a, p in calls if a == "fetch_ptt_text"]
    assert fetch_calls and fetch_calls[-1]["message_id"] == 555

    # Unsupported backend / failure: silently keep the original placeholder.
    events2: list[Any] = []
    adapter2 = _adapter(tmp_path / "b", events2)

    async def _boom(action: str, params: dict[str, Any]) -> Any:
        if action == "fetch_ptt_text":
            raise RuntimeError("unsupported action")
        return {}

    adapter2.request = _boom  # type: ignore[method-assign]
    await adapter2.handle_raw_event_for_test(_voice_payload(556))
    await __import__("asyncio").sleep(0.05)
    assert events2 and "转写" not in events2[-1].content_text
    assert "[语音·5秒]" in events2[-1].content_text and "听听" in events2[-1].content_text

    # Config gate off: never call fetch_ptt_text.
    events3: list[Any] = []
    adapter3 = _adapter(tmp_path / "c", events3)
    adapter3.config.app.onebot.voice_ptt_enabled = False
    seen: list[str] = []

    async def _req3(action: str, params: dict[str, Any]) -> Any:
        seen.append(action)
        return {"text": "不应该被用上"}

    adapter3.request = _req3  # type: ignore[method-assign]
    await adapter3.handle_raw_event_for_test(_voice_payload(557))
    await __import__("asyncio").sleep(0.05)
    assert "fetch_ptt_text" not in seen
    assert events3 and "转写" not in events3[-1].content_text


async def test_private_typing_and_mood_online_status_cooldown(tmp_path):
    adapter = _adapter(tmp_path)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _req(action: str, params: dict[str, Any]) -> Any:
        calls.append((action, dict(params)))
        return {}

    adapter.request = _req  # type: ignore[method-assign]
    await adapter.notify_private_typing("10001234")
    await adapter.notify_private_typing("10001234")
    typing_calls = [p for a, p in calls if a == "set_input_status"]
    assert len(typing_calls) == 1
    assert typing_calls[0] == {"user_id": 10001234, "event_type": 1}
    # After the 10s debounce window expires, a new indicator is allowed.
    adapter._typing_last["10001234"] = time.time() - 11.0
    await adapter.notify_private_typing("10001234")
    assert len([1 for a, _ in calls if a == "set_input_status"]) == 2

    assert await adapter.sync_mood_online_status("摸鱼中") is True
    mood_calls = [p for a, p in calls if a == "set_diy_online_status"]
    assert len(mood_calls) == 1 and mood_calls[0]["wording"] == "摸鱼中"
    assert mood_calls[0]["face_type"] == "1"
    # Same wording: never re-send.
    assert await adapter.sync_mood_online_status("摸鱼中") is False
    assert len([1 for a, _ in calls if a == "set_diy_online_status"]) == 1
    # Different wording inside the 15-minute cooldown: still suppressed.
    assert await adapter.sync_mood_online_status("开心") is False
    assert len([1 for a, _ in calls if a == "set_diy_online_status"]) == 1
    # After cooldown expires, changed wording syncs once.
    adapter._last_online_status_ts -= 901.0
    assert await adapter.sync_mood_online_status("开心") is True
    mood_calls = [p for a, p in calls if a == "set_diy_online_status"]
    assert len(mood_calls) == 2 and mood_calls[-1]["wording"] == "开心"

    # Config switches off both Layer 0 helpers.
    adapter.config.app.onebot.private_input_status = False
    adapter.config.app.onebot.sync_online_status = False
    before = len(calls)
    await adapter.notify_private_typing("10002222")
    assert await adapter.sync_mood_online_status("安静发呆") is False
    assert len(calls) == before


async def test_plain_react_protocol_parses_and_delivers_solo_or_with_text():
    env = ParseEnvironment(
        platform="qq",
        msg_index_map={12: "ob_n123456_12"},
        auto_fallback_reply_id="ob_n123456_7",
    )
    solo = parse_plain_chat_output("[react:#12 吃瓜]", env)
    assert solo.decision.action == "speak"
    assert solo.decision.speech_plan is not None
    assert solo.decision.speech_plan.bubbles == []
    assert solo.decision.speech_plan.reaction_emoji == "吃瓜"
    assert solo.decision.speech_plan.reaction_msg_id == "ob_n123456_12"

    default_target = parse_plain_chat_output("[react:赞]", env)
    assert default_target.decision.action == "speak"
    assert default_target.decision.speech_plan.bubbles == []
    assert default_target.decision.speech_plan.reaction_msg_id == "ob_n123456_7"

    with_text = parse_plain_chat_output("好耶\n[react:吃瓜]", env)
    assert with_text.decision.action == "speak"
    assert with_text.decision.speech_plan.bubbles == ["好耶"]
    assert with_text.decision.speech_plan.reaction_emoji == "吃瓜"

    unknown = parse_plain_chat_output("[react:不存在的表情xyz]", env)
    assert unknown.decision.action == "silent"
    stale = parse_plain_chat_output("[react:#99 吃瓜]", env)
    assert stale.decision.action == "silent"

    # Delivery: solo reaction -> react handler only, marker in delivered_texts, no fake raw_messages write.
    captured_self: list[Any] = []
    sent: list[dict[str, Any]] = []
    reacts: list[tuple[str, str, str]] = []

    class _Guard:
        def record_sent(self, *_a: Any, **_k: Any) -> None:
            return None

        def can_send_followup(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(allowed=True, reason="")

    async def _send(stream_id: str, text: str, reply_id: str = "") -> DeliveryReceipt:
        sent.append({"text": text, "reply_id": reply_id})
        return DeliveryReceipt(ok=True, message_id="ob_sent_x")

    async def _react(stream_id: str, msg_id: str, emoji: str) -> bool:
        reacts.append((stream_id, msg_id, emoji))
        return True

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    class _Ctx(DeliveryContext):
        async def _record_self_message(self, stream: Any, text: str, **kw: Any) -> Any:
            captured_self.append({"text": text, **kw})
            return SimpleNamespace(msg_id="ob_sent_x")

    gcfg = SimpleNamespace(
        typing_delay_min_ms=0, typing_delay_max_ms=0, split_delay_min_ms=0, split_delay_max_ms=0,
        plugins=SimpleNamespace(memes=SimpleNamespace(enabled=False)),
    )
    dctx = _Ctx(
        config=SimpleNamespace(app=SimpleNamespace(guard=gcfg, plugins=gcfg.plugins)),
        guard=_Guard(), streams=None, persons=None,
        self_core=SimpleNamespace(state=SimpleNamespace(mood_label="平静")),
        channel_manager=None,
        send_handlers={"qq": _send}, meme_handlers={}, meme_vault=None,
        _stream_send_locks={}, _record_trace=_noop, _emit=_noop, _log=lambda *_a: None,
        react_handlers={"qq": _react},
    )
    stream = SimpleNamespace(stream_id="qq:group:80001234", platform="qq", chat_type="group", chat_name="测试群")
    delivered, err = await deliver_plans(
        dctx, stream_id=stream.stream_id, stream=stream,
        plans=[SpeechPlan(bubbles=[], reaction_emoji="吃瓜", reaction_msg_id="ob_target_99")],
        recent=[], trace_id="tr_react", trigger_type="at_mention", sensor_summary="",
        recalled_refs=[], tool_calls=[], planner_raw="[react:吃瓜]",
        turn_started_at=time.monotonic() - 10.0,
    )
    assert err == "" and delivered == ["[react:吃瓜]"]
    assert reacts == [("qq:group:80001234", "ob_target_99", "吃瓜")]
    assert sent == [] and captured_self == [], "reaction-only must not send or fake a chat message"

    sent.clear()
    reacts.clear()
    delivered2, err2 = await deliver_plans(
        dctx, stream_id=stream.stream_id, stream=stream,
        plans=[SpeechPlan(bubbles=["好耶"], reaction_emoji="赞", reaction_msg_id="ob_target_98")],
        recent=[], trace_id="tr_react2", trigger_type="at_mention", sensor_summary="",
        recalled_refs=[], tool_calls=[], planner_raw="好耶\n[react:赞]",
        turn_started_at=time.monotonic() - 10.0,
    )
    assert err2 == "" and "[react:赞]" in delivered2 and "好耶" in delivered2
    assert reacts == [("qq:group:80001234", "ob_target_98", "赞")]
    assert any(s["text"] == "好耶" for s in sent)


async def test_core_tool_count_stays_unbloated_in_normal_group_chat(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        ctx = ToolContext(
            stream_id="qq:group:80001234", platform="qq", chat_type="group",
            sender_uid="10001234", person_id="p_guest", is_owner=False, trust_tier="group_social",
        )
        schemas = rt.tools.openai_tools_for(ctx)
        names = [s["function"]["name"] for s in schemas]
        assert "tool_discover" in names
        for forbidden in ("qq_read_profile", "qq_inspect_avatar", "qq_group_info", "qq_social_action"):
            assert forbidden not in names, f"{forbidden} must stay folded inside tool_discover"
            spec = rt.tools._tools[forbidden]
            assert spec.deferred is True and spec.read_only is (forbidden != "qq_social_action")
            assert spec.public_safe is False
        core = {n for n in names if n not in ("tool_discover", "tool_invoke")}
        assert core == {
            "memory_search", "chat_history_read", "vision_read",
            "web_search", "web_read", "search_meme_wiki",
        }
        # The three read-only QQ queries are unlocked by Chinese intent queries.
        matched, _ = rt.tools.discover_tools(ctx, query="头像")
        assert "qq_inspect_avatar" in matched
        matched2, _ = rt.tools.discover_tools(ctx, query="群管理")
        assert "qq_group_info" in matched2
    finally:
        await rt.stop()


async def test_react_plus_text_does_not_trip_followup_guard_or_double_count():
    sent: list[str] = []
    reacts: list[str] = []
    recorded_sends: list[tuple[str, str]] = []
    followup_checks = 0

    class _StrictGuard:
        def record_sent(self, stream_id: str, platform: str) -> None:
            recorded_sends.append((stream_id, platform))

        def can_send_followup(self, *_a: Any, **_k: Any) -> Any:
            nonlocal followup_checks
            followup_checks += 1
            return SimpleNamespace(allowed=False, reason="hourly_cap")

    async def _send(stream_id: str, text: str, reply_id: str = "") -> DeliveryReceipt:
        sent.append(text)
        return DeliveryReceipt(ok=True, message_id=f"ob_s_{len(sent)}")

    async def _react(stream_id: str, msg_id: str, emoji: str) -> bool:
        reacts.append(emoji)
        return True

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    class _Ctx(DeliveryContext):
        async def _record_self_message(self, stream: Any, text: str, **kw: Any) -> Any:
            return SimpleNamespace(msg_id=kw.get("msg_id") or "ob_s")

    gcfg = SimpleNamespace(
        typing_delay_min_ms=0, typing_delay_max_ms=0, split_delay_min_ms=0, split_delay_max_ms=0,
        plugins=SimpleNamespace(memes=SimpleNamespace(enabled=False)),
    )
    dctx = _Ctx(
        config=SimpleNamespace(app=SimpleNamespace(guard=gcfg, plugins=gcfg.plugins)),
        guard=_StrictGuard(), streams=None, persons=None,
        self_core=SimpleNamespace(state=SimpleNamespace(mood_label="平静")),
        channel_manager=None,
        send_handlers={"qq": _send}, meme_handlers={}, meme_vault=None,
        _stream_send_locks={}, _record_trace=_noop, _emit=_noop, _log=lambda *_a: None,
        react_handlers={"qq": _react},
    )
    stream = SimpleNamespace(stream_id="qq:group:80001234", platform="qq", chat_type="group", chat_name="测试群")
    # Combo: react + 2 bubbles. Primary bubble must NOT be blocked by react; 2nd bubble IS blocked; record_sent once.
    delivered, err = await deliver_plans(
        dctx, stream_id=stream.stream_id, stream=stream,
        plans=[SpeechPlan(bubbles=["第一句", "第二句"], reaction_emoji="赞", reaction_msg_id="ob_target_98")],
        recent=[], trace_id="tr_combo", trigger_type="at_mention", sensor_summary="",
        recalled_refs=[], tool_calls=[], planner_raw="第一句\n第二句\n[react:赞]",
        turn_started_at=time.monotonic() - 10.0,
    )
    assert err == ""
    assert reacts == ["赞"] and sent == ["第一句"]
    assert delivered == ["[react:赞]", "第一句"]
    assert followup_checks == 1
    assert len(recorded_sends) == 1

    # Solo reaction still records one send event.
    recorded_sends.clear()
    delivered_solo, err_solo = await deliver_plans(
        dctx, stream_id=stream.stream_id, stream=stream,
        plans=[SpeechPlan(bubbles=[], reaction_emoji="吃瓜", reaction_msg_id="ob_target_99")],
        recent=[], trace_id="tr_solo", trigger_type="at_mention", sensor_summary="",
        recalled_refs=[], tool_calls=[], planner_raw="[react:吃瓜]",
        turn_started_at=time.monotonic() - 10.0,
    )
    assert err_solo == "" and delivered_solo == ["[react:吃瓜]"]
    assert len(recorded_sends) == 1


async def test_layer0_offline_transient_recovery_and_negative_voice_mid(tmp_path):
    import asyncio as _asyncio

    events: list[Any] = []
    adapter = _adapter(tmp_path, events)
    calls: list[tuple[str, dict[str, Any]]] = []
    fail_once = True

    async def _req(action: str, params: dict[str, Any]) -> Any:
        nonlocal fail_once
        calls.append((action, dict(params)))
        if action == "set_diy_online_status" and fail_once:
            fail_once = False
            raise _asyncio.TimeoutError()
        if action == "fetch_ptt_text":
            return {"text": "负数消息号转写"}
        return {}

    adapter.request = _req  # type: ignore[method-assign]
    # While offline, Layer 0 helpers must short-circuit without calling request or marking unsupported.
    adapter.online = False
    await adapter.notify_private_typing("10001234")
    assert await adapter.sync_mood_online_status("开心") is False
    assert await adapter.react_message("qq:group:80001234", "ob_12345678", "吃瓜") is False
    assert calls == [] and adapter._online_status_unsupported is False

    # Online transient timeout must not permanently disable online-status sync or cache unapplied wording.
    adapter.online = True
    assert await adapter.sync_mood_online_status("开心") is False
    assert adapter._online_status_unsupported is False
    assert await adapter.sync_mood_online_status("开心") is True
    assert adapter._last_online_wording == "开心"

    # Negative int32 OneBot message_id still transcribes voice records.
    await adapter.handle_raw_event_for_test(_voice_payload(-123456))
    await _asyncio.sleep(0.05)
    assert events and "|转写: 负数消息号转写" in events[-1].content_text
    ptt_calls = [p for a, p in calls if a == "fetch_ptt_text"]
    assert ptt_calls and ptt_calls[-1]["message_id"] == -123456
