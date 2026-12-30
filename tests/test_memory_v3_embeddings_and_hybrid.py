from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest

from app.config import ConfigManager
from app.db.sqlite import Database
from app.memory.embeddings import (
    LOCAL_BGE_MODEL_ID,
    LocalFastEmbedProvider,
    MemoryVectorIndex,
    build_embedding_provider,
    build_embedding_doc_text,
    pack_vec_f16,
    unpack_vec_f16,
)
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.recall import MemoryRecall
from app.memory.vault import MemoryVault


class FakeEmbeddingProvider:
    """Deterministic offline provider: topic A/B live on orthogonal axes."""

    def __init__(self, *, model_id: str = "fake-v1", fail: bool = False) -> None:
        self.model_id = model_id
        self.dim = 4
        self.fail = fail
        self.is_ready = True

    def _one(self, text: str) -> np.ndarray:
        t = str(text or "")
        if any(k in t for k in ("存储", "DDR5", "芯片", "条子", "装机", "开黑")):
            return np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        if any(k in t for k in ("天气", "晚饭", "吃啥", "真好")):
            return np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        seed = sum(ord(c) for c in t) % 3
        v = np.zeros(4, dtype=np.float32)
        v[2 + seed % 2] = 1.0
        return v

    async def embed_documents(self, texts: list[str]) -> np.ndarray | None:
        if self.fail:
            return None
        if not texts:
            return np.zeros((0, 4), dtype=np.float32)
        return np.stack([self._one(t) for t in texts]).astype(np.float32)

    async def embed_query(self, query: str) -> np.ndarray | None:
        if self.fail:
            return None
        return self._one(query)


class RecordingVectorIndex:
    def __init__(self) -> None:
        self.upserts: list[str] = []
        self.removed: list[str] = []

    async def upsert(self, memory_id: str, doc_text: str, **_kwargs) -> bool:
        self.upserts.append(str(memory_id))
        return True

    async def remove(self, memory_id: str) -> None:
        self.removed.append(str(memory_id))


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "b.sqlite")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def test_vector_index_upsert_search_remove_and_f16_roundtrip(db, tmp_path):
    vi = MemoryVectorIndex(db, FakeEmbeddingProvider())
    idx = MemoryIndexer(db, vector_index=vi)
    mid = await idx.write_memory(
        summary="存储芯片 DDR5 现货跌价", entities=["DDR5"], keywords_aliases="内存 条子",
        visibility="global", stream_id="qq:group:1", category="episode",
    )
    assert await vi.ensure_loaded()
    scores, available = await vi.score_query("装机买条子和盘是不是便宜点了")
    assert available and scores[mid] > 0.9
    hits = await vi.search("装机买条子和盘是不是便宜点了", top_k=5, min_cos=0.54)
    assert hits and hits[0][0] == mid
    assert await vi.search("装机买条子和盘是不是便宜点了", top_k=5, min_cos=1.01) == []

    rng = np.random.default_rng(7)
    vec = rng.normal(size=384).astype(np.float32)
    vec = vec / np.linalg.norm(vec)
    restored = unpack_vec_f16(pack_vec_f16(vec), 384)
    assert float(np.linalg.norm(restored)) == pytest.approx(1.0, abs=1e-5)
    assert float(vec @ restored) > 0.997
    assert (await vi.document_scores("存储芯片 DDR5"))[1] is True

    await vi.remove(mid)
    assert await vi.search("装机买条子和盘是不是便宜点了", top_k=5, min_cos=0.0) == []
    row = await db.fetchone("SELECT 1 AS x FROM memory_embeddings WHERE memory_id = ?", (mid,))
    assert row is None


async def test_vector_sync_waits_for_outer_commit_and_is_discarded_on_rollback(db):
    vec = RecordingVectorIndex()
    idx = MemoryIndexer(db, vector_index=vec)
    async with db.transaction():
        committed = await idx.write_memory(
            summary="外层事务提交后才写向量", visibility="global", stream_id="qq:group:1"
        )
        assert vec.upserts == [], "transaction still open: vector sync must be deferred"
    assert vec.upserts == [committed]

    vec.upserts.clear()
    with pytest.raises(RuntimeError):
        async with db.transaction():
            rolled_back = await idx.write_memory(
                summary="外层事务回滚，不应留下向量副作用", visibility="global", stream_id="qq:group:1"
            )
            assert rolled_back
            raise RuntimeError("rollback")
    assert vec.upserts == []
    assert await db.fetchone("SELECT 1 AS x FROM memories WHERE summary LIKE '%回滚，不应留下%'") is None


async def test_vector_index_backfill_and_model_switch(db):
    plain = MemoryIndexer(db)
    now = int(time.time() * 1000)
    active: list[str] = []
    for i in range(5):
        active.append(await plain.write_memory(
            summary=f"第{i}条 active 事件，主题 存储芯片 DDR5", visibility="global",
            stream_id="qq:group:1", event_ts=now - i * 1000,
        ))
    archived = await plain.write_memory(
        summary="归档事件，不应建向量", visibility="global", stream_id="qq:group:1",
    )
    await plain.update_memory_status(archived, "archived")

    p1 = FakeEmbeddingProvider(model_id="fake-v1")
    vi = MemoryVectorIndex(db, p1)
    assert await vi.backfill_missing(batch_size=2, max_items=200) == 5
    rows = await db.fetchall("SELECT memory_id, model_id FROM memory_embeddings ORDER BY memory_id")
    assert {r["memory_id"] for r in rows} == set(active)
    assert all(r["model_id"] == "fake-v1" for r in rows)
    assert await vi.backfill_missing() == 0

    vi.provider = FakeEmbeddingProvider(model_id="fake-v2")
    assert await vi.ensure_loaded()
    assert await vi.search("存储芯片 DDR5", top_k=20) == []
    assert await vi.backfill_missing(batch_size=3, max_items=200) == 5
    rows = await db.fetchall("SELECT memory_id, model_id FROM memory_embeddings")
    assert len(rows) == 5 and all(r["model_id"] == "fake-v2" for r in rows)


def test_local_provider_graceful_fallback_and_idle_unload(tmp_path, monkeypatch):
    import builtins

    p = LocalFastEmbedProvider(cache_dir=tmp_path / "models", idle_unload_sec=0)
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "fastembed" or name.startswith("fastembed."):
            raise ImportError("fastembed missing in test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert p._embed_sync(["hello"]) is None
    assert p.is_ready is False
    assert p._cooldown_until > 0

    monkeypatch.setattr(builtins, "__import__", real_import)
    p._cooldown_until = 0.0
    p._model = object()
    p._has_local_weights = True
    p.idle_unload_sec = 600
    p._last_used = time.monotonic() - 1000
    assert p.maybe_unload_idle() is True
    assert p._model is None
    assert p.is_ready is True, "cached local weights must stay ready so next query reloads instead of dying for 15 min"
    assert p.maybe_unload_idle() is False

    # Pre-cached ONNX file on disk (e.g. after app restart) must report is_ready=True immediately.
    p2 = LocalFastEmbedProvider(cache_dir=tmp_path / "cached_models", idle_unload_sec=600)
    assert p2.is_ready is False
    onnx_dir = tmp_path / "cached_models" / "models--Xenova--bge-small-zh-v1.5" / "onnx"
    onnx_dir.mkdir(parents=True, exist_ok=True)
    (onnx_dir / "model_quantized.onnx").write_bytes(b"0" * 1_100_000)
    assert p2.is_ready is True


async def test_memory_indexer_hybrid_semantic_zero_overlap_and_negative_gate(db):
    vi = MemoryVectorIndex(db, FakeEmbeddingProvider())
    idx = MemoryIndexer(db, vector_index=vi)
    target = await idx.write_memory(
        summary="存储芯片 DDR5 现货跌价", entities=["DDR5"], keywords_aliases="内存 条子",
        visibility="global", stream_id="qq:group:1", category="episode",
    )
    await idx.write_memory(
        summary="明天下午开黑，晚饭后上线", visibility="global", stream_id="qq:group:1",
    )
    hits = await idx.search_memories(
        "装机买条子和盘是不是便宜点了", chat_type="group", stream_id="qq:group:1",
        limit=5, min_rrf_score=0.015,
    )
    assert hits and hits[0].memory_id == target

    noise = await idx.search_memories(
        "天气真好，晚饭吃啥", chat_type="group", stream_id="qq:group:1",
        limit=5, min_rrf_score=0.015, cos_floor=0.54,
    )
    assert noise == []


async def test_hot_delta_topic_switch_not_blind_and_fts_fallback(db, tmp_path):
    cfg = ConfigManager(tmp_path)
    cfg.app.memory.max_v2_recall = 2
    vi = MemoryVectorIndex(db, FakeEmbeddingProvider())
    idx = MemoryIndexer(db, vector_index=vi)
    persons = PersonStore(db, MemoryVault(tmp_path / "vault"))
    recall = MemoryRecall(cfg, persons, idx)
    target = await idx.write_memory(
        summary="存储芯片 DDR5 现货跌价", entities=["DDR5"], keywords_aliases="内存 条子",
        visibility="global", stream_id="qq:group:1", category="episode",
    )
    hot = await recall.gather(
        chat_type="group", participant_ids=[], query_text="装机买条子和盘是不是便宜点了",
        focus_text="装机买条子和盘是不是便宜点了", stream_id="qq:group:1", is_hot_delta=True,
    )
    assert any(m.memory_id == target for m in hot.memories)

    # 离线降级：provider 失败时仍能靠精确关键词召回
    vi.provider.fail = True
    plain = MemoryIndexer(db)
    fallback_id = await plain.write_memory(
        summary="绝密关键词 蓝色鲸鱼", visibility="global", stream_id="qq:group:1",
    )
    hits = await plain.search_memories(
        "蓝色鲸鱼", chat_type="group", stream_id="qq:group:1", limit=5, min_rrf_score=0.015,
    )
    assert [h.memory_id for h in hits] == [fallback_id]
    gated = await idx.search_memories(
        "蓝色鲸鱼", chat_type="group", stream_id="qq:group:1", limit=5, min_rrf_score=0.015,
    )
    assert [h.memory_id for h in gated] == [fallback_id]


async def test_unified_pool_shares_qq_web_while_public_square_stays_global(db):
    idx = MemoryIndexer(db)
    common = "跨入口可见域矩阵 测试 关键词"
    ids: dict[str, str] = {}
    for name, vis, sid in (
        ("global", "global", ""),
        ("owner", "owner_only", ""),
        ("private", "private:p1", ""),
        ("current", "stream:qq:group:1", "qq:group:1"),
        ("other", "stream:qq:group:2", "qq:group:2"),
    ):
        ids[name] = await idx.write_memory(
            summary=f"{common} {name}", visibility=vis, stream_id=sid, category="episode",
        )
    # 默认全通道统一记忆池（unified=True, strict_group=False）：QQ群可查全池含 owner_only/private/跨群
    group_unified = await idx.search_memories(
        common, chat_type="group", stream_id="qq:group:1", peer_pid="p1", is_owner=False,
        strict_group=False, unified=True, limit=10,
    )
    assert {m.memory_id for m in group_unified} == set(ids.values())
    # 显式严格模式仍隔离
    group_strict = await idx.search_memories(
        common, chat_type="group", stream_id="qq:group:1", strict_group=True, unified=True, limit=10,
    )
    assert {m.memory_id for m in group_strict} == {ids["global"], ids["current"]}
    # 公开评论区（B站等）永远只读 global，不外泄私聊/群聊
    public = await idx.search_memories(
        common, chat_type="public_thread", stream_id="bilibili:public_thread:1",
        strict_group=False, unified=True, limit=10,
    )
    assert {m.memory_id for m in public} == {ids["global"]}


async def test_sqlite_migration_adds_embeddings_and_group_cards(tmp_path):
    old = tmp_path / "old.sqlite"
    con = sqlite3.connect(old)
    con.executescript("""
        CREATE TABLE persons (
            person_id TEXT PRIMARY KEY, platform TEXT NOT NULL, platform_uid TEXT NOT NULL,
            display_name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]',
            relationship TEXT NOT NULL DEFAULT 'stranger', affinity REAL NOT NULL DEFAULT 0.0,
            short_gist TEXT NOT NULL DEFAULT '', profile_ref TEXT NOT NULL DEFAULT '',
            last_seen_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0
        );
    """)
    con.commit()
    con.close()

    database = Database(old)
    for _ in range(2):
        await database.connect()
        cols = {r[1] for r in await (await database.conn.execute("PRAGMA table_info(persons)")).fetchall()}
        assert "group_cards_json" in cols
        tbl = await (await database.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memory_embeddings'"
        )).fetchone()
        assert tbl is not None
        await database.close()


def test_build_embedding_doc_text_contract():
    text = build_embedding_doc_text(" 摘要 ", [f"e{i}" for i in range(10)], "别名" * 100)
    assert text.startswith("摘要 | e0 e1 e2 e3 e4 e5 e6 e7 | ")
    assert "e8" not in text
    assert len(text.split(" | ")[-1]) == 120
    assert LOCAL_BGE_MODEL_ID == "custom/bge-small-zh-v1.5-int8"


def test_memory_config_safe_defaults_and_embedding_secret_masking(tmp_path):
    cm = ConfigManager(tmp_path)
    mem = cm.app.memory
    assert mem.strict_group_privacy is False
    assert mem.unified_memory_pool is True
    assert mem.embedding_provider == "local"
    secret = "sk-test-embedding-secret-123456"
    mem.embedding_api_key = secret
    masked = cm.masked_app_dict()["memory"]
    assert masked["has_embedding_api_key"] is True
    assert secret not in str(masked["embedding_api_key"])
    mem.embedding_provider = "off"
    assert build_embedding_provider(mem, tmp_path) is None
    mem.embedding_provider = "local"
    p = build_embedding_provider(mem, tmp_path)
    assert isinstance(p, LocalFastEmbedProvider)
    assert str(p.cache_dir).endswith(str(Path("models") / "fastembed"))
