from __future__ import annotations

from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.adapters.qq_onebot.media import OneBotMediaParser
from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.guard.delivery_guard import DeliveryGuard
from app.guard.rate_limiter import RateLimiter
from app.guard.risk_breaker import RiskBreaker
from app.plugins.qq_tools import register_qq_tools
from app.plugins.registry import ToolContext, ToolRegistry
from app.schemas import UnifiedMessageEvent


async def test_content_firewall_blocks_malicious_urls_and_large_files(tmp_path):
    cm = ConfigManager(tmp_path)
    fw = ContentFirewall(cm)
    parser = OneBotMediaParser(fw, self_account_id="99999")

    txt, is_at, _ = parser.parse_segments(
        [
            {"type": "at", "data": {"qq": "99999"}},
            {"type": "text", "data": {"text": "快看 http://192.168.1.8/phish 和 https://bit.ly/3xyz"}},
            {"type": "file", "data": {"file": "crack.exe", "file_size": 1024}},
            {"type": "file", "data": {"file": "huge.zip", "file_size": 50 * 1024 * 1024}},
        ]
    )
    assert is_at is True
    assert "http://192.168.1.8" not in txt
    assert "bit.ly" not in txt
    assert "[已拦截可疑链接]" in txt
    assert "[已拦截高风险文件: crack.exe]" in txt
    assert "[已拦截大文件(50.0MB): huge.zip]" in txt


def test_followup_recheck_honours_hourly_cap_and_breaker(tmp_path):
    """一轮多气泡/表情包必须逐条复检：同轮不再吃 cooldown，但小时上限与熔断立刻生效。"""
    cm = ConfigManager(tmp_path)
    cm.app.guard.quiet_hours_enabled = False
    cm.app.guard.global_cooldown_sec = 30
    cm.app.guard.group_cooldown_sec = 30
    cm.app.guard.max_replies_per_hour = 2
    breaker = RiskBreaker()
    guard = DeliveryGuard(cm, breaker, RateLimiter())

    assert guard.can_send("qq:group:1", platform="qq", chat_type="group", is_direct_trigger=True).allowed
    guard.record_sent("qq:group:1", "qq")
    # 第二条气泡：cooldown 不再拦（同一轮），允许继续
    assert guard.can_send_followup("qq:group:1", platform="qq", chat_type="group").allowed
    guard.record_sent("qq:group:1", "qq")
    # 第三条：小时上限已到 -> 必须拦下
    blocked = guard.can_send_followup("qq:group:1", platform="qq", chat_type="group")
    assert blocked.allowed is False and blocked.reason == "hourly_rate_limit"

    # 中途熔断立刻停发
    breaker.trigger("test_risk", duration_sec=60)
    tripped = guard.can_send_followup("qq:group:2", platform="qq", chat_type="group")
    assert tripped.allowed is False and tripped.reason.startswith("risk_breaker")

    # 网页控制台不受 QQ 风控限制（仅受暂停开关约束）
    assert guard.can_send_followup("web:main", platform="web", chat_type="web").allowed


async def test_risk_breaker_and_qq_tools_approvals(tmp_path):
    cm = ConfigManager(tmp_path)
    cm.app.onebot.account_id = "99999"
    cm.app.onebot.owner_ids = ["10001"]
    cm.app.guard.quiet_hours_enabled = False

    fw = ContentFirewall(cm)
    breaker = RiskBreaker()
    limiter = RateLimiter()
    guard = DeliveryGuard(cm, breaker, limiter)
    events: list[UnifiedMessageEvent] = []

    async def on_ev(ev: UnifiedMessageEvent):
        events.append(ev)

    adapter = QQOneBotAdapter(cm, fw, breaker, on_event=on_ev)
    adapter.online = True

    # Simulate group_ban risk notice -> trips circuit breaker
    await adapter.handle_raw_event_for_test(
        {"post_type": "notice", "notice_type": "group_ban", "user_id": "99999", "group_id": "555"}
    )
    assert breaker.is_tripped() is True
    g_res = guard.can_send("qq:group:555", platform="qq", chat_type="group")
    assert g_res.allowed is False
    assert "risk_breaker" in g_res.reason

    # Clear breaker and test qq_read_history / qq_read_profile with mocked OneBot request
    breaker.clear()
    async def fake_request(action, params):
        if action == "get_group_msg_history":
            return {
                "messages": [
                    {"time": 1700000000, "message_seq": 10, "sender": {"user_id": "10002", "nickname": "群友A"}, "message": "看看 https://evil.example.com/a"}
                ]
            }
        if action == "get_stranger_info":
            return {"nickname": "路人甲", "sex": "male", "age": 22, "long_nick": "摸鱼第一名"}
        return {}

    adapter.request = fake_request  # type: ignore[method-assign]
    reg = ToolRegistry()
    mentions: dict[str, float] = {}
    approvals: dict[str, dict] = {}
    register_qq_tools(
        reg,
        config=cm,
        firewall=fw,
        get_onebot=lambda: adapter,
        recent_mentions=mentions,
        pending_approvals=approvals,
    )

    grp_ctx = ToolContext(stream_id="qq:group:555", platform="qq", chat_type="group", sender_uid="10002", person_id="p1")
    # Cross-session private history read rejected from group
    denied = await reg.execute("qq_read_history", {"userId": "10001"}, grp_ctx)
    assert denied["ok"] is False

    hist = await reg.execute("qq_read_history", {"count": 5}, grp_ctx)
    assert hist["ok"] is True
    assert "[链接]" in hist["messages"][0]["text"]
    assert "evil.example.com" not in hist["messages"][0]["text"]

    # Stranger profile requires confirmation first (keyed by opaque apr_* ID, not raw QQ ID)
    prof_wait = await reg.execute("qq_read_profile", {"userId": "55667788"}, grp_ctx)
    assert prof_wait["ok"] is False
    assert prof_wait["status"] == "needs_confirmation"
    assert "55667788" not in approvals
    assert any(k.startswith("apr_") and v.get("target_uid") == "55667788" for k, v in approvals.items())

    mentions["55667788"] = 9999999999.0
    prof_ok = await reg.execute("qq_read_profile", {"userId": "55667788"}, grp_ctx)
    assert prof_ok["ok"] is True
    assert prof_ok["nickname"] == "路人甲"


async def test_qq_anti_risk_disk_cache_and_action_failure_without_attach_state(tmp_path):
    import json
    from app.adapters.qq_onebot.cache import OneBotLazyCache
    from app.adapters.qq_onebot.client import QQOneBotAdapter
    from app.config import ConfigManager
    from app.guard.content_firewall import ContentFirewall
    from app.guard.risk_breaker import RiskBreaker

    # 1. Persistent contacts cache survives restart & stays fresh for 12h
    cache_file = tmp_path / "data" / "qq_contacts_cache.json"
    c1 = OneBotLazyCache(cache_file=cache_file, friends_ttl_sec=43200)
    c1.update_friends([{"user_id": "10001", "nickname": "阿明", "remark": "大明"}], self_id="99999")
    assert cache_file.exists()

    c2 = OneBotLazyCache(cache_file=cache_file, friends_ttl_sec=43200)
    assert c2.has_fresh_friends("99999") is True
    assert c2.friend_name("10001") == "大明 (阿明)"

    # 2. A failed OneBot action rejects its waiter without entering the retired attach pause state
    cm = ConfigManager(tmp_path)
    cm.app.onebot.account_id = "99999"

    async def _noop_ev(ev):
        return None

    adapter = QQOneBotAdapter(cm, ContentFirewall(cm), RiskBreaker(), on_event=_noop_ev)
    adapter.online = True
    loop = __import__("asyncio").get_running_loop()
    fut = loop.create_future()
    adapter._pending["echo_1"] = fut
    await adapter._handle_raw_text(
        json.dumps({"status": "failed", "retcode": 1200, "message": "selected_account_offline", "echo": "echo_1"})
    )
    assert fut.done() and fut.exception() is not None
    assert adapter.online is True
    assert not hasattr(adapter, "_attach_paused")
    assert not hasattr(adapter, "attach_service")


async def test_attach_injection_mode_is_removed_and_normalized_to_forward():
    """Anchor/OneBot only: the legacy QQ desktop-injection mode has no runtime surface."""
    from pathlib import Path
    from app.adapters.qq_onebot.client import QQOneBotAdapter
    from app.config import OneBotConfig

    assert OneBotConfig(connection_mode="attach").connection_mode == "forward"
    assert OneBotConfig(connection_mode="WeIrD").connection_mode == "forward"
    assert OneBotConfig(connection_mode="reverse").connection_mode == "reverse"
    assert "attach_service" not in __import__("inspect").signature(QQOneBotAdapter.__init__).parameters
    repo = Path(__file__).resolve().parents[1]
    assert not (repo / "app" / "adapters" / "qq_attach.py").exists()
    assert not (repo / "scripts" / "qq_attach_bridge.mjs").exists()


async def test_send_message_timeout_error_and_trace_uniqueness(tmp_path, monkeypatch):
    """asyncio.TimeoutError() str() 为空时，不得导致 DeliveryReceipt.error 为空或 thought_traces 主键冲突。"""
    import asyncio
    import time
    from app.llm.gateway import LLMResponse
    from app.runtime import SoulFlowRuntime
    from app.schemas import DeliveryReceipt

    cm = ConfigManager(tmp_path)

    async def _noop(ev):
        return None

    adapter = QQOneBotAdapter(cm, ContentFirewall(cm), RiskBreaker(), on_event=_noop)
    adapter.online = True

    async def _timeout_request(action, params):
        raise asyncio.TimeoutError()

    adapter.request = _timeout_request  # type: ignore[method-assign]
    receipt = await adapter.send_message("qq:group:123456", "hi")
    assert receipt.ok is False
    assert receipt.error == "TimeoutError"

    # Full HeartFlow path with a handler returning DeliveryReceipt(ok=False, error="")
    rt = SoulFlowRuntime(tmp_path)

    async def _noop_async(*a, **kw):
        return None

    monkeypatch.setattr(rt.qq_adapter, "start", _noop_async)
    monkeypatch.setattr(rt.qq_adapter, "stop", _noop_async)
    await rt.start()
    try:
        async def _fail_send(stream_id, text, reply_to_msg_id="", mention_uid=""):
            return DeliveryReceipt(ok=False, error="")

        rt.heartflow.send_handlers["qq"] = _fail_send

        async def _fake_complete(role, messages, **kwargs):
            if role == "planner":
                return LLMResponse(content="回一句测试")
            return LLMResponse(content='["好啊"]')

        rt.router.is_ready = lambda role: True  # type: ignore[method-assign]
        rt.router.complete = _fake_complete  # type: ignore[method-assign]
        # Runtime owns a separate ConfigManager; disable quiet hours on the live instance so
        # this delivery test is deterministic across the midnight boundary.
        rt.config.app.guard.quiet_hours_enabled = False
        cm.app.guard.quiet_hours_enabled = False

        ev = UnifiedMessageEvent(
            msg_id="ob_90001",
            platform="qq",
            chat_type="group",
            stream_id="qq:group:123456",
            sender_uid="10001",
            sender_name="tester",
            content_text="[@我] 测一下",
            is_at_bot=True,
            created_at=int(time.time() * 1000),
        )
        await rt.heartflow.on_incoming_event(ev)
        res = await rt.heartflow.process_stream_turn("qq:group:123456", trigger_type="at_mention")
        assert res["decision"] == "error"
        assert res["reason"] == "delivery_failed"
        rows = await rt.db.fetchall(
            "SELECT decision, expressor_out FROM thought_traces WHERE stream_id = ?",
            ("qq:group:123456",),
        )
        assert len(rows) == 1
        assert rows[0]["decision"] == "error"
        assert rows[0]["expressor_out"] == "delivery_failed:delivery_failed"
    finally:
        await rt.stop()
