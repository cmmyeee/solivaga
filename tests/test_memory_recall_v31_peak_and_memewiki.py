from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.brain.delivery import DeliveryContext, deliver_plans
from app.brain.hot_session import MAX_HOT_DELTA_PASSIVE_RECALLS, HotSessionManager
from app.brain.turn_context import TurnContextMixin
from app.config import ConfigManager
from app.db.sqlite import Database
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.recall import MemoryRecall, rewrite_cross_thread_query
from app.memory.vault import MemoryVault
from app.plugins.memewiki import MemeWikiService
from app.schemas import DeliveryReceipt, SpeechPlan


class FakeVectorIndex:
    """Deterministic cosine-score stub; no model/network."""

    def __init__(self, scores: dict[str, float], available: bool = True) -> None:
        self.scores = scores
        self.available = available

    async def upsert(self, memory_id: str, doc_text: str, **_kwargs: Any) -> bool:
        return True

    async def remove(self, memory_id: str) -> None:
        return None

    async def score_query(self, query: str) -> tuple[dict[str, float], bool]:
        return dict(self.scores), self.available


async def _db_env(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.app.memory.strict_group_privacy = False
    db = Database(tmp_path / "b.sqlite")
    await db.connect()
    persons = PersonStore(db, MemoryVault(tmp_path / "vault"))
    return cfg, db, persons


def test_rewrite_cross_thread_query_does_not_splice_short_chatter():
    window = [
        {"content_text": "这是创世神给你的仓库焚诀"},
        {"content_text": "我内裤挂仓库上不太合适吧"},
    ]
    for filler in ("哦", "不是", "马上说", "我不想说", "嗯", "行", "hyw"):
        assert rewrite_cross_thread_query(filler, window) == filler
    rewritten = rewrite_cross_thread_query("刚才那个店几点关门", window)
    assert "焚诀" in rewritten or "仓库" in rewritten


async def test_hot_delta_blocks_low_cosine_fts_or_trigram_bypass(tmp_path: Path):
    cfg, db, persons = await _db_env(tmp_path)
    try:
        idx_plain = MemoryIndexer(db)
        ids: list[str] = []
        for i in range(10):
            ids.append(
                await idx_plain.write_memory(
                    summary=f"第{i}条闲聊反复说到共享记忆这件事，不确定也没解释",
                    category="episode",
                    visibility="global",
                    stream_id="qq:group:80001234",
                    entities=["共享记忆"],
                    keywords_aliases="共享记忆",
                    event_ts=int(time.time() * 1000) - i * 1000,
                )
            )
        # Flat plateau 0.50..0.536: FAR below the hot-delta floor 0.65 and without any peak.
        scores = {mid: 0.50 + i * 0.004 for i, mid in enumerate(ids)}
        indexer = MemoryIndexer(db, vector_index=FakeVectorIndex(scores))
        recall = MemoryRecall(cfg, persons, indexer)
        bundle = await recall.gather(
            chat_type="group",
            participant_ids=[],
            query_text="共享记忆",
            focus_text="共享记忆",
            stream_id="qq:group:80001234",
            is_hot_delta=True,
        )
        assert bundle.memories == []
        # Direct peak-only search must also reject the AND/FTS plateau lift.
        hits = await indexer.search_memories(
            "共享记忆",
            chat_type="group",
            stream_id="qq:group:80001234",
            limit=1,
            cos_floor=0.65,
            min_rrf_score=0.02,
            peak_only=True,
            cross_stream_requires_and=True,
            allow_single_char=False,
        )
        assert hits == []
    finally:
        await db.close()


async def test_hot_delta_flashes_high_confidence_vector_peak_without_intent_words(tmp_path: Path):
    cfg, db, persons = await _db_env(tmp_path)
    try:
        idx_plain = MemoryIndexer(db)
        ids: list[str] = []
        for i in range(21):
            ids.append(
                await idx_plain.write_memory(
                    summary=f"第{i}条无关旧事：周末去郊区看云，买了两瓶汽水。",
                    category="episode",
                    visibility="global",
                    stream_id="qq:group:80001234",
                    entities=["云"],
                    event_ts=int(time.time() * 1000) - (i + 1) * 86400000,
                )
            )
        target = ids[0]
        # 1) strong absolute peak (>= 0.65), no "上次/还记得" intent words in the clean sentence.
        vi = FakeVectorIndex({mid: (0.66 if mid == target else 0.49) for mid in ids})
        recall = MemoryRecall(cfg, persons, MemoryIndexer(db, vector_index=vi))
        strong = await recall.gather(
            chat_type="group",
            participant_ids=[],
            query_text="周末去郊区看云",
            focus_text="周末去郊区看云",
            stream_id="qq:group:80001234",
            is_hot_delta=True,
        )
        assert [m.memory_id for m in strong.memories] == [target]

        # 2) moderate cosine 0.60, but a genuine isolated peak: gap vs top5 = 0.11, z = ~4.5.
        vi.scores = {mid: (0.60 if mid == target else 0.49) for mid in ids}
        moderate = await recall.gather(
            chat_type="group",
            participant_ids=[],
            query_text="周末去郊区看云",
            focus_text="周末去郊区看云",
            stream_id="qq:group:80001234",
            is_hot_delta=True,
        )
        assert [m.memory_id for m in moderate.memories] == [target]
    finally:
        await db.close()


async def test_hot_session_caps_cumulative_passive_delta_recalls(tmp_path: Path):
    cfg, db, persons = await _db_env(tmp_path)
    try:
        idx_plain = MemoryIndexer(db)
        ids = []
        for i in range(21):
            ids.append(
                await idx_plain.write_memory(
                    summary=f"旧事第{i}条：去山上看云喝汽水。",
                    category="episode",
                    visibility="global",
                    stream_id="qq:group:80001234",
                    entities=["云"],
                )
            )
        target = ids[0]
        vi = FakeVectorIndex({mid: (0.70 if mid == target else 0.40) for mid in ids})
        recall = MemoryRecall(cfg, persons, MemoryIndexer(db, vector_index=vi))
        mgr = HotSessionManager(cfg)
        sid = "qq:group:80001234"
        sys_msg = {"role": "system", "content": "sys"}
        h = "hash_v31"
        assert mgr.commit_turn(
            sid, chat_type="group", system_msg=sys_msg, system_hash=h,
            user_msg={"role": "user", "content": "cold"},
            turn_exchange=[{"role": "assistant", "content": "ok"}],
            last_msg_id="m0", seen_msg_ids=["m0"],
        )
        sess = mgr.get(sid)
        assert sess is not None and sess.hot_delta_recall_count == 0
        per_round: list[int] = []
        for rnd in range(1, 7):
            exhausted = sess.hot_delta_recall_count >= MAX_HOT_DELTA_PASSIVE_RECALLS
            bundle = await recall.gather(
                chat_type="group", participant_ids=[], query_text="去山上看云喝汽水",
                focus_text="去山上看云喝汽水", stream_id=sid,
                is_hot_delta=True, hot_delta_budget_exhausted=exhausted,
            )
            n = len(bundle.memories)
            per_round.append(n)
            if n:
                assert mgr.commit_turn(
                    sid, chat_type="group", system_msg=sys_msg, system_hash=h,
                    user_msg={"role": "user", "content": f"round{rnd}"},
                    turn_exchange=[{"role": "assistant", "content": "ok"}],
                    last_msg_id=f"m{rnd}", seen_msg_ids=[f"m{rnd}"],
                    delta_recalled_count=n,
                    memewiki_title="测试词条" if rnd == 1 else "",
                )
        assert per_round == [1, 1, 1, 1, 0, 0]
        assert sess.hot_delta_recall_count == MAX_HOT_DELTA_PASSIVE_RECALLS == 4
        assert "测试词条" in sess.seen_memewiki_titles
        assert "测试词条" in sess.seen_memewiki_titles and len(sess.seen_memewiki_titles) == 1
        # The budget-exhausted flag alone must skip memory search while still returning the bundle shape.
        skipped = await recall.gather(
            chat_type="group", participant_ids=[], query_text="去山上看云喝汽水",
            focus_text="去山上看云喝汽水", stream_id=sid,
            is_hot_delta=True, hot_delta_budget_exhausted=True,
        )
        assert skipped.memories == []
    finally:
        await db.close()


def test_memewiki_blocks_two_char_prefix_false_hit_and_dedups_in_hot_session(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    # Ensure the long entry exists even if the bundled DB version differs.
    if service.lookup("不是商单") is None:
        service.save_entry({"title": "不是商单", "summary": "测试词条", "usage": "测试", "aliases": ""})
    assert service.lookup("不是") is None
    matched: list[str] = []
    hint1 = service.prefetch_for_messages([{"content_text": "hyw"}], matched_title_out=matched)
    assert hint1 and "何意味" in hint1
    assert matched == ["何意味"]
    matched2: list[str] = []
    hint2 = service.prefetch_for_messages(
        [{"content_text": "hyw"}], skip_titles={"何意味"}, matched_title_out=matched2
    )
    assert hint2 == "" and matched2 == []


async def test_delivery_records_reply_to_msg_id_in_self_raw_meta():
    captured: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []

    class _Guard:
        def record_sent(self, *_a: Any, **_k: Any) -> None:
            return None

        def can_send_followup(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(allowed=True, reason="")

    async def _send(stream_id: str, text: str, reply_id: str = "") -> DeliveryReceipt:
        sent.append({"stream_id": stream_id, "text": text, "reply_id": reply_id})
        return DeliveryReceipt(ok=True, message_id="ob_sent_1")

    class _RecordingCtx(DeliveryContext):
        async def _record_self_message(self, stream: Any, text: str, **kw: Any) -> Any:
            captured.append({"text": text, **kw})
            return SimpleNamespace(msg_id="ob_sent_1")

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    dctx = _RecordingCtx(
        config=SimpleNamespace(app=SimpleNamespace(guard=SimpleNamespace(typing_delay_min_ms=0, typing_delay_max_ms=0, split_delay_min_ms=0, split_delay_max_ms=0, plugins=SimpleNamespace(memes=SimpleNamespace(enabled=False))), plugins=SimpleNamespace(memes=SimpleNamespace(enabled=False)))),
        guard=_Guard(),
        streams=None,
        persons=None,
        self_core=SimpleNamespace(state=SimpleNamespace(mood_label="平静")),
        channel_manager=None,
        send_handlers={"qq": _send},
        meme_handlers={},
        meme_vault=None,
        _stream_send_locks={},
        _record_trace=_noop,
        _emit=_noop,
        _log=lambda *_a: None,
        react_handlers={},
    )
    stream = SimpleNamespace(stream_id="qq:group:80001234", platform="qq", chat_type="group", chat_name="测试群")
    plans = [SpeechPlan(bubbles=["好"], reply_to_msg_id="ob_target_98")]
    delivered, err = await deliver_plans(
        dctx,
        stream_id=stream.stream_id,
        stream=stream,
        plans=plans,
        recent=[],
        trace_id="tr_v31",
        trigger_type="at_mention",
        sensor_summary="",
        recalled_refs=[],
        tool_calls=[],
        planner_raw="好",
        turn_started_at=time.monotonic() - 10.0,
    )
    assert err == "" and delivered == ["好"]
    assert len(captured) == 1
    assert captured[0]["raw_meta"]["reply_to_msg_id"] == "ob_target_98"
