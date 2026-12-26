from __future__ import annotations

import time

import pytest

from app.brain.turn_ingress import followup_debounce_delay
from app.runtime import SoulFlowRuntime
from app.schemas import UnifiedMessageEvent


def test_followup_debounce_delay_extends_past_cooldown():
    base = 3.2
    # 22:29:59 回了 followup，+1.76s 有人接话：5s 冷却还剩 3.24s，不能按 3.2s 就开跑。
    assert followup_debounce_delay(
        base, now_ms=10_000 + 1_760, last_followup_spoke_at=10_000, min_gap_sec=5
    ) == pytest.approx(3.39)
    # 冷却已经结束后到达：保持正常防抖延迟。
    assert followup_debounce_delay(
        base, now_ms=10_000 + 5_000, last_followup_spoke_at=10_000, min_gap_sec=5
    ) == base
    # 没开冷却 / 没回过 followup：保持正常防抖延迟。
    assert followup_debounce_delay(base, now_ms=5_000, last_followup_spoke_at=0, min_gap_sec=5) == base
    assert followup_debounce_delay(base, now_ms=5_000, last_followup_spoke_at=4_000, min_gap_sec=0) == base


@pytest.mark.asyncio
async def test_followup_inside_cooldown_is_scheduled_not_dropped(tmp_path):
    """刚回完 followup，冷却窗口内有人接话：仍要排一个防抖回合，不能像旧逻辑那样直接 silent drop。"""
    rt = SoulFlowRuntime(tmp_path / "rt_fu_cd")
    await rt.start()
    try:
        sid = "qq:group:77001"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="测试群")
        now = int(time.time() * 1000)
        await rt.db.execute("UPDATE chat_streams SET last_spoke_at = ? WHERE stream_id = ?", (now - 1000, sid))
        rt.heartflow._last_followup_spoke_at[sid] = now - 1000
        rt.config.app.heartflow.focus_followup_sec = 40
        rt.config.app.heartflow.followup_min_gap_sec = 5
        rt.config.app.heartflow.fast_debounce_ms = 2000
        ev = UnifiedMessageEvent(
            msg_id="ob_fu_cd",
            stream_id=sid,
            platform="qq",
            chat_type="group",
            chat_name="测试群",
            sender_uid="20001",
            sender_name="群友A",
            is_self=False,
            is_owner=False,
            content_text="刚答完接一句",
            created_at=now,
        )
        await rt.heartflow.on_incoming_event(ev)
        task = rt.heartflow._debounce_tasks.get(sid)
        assert task is not None and not task.done(), "冷却期内的接话必须排期，不能被直接丢掉"
        meta = rt.heartflow._pending_direct_meta.get(sid) or {}
        assert meta.get("trigger") == "followup" and meta.get("msg_id") == "ob_fu_cd"
    finally:
        await rt.stop()
