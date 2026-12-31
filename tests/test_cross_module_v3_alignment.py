"""Regression tests for cross-module Memory V3, Self-Evolution, API & Group-Card alignments."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from app.brain.growth_proposals import _collect_known_names
from app.brain.persona_store import PersonaEvolutionStore
from app.brain.reflection import SelfReflectionEngine
from app.brain.self_model import SelfModelStore
from app.config import ConfigManager
from app.db.sqlite import Database
from app.memory.embeddings import MemoryVectorIndex
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.vault import MemoryVault
from app.plugins.memory_tools import register_memory_tools
from app.plugins.registry import ToolContext, ToolRegistry
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


class _StaticEmbedProvider:
    name = "stub"
    model_id = "stub-vec"
    dim = 4
    is_ready = True

    def _vec(self, text: str) -> list[float]:
        s = str(text or "")
        if "显卡" in s or "RTX" in s:
            return [1.0, 0.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0, 0.0]

    async def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.asarray([self._vec(t) for t in texts], dtype=np.float32)

    async def embed_query(self, text: str) -> np.ndarray:
        return np.asarray(self._vec(text), dtype=np.float32)


@pytest.mark.asyncio
async def test_memory_correct_and_forget_aligned_with_unified_pool_and_public_thread(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    cm.app.memory.unified_memory_pool = True
    cm.app.memory.strict_group_privacy = False
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "mem")
        indexer = MemoryIndexer(db)
        reg = ToolRegistry()
        register_memory_tools(reg, config=cm, vault=vault, indexer=indexer)

        m_owner = await indexer.write_memory(
            summary="主人在网页端约定周末去爬山",
            category="episode",
            source_scope="chat",
            visibility="owner_only",
            stream_id="web:main",
        )
        m_priv = await indexer.write_memory(
            summary="私聊提到下周三提交报告",
            category="episode",
            source_scope="private",
            visibility="private:p_friend",
            stream_id="qq:private:20001",
        )

        group_ctx = ToolContext(
            stream_id="qq:group:88001",
            platform="qq",
            chat_type="group",
            sender_uid="20002",
            person_id="p_guest",
            is_owner=False,
        )
        pub_ctx = ToolContext(
            stream_id="bilibili:comment:bv1",
            platform="bilibili",
            chat_type="public_thread",
            sender_uid="30001",
            person_id="p_pub",
            is_owner=False,
        )

        # Public thread is always blocked from owner_only/private memories
        pub_corr = await reg.execute(
            "memory_correct",
            {"target_id": m_owner, "action": "replace", "corrected_text": "试图在评论区篡改"},
            pub_ctx,
        )
        assert pub_corr["ok"] is False

        # Unified pool: group turn can correct & forget owner_only / private:* memories recalled in unified mode
        g_corr = await reg.execute(
            "memory_correct",
            {"target_id": m_owner, "action": "replace", "corrected_text": "周末改成去露营"},
            group_ctx,
        )
        assert g_corr["ok"] is True
        updated = await indexer.get_memory(m_owner)
        assert updated is not None and "露营" in updated.summary

        g_forget = await reg.execute("memory_forget", {"memory_id": m_priv}, group_ctx)
        assert g_forget["ok"] is True
        archived = await indexer.get_memory(m_priv)
        assert archived is not None and archived.status == "archived"

        # Strict mode: group turn is blocked again
        cm.app.memory.strict_group_privacy = True
        g_strict = await reg.execute("memory_forget", {"memory_id": m_owner}, group_ctx)
        assert g_strict["ok"] is False and "隐私保护" in g_strict["error"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_self_evolution_known_names_include_group_cards_and_persona_evolve_filters(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    cm.app.growth.proposal_review_required = False
    cm.app.memory.private_self_policy = "abstracted"
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "mem")
        persons = PersonStore(db, vault)
        await persons.upsert_seen("qq", "881001", "普通昵称")
        await persons.upsert_seen("qq", "881001", "铁柱大侠", stream_id="qq:group:88001")
        await persons.upsert_seen("qq", "881001", "深夜厨师", stream_id="qq:group:88002")

        # 1) growth_proposals._collect_known_names includes group_cards
        names = await _collect_known_names(persons)
        assert "铁柱大侠" in names and "深夜厨师" in names

        # 2) reflection._apply_private_self_knowledge filters out group_cards names
        sm = SelfModelStore(vault)

        class _FakeRouter:
            def is_ready(self, role: str) -> bool:
                return True

            async def complete(self, role, messages, **kwargs):
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "thought": "测试",
                            "deltas": [
                                {"op": "add", "section": "identity", "statement": "我和深夜厨师聊天时总是会笑场", "trigger": "私聊"},
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        now = int(time.time() * 1000)
        await db.execute(
            "INSERT INTO thought_traces(trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
            "VALUES('tr_p1', 'qq:private:881001', 'private_dm', 'spoke', '哈哈行吧', ?)",
            (now - 5000,),
        )
        await db.execute(
            "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
            "VALUES('m_p1', 'qq:private:881001', 'p_x', '深夜厨师', 0, '这是一段超过十个字的私聊真实对话内容', ?)",
            (now,),
        )
        ref = SelfReflectionEngine(streams=None, db=db, router=_FakeRouter(), planner=None, tools=None, self_model=sm, config=cm)
        priv_res = await ref._apply_private_self_knowledge()
        assert priv_res["kept"] == 0
        assert any("names_person" in d for d in (priv_res.get("dropped") or []))

        # 3) persona_evolve non-PR path passes known_names + private_self_policy
        indexer = MemoryIndexer(db)
        reg = ToolRegistry()
        register_memory_tools(
            reg,
            config=cm,
            vault=vault,
            indexer=indexer,
            persons=persons,
            persona_store=PersonaEvolutionStore(vault),
            self_model=sm,
        )
        # Owner-private is the only private surface allowed to mutate self/persona;
        # trusted DMs are intentionally blocked by the unified capability matrix.
        priv_ctx = ToolContext(
            stream_id="qq:private:881001",
            platform="qq",
            chat_type="private",
            sender_uid="881001",
            person_id="p_x",
            is_owner=True,
        )
        pe_spec = next(s for s in reg.list_specs() if s.name == "persona_evolve")
        pe_res = await pe_spec.handler(
            {"action": "add", "category": "self_understanding", "trait": "我一看到铁柱大侠就会想吐槽", "reason": "私聊"},
            priv_ctx,
        )
        assert pe_res["ok"] is False and "names_person" in str(pe_res.get("error") or "")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_knowledge_write_uses_vector_similarity_supersede_in_unified_pool(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    cm.app.memory.unified_memory_pool = True
    cm.app.memory.strict_group_privacy = False
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "mem")
        vi = MemoryVectorIndex(db, _StaticEmbedProvider())
        indexer = MemoryIndexer(db, vector_index=vi)
        reg = ToolRegistry()
        register_memory_tools(reg, config=cm, vault=vault, indexer=indexer)

        old_mid = await indexer.write_memory(
            summary="旧显卡消息：RTX 5090 传闻明年发布",
            category="knowledge",
            source_scope="autonomy",
            visibility="stream:qq:group:88001",
            stream_id="qq:group:88001",
        )
        await vi.refresh()
        assert vi.status_snapshot()["loaded"] is True

        web_ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_owner", is_owner=True)
        res = await reg.execute(
            "verified_fact_save",
            {
                "topic": "显卡新动态",
                "fact": "RTX 5090 官方参数已正式发布并公布售价细节",
                "source": "官方发布会",
                "keywords": "显卡 RTX",
            },
            web_ctx,
        )
        assert res["ok"] is True and res.get("memory_id")
        old_after = await indexer.get_memory(old_mid)
        assert old_after is not None and old_after.status == "superseded"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_api_persons_group_card_entries_and_brain_state_unified_fields(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        await rt.streams.ensure_stream("qq:group:80001234", platform="qq", chat_type="group", chat_name="技术交流群")
        await rt.persons.upsert_seen("qq", "90001122", "小王")
        await rt.persons.upsert_seen("qq", "90001122", "王工", stream_id="qq:group:80001234")

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            ps = (await client.get("/api/persons")).json()
            target = next(p for p in ps["items"] if p["display_name"] == "小王")
            assert target["group_card_entries"] == [{"group_name": "技术交流群", "card": "王工"}]
            # Raw numeric group ID must be masked in group_cards keys
            assert all("80001234" not in k for k in (target.get("group_cards") or {}))

            st = (await client.get("/api/brain/state")).json()
            assert st["memory"]["unified_memory_pool"] is True
            assert st["memory"]["strict_group_privacy"] is False
            assert st["memory"]["embedding_provider"] == "local"
    finally:
        await rt.stop()
