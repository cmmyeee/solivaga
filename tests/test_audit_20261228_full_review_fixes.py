"""Regression tests for 2026-12-28 full-project audit P1 fixes."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.adapters.napuketto import NapukettoService
from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.brain.autonomy import IntentionStore
from app.brain.planner_parser import ParseEnvironment, parse_plain_chat_output
from app.config import ConfigManager
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.memory.person_fact_rules import normalize_slot_key
from app.memory.person_store import PersonStore
from app.memory.thread_cluster import _MEDIA_PLACEHOLDER_RE
from app.memory.vault import MemoryVault
from app.plugins.memory_tools.history import build_history_handlers
from app.plugins.memory_tools.search import build_search_handlers
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime


def test_media_placeholder_regex_no_redos():
    t0 = time.perf_counter()
    _MEDIA_PLACEHOLDER_RE.search("[图片" + "a" * 200)
    assert time.perf_counter() - t0 < 0.1


def test_normalize_slot_key_no_like_dislike_inversion():
    assert normalize_slot_key("preference", "like", "喜欢猫") != "dislike:猫"
    assert not normalize_slot_key("preference", "like", "喜欢猫").startswith("dislike")
    assert normalize_slot_key("preference", "hate_food", "不吃香菜").startswith("dislike")
    assert normalize_slot_key("preference", "me", "喜欢猫").startswith("me")


def test_napuketto_detach_prevents_atexit_kill(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    svc = NapukettoService(cfg)
    sentinel = object()
    svc._proc = sentinel  # type: ignore[assignment]
    svc.detach_owned_process()
    assert svc._proc is None


async def test_require_manual_confirm_blocks_overwrite_of_confirmed_slot(tmp_path: Path):
    (tmp_path / "data" / "memory").mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "data" / "memory")
        persons = PersonStore(db, vault)
        p = await persons.upsert_seen("qq", "1001", "小明")
        await persons.upsert_fact(
            person_id=p.person_id,
            category="identity",
            slot_key="role",
            content="计算机系在读大学生",
            visibility="stream:qq:group:1",
            source_stream="qq:group:1",
            confidence=0.95,
            require_manual_confirm=False,
        )
        await persons.upsert_fact(
            person_id=p.person_id,
            category="identity",
            slot_key="role",
            content="互联网创业公司老板",
            visibility="stream:qq:group:1",
            source_stream="qq:group:1",
            confidence=0.80,
            require_manual_confirm=True,
        )
        rows = await db.fetchall(
            "SELECT status, content FROM person_facts WHERE person_id = ? AND category = 'identity'",
            (p.person_id,),
        )
        by_status = {r["status"]: r["content"] for r in rows}
        assert by_status.get("confirmed") == "计算机系在读大学生"
        assert by_status.get("tentative") == "互联网创业公司老板"
    finally:
        await db.close()


def test_plain_at_bracket_resolves_person_ref():
    env = ParseEnvironment(
        platform="qq",
        person_refs={"小王": "p_abc123"},
    )
    res = parse_plain_chat_output("[@小王] 你好呀", env)
    assert res.decision is not None
    assert res.decision.speech_plan is not None
    assert res.decision.speech_plan.mention_person_id == "p_abc123"


async def test_group_ban_lift_does_not_trip_risk_breaker(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.app.onebot.account_id = "99999"
    cfg.app.onebot.enabled = True
    breaker_calls: list[str] = []

    class _Breaker:
        def trigger(self, reason: str, duration_sec: int = 1800) -> None:
            breaker_calls.append(reason)

    adapter = QQOneBotAdapter(cfg, ContentFirewall(cfg), _Breaker(), on_event=AsyncMock())  # type: ignore[arg-type]
    await adapter.handle_raw_event_for_test(
        {
            "post_type": "notice",
            "notice_type": "group_ban",
            "sub_type": "lift_ban",
            "user_id": "99999",
            "group_id": "12345",
            "duration": 0,
        }
    )
    assert breaker_calls == []


async def test_napuketto_boot_key_changes_when_account_runtime_restarts(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.app.onebot.engine_mode = "napuketto"
    cfg.app.onebot.account_id = "88888"
    droot = tmp_path / "napuketto" / "data"
    acct_dir = droot / "88888"
    acct_dir.mkdir(parents=True, exist_ok=True)
    (droot / "supervisor.json").write_text('{"pid": 100, "startedAt": 1}', encoding="utf-8")
    (acct_dir / "runtime.json").write_text('{"pid": 200, "startedAt": 10}', encoding="utf-8")

    class _Breaker:
        def trigger(self, *a, **k):
            pass

    adapter = QQOneBotAdapter(cfg, ContentFirewall(cfg), _Breaker(), on_event=AsyncMock())  # type: ignore[arg-type]
    k1 = adapter._probe_napuketto_boot_key()
    (acct_dir / "runtime.json").write_text('{"pid": 300, "startedAt": 20}', encoding="utf-8")
    k2 = adapter._probe_napuketto_boot_key()
    assert k1 != k2


async def test_chat_history_get_msg_blocks_cross_stream_message(tmp_path: Path):
    (tmp_path / "data" / "memory").mkdir(parents=True, exist_ok=True)
    cfg = ConfigManager(tmp_path)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        from app.memory.indexer import MemoryIndexer

        indexer = MemoryIndexer(db)

        class _Bot:
            online = True

            async def request(self, action, params):
                return {
                    "message_type": "private",
                    "user_id": 777777,
                    "message": "秘密私聊内容",
                    "time": int(time.time()),
                    "sender": {"user_id": 777777, "nickname": "主人"},
                }

        env = SimpleNamespace(
            config=cfg,
            vault=MemoryVault(tmp_path / "data" / "memory"),
            indexer=indexer,
            self_notes=None,
            artifacts=None,
            persons=None,
            persona_store=None,
            self_timeline=None,
            self_model=None,
            proposal_store=None,
            compaction=None,
            get_onebot=lambda: _Bot(),
            firewall=None,
            router=None,
            intentions=None,
            on_memory_mutated=None,
            _notify_memory_mutated=AsyncMock(),
            _v2_memory_enabled=lambda: True,
            _private_self_policy=lambda: "block",
            _known_person_names=AsyncMock(return_value=set()),
            _bot_self_name=lambda: "bot",
            _private_self_write_check=lambda *a, **k: (True, ""),
            _write_knowledge_memory=AsyncMock(),
            _memory_visible_here=lambda *a, **k: True,
            _legacy_visible_here=lambda *a, **k: True,
            _try_write_knowledge_memory=AsyncMock(),
        )
        handlers = build_history_handlers(env)
        ctx = ToolContext(
            stream_id="qq:group:11111",
            platform="qq",
            chat_type="group",
            sender_uid="1002",
            person_id="p_1002",
            is_owner=False,
        )
        res = await handlers["handle_chat_history_read"]({"msg_id": "ob_12345"}, ctx)
        assert "秘密私聊内容" not in str(res)
    finally:
        await db.close()


async def test_memory_search_hides_self_notes_in_group_and_non_owner_dm(tmp_path: Path):
    (tmp_path / "data" / "memory").mkdir(parents=True, exist_ok=True)
    cfg = ConfigManager(tmp_path)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        await db.execute(
            "INSERT INTO self_notes (note_id, narrative, trigger_text, weight, archived, created_at, last_used_at, updated_at) "
            "VALUES ('sn1', '主人告诉我秘密计划', '秘密计划', 1.0, 0, 1, 1, 1)"
        )
        self_notes = SimpleNamespace(db=db)
        env = SimpleNamespace(
            config=cfg,
            vault=MemoryVault(tmp_path / "data" / "memory"),
            indexer=None,
            self_notes=self_notes,
            artifacts=None,
            persons=None,
            persona_store=None,
            self_timeline=None,
            self_model=None,
            proposal_store=None,
            compaction=None,
            get_onebot=None,
            firewall=None,
            router=None,
            intentions=None,
            on_memory_mutated=None,
            _notify_memory_mutated=AsyncMock(),
            _v2_memory_enabled=lambda: False,
            _private_self_policy=lambda: "block",
            _known_person_names=AsyncMock(return_value=set()),
            _bot_self_name=lambda: "bot",
            _private_self_write_check=lambda *a, **k: (True, ""),
            _write_knowledge_memory=AsyncMock(),
            _memory_visible_here=lambda *a, **k: True,
            _legacy_visible_here=lambda *a, **k: True,
            _try_write_knowledge_memory=AsyncMock(),
        )
        handlers = build_search_handlers(env)
        # 严格隔离模式下群聊不查 self_notes；公开评论区无论是否统一池都不查 self_notes
        env.config.app.memory.strict_group_privacy = True
        grp_res = await handlers["handle_memory_search"](
            {"query": "秘密计划"},
            ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1002", person_id="p_1002", is_owner=False),
        )
        assert grp_res["self_memories"] == []
        env.config.app.memory.strict_group_privacy = False
        pub_res = await handlers["handle_memory_search"](
            {"query": "秘密计划"},
            ToolContext(stream_id="bilibili:comment:1:9:1", platform="bilibili", chat_type="public_thread", sender_uid="1002", person_id="p_1002", is_owner=False),
        )
        assert pub_res["self_memories"] == []
        web_res = await handlers["handle_memory_search"](
            {"query": "秘密计划"},
            ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="OWNER", is_owner=True),
        )
        assert len(web_res["self_memories"]) == 1
    finally:
        await db.close()


def test_intention_snapshot_excludes_private_and_web_when_requested(tmp_path: Path):
    store = IntentionStore(tmp_path)
    store.add(kind="reminder", content="私聊秘密", target_stream_id="qq:private:999")
    store.add(kind="reminder", content="网页待办", target_stream_id="web:main")
    store.add(kind="reminder", content="群里公开约定", target_stream_id="qq:group:1")
    snap = store.render_all_snapshot(limit=8, exclude_private_web=True)
    assert "群里公开约定" in snap
    assert "私聊秘密" not in snap
    assert "网页待办" not in snap


def test_approve_profile_lookup_rejects_unknown_id():
    rt = SoulFlowRuntime.__new__(SoulFlowRuntime)
    rt.pending_profile_approvals = {"apr_1": {"target_uid": "555555"}}
    rt.recent_mentions = {}
    assert rt.approve_profile_lookup("nonexistent") is False
    assert rt.approve_profile_lookup("apr_1") is True
    assert "555555" in rt.recent_mentions


async def test_outbox_discard_does_not_overwrite_sent_and_strips_id(tmp_path: Path):
    from app.channels.manager import ChannelManager

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        mgr = ChannelManager(db)
        assert mgr.outbox is not None
        d = await mgr.outbox.enqueue(
            platform="bilibili",
            stream_id="bili:comment:1",
            chat_type="public_thread",
            target_meta={},
            draft_text="hello",
        )
        await mgr.outbox.mark_sent(d.draft_id, external_msg_id="ext_1")
        res = await mgr.discard_draft(f" {d.draft_id} ")
        assert res["ok"] is False
        after = await mgr.outbox.get(d.draft_id)
        assert after is not None and after.status == "sent"
    finally:
        await db.close()


async def test_router_usage_record_failure_does_not_retry_paid_call():
    from app.config import ModelsConfig, ProviderConfig, RolesConfig
    from app.llm.router import BrainModelRouter, LLMResponse

    calls = 0

    class _GW:
        async def chat_completion(self, *a, **k):
            nonlocal calls
            calls += 1
            return LLMResponse(content="ok", prompt_tokens=10, completion_tokens=5, total_tokens=15, latency_ms=10)

    class _BadUsage:
        async def record(self, **k):
            raise RuntimeError("sqlite busy")

    cfg = SimpleNamespace(
        models=ModelsConfig(
            providers=[
                ProviderConfig(id="p_cons", label="c", base_url="https://a.example/v1", api_key="k1", model="m1"),
                ProviderConfig(id="p_plan", label="p", base_url="https://b.example/v1", api_key="k2", model="m2"),
            ],
            roles=RolesConfig(consolidator="p_cons", planner="p_plan"),
        )
    )
    router = BrainModelRouter(cfg, _GW(), _BadUsage())  # type: ignore[arg-type]
    res = await router.complete("consolidator", [{"role": "user", "content": "hi"}])
    assert res.content == "ok"
    assert calls == 1


async def test_growth_proposal_reject_blocks_already_approved(tmp_path: Path):
    from app.brain.growth_proposals import GrowthProposalStore

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        cfg = ConfigManager(tmp_path)
        store = GrowthProposalStore(db, cfg, persons=None)
        sub = await store.submit_proposal(
            kind="self_belief",
            title="t",
            summary="s",
            payload={"deltas": [{"section": "identity", "op": "add", "statement": "喜欢听音乐"}]},
            source="test",
            current_self_md="",
            bypass_evidence_gate=True,
            run_critic=False,
        )
        assert sub.get("proposal") is not None
        pid = sub["proposal"]["proposal_id"]
        await db.execute("UPDATE growth_proposals SET status = 'approved' WHERE proposal_id = ?", (pid,))
        rej = await store.reject_proposal(pid, reason="late reject")
        assert rej["ok"] is False
        row = await store.get(pid)
        assert row is not None and row["status"] == "approved"
    finally:
        await db.close()


async def test_tool_registry_enforces_context_filter_when_requested():
    from app.plugins.registry import ToolRegistry, ToolSpec

    reg = ToolRegistry()

    async def _handler(args, ctx):
        return {"ok": True}

    reg.register(
        ToolSpec(
            name="secret_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
            handler=_handler,
            context_filter=lambda _ctx: False,
        )
    )
    res = await reg.execute(
        "secret_tool",
        {},
        ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="o", person_id="O", is_owner=True),
        enforce_context_filter=True,
    )
    assert res["ok"] is False


async def test_ws_hub_broadcast_does_not_reinsert_disconnected_lock():
    from app.server.ws_hub import WSHub

    hub = WSHub()

    class _FakeWS:
        async def send_text(self, msg: str):
            pass

    ws = _FakeWS()
    hub._clients.add(ws)  # type: ignore[arg-type]
    await hub.broadcast("ping", {"ok": True})
    assert ws not in hub._client_locks

