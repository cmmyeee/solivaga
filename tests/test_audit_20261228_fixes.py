"""Regression tests for 2026-12-28 memory consolidation, citation, slot, and ruff audit fixes."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.brain.citation_infer import infer_used_memory_ids
from app.brain.prompt_overrides import DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.router import LLMResponse
from app.memory.consolidator import ConsolidationError, MemoryConsolidator, _default_side_product_rules
from app.memory.indexer import MemoryIndexer
from app.memory.person_fact_rules import is_polluted_person_fact, normalize_slot_key
from app.memory.person_store import PersonStore
from app.memory.vault import MemoryVault

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


class _FakeRouter:
    def __init__(self, handler=None) -> None:
        self._handler = handler
        self.calls = 0

    def is_ready(self, role: str) -> bool:
        return True

    async def complete(self, role, messages, **kwargs):
        self.calls += 1
        if self._handler is not None:
            return await self._handler(role, messages, **kwargs)
        return LLMResponse(
            content=json.dumps(
                {
                    "summary": "群友围绕同一个话题展开了连续追问并完成讨论。",
                    "entities": ["大麻", "烤肉"],
                    "keywords_aliases": "追问 味道 讨论",
                    "category": "episode",
                    "importance": 0.5,
                    "facts": [],
                    "person_updates": [],
                },
                ensure_ascii=False,
            )
        )


async def _make_env(tmp_path: Path, router=None):
    (tmp_path / "data" / "memory").mkdir(parents=True, exist_ok=True)
    cfg = ConfigManager(tmp_path)
    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    vault = MemoryVault(tmp_path / "data" / "memory")
    persons = PersonStore(db, vault)
    indexer = MemoryIndexer(db)
    cons = MemoryConsolidator(cfg, db, vault, persons, indexer, router or _FakeRouter())
    return cfg, db, vault, persons, indexer, cons


def test_consolidator_side_products_single_source():
    import subprocess

    assert _default_side_product_rules() == DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS
    # Guard against app.memory -> app.brain -> app.memory circular import when imported fresh
    proc = subprocess.run(
        [sys.executable, "-c", "import app.memory; print('OK')"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


async def test_disentangle_keeps_unquoted_followups_and_drops_synthetic_events(tmp_path):
    _, db, _, _, _, cons = await _make_env(tmp_path)
    try:
        base = int(time.time() * 1000) - 600_000
        msgs = [
            {"msg_id": "m1", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "is_self": 0, "content_text": "抹这种大麻东西会不会自爆", "raw_meta_json": "{}", "created_at": base},
            {"msg_id": "m2", "stream_id": "qq:group:1", "person_id": "SELF", "sender_name": "bot",
             "is_self": 1, "content_text": "那股味谁闻不出来", "raw_meta_json": "{}", "created_at": base + 3000},
            {"msg_id": "m3", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "is_self": 0, "content_text": "为什么", "raw_meta_json": "{}", "created_at": base + 6000},
            {"msg_id": "m4", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "is_self": 0, "content_text": "你怎么知道大麻什么味", "raw_meta_json": "{}", "created_at": base + 12000},
            {"msg_id": "recall_99", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "is_self": 0, "content_text": "[甲 撤回了一条消息]", "raw_meta_json": "{}", "created_at": base + 15000},
            {"msg_id": "poke_88", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "is_self": 0, "content_text": "[甲 戳了戳你]", "raw_meta_json": "{}", "created_at": base + 16000},
        ]
        clusters, filler = await cons.disentangle_for_consolidation("qq:group:1", msgs)
        assert set(filler) == {"recall_99", "poke_88"}
        assert len(clusters) == 1
        assert [m["msg_id"] for m in clusters[0]["msgs"]] == ["m1", "m2", "m3", "m4"]
    finally:
        await db.close()


async def test_idle_closed_thread_closes_watermark_even_past_max_span(tmp_path):
    cfg, db, _, persons, _, cons = await _make_env(tmp_path)
    try:
        cfg.app.memory.thread_idle_close_sec = 900
        cfg.app.memory.thread_max_span_sec = 1800
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        old = now - 3 * 3600_000
        for i in range(4):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"ic{i}", "qq:group:1", p.person_id, "老王",
                 f"聊点烤肉店推荐第{i}句挺香的", "{}", old + i * 2000),
            )
        stats = await cons.consolidate_threads_v2(min_idle_sec=300)
        assert stats["memories"] == 1
        wm = await db.fetchone("SELECT state, first_msg_ts, pending_count FROM thread_watermarks")
        assert wm is not None
        assert wm["state"] == "closed"
        assert int(wm["first_msg_ts"]) > 0
        assert int(wm["pending_count"]) == 0
    finally:
        await db.close()


async def test_consolidator_backs_off_after_transient_error(tmp_path):
    async def _boom(role, messages, **kwargs):
        raise ConnectionError("network unreachable")

    router = _FakeRouter(_boom)
    _, db, _, persons, _, cons = await _make_env(tmp_path, router=router)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        old = int(time.time() * 1000) - 3 * 3600_000
        # Two separate topics far apart in time: second topic must be skipped once first hits ConnectionError.
        for i in range(2):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"t1_{i}", "qq:group:1", p.person_id, "老王",
                 f"第一组烤肉聊天内容第{i}句够长", "{}", old + i * 1000),
            )
        for i in range(2):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"t2_{i}", "qq:group:1", p.person_id, "老王",
                 f"第二组完全不同游戏话题第{i}句", "{}", old + 900_000 + i * 1000),
            )
        stats = await cons.consolidate_threads_v2(min_idle_sec=300)
        assert stats["failed"] == 1
        assert router.calls == 2  # single cluster retries (2 attempts), second cluster backed off
        calls_after_first = router.calls
        await cons.consolidate_threads_v2(min_idle_sec=300)
        assert router.calls == calls_after_first  # stream still in backoff window
    finally:
        await db.close()


async def test_write_memory_initializes_last_recalled_at_zero(tmp_path):
    _, db, _, _, indexer, _ = await _make_env(tmp_path)
    try:
        mid = await indexer.write_memory(
            summary="一条新的测试记忆，尚未被任何回合召回过。",
            category="episode",
            source_scope="chat",
            visibility="stream:qq:group:1",
            stream_id="qq:group:1",
            source_msg_ids=["m1"],
        )
        row = await db.fetchone(
            "SELECT recall_count, last_recalled_at FROM memories WHERE memory_id = ?",
            (mid,),
        )
        assert row["recall_count"] == 0
        assert row["last_recalled_at"] == 0
        await indexer.mark_memories_recalled([mid])
        row2 = await db.fetchone(
            "SELECT recall_count, last_recalled_at FROM memories WHERE memory_id = ?",
            (mid,),
        )
        assert row2["recall_count"] == 1
        assert row2["last_recalled_at"] > 0
    finally:
        await db.close()


def test_person_fact_rules_block_vague_and_remap_negative_fav():
    assert is_polluted_person_fact(
        "preference",
        "game_fav:1400小时",
        "自称是1400小时玩家（本轮未说明具体是哪款游戏）",
    )
    assert normalize_slot_key("preference", "game_fav:冷暴力", "对游戏《冷暴力》的游戏风格不感兴趣") == "dislike:冷暴力"
    slot = normalize_slot_key("preference", "game_fav", "自称是老玩家以撒很强")
    assert "自称是" not in slot


def test_citation_infer_explicit_searched_entity_and_non_match():
    m1 = SimpleNamespace(memory_id="mem_isaac", entities=["以撒的结合", "里罗"], summary="聊了以撒无伤通关", keywords_aliases="")
    m2 = SimpleNamespace(memory_id="mem_ram", entities=["内存价格"], summary="DDR5现货跌价", keywords_aliases="")

    assert infer_used_memory_ids(
        explicit_ids=["mem_ram"],
        searched_ids=["mem_isaac"],
        injected_ids=["mem_isaac", "mem_ram"],
        spoken_texts=["以撒里罗确实难"],
        memories=[m1, m2],
    ) == ["mem_ram"]

    assert infer_used_memory_ids(
        searched_ids=["mem_isaac"],
        injected_ids=["mem_ram"],
        spoken_texts=["刚查过了"],
        memories=[m1, m2],
    ) == ["mem_isaac"]

    assert infer_used_memory_ids(
        injected_ids=["mem_isaac", "mem_ram"],
        spoken_texts=["你玩里罗确实强啊"],
        memories=[m1, m2],
    ) == ["mem_isaac"]

    assert infer_used_memory_ids(
        injected_ids=["mem_isaac", "mem_ram"],
        spoken_texts=["嗯，在"],
        memories=[m1, m2],
    ) == []

    assert infer_used_memory_ids(
        searched_ids=["mem_isaac"],
        injected_ids=["mem_isaac"],
        spoken_texts=[],
        memories=[m1],
    ) == []


def test_memory_health_report_script(tmp_path):
    import memory_health_report as mhr

    db_file = tmp_path / "brain.sqlite"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE persons (person_id TEXT, relationship TEXT);
        CREATE TABLE memories (
            memory_id TEXT, status TEXT, source_scope TEXT, legacy INTEGER,
            cited_count INTEGER, recall_count INTEGER, last_recalled_at INTEGER,
            last_cited_at INTEGER, source_msg_ids_json TEXT, created_at INTEGER, event_ts INTEGER
        );
        CREATE TABLE context_diaries (diary_id TEXT, source_msg_ids_json TEXT);
        CREATE TABLE raw_messages (
            msg_id TEXT, stream_id TEXT, person_id TEXT, is_self INTEGER,
            content_text TEXT, consolidated INTEGER, created_at INTEGER
        );
        CREATE TABLE thread_watermarks (state TEXT, first_msg_ts INTEGER, pending_count INTEGER);
        CREATE TABLE thought_traces (recalled_refs TEXT, used_refs TEXT, created_at INTEGER);
        CREATE TABLE person_facts (slot_key TEXT, category TEXT, status TEXT, evidence_count INTEGER, content TEXT);
        CREATE TABLE llm_usage (role TEXT, ok INTEGER, latency_ms INTEGER, created_at INTEGER);
        """
    )
    now = int(time.time() * 1000)
    conn.execute("INSERT INTO persons VALUES ('p_h', 'stranger')")
    conn.execute(
        "INSERT INTO raw_messages VALUES ('m1', 'qq:group:123456789', 'p_h', 0, '你好啊世界', 1, ?)",
        (now - 60_000,),
    )
    conn.execute(
        "INSERT INTO memories VALUES ('mem_1', 'active', 'chat', 0, 0, 0, 0, 0, '[\"m1\"]', ?, ?)",
        (now, now - 60_000),
    )
    conn.execute("INSERT INTO thread_watermarks VALUES ('open', 0, 0)")
    conn.execute(
        "INSERT INTO person_facts VALUES ('game_fav:冷暴力', 'preference', 'tentative', 1, '对《冷暴力》不感兴趣')"
    )
    conn.commit()
    conn.close()

    rep = mhr.collect_report(db_file, days=3, now_ms=now)
    assert rep["memories"]["bad_last_recalled_at"] == 0
    assert rep["thread_watermarks"]["zombie_open"] == 1
    assert rep["person_facts"]["suspect_slots"] == 1
    day_row = next(iter(rep["qq_group_human_coverage"].values()))
    assert day_row["human_total"] == 1
    assert day_row["in_memories"] == 1


def test_cleanup_memory_hygiene_dry_run_and_apply(tmp_path):
    import cleanup_memory_hygiene as cmh

    db_file = tmp_path / "brain.sqlite"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE thread_watermarks (
            stream_id TEXT, thread_id TEXT, state TEXT,
            first_msg_ts INTEGER, pending_count INTEGER, last_msg_ts INTEGER, updated_at INTEGER
        );
        CREATE TABLE memories (
            memory_id TEXT, recall_count INTEGER, last_recalled_at INTEGER,
            source_msg_ids_json TEXT, updated_at INTEGER
        );
        CREATE TABLE person_facts (
            fact_id TEXT, person_id TEXT, category TEXT, slot_key TEXT,
            visibility TEXT, content TEXT, addressee_scope TEXT,
            status TEXT, legacy INTEGER, updated_at INTEGER
        );
        """
    )
    now = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO thread_watermarks VALUES ('qq:group:1', 'th_z', 'open', 0, 0, ?, ?)",
        (now - 5 * 3600_000, now - 5 * 3600_000),
    )
    conn.execute(
        "INSERT INTO memories VALUES ('mem_1', 0, ?, '[\"m1\", \"recall_2\", \"poke_3\"]', ?)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO person_facts VALUES ('pf_vague', 'p1', 'preference', 'game_fav:1400', 'stream:qq:group:1', "
        "'自称是1400小时玩家（本轮未说明具体是哪款游戏）', '', 'tentative', 0, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO person_facts VALUES ('pf_neg', 'p1', 'preference', 'game_fav:冷暴力', 'stream:qq:group:1', "
        "'对游戏《冷暴力》的游戏风格不感兴趣', '', 'tentative', 0, ?)",
        (now,),
    )
    conn.commit()
    conn.close()

    dry = cmh.cleanup_db(db_file, apply=False, now_ms=now)
    assert dry["zombie_watermarks_closed"] == 1
    assert dry["bad_last_recalled_reset"] == 1
    assert dry["memories_synthetic_stripped"] == 1
    assert dry["facts_superseded_polluted"] == 1
    assert dry["facts_slot_renamed"] == 1

    res = cmh.cleanup_db(db_file, apply=True, backup_dir=tmp_path / "baks", now_ms=now)
    assert Path(res["backup_path"]).is_file()

    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT state FROM thread_watermarks").fetchone()[0] == "closed"
    assert conn.execute("SELECT last_recalled_at FROM memories").fetchone()[0] == 0
    assert json.loads(conn.execute("SELECT source_msg_ids_json FROM memories").fetchone()[0]) == ["m1"]
    assert conn.execute("SELECT status FROM person_facts WHERE fact_id='pf_vague'").fetchone()[0] == "superseded"
    assert conn.execute("SELECT slot_key FROM person_facts WHERE fact_id='pf_neg'").fetchone()[0] == "dislike:冷暴力"
    conn.close()
