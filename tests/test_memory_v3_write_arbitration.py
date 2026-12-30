"""Offline regression tests for V3 write arbitration and pipeline fixes."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.brain.planner_parser import ParseEnvironment, parse_plain_chat_output
from app.brain.prompt_autonomy import build_autonomy_messages
from app.brain.turn_completion import TurnCompletionMixin
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.memory.consolidator import MemoryConsolidator
from app.memory.indexer import MemoryIndexer
from app.memory.person_fact_rules import is_polluted_person_fact
from app.memory.person_store import PersonStore
from app.memory.recall import RecallBundle
from app.memory.vault import MemoryVault
from app.schemas import PlannerDecision, SelfState


class _FakeVectorIndex:
    def __init__(self) -> None:
        self.upserts: list[str] = []
        self.removed: list[str] = []

    async def upsert(self, memory_id: str, doc_text: str, **_kwargs) -> bool:
        self.upserts.append(str(memory_id))
        return True

    async def remove(self, memory_id: str) -> None:
        self.removed.append(str(memory_id))


async def _env(tmp_path):
    cm = ConfigManager(tmp_path)
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    vault = MemoryVault(tmp_path / "memory")
    persons = PersonStore(db, vault)
    indexer = MemoryIndexer(db)
    router = BrainModelRouter(cm, LLMGateway(), UsageTracker(db))
    cons = MemoryConsolidator(cm, db, vault, persons, indexer, router)
    return cm, db, vault, persons, indexer, cons


async def _seed_batch(db, persons, *, stream_id="qq:group:1", chat_type="group", texts=None, prefix="m"):
    texts = texts or [
        "我跟你们说个正事，周末约好一起打以撒，记得带手柄",
        "行，我记一下，周六晚上八点见，别迟到",
    ]
    await db.execute(
        "INSERT OR IGNORE INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES (?,?,?,?)",
        (stream_id, "qq", chat_type, "T"),
    )
    person = await persons.upsert_seen("qq", "900001", "老王")
    now = int(time.time() * 1000)
    for i, text in enumerate(texts):
        await db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
            "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (f"{prefix}{i}", stream_id, person.person_id, "老王", text, "{}", now - 700_000 + i * 1000),
        )
    return person, now


async def _run(cons, monkeypatch, *, candidates, parsed):
    async def fake_collect(*_args, **_kwargs):
        return list(candidates)

    async def fake_extract(**_kwargs):
        return dict(parsed)

    monkeypatch.setattr(cons, "_collect_similar_candidates", fake_collect)
    monkeypatch.setattr(cons, "_extract_cluster", fake_extract)
    return await cons.consolidate_threads_v2(min_idle_sec=0)


def _candidate(alias: str, memory_id: str) -> dict:
    return {"alias": alias, "memory_id": memory_id, "summary": "旧记忆", "event_ts": int(time.time() * 1000)}


def _parsed(action: str, alias: str = "", summary: str = "") -> dict:
    return {
        "mem_action": action,
        "target_alias": alias,
        "summary": summary,
        "entities": [],
        "keywords_aliases": "",
        "category": "episode",
        "importance": 0.6,
        "supersedes": [],
        "facts": [],
        "_part_pids": [],
        "_addressees": [],
    }


def test_candidate_prompt_uses_only_m0_to_m4_aliases():
    candidates = [
        {"alias": f"M{i}", "memory_id": f"mem_secret_{i}", "summary": f"候选旧事{i}", "event_ts": 1_700_000_000_000}
        for i in range(7)
    ]
    rendered = MemoryConsolidator._render_similar_candidates(candidates)
    for i in range(5):
        assert f"- M{i} " in rendered
    assert "M5" not in rendered and "M6" not in rendered
    assert "mem_secret_" not in rendered
    assert "只允许填 M0..M4" in rendered


async def test_extract_cluster_accepts_none_and_delete_without_summary(tmp_path):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        await _seed_batch(db, persons)
        msgs = await db.fetchall("SELECT * FROM raw_messages WHERE stream_id='qq:group:1' ORDER BY created_at")
        class _Router:
            def __init__(self, payload: str) -> None:
                self.payload = payload

            def is_ready(self, _role: str) -> bool:
                return True

            async def complete(self, *_args, **_kwargs):
                return SimpleNamespace(content=self.payload)

        for payload, action in (("{\"mem_action\":\"NONE\"}", "NONE"),
                                ("{\"mem_action\":\"DELETE\",\"target_alias\":\"M0\"}", "DELETE")):
            cons.router = _Router(payload)
            parsed = await cons._extract_cluster(
                stream_id="qq:group:1", chat_type="group",
                cluster={"thread_id": "t", "msgs": msgs, "ancestors": []},
                bot_pids=set(), bot_names=set(), canon_names={}, quote_map={},
                recent_active=[], existing_facts=[], self_name="S",
            )
            assert parsed is not None and parsed["mem_action"] == action
            assert "_memory_candidates" in parsed
    finally:
        await db.close()


async def test_consolidator_none_consumes_messages_without_adding_memory(tmp_path, monkeypatch):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        _, now = await _seed_batch(db, persons)
        old_id = await indexer.write_memory(
            summary="周末约好一起打以撒，记得带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", event_ts=now - 86_400_000, now_ms=now - 86_400_000,
        )
        before = int((await db.fetchone("SELECT COUNT(*) AS c FROM memories"))["c"])
        stats = await _run(
            cons, monkeypatch,
            candidates=[_candidate("M0", old_id)],
            parsed=_parsed("NONE", "M0"),
        )
        assert stats["mem_none"] == 1 and stats["memories"] == 0, stats
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories"))["c"]) == before
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}
        wm = await db.fetchone("SELECT state, pending_count FROM thread_watermarks WHERE stream_id='qq:group:1'")
        assert wm and wm["state"] == "closed" and int(wm["pending_count"] or 0) == 0
    finally:
        await db.close()


async def test_consolidator_update_supersedes_old_and_purges_fts_and_vector(tmp_path, monkeypatch):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        _, now = await _seed_batch(db, persons)
        old_id = await indexer.write_memory(
            summary="周末约好一起打以撒，记得带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", event_ts=now - 86_400_000, now_ms=now - 86_400_000,
        )
        fake_vec = _FakeVectorIndex()
        indexer.vector_index = fake_vec
        stats = await _run(
            cons, monkeypatch,
            candidates=[_candidate("M0", old_id)],
            parsed=_parsed("UPDATE", "M0", "周末约好周六晚上八点一起打以撒，大家都带手柄"),
        )
        assert stats["mem_updates"] == 1 and stats["memories"] == 1, stats
        old = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id=?", (old_id,))
        new_id = str(old["superseded_by"] or "")
        assert old["status"] == "superseded" and new_id and new_id != old_id
        new = await db.fetchone("SELECT status, summary FROM memories WHERE memory_id=?", (new_id,))
        assert new and new["status"] == "active" and "八点" in new["summary"]
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories_fts WHERE memory_id=?", (old_id,)))["c"]) == 0
        assert old_id in fake_vec.removed and new_id in fake_vec.upserts
    finally:
        await db.close()


async def test_consolidator_delete_archives_only_authorized_target(tmp_path, monkeypatch):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        _, now = await _seed_batch(db, persons)
        old_id = await indexer.write_memory(
            summary="周末约好一起打以撒，记得带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", event_ts=now - 86_400_000, now_ms=now - 86_400_000,
        )
        stats = await _run(
            cons, monkeypatch,
            candidates=[_candidate("M0", old_id)],
            parsed=_parsed("DELETE", "M0"),
        )
        assert stats["mem_deletes"] == 1 and stats["memories"] == 0, stats
        row = await db.fetchone("SELECT status FROM memories WHERE memory_id=?", (old_id,))
        assert row["status"] == "archived"
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories WHERE legacy=0"))["c"]) == 1
    finally:
        await db.close()


async def test_invalid_alias_delete_is_noop_and_update_downgrades_to_add(tmp_path, monkeypatch):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        _, now = await _seed_batch(db, persons)
        old_id = await indexer.write_memory(
            summary="周末约好一起打以撒，记得带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", event_ts=now - 86_400_000, now_ms=now - 86_400_000,
        )
        stats = await _run(
            cons, monkeypatch, candidates=[_candidate("M0", old_id)], parsed=_parsed("DELETE", "M9"),
        )
        assert stats["arbitration_rejected"] == 1 and stats["mem_deletes"] == 0
        assert (await db.fetchone("SELECT status FROM memories WHERE memory_id=?", (old_id,)))["status"] == "active"
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories"))["c"]) == 1
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}

        # 新一批 UPDATE 使用了不存在的 alias：安全降级为 ADD，旧条保持 active。
        await _seed_batch(db, persons, prefix="n", texts=[
            "还有一件事，周六晚上八点以撒联机改到九点了",
            "行，九点我肯定到，还是老地方见",
        ])
        stats2 = await _run(
            cons, monkeypatch, candidates=[_candidate("M0", old_id)],
            parsed=_parsed("UPDATE", "M9", "周六晚上八点以撒联机改到九点，大家还是带手柄"),
        )
        assert stats2["memories"] == 1 and stats2["arbitration_rejected"] == 1, stats2
        old = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id=?", (old_id,))
        assert old["status"] == "active" and old["superseded_by"] is None
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories WHERE status='active'"))["c"]) == 2
    finally:
        await db.close()


async def test_unified_mode_allows_cross_stream_update_and_supersedes_old(tmp_path, monkeypatch):
    cm, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        assert cm.app.memory.unified_memory_pool is True and cm.app.memory.strict_group_privacy is False
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES ('web:main','web','web','W')"
        )
        other = await indexer.write_memory(
            summary="在网页看的新闻：周末约好打以撒带手柄",
            category="episode", source_scope="chat", visibility="owner_only",
            stream_id="web:main", event_ts=int(time.time() * 1000) - 86_400_000,
        )
        await _seed_batch(db, persons)
        stats = await _run(
            cons, monkeypatch,
            candidates=[_candidate("M0", other)],
            parsed=_parsed("UPDATE", "M0", "群里补充确认：周末周六晚上八点打以撒，大家都带手柄"),
        )
        assert stats["mem_updates"] == 1 and stats["memories"] == 1, stats
        old = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id=?", (other,))
        assert old["status"] == "superseded" and old["superseded_by"], "cross-stream UPDATE must supersede old row"
    finally:
        await db.close()


async def test_unauthorized_other_group_target_denied_in_strict_mode(tmp_path, monkeypatch):
    cm, db, _, persons, indexer, cons = await _env(tmp_path)
    cm.app.memory.strict_group_privacy = True
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES ('qq:group:other','qq','group','O')"
        )
        other = await indexer.write_memory(
            summary="另一个群里约好周末打以撒带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:other",
            stream_id="qq:group:other", event_ts=int(time.time() * 1000) - 86_400_000,
        )
        await _seed_batch(db, persons)
        stats = await _run(
            cons, monkeypatch, candidates=[_candidate("M0", other)], parsed=_parsed("DELETE", "M0"),
        )
        assert stats["mem_deletes"] == 0 and stats["arbitration_rejected"] == 1, stats
        assert (await db.fetchone("SELECT status FROM memories WHERE memory_id=?", (other,)))["status"] == "active"
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories"))["c"]) == 1
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}

        # 新一批 UPDATE 指向他群记忆：拒绝覆盖，降级为安全 ADD，他群旧条不动。
        await db.execute("DELETE FROM thread_watermarks")
        await _seed_batch(db, persons, prefix="n", texts=[
            "刚才说的周末以撒联机，我已经把时间记错了，应该是周日下午",
            "好，那就周日下午，大家记得带手柄来",
        ])
        stats2 = await _run(
            cons, monkeypatch, candidates=[_candidate("M0", other)],
            parsed=_parsed("UPDATE", "M0", "群里纠正为周日下午打以撒，大家带手柄"),
        )
        assert stats2["memories"] == 1 and stats2["arbitration_rejected"] == 1, stats2
        old = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id=?", (other,))
        assert old["status"] == "active" and old["superseded_by"] is None
        assert int((await db.fetchone("SELECT COUNT(*) AS c FROM memories WHERE status='active'"))["c"]) == 2
    finally:
        await db.close()


async def test_mem_action_target_cannot_be_real_memory_id(tmp_path, monkeypatch):
    _, db, _, persons, indexer, cons = await _env(tmp_path)
    try:
        _, now = await _seed_batch(db, persons)
        old_id = await indexer.write_memory(
            summary="周末约好一起打以撒，记得带手柄",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", event_ts=now - 86_400_000, now_ms=now - 86_400_000,
        )
        stats = await _run(
            cons, monkeypatch, candidates=[_candidate("M0", old_id)],
            parsed=_parsed("UPDATE", old_id, "周末约好周六晚上八点一起打以撒，大家都带手柄"),
        )
        assert stats["memories"] == 1 and stats["arbitration_rejected"] == 1, stats
        old = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id=?", (old_id,))
        assert old["status"] == "active" and old["superseded_by"] is None
    finally:
        await db.close()


def test_banter_and_question_fact_rejected():
    assert is_polluted_person_fact("identity", "game_skill", "自称是1400小时玩家") is True
    assert is_polluted_person_fact("preference", "game_fav:围棋", "下围棋偷看算不算作弊？") is True
    assert is_polluted_person_fact("preference", "drink_fav:咖啡", "喜欢喝冰美式") is False


def test_autonomy_prompt_renders_self_notes_and_drops_dead_trace_lines(tmp_path):
    cm = ConfigManager(tmp_path)
    from app.brain.prompt_builder import PromptBuilder

    recall = RecallBundle(self_notes=[{"narrative": "我最近学会了先停一下再回复", "source_stream": "qq:group:1"}])
    msgs = build_autonomy_messages(
        PromptBuilder(cm)._runtime_env(),
        self_state=SelfState(mood_label="安静"),
        recall=recall,
        intentions_snapshot="",
        candidate_streams=[],
        recent_traces=[{"decision": "speak", "stream_id": "s", "planner_out": "死变量不该出现"}],
    )
    user = str(msgs[1]["content"])
    assert "【近期自我心得】" in user and "先停一下再回复" in user
    assert "死变量不该出现" not in user


def test_planner_parser_accepts_self_note_refs():
    env = ParseEnvironment(injected_self_note_ids=frozenset({"note_abc123"}))
    result = parse_plain_chat_output("好的 [mem:self:note_abc123]", env)
    assert result.decision.used_self_note_ids == ["note_abc123"]
    assert "mem:self" not in (result.decision.speech_plan.bubbles[0] if result.decision.speech_plan else "")


async def test_hot_delta_turn_completion_does_not_reuse_stale_recalled_refs():
    class _Dummy(TurnCompletionMixin):
        def __init__(self) -> None:
            self.recall = SimpleNamespace(self_notes=None)
            self._state_lock = asyncio.Lock()
            self.self_core = SimpleNamespace(
                state=SelfState(),
                apply_delta=self._apply_delta,
            )
            self.streams = SimpleNamespace(mark_checked=self._mark_checked)
            self.captured: dict = {}

        async def _apply_delta(self, *_a, **_k):
            return None

        async def _mark_checked(self, *_a, **_k):
            return None

        def _log(self, *_a, **_k):
            return None

        async def _emit(self, *_a, **_k):
            return None

        async def _record_trace(self, **kwargs):
            self.captured = kwargs

        def _commit(self):
            return None

        def _invalidate(self, *_a, **_k):
            return None

    dummy = _Dummy()
    common = dict(
        stream_id="qq:group:1",
        stream=SimpleNamespace(chat_type="group", platform="qq"),
        trace_id="t1", trigger_type="at_mention",
        direct_person_id="", direct_is_owner=False, is_direct=False, must_reply=False,
        recent=[], ctx=SimpleNamespace(trace_calls=[]),
        decision=PlannerDecision(action="silent", reason="test"),
        planner_raw="", sensor_summary="",
        recall_bundle=RecallBundle(recalled_refs=["mem_stale"]),
        planner_mem_out={},
        use_hot_session=True, hot_sess=None, planner_user_msg={},
        hot_expected_turns=0, hot_turn_exchange=[],
        commit_hot_turn=dummy._commit, apply_mood_now=dummy._apply_delta,
        invalidate_hot_on_abort=dummy._invalidate,
    )
    await dummy._post_planner_locked(
        **common, hot_meta_out={"is_hot_delta": True},
    )
    assert dummy.captured["recalled_refs"] == []
    await dummy._post_planner_locked(
        **common, hot_meta_out={"is_hot_delta": False},
    )
    assert dummy.captured["recalled_refs"] == ["mem_stale"]
