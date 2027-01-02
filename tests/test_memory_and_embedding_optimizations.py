"""TDD tests for v1.2.39 low-risk memory & Gemini Embedding API optimizations."""
from __future__ import annotations

from pathlib import Path
import time

import httpx
import numpy as np

from app.adapters.napuketto import _apply_node_heap_limit
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.memory.embeddings import (
    MemoryVectorIndex,
    OpenAIEmbeddingProvider,
    recommended_cos_floor,
)
from app.memory.indexer import MemoryIndexer
from app.sensory.image_cache import ImageCache


async def test_openai_embedding_provider_reuses_http_client_and_closes(monkeypatch):
    created: list[httpx.AsyncClient] = []
    orig_client = httpx.AsyncClient

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0]}]},
        )

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_transport)
        c = orig_client(*args, **kwargs)
        created.append(c)
        return c

    monkeypatch.setattr("app.memory.embeddings.httpx.AsyncClient", _factory)
    prov = OpenAIEmbeddingProvider(
        base_url="https://example.invalid/v1",
        api_key="k-test",
        model="gemini-embedding-001",
    )
    try:
        v1 = await prov.embed_query("第一次查询")
        v2 = await prov.embed_query("第二次查询")
        m3 = await prov.embed_documents(["一条文档"])
        assert v1 is not None and v2 is not None and m3 is not None
        assert len(created) == 1, f"expected 1 reused AsyncClient, got {len(created)}"
        assert created[0].is_closed is False
    finally:
        await prov.aclose()
    assert created[0].is_closed is True


def test_recommended_cos_floor_calibrates_gemini_only():
    assert recommended_cos_floor("gemini-embedding-001") == 0.68
    assert recommended_cos_floor("models/gemini-embedding-001") == 0.68
    assert recommended_cos_floor("gemini-embedding-2") == 0.68
    assert recommended_cos_floor("custom/bge-small-zh-v1.5-int8") == 0.0
    assert recommended_cos_floor("text-embedding-3-small") == 0.0
    assert recommended_cos_floor("") == 0.0


class _ControlledVecProvider:
    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self.dim = 2
        self.is_ready = True

    def _vec(self, text: str) -> list[float]:
        # cos([1, 0], [0.75, sqrt(1-0.75^2)]) == 0.75 (relevant)
        # cos([1, 0], [0.63, sqrt(1-0.63^2)]) == 0.63 (distractor for gemini, relevant for bge)
        if "火锅" in text:
            return [0.75, float(np.sqrt(1.0 - 0.75**2))]
        if "周报" in text:
            return [0.63, float(np.sqrt(1.0 - 0.63**2))]
        return [1.0, 0.0]

    async def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.asarray([self._vec(t) for t in texts], dtype=np.float32)

    async def embed_query(self, query: str) -> np.ndarray:
        return np.asarray([1.0, 0.0], dtype=np.float32)


async def test_search_memories_applies_gemini_cos_floor_without_breaking_local_bge(tmp_path: Path):
    now = int(time.time() * 1000)
    # 1) gemini-embedding-001: 0.63 distractor blocked (< 0.68), 0.75 match kept (>= 0.68)
    db_g = Database(tmp_path / "gem.sqlite")
    await db_g.connect()
    try:
        vi = MemoryVectorIndex(db_g, _ControlledVecProvider("gemini-embedding-001"))
        idx = MemoryIndexer(db_g, vector_index=vi)
        m_rel = await idx.write_memory(
            summary="周末吃潮汕牛肉火锅", category="episode", source_scope="chat",
            visibility="global", stream_id="qq:group:1", event_ts=now, now_ms=now,
        )
        m_dis = await idx.write_memory(
            summary="下周三提交接口周报", category="episode", source_scope="chat",
            visibility="global", stream_id="qq:group:1", event_ts=now, now_ms=now,
        )
        await vi.refresh()
        hits = await idx.search_memories(
            "完全不同的新问法", chat_type="group", stream_id="qq:group:1", cos_floor=0.56,
        )
        hit_ids = [h.memory_id for h in hits]
        assert m_rel in hit_ids
        assert m_dis not in hit_ids, "0.63 distractor must be filtered under gemini-embedding-001 cos_floor"
    finally:
        await db_g.close()

    # 2) local bge-small-zh: 0.63 still passes raw cos_floor=0.56 untouched
    db_b = Database(tmp_path / "bge.sqlite")
    await db_b.connect()
    try:
        vi2 = MemoryVectorIndex(db_b, _ControlledVecProvider("custom/bge-small-zh-v1.5-int8"))
        idx2 = MemoryIndexer(db_b, vector_index=vi2)
        m_mid = await idx2.write_memory(
            summary="下周三提交接口周报", category="episode", source_scope="chat",
            visibility="global", stream_id="qq:group:1", event_ts=now, now_ms=now,
        )
        await vi2.refresh()
        hits2 = await idx2.search_memories(
            "完全不同的新问法", chat_type="group", stream_id="qq:group:1", cos_floor=0.56,
        )
        assert [h.memory_id for h in hits2] == [m_mid]
    finally:
        await db_b.close()


def test_napuketto_node_heap_limit_preserves_user_options():
    e1 = _apply_node_heap_limit({})
    assert "--max-old-space-size=128" in e1["NODE_OPTIONS"]

    e2 = _apply_node_heap_limit({"NODE_OPTIONS": "--dns-result-order=ipv4first"})
    assert "--dns-result-order=ipv4first" in e2["NODE_OPTIONS"]
    assert "--max-old-space-size=128" in e2["NODE_OPTIONS"]

    e3 = _apply_node_heap_limit({"NODE_OPTIONS": "--max-old-space-size=256"})
    assert e3["NODE_OPTIONS"] == "--max-old-space-size=256"


def test_bounded_buffers_and_hidden_tab_guard(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    router = BrainModelRouter(cm, LLMGateway(), UsageTracker(Database(tmp_path / "u.sqlite")))
    assert router._flow_records.maxlen == 50
    assert ImageCache._PREPARE_LRU_MAX == 6

    root = Path(__file__).resolve().parents[1]
    app_js = (root / "web" / "app.js").read_text(encoding="utf-8")
    assert "document.hidden" in app_js
    assert "visibilitychange" in app_js
