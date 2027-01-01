"""平台无关的通道门控 / 审阅箱闭环 / 无阻塞回落通用单测（不绑定任何具体平台实现）。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.brain.turn_completion import TurnCompletionMixin
from app.channels.base import ChannelAdapter, ChannelCapabilities
from app.config import ConfigManager
from app.guard.delivery_guard import DeliveryGuard
from app.guard.rate_limiter import RateLimiter
from app.guard.risk_breaker import RiskBreaker
from app.runtime import SolivagaRuntime
from app.schemas import DeliveryReceipt, PlannerDecision, SpeechPlan


class _BridgeAdapter(ChannelAdapter):
    """通用测试通道：可配置是否允许主动唤醒 / 复读 / 走审阅箱。"""

    platform_id = "bridge"
    display_name = "Bridge Test"
    description = "generic test adapter"
    capabilities = ChannelCapabilities(
        supports_dm=False,
        supports_group=True,
        supports_proactive=False,
        supports_multi_bubble=False,
        default_hot_session=True,
        max_reply_chars=600,
    )

    def __init__(self, *, allow_wake: bool = True, allow_repeat: bool = True, review: bool = False) -> None:
        self.allow_wake = allow_wake
        self.allow_repeat = allow_repeat
        self.review = review
        self.sent: list[dict[str, Any]] = []
        self.started = 0
        self.stopped = 0
        self.enabled_flag = False
        self.next_receipt: DeliveryReceipt | None = None

    async def start(self) -> None:
        self.started += 1
        self.enabled_flag = True

    async def stop(self) -> None:
        self.stopped += 1
        self.enabled_flag = False

    def health(self) -> dict[str, Any]:
        return {"status": "running" if self.enabled_flag else "disabled", "enabled": self.enabled_flag}

    async def send_message(self, stream_id, text, reply_to_msg_id="", mention_uid="", *, meta=None) -> DeliveryReceipt:
        self.sent.append({
            "stream_id": stream_id,
            "text": text,
            "reply_to_msg_id": reply_to_msg_id,
            "mention_uid": mention_uid,
            "meta": dict(meta or {}),
        })
        if self.next_receipt is not None:
            return self.next_receipt
        return DeliveryReceipt(ok=True, message_id=f"m_{len(self.sent)}")

    def should_review_before_send(self, *, stream_id, chat_type="", sender_uid="", meta=None) -> bool:
        return self.review

    def allows_unprompted_group_wake(self, *, stream_id: str = "") -> bool:
        return self.allow_wake

    def allows_repeater(self, *, stream_id: str = "") -> bool:
        return self.allow_repeat

    async def set_enabled(self, enabled: bool) -> None:
        await (self.start() if enabled else self.stop())


# ---------------------------------------------------------------------------
# 1. ChannelAdapter 默认门控 + set_enabled
# ---------------------------------------------------------------------------
async def test_channel_adapter_default_gates_and_set_enabled() -> None:
    class _Plain(ChannelAdapter):
        platform_id = "plain"

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def start(self) -> None:
            self.calls.append("start")

        async def stop(self) -> None:
            self.calls.append("stop")

        def health(self) -> dict[str, Any]:
            return {}

        async def send_message(self, stream_id, text, reply_to_msg_id="", mention_uid="", *, meta=None):
            return DeliveryReceipt(ok=True)

    a = _Plain()
    assert a.allows_unprompted_group_wake() is True
    assert a.allows_unprompted_group_wake(stream_id="plain:group:1") is True
    assert a.allows_repeater() is True
    await a.set_enabled(True)
    await a.set_enabled(False)
    assert a.calls == ["start", "stop"]


# ---------------------------------------------------------------------------
# 2. DeliveryGuard manual_review 语义
# ---------------------------------------------------------------------------
def test_delivery_guard_manual_review_semantics(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    breaker = RiskBreaker()
    guard = DeliveryGuard(cm, breaker, RateLimiter())
    g = cm.app.guard
    g.quiet_hours_enabled = True
    g.quiet_start_hour = 0
    g.quiet_end_hour = 8
    g.max_replies_per_hour = 2
    g.global_cooldown_sec = 30
    g.group_cooldown_sec = 300
    quiet_now = datetime(2026, 1, 1, 3, 0, 0)
    day_now = datetime(2026, 1, 1, 12, 0, 0)

    # 夜间静默：自动被拦，人工放行
    auto = guard.can_send("bridge:group:1", platform="bridge", chat_type="group", now=quiet_now)
    assert not auto.allowed and auto.reason == "quiet_hours"
    manual = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", manual_review=True, now=quiet_now
    )
    assert manual.allowed

    # 冷却期内：自动被拦，人工放行；人工放行仍占用小时窗口
    guard.record_sent("bridge:group:1", "bridge")
    auto_cd = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", is_direct_trigger=True, now=day_now
    )
    assert not auto_cd.allowed and auto_cd.reason in ("global_cooldown", "group_cooldown")
    manual_cd = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", manual_review=True, now=day_now
    )
    assert manual_cd.allowed

    # 小时硬上限对人工放行仍生效
    guard.record_sent("bridge:group:1", "bridge")
    over = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", manual_review=True, now=day_now
    )
    assert not over.allowed and over.reason == "hourly_rate_limit"

    # 暂停开关 / 熔断对人工放行仍生效
    g.max_replies_per_hour = 10
    g.paused_speaking = True
    paused = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", manual_review=True, now=day_now
    )
    assert not paused.allowed and paused.reason == "paused_speaking"
    g.paused_speaking = False
    breaker.trigger("risk", duration_sec=600)
    tripped = guard.can_send(
        "bridge:group:1", platform="bridge", chat_type="group", manual_review=True, now=day_now
    )
    assert not tripped.allowed and tripped.reason.startswith("risk_breaker")


# ---------------------------------------------------------------------------
# 3. 审阅箱放行：guard + mention_uid + is_self 回写 + HotSession 失效
# ---------------------------------------------------------------------------
async def test_approve_draft_guard_mention_uid_and_post_send_writeback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        adapter = _BridgeAdapter()
        await rt.register_external_channel(adapter)
        sid = "bridge:group:g1"
        await rt.streams.ensure_stream(sid, platform="bridge", chat_type="group", chat_name="测试群")
        rt.config.app.guard.quiet_hours_enabled = True
        rt.config.app.guard.quiet_start_hour = 0
        rt.config.app.guard.quiet_end_hour = 24
        rt.config.app.guard.global_cooldown_sec = 60
        rt.config.app.guard.group_cooldown_sec = 600
        rt.config.app.guard.max_replies_per_hour = 10
        rt.guard.record_sent(sid, "bridge")  # 制造冷却并占用小时窗口

        invalidated: list[tuple[str, str]] = []
        orig_invalidate = rt.heartflow.hot_sessions.invalidate

        def _spy(stream_id: str, *, reason: str = "") -> bool:
            invalidated.append((stream_id, reason))
            return orig_invalidate(stream_id, reason=reason)

        monkeypatch.setattr(rt.heartflow.hot_sessions, "invalidate", _spy)

        draft = await rt.channels.enqueue_review_draft(
            platform="bridge",
            stream_id=sid,
            chat_type="group",
            draft_text="大家好",
            target_meta={"mention_uid": "ext-uid-1", "mention_label": "阿桥", "reply_to_msg_id": "q-1"},
        )
        assert draft is not None
        before_hour = rt.guard.limiter.count_last_hour()
        res = await rt.channels.approve_draft(draft.draft_id)
        assert res["ok"] is True
        assert len(adapter.sent) == 1
        call = adapter.sent[0]
        assert call["mention_uid"] == "ext-uid-1"
        assert call["meta"]["approved_from_outbox"] is True
        assert call["meta"]["mention_label"] == "阿桥"
        assert rt.guard.limiter.count_last_hour() == before_hour + 1
        row = await rt.db.fetchone(
            "SELECT msg_id, is_self, content_text FROM raw_messages "
            "WHERE stream_id = ? AND is_self = 1 ORDER BY created_at DESC LIMIT 1",
            (sid,),
        )
        assert row is not None
        assert int(row["is_self"]) == 1 and row["content_text"] == "大家好"
        assert row["msg_id"] == "m_1"
        assert (sid, "outbox_draft_sent") in invalidated

        # 守卫拒绝（暂停发言）：不改草稿状态、不外发、不记 guard
        rt.config.app.guard.paused_speaking = True
        draft2 = await rt.channels.enqueue_review_draft(
            platform="bridge",
            stream_id=sid,
            chat_type="group",
            draft_text="第二条",
            target_meta={"mention_uid": "ext-uid-1"},
        )
        assert draft2 is not None
        sent_before = len(adapter.sent)
        hour_before = rt.guard.limiter.count_last_hour()
        blocked = await rt.channels.approve_draft(draft2.draft_id)
        assert blocked["ok"] is False and blocked.get("blocked_by_guard") is True
        assert blocked["error"] == "paused_speaking"
        assert len(adapter.sent) == sent_before
        assert rt.guard.limiter.count_last_hour() == hour_before
        still = await rt.channels.outbox.get(draft2.draft_id)
        assert still is not None and still.status == "pending"
    finally:
        await rt.db.close()


# ---------------------------------------------------------------------------
# 4. DeliveryReceipt.deferred_to_review 无阻塞回落审阅箱
# ---------------------------------------------------------------------------
async def test_deferred_receipt_falls_back_to_review_queue_without_error_trace(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        adapter = _BridgeAdapter()
        await rt.register_external_channel(adapter)
        adapter.next_receipt = DeliveryReceipt(ok=False, error="user_busy", deferred_to_review=True)
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        sid = "bridge:group:g2"
        await rt.streams.ensure_stream(sid, platform="bridge", chat_type="group", chat_name="测试群二")
        st = await rt.streams.get_stream(sid)
        assert st is not None
        before_hour = rt.guard.limiter.count_last_hour()
        delivered, err = await rt.heartflow._deliver_plans(
            stream_id=sid,
            stream=st,
            plans=[
                SpeechPlan(bubbles=["第一句", "第二句"], reply_to_msg_id="q-9"),
                SpeechPlan(bubbles=["第三句"]),
            ],
            recent=[],
            trace_id="tr_deferred_1",
            trigger_type="at_mention",
            sensor_summary="",
            recalled_refs=[],
            tool_calls=[],
            planner_raw="{}",
            direct_sender_uid="ext-uid-9",
            outbound_meta={"mention_label": "阿桥"},
        )
        assert err == "queued_for_review"
        assert delivered == ["第一句 第二句"]
        # 只尝试过一次：一条 deferred 即终止整个 plan 的后续气泡
        assert len(adapter.sent) == 1
        assert rt.guard.limiter.count_last_hour() == before_hour
        pending = await rt.channels.outbox.list_items(status="pending", platform="bridge")
        assert len(pending) == 1
        meta = pending[0].target_meta
        assert meta["mention_label"] == "阿桥"
        assert meta["reply_to_msg_id"] == "q-9"
        assert pending[0].draft_text == "第一句 第二句"
        traces = await rt.db.fetchall(
            "SELECT decision FROM thought_traces WHERE trace_id = ?", ("tr_deferred_1",)
        )
        assert all(str(t["decision"]) != "error" for t in traces)
    finally:
        await rt.db.close()


# ---------------------------------------------------------------------------
# 5. 群 @成员：跨平台 UID 解析（非数字 UID）+ 群名片 mention_label 全路径透传
# ---------------------------------------------------------------------------
async def test_group_mention_resolves_cross_platform_uid_and_group_card(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        adapter = _BridgeAdapter()
        await rt.register_external_channel(adapter)
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        sid = "bridge:group:g3"
        await rt.streams.ensure_stream(sid, platform="bridge", chat_type="group", chat_name="测试群三")
        st = await rt.streams.get_stream(sid)
        assert st is not None
        # 主身份是另一个平台（纯数字），绑定非数字 UID 到本平台后再出现本群名片
        member = await rt.persons.upsert_seen("qq", "123456", "QQ名")
        linked = await rt.persons.link_identity(member.person_id, "bridge", "ext-uid-77", nickname="桥名")
        assert linked["ok"] is True
        member = await rt.persons.upsert_seen("bridge", "ext-uid-77", "群名片阿桥", stream_id=sid)
        assert await rt.persons.resolve_platform_uid(member.person_id, "bridge") == "ext-uid-77"
        assert await rt.persons.resolve_platform_uid(member.person_id, "qq") == "123456"

        outbound = {"source": "test"}
        delivered, err = await rt.heartflow._deliver_plans(
            stream_id=sid,
            stream=st,
            plans=[SpeechPlan(bubbles=["你好"], mention_person_id=member.person_id)],
            recent=[{"person_id": member.person_id}],
            trace_id="tr_mention_1",
            trigger_type="at_mention",
            sensor_summary="",
            recalled_refs=[],
            tool_calls=[],
            planner_raw="{}",
            direct_sender_uid="ext-uid-1",
            outbound_meta=outbound,
        )
        assert err == ""
        assert len(adapter.sent) == 1
        call = adapter.sent[0]
        assert call["mention_uid"] == "ext-uid-77"
        assert call["meta"]["mention_label"] == "群名片阿桥"
        assert call["text"] == "你好"
        assert delivered == ["@群名片阿桥 你好"]
        # 不得原地修改调用方传入的 outbound_meta
        assert outbound == {"source": "test"}

        # 走审阅箱的路径：target_meta 同时带 mention_uid 与 mention_label
        adapter.review = True
        delivered2, err2 = await rt.heartflow._deliver_plans(
            stream_id=sid,
            stream=st,
            plans=[SpeechPlan(bubbles=["审阅草稿"], mention_person_id=member.person_id)],
            recent=[{"person_id": member.person_id}],
            trace_id="tr_mention_2",
            trigger_type="at_mention",
            sensor_summary="",
            recalled_refs=[],
            tool_calls=[],
            planner_raw="{}",
            direct_sender_uid="ext-uid-1",
            outbound_meta={"source": "test"},
        )
        assert err2 == "queued_for_review"
        assert delivered2 == ["审阅草稿"]
        pending = await rt.channels.outbox.list_items(status="pending", platform="bridge")
        meta = pending[0].target_meta
        assert meta["mention_uid"] == "ext-uid-77"
        assert meta["mention_label"] == "群名片阿桥"
    finally:
        await rt.db.close()


# ---------------------------------------------------------------------------
# 6. 复读机 / 主动唤醒门控（通道可禁用，且不得绕过审阅箱）
# ---------------------------------------------------------------------------
async def test_repeater_and_unprompted_wake_respect_adapter_gates(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        adapter = _BridgeAdapter(allow_repeat=False, allow_wake=False)
        await rt.register_external_channel(adapter)
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.quiet_hours_enabled = False
        rt.heartflow._repeat_rng = SimpleNamespace(random=lambda: 0.0)
        rt.config.app.heartflow.repeater_probability = 1.0
        sid = "bridge:group:g4"
        await rt.streams.ensure_stream(sid, platform="bridge", chat_type="group", chat_name="测试群四")
        st = await rt.streams.get_stream(sid)
        assert st is not None
        now_ms = int(__import__("time").time() * 1000)
        rt.heartflow._repeat_window[sid] = [
            {"uid": "p_a", "text": "好耶", "at": now_ms - 1000},
            {"uid": "p_b", "text": "好耶", "at": now_ms - 500},
        ]
        ev = SimpleNamespace(content_text="好耶")
        person = SimpleNamespace(person_id="p_c")
        hit = await rt.heartflow._maybe_repeat(st, ev, person, now_ms=now_ms)
        assert hit is None and len(adapter.sent) == 0

        # 允许复读但通道走审阅箱：同样不得绕过审阅箱直发
        adapter.allow_repeat = True
        adapter.review = True
        hit2 = await rt.heartflow._maybe_repeat(st, ev, person, now_ms=now_ms)
        assert hit2 is None and len(adapter.sent) == 0

        # 两者都放行时才允许 0-Token 复读
        adapter.review = False
        hit3 = await rt.heartflow._maybe_repeat(st, ev, person, now_ms=now_ms)
        assert hit3 == {"text": "好耶"} and len(adapter.sent) == 1

    finally:
        await rt.db.close()


async def test_group_ingress_blocks_name_and_followup_wake_when_adapter_disallows(tmp_path: Path) -> None:
    from app.schemas import UnifiedMessageEvent

    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        adapter = _BridgeAdapter(allow_wake=False)
        await rt.register_external_channel(adapter)
        sid = "bridge:group:g6"
        await rt.streams.ensure_stream(sid, platform="bridge", chat_type="group", chat_name="测试群六")
        bot_name = str(rt.config.app.persona.name or "小索")
        ev = UnifiedMessageEvent(
            msg_id="m_wake_1",
            stream_id=sid,
            platform="bridge",
            chat_type="group",
            chat_name="测试群六",
            sender_uid="u_wake_1",
            sender_name="甲",
            content_text=f"{bot_name} 在吗",
            created_at=int(__import__("time").time() * 1000),
        )
        await rt.heartflow.on_incoming_event(ev)
        # 通道不允许主动唤醒：叫名字不得排期回合（消息仍正常入库）
        assert rt.heartflow._pending_direct_meta.get(sid) is None
        assert rt.heartflow._debounce_tasks.get(sid) is None
        row = await rt.db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE stream_id = ?", (sid,))
        assert int(row["c"]) >= 1

        # 允许主动唤醒时，同一句话会进入 name_mention 防抖回合
        adapter.allow_wake = True
        ev2 = ev.model_copy(update={"msg_id": "m_wake_2", "content_text": f"{bot_name} 在吗"})
        await rt.heartflow.on_incoming_event(ev2)
        meta = rt.heartflow._pending_direct_meta.get(sid)
        assert meta is not None and meta.get("trigger") == "name_mention"
        task = rt.heartflow._debounce_tasks.pop(sid, None)
        if task is not None:
            task.cancel()
    finally:
        await rt.db.close()


# ---------------------------------------------------------------------------
# 7. queued_for_review 早返不提前提交 HotSession
# ---------------------------------------------------------------------------
async def test_queued_for_review_returns_before_hot_session_commit() -> None:
    calls: list[str] = []

    class Dummy(TurnCompletionMixin):
        def __init__(self) -> None:
            self._stream_send_locks: dict[str, asyncio.Lock] = {}
            self._last_followup_spoke_at: dict[str, int] = {}
            self.guard = SimpleNamespace(can_send=lambda *a, **k: SimpleNamespace(allowed=True, reason=""))
            self.streams = SimpleNamespace(db=None, mark_checked=self._mark)
            self.recall = SimpleNamespace(indexer=SimpleNamespace(bump_cited=self._bump), self_notes=None)
            self.traces: list[dict[str, Any]] = []

        @staticmethod
        def _get_stream_lock(pool: dict[str, asyncio.Lock], stream_id: str) -> asyncio.Lock:
            lock = pool.get(stream_id)
            if lock is None:
                lock = asyncio.Lock()
                pool[stream_id] = lock
            return lock

        async def _deliver_plans(self, **kwargs: Any) -> tuple[list[str], str]:
            calls.append("deliver")
            return ["草稿正文"], "queued_for_review"

        async def _mark(self, *_a: Any, **_k: Any) -> None:
            return None

        async def _bump(self, *_a: Any, **_k: Any) -> None:
            return None

        async def _record_trace(self, **kwargs: Any) -> None:
            self.traces.append(kwargs)

        def _log(self, *_a: Any, **_k: Any) -> None:
            return None

        def _schedule_background_compaction(self, *_a: Any, **_k: Any) -> None:
            return None

    dummy = Dummy()

    async def _commit(**_k: Any) -> None:
        calls.append("commit_hot")

    async def _mood() -> None:
        calls.append("apply_mood")

    def _invalidate(_reason: str) -> None:
        calls.append("invalidate")

    res = await dummy._deliver_turn_final(
        "bridge:group:g5",
        stream=SimpleNamespace(platform="bridge", chat_type="group"),
        trace_id="tr_qfr",
        trigger_type="at_mention",
        direct_person_id="p_1",
        direct_sender_uid="ext-uid-1",
        direct_is_owner=False,
        focus_msg_id="",
        focus_msg_ids=None,
        sensor_summary="",
        thread_context=None,
        outbound_meta=None,
        turn_t0=0.0,
        is_direct=True,
        is_public_thread=False,
        must_reply=False,
        recent=[],
        ctx=SimpleNamespace(trace_calls=[], searched_memory_ids=()),
        decision=PlannerDecision(action="speak", speech_plan=SpeechPlan(bubbles=["草稿正文"])),
        planner_raw="",
        recalled_ids=[],
        used_refs=[],
        use_hot_session=True,
        planner_focus_ids=None,
        quote_map={},
        bot_person_ids=set(),
        commit_hot_turn=_commit,
        apply_mood_now=_mood,
        invalidate_hot_on_abort=_invalidate,
        plans=[SpeechPlan(bubbles=["草稿正文"])],
        state_snapshot=None,
    )
    assert res["decision"] == "drafted"
    assert calls == ["deliver"]
    assert dummy.traces and dummy.traces[0]["decision"] == "drafted"
