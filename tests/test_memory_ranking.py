"""记忆排序与反馈强化的契约测试（权重一改就必须先跑这里）。"""
from __future__ import annotations

import time

import pytest

from app.db.sqlite import Database
from app.memory.indexer import MemoryIndexer


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "b.sqlite")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def test_precision_hit_beats_weak_or_match(db):
    """精度路（AND 全词命中）过的记忆，应当压过只是 OR 零星命中的新记忆。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    day = 86_400_000
    precise = await idx.write_memory(
        summary="周六晚上八点群里约了以撒联机，大家都带手柄",
        category="episode", importance=0.35, visibility="global",
        stream_id="qq:group:1", event_ts=now - 20 * day,
    )
    await idx.write_memory(
        summary="今天排队买咖啡等了好久，聊了两句天气",
        category="episode", importance=0.95, visibility="global",
        stream_id="qq:group:1", event_ts=now,
    )
    hits = await idx.search_memories("周六八点以撒联机带手柄", chat_type="group", stream_id="qq:group:1", limit=2)
    assert hits, "应当命中"
    assert hits[0].memory_id == precise, "精度命中应当排第一，不能被高重要度但无关的新记忆挤掉"


async def test_weak_matches_tie_break_by_importance_and_recency(db):
    """全是弱命中时视为打平，由重要性与新鲜度决定，而不是由 0.002 的 BM25 分差决定。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    day = 86_400_000
    await idx.write_memory(
        summary="群友闲聊奶茶店排队长",
        category="episode", importance=0.3, visibility="global",
        stream_id="qq:group:1", event_ts=now - 40 * day,
    )
    fresh = await idx.write_memory(
        summary="群友闲聊时答应以后别再提他秃头",
        category="episode", importance=0.9, visibility="global",
        stream_id="qq:group:1", event_ts=now,
    )
    hits = await idx.search_memories("群友闲聊", chat_type="group", stream_id="qq:group:1", limit=2)
    assert hits[0].memory_id == fresh, "弱命中打平时，重要且新的应当排第一"


async def test_topic_quota_limits_same_entity_set(db):
    """同一组实体的多条事件（同一件事/同一条新闻）最多占 topic_cap 个名额。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    for i in range(4):
        await idx.write_memory(
            summary=f"群里在传同一条新闻的第{i + 1}个角度，大家都说离谱",
            category="episode", importance=0.8, visibility="global",
            stream_id="qq:group:1", event_ts=now - i * 1000,
            entities=["同一条新闻", "群友"],
        )
    for i in range(3):
        await idx.write_memory(
            summary=f"另外几个不同话题的闲聊第{i}件，说的都是别的事",
            category="episode", importance=0.5, visibility="global",
            stream_id="qq:group:1", event_ts=now - 500_000 - i * 1000,
            entities=[f"话题{i}"],
        )
    hits = await idx.search_memories("群里在传同一条新闻角度离谱", chat_type="group", stream_id="qq:group:1", limit=5, topic_cap=2)
    same = [h for h in hits if set(h.entities) == {"同一条新闻", "群友"}]
    assert len(same) <= 2, f"同题材最多 2 条，实际 {len(same)}"
    assert len(hits) >= 3, "应当用其它话题补满预算，而不是留空"


async def test_cited_memory_decays_slower(db):
    """被引用过的记忆衰减更慢（MemoryBank 的 S 语义）。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    day = 86_400_000
    plain = await idx.write_memory(
        summary="没人再提过的一件小事", category="episode", importance=0.3,
        visibility="global", stream_id="qq:group:1", event_ts=now - 10 * day,
    )
    cited = await idx.write_memory(
        summary="被反复用上的一条关键事实", category="episode", importance=0.3,
        visibility="global", stream_id="qq:group:1", event_ts=now - 10 * day,
    )
    await db.execute("UPDATE memories SET cited_count = 6 WHERE memory_id = ?", (cited,))
    await db.execute("UPDATE memories SET strength = 1.0, last_decayed_at = 0 WHERE memory_id IN (?, ?)", (plain, cited))
    await idx.apply_forgetting_decay(half_life_hours=168.0, min_strength=0.12, decay_pointers=False)

    rows = {r["memory_id"]: r for r in await db.fetchall("SELECT * FROM memories")}
    assert float(rows[cited]["strength"]) > float(rows[plain]["strength"]), "被引用过的应当衰减更慢"


async def test_low_strength_uncited_gets_archived_not_deleted(db):
    """低强度、低重要性、超 30 天且没被引用过的事件：只归档不删；被引用过的保留。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    day = 86_400_000
    plain = await idx.write_memory(
        summary="四十天没人提过的琐事", category="episode", importance=0.3,
        visibility="global", stream_id="qq:group:1", event_ts=now - 40 * day,
    )
    cited = await idx.write_memory(
        summary="四十天前但一直被用上的事实", category="episode", importance=0.3,
        visibility="global", stream_id="qq:group:1", event_ts=now - 40 * day,
    )
    await db.execute("UPDATE memories SET cited_count = 3 WHERE memory_id = ?", (cited,))
    await db.execute("UPDATE memories SET strength = 0.10, last_decayed_at = 0 WHERE memory_id IN (?, ?)", (plain, cited))
    await idx.apply_forgetting_decay(half_life_hours=168.0, min_strength=0.12, decay_pointers=False)

    rows = {r["memory_id"]: r for r in await db.fetchall("SELECT * FROM memories")}
    assert rows[plain]["status"] == "archived", "低强度又没被引用过、超过 30 天的应当归档"
    assert rows[cited]["status"] == "active", "被引用过的不能被淘汰"
    assert rows[plain]["summary"], "归档不删数据，摘要仍在（可回捞）"


async def test_merge_autonomy_topic_updates_in_place(db):
    """知识池同题材合并：抬重要性、刷新时间、追加溯源消息号，不新写一条。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    mid = await idx.write_memory(
        summary="某实验室发布了新模型，参数规模翻倍", category="knowledge",
        source_scope="autonomy", importance=0.5, visibility="global",
        stream_id="autonomy:self", event_ts=now - 3600_000, source_msg_ids=["m1"],
    )
    ok = await idx.merge_autonomy_memory(
        memory_id=mid, importance=0.8, event_ts=now, source_msg_ids=["m2"],
    )
    assert ok is True
    row = await db.fetchone("SELECT * FROM memories WHERE memory_id = ?", (mid,))
    assert float(row["importance"]) == 0.8
    assert int(row["event_ts"]) == now
    assert "m2" in str(row["source_msg_ids_json"])
    total = await db.fetchone("SELECT COUNT(*) AS c FROM memories")
    assert int(total["c"]) == 1, "合并后不应新增第二条"


async def test_trace_keeps_injected_and_used_separate(db):
    """回执必须与注入分离存，否则无法判断「给了没用」还是「真用了」。"""
    from app.sensory.stream_manager import StreamManager

    sm = StreamManager(db)
    await sm.record_thought_trace(
        trace_id="tr1", stream_id="qq:group:1", trigger_type="at_mention",
        decision="spoke", recalled_refs=["mem_a", "mem_b"], used_refs=["mem_b"],
    )
    row = await db.fetchone("SELECT recalled_refs, used_refs FROM thought_traces WHERE trace_id = ?", ("tr1",))
    assert row["recalled_refs"] == '["mem_a", "mem_b"]'
    assert row["used_refs"] == '["mem_b"]'


async def test_private_chat_blocks_weak_cross_stream_group_noise_and_caps_diaries(db, tmp_path):
    """私聊中常见口语（如"这说的什么话"）不得凭单字"什/话"召回弱相关的旧群聊，且私聊前情日记限最近 4 篇。"""
    from app.brain.prompt_builder import PromptBuilder
    from app.config import ConfigManager
    from app.memory.compaction import ContextCompactionEngine
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState

    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    priv_sid = "qq:private:10001"
    grp_sid = "qq:group:10002"
    # 群聊里一条含单字"什"的无关旧事（以前会被"这说的什么话"的 OR "什" 强行拖进私聊）
    grp_noise = await idx.write_memory(
        summary="路人让友方Bot替自己回应群友「什」，问以撒开局拿了啥道具",
        category="episode", importance=0.5, visibility=f"stream:{grp_sid}",
        stream_id=grp_sid, event_ts=now - 5 * 86_400_000,
    )
    hits = await idx.search_memories(
        "这说的什么话",
        chat_type="private",
        stream_id=priv_sid,
        peer_pid="p_owner",
        is_owner=True,
        strict_group=True,
        focus_pids=["p_owner"],
        limit=5,
        min_rrf_score=0.045,
        allow_single_char=False,
    )
    assert all(h.memory_id != grp_noise for h in hits), f"私聊不应被单字'什'串台召回无关群聊: {hits}"

    # 私聊日记片区与 prompt_builder 一致上限 4 篇
    diaries = [
        {"diary_id": f"d{i}", "time_range_label": f"t{i}", "source_count": 10, "diary_tokens": 200, "diary_text": f"私聊日记第{i}篇"}
        for i in range(8)
    ]
    kept, _ = ContextCompactionEngine._active_diary_slice(priv_sid, diaries, {"budget_tokens": 120_000})
    assert [d["diary_id"] for d in kept] == ["d4", "d5", "d6", "d7"]

    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    msgs = pb.build_planner_messages(
        self_state=SelfState(),
        stream=ChatStreamState(stream_id=priv_sid, platform="qq", chat_type="private", chat_name="主人"),
        recall=RecallBundle(),
        recent_messages=[],
        trigger_type="private_dm",
        compacted_diaries=diaries,
    )
    user_txt = str(msgs[1]["content"])
    assert "私聊日记第7篇" in user_txt and "私聊日记第4篇" in user_txt
    assert "私聊日记第3篇" not in user_txt and "私聊日记第0篇" not in user_txt
