"""P2B 概念/情绪联想召回（第 4 路）契约测试。

真实临时 SQLite + 真实 MemoryIndexer，不 mock 任何 SQL 或被测函数。
覆盖：零字符重叠召回、精确字面优先、私聊零泄漏、短水聊不触发、开关可关、槽位上限。
"""

from __future__ import annotations

import time

import pytest

from app.db.sqlite import Database, to_search_tokens
from app.memory.associative import (
    CONCEPT_CLUSTERS,
    compute_associative_score,
    cosine_similarity,
    expand_associative_terms,
    match_concept_clusters,
)
from app.memory.indexer import MemoryIndexer

GROUP = "qq:group:1001"
GROUP_OTHER = "qq:group:1002"
DM_OWNER = "qq:private:10002"
OWNER_PID = "p_owner"

# 一组刻意做成"零字符重叠"的对照：
#   query  : 今天论文被拒了好难受
#   memory : 上次实验白忙活一宿挺崩溃的
QUERY = "今天论文被拒了好难受"
EXPERIMENT = "上次实验白忙活一宿挺崩溃的"


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "assoc.sqlite")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def _write(idx, summary, *, stream=GROUP, visibility=None, importance=0.6, ts=None):
    return await idx.write_memory(
        summary=summary,
        entities=[],
        category="episode",
        source_scope="chat",
        visibility=visibility or f"stream:{stream}",
        stream_id=stream,
        event_ts=ts if ts is not None else int(time.time() * 1000),
        importance=importance,
    )


def _tokens(text: str) -> set[str]:
    return set(to_search_tokens(text).split())


# ---------------------------------------------------------------- 召回效果
async def test_zero_char_overlap_emotional_and_concept_recall(db):
    """零字符重叠：情绪(难受/被拒) + 概念(论文/实验) 同构，必须联想得到。"""
    idx = MemoryIndexer(db)
    mid = await _write(idx, EXPERIMENT)

    # 前提校验：两者确实没有任何字面 token 重合（否则这条测试就没意义了）
    assert not (_tokens(QUERY) & _tokens(EXPERIMENT)), "测试前提：query 与记忆必须零字符重叠"

    hits = await idx.search_memories(
        QUERY,
        chat_type="group",
        stream_id=GROUP,
        limit=5,
        min_rrf_score=0.05,   # 与线上 recall 的默认门槛一致：纯联想必须能过这一关
        allow_single_char=False,
    )
    assert [h.memory_id for h in hits] == [mid], "零字符重叠的旧事必须靠概念/情绪联想被召回"


async def test_exact_lexical_match_always_outranks_associative(db):
    """精确字面命中永远排在纯联想之前（哪怕联想那条更"重要"、更新）。"""
    idx = MemoryIndexer(db)
    now = int(time.time() * 1000)
    exact = await _write(idx, "今天论文被拒了导师让改", importance=0.5, ts=now)
    assoc = await _write(idx, EXPERIMENT, importance=0.95, ts=now)

    hits = await idx.search_memories(
        "论文被拒",
        chat_type="group",
        stream_id=GROUP,
        limit=5,
        min_rrf_score=0.05,
        allow_single_char=False,
    )
    ids = [h.memory_id for h in hits]
    assert ids[0] == exact, f"精确字面命中必须第 1 位，实际 {ids}"
    assert assoc in ids, "联想记忆仍应作为补充出现，只是排在后面"


# ---------------------------------------------------------------- 隐私红线
async def test_associative_strict_privacy_isolation(db):
    """私聊记忆绝不能因为"联想"漏进公开群：两种隐私模式下都必须返回 []。"""
    idx = MemoryIndexer(db)
    mid = await _write(
        idx, EXPERIMENT, stream=DM_OWNER, visibility=f"private:{OWNER_PID}"
    )
    for strict in (True, False):
        leaked = await idx.search_memories(
            QUERY,
            chat_type="group",
            stream_id=GROUP,
            strict_group=strict,
            limit=5,
            min_rrf_score=0.05,
            allow_single_char=False,
        )
        assert leaked == [], f"strict_group={strict} 时私聊记忆绝不能被联想进公开群"

    # 同一条记忆在它自己的私聊窗口里仍然记得起来（证明它只是被可见域挡住，不是索引坏了）
    own = await idx.search_memories(
        QUERY,
        chat_type="private",
        stream_id=DM_OWNER,
        peer_pid=OWNER_PID,
        is_owner=True,
        limit=5,
        min_rrf_score=0.05,
        allow_single_char=False,
    )
    assert [h.memory_id for h in own] == [mid]


async def test_associative_does_not_cross_into_foreign_group_stream(db):
    """别的群里的旧事不能靠"概念相近"被联想进当前群（宁可少召回，不跨边界）。"""
    idx = MemoryIndexer(db)
    await _write(idx, EXPERIMENT, stream=GROUP_OTHER, visibility=f"stream:{GROUP_OTHER}")

    for strict in (False, True):
        hits = await idx.search_memories(
            QUERY,
            chat_type="group",
            stream_id=GROUP,
            strict_group=strict,
            limit=5,
            min_rrf_score=0.05,
            allow_single_char=False,
        )
        assert hits == [], f"strict_group={strict} 时跨群纯联想必须被拦住"


# ---------------------------------------------------------------- 噪声与开关
async def test_associative_skips_short_banter_noise(db):
    """2~3 字水聊只走字面匹配，不做发散联想。"""
    idx = MemoryIndexer(db)
    await _write(idx, EXPERIMENT)
    await _write(idx, "群里聊到奶茶外卖和火锅")
    for q in ("哈哈", "好的", "嗯嗯"):
        assert await idx.search_memories(q, chat_type="group", stream_id=GROUP, limit=5) == []
        assert (
            await idx.search_memories(
                q,
                chat_type="group",
                stream_id=GROUP,
                limit=5,
                min_rrf_score=0.05,
                allow_single_char=False,
            )
            == []
        ), f"{q} 不应触发任何召回"


async def test_associative_can_be_disabled_flag(db):
    """associative=False 时行为回到三路字面检索（灰度回滚开关）。"""
    idx = MemoryIndexer(db)
    mid = await _write(idx, EXPERIMENT)

    off = await idx.search_memories(
        QUERY,
        chat_type="group",
        stream_id=GROUP,
        limit=5,
        min_rrf_score=0.05,
        allow_single_char=False,
        associative=False,
    )
    assert off == [], "关掉联想路后，零字符重叠不应该还能召回"

    on = await idx.search_memories(
        QUERY,
        chat_type="group",
        stream_id=GROUP,
        limit=5,
        min_rrf_score=0.05,
        allow_single_char=False,
        associative=True,
    )
    assert [h.memory_id for h in on] == [mid]


async def test_associative_respects_slot_cap(db):
    """纯联想最多占 min(2, max(1, limit//3)) 个槽位，不能撑爆上下文预算。"""
    idx = MemoryIndexer(db)
    for summary in (
        EXPERIMENT,
        "投稿被退回来那阵子整个人破防",
        "开题被导师否掉整宿没合眼",
        "答辩前一晚上彻底慌成狗",
        "数据全崩了整个人emo",
    ):
        assert not (_tokens(QUERY) & _tokens(summary)), "测试前提：这几条都必须与 query 零字面重合"
        await _write(idx, summary)

    hits = await idx.search_memories(
        QUERY,
        chat_type="group",
        stream_id=GROUP,
        limit=6,
        min_rrf_score=0.05,
        allow_single_char=False,
    )
    cap = min(2, max(1, 6 // 3))
    assert cap == 2
    assert 1 <= len(hits) <= cap, f"5 条纯联想候选只能放出 {cap} 条，实际 {len(hits)}"


# ---------------------------------------------------------------- 纯函数单点
async def test_concept_matcher_expansion_and_score():
    """簇命中 / 联想词扩展 / 重合度打分的基本契约（纯函数，无 IO）。"""
    assert len(CONCEPT_CLUSTERS) >= 20, "至少 20 个语义簇"
    for name, terms in CONCEPT_CLUSTERS.items():
        assert 8 <= len(terms) <= 16, f"{name} 应包含 8~16 个口语触发词"
        assert len(set(terms)) == len(terms), f"{name} 内有重复触发词"
        assert all(t == t.strip().lower() for t in terms), f"{name} 触发词需小写去空白"

    # 情绪簇命中词数(2) 多于科研簇(1)，排序靠前
    assert match_concept_clusters(QUERY) == ["affect_frustration", "topic_research"]
    assert match_concept_clusters("哈哈") == []
    assert match_concept_clusters("嗯嗯") == []
    assert match_concept_clusters("哦") == []
    assert match_concept_clusters("？") == []
    assert match_concept_clusters("") == []
    assert match_concept_clusters("破防") == ["affect_frustration"], "2 字高信号词仍应命中"

    terms = expand_associative_terms(QUERY, max_terms=12)
    assert len(terms) == 12
    assert "论文" not in terms and "难受" not in terms, "已经说出口的词不该再当联想词"
    assert "崩溃" in terms and "实验" in terms, "两个命中簇都要被轮询覆盖到"
    assert len(expand_associative_terms(QUERY, max_terms=0)) == 0
    assert expand_associative_terms("哈哈") == []

    assert compute_associative_score(QUERY, EXPERIMENT) > 0.3
    assert compute_associative_score(QUERY, "今天天气不错，出门散步") == 0.0
    assert compute_associative_score("", EXPERIMENT) == 0.0


async def test_cosine_similarity_extension_point():
    """可选 embedding 扩展口：纯 math 实现，空/零向量安全。"""
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([], [1.0, 2.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [0.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 1.0], [1.0, 1.0]) == pytest.approx(1.0)
