"""Memory V2 架构离线回归（无外部网络）。

覆盖 `docs/MEMORY_V2_IMPLEMENTATION_GUIDE.md` 要求锁死的几个不变量：
分词/FTS 转义、双 FTS5 同步清理、部分唯一索引、事务原子性、三域可见性、
线程解纠缠与水位线续接、玩梗门禁与 TTL、`engine="v1"` 回滚切换。
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from app.config import ConfigManager
from app.db.sqlite import Database, build_fts_queries, to_search_tokens
from app.llm.gateway import LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.memory.consolidator import MemoryConsolidator
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore, normalize_slot_key
from app.memory.recall import MemoryRecall, rewrite_cross_thread_query
from app.memory.vault import MemoryVault


async def _env(tmp_path):
    cm = ConfigManager(tmp_path)
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    vault = MemoryVault(tmp_path / "memory")
    persons = PersonStore(db, vault)
    indexer = MemoryIndexer(db)
    router = BrainModelRouter(cm, LLMGateway(), UsageTracker(db))
    cons = MemoryConsolidator(cm, db, vault, persons, indexer, router)
    recall = MemoryRecall(cm, persons, indexer)
    return cm, db, vault, persons, indexer, cons, recall


# ---------------------------------------------------------------- 分词 / 转义
def test_tokenizer_covers_bigrams_short_runs_and_unigrams():
    toks = to_search_tokens("技术群聊显卡升级与5070价格").split()
    assert "显卡" in toks and "5070" in toks
    assert "价格" in toks
    # 2~6 字整串保留
    assert "隆江猪脚饭" in to_search_tokens("隆江猪脚饭").split()
    # 单字兜底：一字口语提问也能命中
    assert to_search_tokens("秃").split() == ["秃"]
    # 虚词单字不入库，避免噪声
    assert "的" not in to_search_tokens("好的一天").split()


def test_fts_query_is_syntax_safe():
    import sqlite3

    and_q, or_q = build_fts_queries('C++ AI:test "quoted" AND/OR http://x')
    assert and_q and or_q
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
    conn.execute("INSERT INTO t(a) VALUES ('ai test http quoted')")
    # 关键：这两条 MATCH 不能抛 FTS5 syntax error
    conn.execute("SELECT count(*) FROM t WHERE t MATCH ?", (and_q,)).fetchone()
    assert conn.execute("SELECT count(*) FROM t WHERE t MATCH ?", (or_q,)).fetchone()[0] >= 1


# ---------------------------------------------------------------- 多端身份
async def test_nickname_change_never_splits_person(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        a = await persons.upsert_seen("qq", "1000000002", "小博he", stream_tag="群A")
        b = await persons.upsert_seen("qq", "1000000002", "经济实力：宛若神明", stream_tag="群A")
        assert a.person_id == b.person_id
        rows = await db.fetchall("SELECT person_id FROM persons")
        assert len(rows) == 1
        ident = await db.fetchone(
            "SELECT * FROM person_identities WHERE platform='qq' AND platform_uid='1000000002'"
        )
        assert ident["person_id"] == a.person_id
        assert "小博he" in json.loads(ident["aliases_json"])
        # 占位符昵称不得污染档案
        c = await persons.upsert_seen("qq", "1000000002", "1000000002")
        assert c.display_name != "1000000002"
    finally:
        await db.close()


async def test_identity_table_drives_lookup_not_persons_columns(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        rec = await persons.upsert_seen("qq", "777", "老王")
        # 模拟历史脏数据：persons 的 platform_uid 被写坏，但 identity 仍指向同一个人
        await db.execute("UPDATE persons SET platform_uid = '999' WHERE person_id = ?", (rec.person_id,))
        again = await persons.upsert_seen("qq", "777", "老王")
        assert again.person_id == rec.person_id
        assert len(await db.fetchall("SELECT person_id FROM persons")) == 1
    finally:
        await db.close()


# ---------------------------------------------------------------- 分槽事实
async def test_partial_unique_index_allows_single_confirmed_slot(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        f1 = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="drink_fav:咖啡",
            content="常喝冰美式", visibility="global", confidence=0.9,
        )
        f2 = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="drink_fav:咖啡",
            content="现在改喝拿铁了", visibility="global", confidence=0.9,
        )
        rows = await db.fetchall(
            "SELECT fact_id, status, superseded_by FROM person_facts "
            "WHERE person_id=? AND slot_key='drink_fav:咖啡'",
            (p.person_id,),
        )
        assert len(rows) == 2
        confirmed = [r for r in rows if r["status"] == "confirmed"]
        assert len(confirmed) == 1 and confirmed[0]["fact_id"] == f2
        old = next(r for r in rows if r["fact_id"] == f1)
        assert old["status"] == "superseded" and old["superseded_by"] == f2
    finally:
        await db.close()


async def test_slot_key_rejects_handle_style_and_category_names():
    """槽位键必须是"属性名"，不能是整句，也不能拿类目名当键。

    以前 `normalize_slot_key` 只要类目是多值的，就给任何带前缀的键追加「内容前 12 字」，
    等于给每条事实现造一个独一无二的键：永远不复用、永远只增不改，而召回按类目限额
    （每类 2 条），一条重复就能白吃一半预算。
    """
    assert normalize_slot_key("preference", "silence_request_child", "嫌友方Bot抢话时会让它别回复") == "silence_request_child"
    assert normalize_slot_key("taboo", "taboo_video_stats", "不爱听人提自己视频播放量") == "taboo_video_stats"
    # 类目名当键 → 收敛到 misc 桶
    assert normalize_slot_key("identity", "identity:要上课", "早上要上课") == "identity_misc:要上课"
    # 全角冒号
    assert normalize_slot_key("preference", "chat_pref：回复别太长", "让 SoulBot 别每条都回长段") == "chat_pref:回复别太长"
    # 单值键上挂整句后缀（>8 字）→ 直接弃掉后缀
    assert normalize_slot_key("preference", "reply_length_pref:嫌SoulBot回消息字数太多", "让 SoulBot 回短点") == "reply_length_pref"
    # 真正的多值前缀仍然保留子实体后缀（否则"喜欢以撒"会被"喜欢星露谷"软失效）
    multi = normalize_slot_key("preference", "game_fav", "卡关时会开以撒控制台作弊")
    assert multi.startswith("game_fav:") and len(multi.split(":", 1)[1]) <= 8, multi
    # 近义前缀收敛
    assert normalize_slot_key("preference", "love_game", "挑史低联机游戏").startswith("game_fav:")


async def test_confirmed_supersedes_shadow_tentative_same_slot(tmp_path):
    """先 tentative、后 confirmed 时必须把那条 tentative 也软失效。

    以前只查 `status='confirmed'` 去找"同槽旧行"，于是猜的那条永远留在 active，
    实测 `game_fav:以撒` 就同时挂着 confirmed 0.75 和 tentative 0.5 两行。
    """
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        weak = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="game_fav:以撒",
            content="知道以撒的百变怪调试", visibility="global", confidence=0.4,
        )
        strong = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="game_fav:以撒",
            content="以撒两百小时三百多个成就", visibility="global", confidence=0.85,
        )
        rows = await db.fetchall(
            "SELECT fact_id, status, superseded_by FROM person_facts "
            "WHERE person_id=? AND slot_key='game_fav:以撒'",
            (p.person_id,),
        )
        active = [r for r in rows if r["status"] in ("confirmed", "tentative")]
        assert len(active) == 1 and active[0]["fact_id"] == strong, rows
        assert next(r for r in rows if r["fact_id"] == weak)["superseded_by"] == strong
    finally:
        await db.close()


async def test_weak_write_after_confirmed_does_not_spawn_second_row(tmp_path):
    """同槽已有定论时，再来一条弱证据只加证据数，不许造第二行。"""
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        strong = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="game_fav:以撒",
            content="以撒两百小时三百多个成就", visibility="global", confidence=0.85,
        )
        again = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="game_fav:以撒",
            content="好像挺爱玩以撒的", visibility="global", confidence=0.4,
        )
        assert again == strong
        rows = await db.fetchall(
            "SELECT fact_id, status, evidence_count FROM person_facts "
            "WHERE person_id=? AND slot_key='game_fav:以撒'",
            (p.person_id,),
        )
        assert len(rows) == 1 and int(rows[0]["evidence_count"]) == 2, rows
    finally:
        await db.close()


async def test_list_active_slots_dedupes_same_slot(tmp_path):
    """整编前注入的「已有槽位」清单里同槽只留一条，别让重复键把清单挤满。"""
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="game_fav:以撒",
            content="玩以撒两百小时", visibility="global", confidence=0.85,
        )
        # 直接插一条同槽的旧式重复行（模拟历史上已经写坏的库）
        await db.execute(
            "INSERT INTO person_facts (fact_id, person_id, category, slot_key, content, visibility, "
            "source_stream, addressee_scope, confidence, evidence_count, status, is_banter, "
            "valid_from, expires_at, superseded_by, source_msg_ids_json, legacy, created_at, updated_at) "
            "VALUES ('pf_dup',?,'preference','game_fav:以撒','旧的一条','global','','',0.5,1,"
            "'tentative',0,1,NULL,NULL,'[]',0,1,1)",
            (p.person_id,),
        )
        slots = await persons.list_active_slots([p.person_id], limit_per_person=10)
        keys = [s["slot_key"] for s in slots if s["category"] == "preference"]
        assert keys.count("game_fav:以撒") == 1, slots
    finally:
        await db.close()


async def test_slot_keeps_its_category_when_model_disagrees(tmp_path):
    """同一件事被归到不同类目时不能变两条：槽位一旦存在，类目由槽位说了算。

    实测 `nickname_for_bot` 同时挂着一条 bot_meta、一条 identity。
    """
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        first = await persons.upsert_fact(
            person_id=p.person_id, category="bot_meta", slot_key="nickname_for_bot",
            content="以后固定叫我小S", visibility="global", confidence=0.9, addressee_scope="SELF",
        )
        second = await persons.upsert_fact(
            person_id=p.person_id, category="identity", slot_key="nickname_for_bot",
            content="习惯叫我小S", visibility="global", confidence=0.8, addressee_scope="SELF",
        )
        rows = await db.fetchall(
            "SELECT category, status FROM person_facts WHERE person_id=? AND slot_key='nickname_for_bot'",
            (p.person_id,),
        )
        assert {r["category"] for r in rows} == {"bot_meta"}, rows
        active = [r for r in rows if r["status"] in ("confirmed", "tentative")]
        assert len(active) == 1, rows
        _ = second
    finally:
        await db.close()


async def test_only_one_live_tentative_per_slot(tmp_path):
    """同槽不能堆两条互相打架的猜测：新猜测落进来时旧的 tentative 要一并软失效。"""
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        first = await persons.upsert_fact(
            person_id=p.person_id, category="temporary_state", slot_key="isaac_mark_issue",
            content="两百小时刷了三百多个成就，标记却还是普通标", visibility="global", confidence=0.5,
        )
        second = await persons.upsert_fact(
            person_id=p.person_id, category="temporary_state", slot_key="isaac_mark_issue",
            content="多次通关困难模式，标记仍是普通标", visibility="global", confidence=0.5,
        )
        rows = await db.fetchall(
            "SELECT fact_id, status FROM person_facts WHERE person_id=? AND slot_key='isaac_mark_issue'",
            (p.person_id,),
        )
        live = [r for r in rows if r["status"] in ("confirmed", "tentative")]
        assert len(live) == 1 and live[0]["fact_id"] == second, rows
        assert next(r for r in rows if r["fact_id"] == first)["status"] == "superseded"
    finally:
        await db.close()


async def test_reply_to_already_consolidated_message_does_not_crash(tmp_path):
    """回复一条**上一轮已经整编**的消息时，解纠缠不能 KeyError。

    `known_thread` 把上一批落盘事件的 `msg_id → thread_id` 记着，本轮窗口里没有那条消息、
    也就没有对应的 thread 壳。旧代码只设了 `assigned` 就直接 `threads[assigned]`，
    于是只要有人回复上一批已整编的消息，整个整编 cycle 就被 KeyError 打挂，
    而下一轮输入完全一样——那一流会永久卡死。
    """
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        # 上一轮已经落盘的事件：带着 thread_id 和一个原始消息号
        await indexer.write_memory(
            summary="上一轮已经记过一段话题，说好改天再聊。",
            entities=["老王"], keywords_aliases="", category="episode",
            source_scope="chat", visibility="stream:qq:group:1", stream_id="qq:group:1",
            thread_id="th_old", participants=[p.person_id], addressee_ids=[],
            source_msg_ids=["old_msg_1"], importance=0.5, event_ts=now - 3_600_000,
            now_ms=now - 3_600_000,
        )
        # 本轮：一条消息引用旧消息（续接），另一条正常发言
        for i, (mid, txt, meta) in enumerate([
            ("new_1", "[引用:old_msg_1 “说好改天再聊”] 那就今天聊吧", '{"message_seq": 101}'),
            ("new_2", "行啊，正好我现在有空", '{"message_seq": 102}'),
        ]):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (mid, "qq:group:1", p.person_id, "老王", txt, meta, now - 700_000 + i * 1000),
            )
        clusters, _filler = await cons.disentangle_for_consolidation(
            "qq:group:1", await db.fetchall("SELECT * FROM raw_messages ORDER BY created_at")
        )
        assert clusters, "应当至少解出一个簇"
        assert any(str(c["thread_id"]) == "th_old" for c in clusters), [
            c["thread_id"] for c in clusters
        ]
    finally:
        await db.close()


async def test_banter_never_overwrites_confirmed_fact(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="drink_fav:咖啡",
            content="常喝冰美式", visibility="global", confidence=0.9,
        )
        await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="drink_fav:咖啡",
            content="发誓只喝白开水", visibility="global", confidence=0.4, is_banter=True,
        )
        facts = await persons.recall_facts_for_context(p.person_id, chat_type="group", stream_id="qq:group:1")
        contents = [f.content for f in facts]
        assert "常喝冰美式" in contents
        assert all("白开水" not in c for c in contents)
    finally:
        await db.close()


async def test_bot_meta_attribution_gate_blocks_other_bot_rules(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "小博he")
        blocked = await persons.upsert_fact(
            person_id=p.person_id, category="bot_meta", slot_key="nickname_for_bot",
            content="让友方Bot不用叫主人大人", visibility="global",
            addressee_scope="OTHER_BOT", confidence=0.95,
        )
        assert blocked is None
        blocked2 = await persons.upsert_fact(
            person_id=p.person_id, category="preference", slot_key="address_term",
            content="友方Bot该称呼 SoulBot 为主人大人", visibility="global", confidence=0.95,
        )
        assert blocked2 is None
        # 本人自述客观偏好必须正常入库
        ok = await persons.upsert_fact(
            person_id=p.person_id, category="taboo", slot_key="diet_dislike:香菜",
            content="绝对不吃香菜", visibility="global", confidence=0.9,
        )
        assert ok is not None
        rows = await db.fetchall("SELECT * FROM person_facts WHERE person_id=?", (p.person_id,))
        assert len(rows) == 1 and rows[0]["slot_key"] == "diet_dislike:香菜"
    finally:
        await db.close()


def test_multi_value_slot_without_suffix_gets_stable_suffix():
    assert normalize_slot_key("preference", "game_fav", "最爱玩以撒").startswith("game_fav:")
    assert normalize_slot_key("preference", "game_fav", "最爱玩以撒") != normalize_slot_key(
        "preference", "game_fav", "爱玩星露谷"
    )
    # 单值槽不加后缀
    assert normalize_slot_key("bot_meta", "nickname_for_bot", "叫小S") == "nickname_for_bot"


async def test_temporary_state_decays_after_ttl(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        await persons.upsert_fact(
            person_id=p.person_id, category="temporary_state", slot_key="schedule:科目三",
            content="下周三考科目三", visibility="global", confidence=0.9, expires_at=now - 1000,
        )
        facts = await persons.recall_facts_for_context(p.person_id, chat_type="group", stream_id="qq:group:1")
        assert all("科目三" not in f.content for f in facts)
    finally:
        await db.close()


async def test_fact_bucket_quota_keeps_bot_meta_from_crowding_out(tmp_path):
    _, db, _, persons, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        for i in range(6):
            await persons.upsert_fact(
                person_id=p.person_id, category="bot_meta", slot_key=f"reply_tone_pref:l{i}",
                content=f"喜欢第{i}种语气", visibility="global", confidence=0.9,
            )
        await persons.upsert_fact(
            person_id=p.person_id, category="identity", slot_key="occupation",
            content="在杭州做后端", visibility="global", confidence=0.9,
        )
        facts = await persons.recall_facts_for_context(p.person_id, chat_type="group", stream_id="qq:group:1")
        cats = [f.category for f in facts]
        assert "identity" in cats
        assert cats.count("bot_meta") <= 2
    finally:
        await db.close()


async def test_non_owner_dm_without_known_peer_sees_no_private_facts(tmp_path):
    """私聊里不知道对面是谁时必须 fail-closed：不能把发言人自己的 private:* 事实顶出来。"""
    _, db, _, persons, indexer, _, recall = await _env(tmp_path)
    try:
        owner = await persons.upsert_seen("qq", "1000000003", "Alice", is_owner=True)
        await persons.upsert_fact(
            person_id=owner.person_id,
            category="temporary_state",
            slot_key="health:脂肪肝",
            content="轻度脂肪肝，别在群里提",
            visibility=f"private:{owner.person_id}",
            confidence=0.95,
        )
        # 严格/非统一模式下 peer_pid 为空 → 只能拿到 global/本流内容，private:* 一律不可见
        facts = await persons.recall_facts_for_context(
            owner.person_id, chat_type="private", stream_id="qq:private:1002",
            peer_pid="", is_owner=False, strict_group=True, unified=False,
        )
        assert facts == []
        # 指定了对方就是本人时才放行
        own = await persons.recall_facts_for_context(
            owner.person_id,
            chat_type="private",
            stream_id="qq:private:1000000003",
            peer_pid=owner.person_id,
            is_owner=True,
        )
        assert any("脂肪肝" in f.content for f in own)
    finally:
        await db.close()


# ---------------------------------------------------------------- 统一事件池
async def test_write_memory_syncs_both_fts_indexes(tmp_path):
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        mid = await indexer.write_memory(
            summary="大王脱发严重，一气之下剃了个大光头",
            entities=["大王"],
            keywords_aliases="秃头 没头发 剃光",
            category="episode",
            source_scope="chat",
            visibility="stream:qq:group:1",
            stream_id="qq:group:1",
            thread_id="th_1",
            participants=["p_dw"],
            source_msg_ids=["m1", "m2"],
        )
        for table in ("memories_fts", "memories_trigram_fts"):
            row = await db.fetchone(f"SELECT COUNT(*) AS c FROM {table} WHERE memory_id = ?", (mid,))
            assert int(row["c"]) == 1
        hits = await indexer.search_memories("秃", chat_type="group", stream_id="qq:group:1", limit=3)
        assert hits and hits[0].memory_id == mid
    finally:
        await db.close()


async def test_supersede_purges_both_fts_and_keeps_negative_guard(tmp_path):
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        old = await indexer.write_memory(
            summary="群友在讨论扣帽子相声的梗",
            entities=["扣帽子"], keywords_aliases="扣帽子 相声",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_old", participants=["p_a"],
        )
        unrelated = await indexer.write_memory(
            summary="群友晚上在聊炭火烤肉自助",
            entities=["烤肉"], keywords_aliases="吃烤肉",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_bbq", participants=["p_b"],
        )
        new = await indexer.write_memory(
            summary="扣其实是谐音抠的荤话，不是扣帽子",
            entities=["扣"], keywords_aliases="谐音 荤话",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_new", participants=["p_a"],
            supersedes=[old],
        )
        old_row = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id = ?", (old,))
        assert old_row["status"] == "superseded" and old_row["superseded_by"] == new
        for table in ("memories_fts", "memories_trigram_fts"):
            row = await db.fetchone(f"SELECT COUNT(*) AS c FROM {table} WHERE memory_id = ?", (old,))
            assert int(row["c"]) == 0
        unrel = await db.fetchone("SELECT status FROM memories WHERE memory_id = ?", (unrelated,))
        assert unrel["status"] == "active"
        hits = await indexer.search_memories("扣帽子", chat_type="group", stream_id="qq:group:1", limit=5)
        assert all(h.memory_id != old for h in hits)
    finally:
        await db.close()


async def test_update_memory_status_archive_purges_fts(tmp_path):
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        mid = await indexer.write_memory(
            summary="临时记下的测试事件内容",
            category="episode", source_scope="chat", visibility="global",
            stream_id="qq:group:1", participants=[],
        )
        assert await indexer.update_memory_status(mid, "archived") is True
        for table in ("memories_fts", "memories_trigram_fts"):
            row = await db.fetchone(f"SELECT COUNT(*) AS c FROM {table} WHERE memory_id = ?", (mid,))
            assert int(row["c"]) == 0
        hits = await indexer.search_memories("临时记下", chat_type="group", stream_id="qq:group:1", limit=5)
        assert all(h.memory_id != mid for h in hits)
    finally:
        await db.close()


async def test_transaction_rolls_back_everything_on_error(tmp_path):
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        before = await db.fetchone("SELECT COUNT(*) AS c FROM memories")
        with pytest.raises(RuntimeError):
            async with db.transaction():
                await indexer.write_memory(
                    summary="这条本来要落盘但事务会回滚",
                    category="episode", source_scope="chat", visibility="global",
                    stream_id="qq:group:1", participants=[],
                )
                raise RuntimeError("boom")
        after = await db.fetchone("SELECT COUNT(*) AS c FROM memories")
        assert int(before["c"]) == int(after["c"])
        fts = await db.fetchone("SELECT COUNT(*) AS c FROM memories_fts")
        assert int(fts["c"]) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------- 三域可见性
async def test_three_domain_visibility_isolation(tmp_path):
    _, db, _, persons, indexer, _, _ = await _env(tmp_path)
    try:
        owner = await persons.upsert_seen("qq", "1000000003", "Alice", is_owner=True)
        peer = await persons.upsert_seen("qq", "1001", "Jughead")
        third = await persons.upsert_seen("qq", "1002", "路人丙")
        await indexer.write_memory(
            summary="Alice 私聊说查出脂肪肝要戒奶茶",
            entities=["脂肪肝"], keywords_aliases="戒奶茶",
            category="episode", source_scope="private",
            visibility=f"private:{owner.person_id}",
            stream_id="qq:private:1000000003", participants=[owner.person_id],
        )
        await indexer.write_memory(
            summary="Jughead 私聊说下个月去杭州工作",
            entities=["杭州"], keywords_aliases="换工作",
            category="episode", source_scope="private",
            visibility=f"private:{peer.person_id}",
            stream_id="qq:private:1001", participants=[peer.person_id],
        )
        await indexer.write_memory(
            summary="群里聊到杭州房价又涨了",
            entities=["杭州"], keywords_aliases="房价",
            category="episode", source_scope="chat",
            visibility="stream:qq:group:1",
            stream_id="qq:group:1", participants=[third.person_id],
        )
        grp = await indexer.search_memories(
            "杭州 脂肪肝", chat_type="group", stream_id="qq:group:1", unified=False, limit=8
        )
        assert all(not m.visibility.startswith("private:") for m in grp)
        # 宽松非统一模式：非主人私聊可以回忆"公开群里发生过的事"，但碰不到任何 private:*
        lax = await indexer.search_memories(
            "杭州 脂肪肝", chat_type="private", stream_id="qq:private:1002",
            peer_pid=third.person_id, is_owner=False, strict_group=False, unified=False, limit=8,
        )
        assert any("杭州房价" in m.summary for m in lax)
        assert all(not m.visibility.startswith("private:") for m in lax)
        # 严格模式：私聊里就别跨窗口了
        strict = await indexer.search_memories(
            "杭州 脂肪肝", chat_type="private", stream_id="qq:private:1002",
            peer_pid=third.person_id, is_owner=False, strict_group=True, unified=False, limit=8,
        )
        assert not any("杭州房价" in m.summary for m in strict)
        assert all(not m.visibility.startswith("private:") for m in strict)
        owner_dm = await indexer.search_memories(
            "脂肪肝", chat_type="private", stream_id="qq:private:1000000003",
            peer_pid=owner.person_id, is_owner=True, limit=8,
        )
        assert any("脂肪肝" in m.summary for m in owner_dm)
    finally:
        await db.close()


async def test_autonomy_scope_quota_cannot_crowd_out_chat(tmp_path):
    _, db, _, persons, indexer, *_ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        for i in range(6):
            await indexer.write_memory(
                summary=f"我在网上看到关于杭州房价的第{i}篇长文",
                entities=["杭州"], keywords_aliases="房价 杭州",
                category="knowledge", source_scope="autonomy", visibility="global",
                stream_id="autonomy:self", participants=[],
            )
        await indexer.write_memory(
            summary="老王说他在杭州租房被中介坑了",
            entities=["杭州", "老王"], keywords_aliases="租房 中介",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", participants=[p.person_id],
        )
        hits = await indexer.search_memories("杭州", chat_type="group", stream_id="qq:group:1", limit=6)
        assert any("中介" in h.summary for h in hits)
        assert sum(1 for h in hits if h.source_scope == "autonomy") <= max(1, 6 // 3)
    finally:
        await db.close()


async def test_alias_only_terms_are_recallable(tmp_path):
    """bm25 权重必须按列数给全：口语别名只存在于 alias_tokens 列，权重错位就召回不到。"""
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        mid = await indexer.write_memory(
            summary="大王把头发全剃了",
            entities=[],
            keywords_aliases="秃头 没头发 光头",
            category="episode",
            source_scope="chat",
            visibility="stream:qq:group:1",
            stream_id="qq:group:1",
            participants=["p_dw"],
        )
        hits = await indexer.search_memories("秃", chat_type="group", stream_id="qq:group:1", limit=3)
        assert hits and hits[0].memory_id == mid
    finally:
        await db.close()


# ---------------------------------------------------------------- 线程解纠缠
async def test_disentangle_splits_interleaved_topics(tmp_path):
    _, db, _, _, _, cons, _ = await _env(tmp_path)
    try:
        base = int(time.time() * 1000) - 3_600_000
        msgs = [
            {"msg_id": "a1", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "content_text": "67个小朋友分67个橘子，只能切一刀，应该怎么切", "raw_meta_json": "{}", "created_at": base},
            {"msg_id": "a2", "stream_id": "qq:group:1", "person_id": "p2", "sender_name": "乙",
             "content_text": "明天是昨天的后天，那是星期几啊", "raw_meta_json": "{}", "created_at": base + 1000},
            {"msg_id": "a3", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "content_text": "横着切一刀叠起来就是最多的橘子", "raw_meta_json": "{}", "created_at": base + 2000},
            {"msg_id": "a4", "stream_id": "qq:group:1", "person_id": "p2", "sender_name": "乙",
             "content_text": "那不就是星期五吗", "raw_meta_json": "{}", "created_at": base + 3000},
            {"msg_id": "a5", "stream_id": "qq:group:1", "person_id": "p3", "sender_name": "丙",
             "content_text": "你们在说啥我完全看不懂", "raw_meta_json": "{}", "created_at": base + 4000},
        ]
        clusters, filler = await cons.disentangle_for_consolidation("qq:group:1", msgs)
        assert filler == []
        assert len(clusters) >= 2
        orange = next(c for c in clusters if any(m["msg_id"] == "a1" for m in c["msgs"]))
        orange_ids = [m["msg_id"] for m in orange["msgs"]]
        # 橘子题只能和橘子那条线程待在一起，星期题绝不能混进来
        assert "a2" not in orange_ids and "a3" in orange_ids
        week = next(c for c in clusters if any(m["msg_id"] == "a2" for m in c["msgs"]))
        assert "a4" in [m["msg_id"] for m in week["msgs"]]
        assert week["thread_id"] != orange["thread_id"]
    finally:
        await db.close()


async def test_disentangle_marks_pure_filler(tmp_path):
    _, db, _, _, _, cons, _ = await _env(tmp_path)
    try:
        base = int(time.time() * 1000) - 60_000
        msgs = [
            {"msg_id": "f1", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "content_text": "[动画表情]", "raw_meta_json": "{}", "created_at": base},
            {"msg_id": "f2", "stream_id": "qq:group:1", "person_id": "p1", "sender_name": "甲",
             "content_text": "嗯", "raw_meta_json": "{}", "created_at": base + 1000},
        ]
        clusters, filler = await cons.disentangle_for_consolidation("qq:group:1", msgs)
        assert clusters == []
        assert set(filler) == {"f1", "f2"}
    finally:
        await db.close()


async def test_watermark_hard_cap_continues_same_thread(tmp_path):
    """40 条硬上限切段：首段 40 条落盘，尾段以 parent_memory_id 续接同一条线程。"""
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        base = now - 900_000
        for i in range(45):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"hc{i}", "qq:group:1", p.person_id, "老王",
                 f"第{i}句关于烤肉的闲聊内容还行吧", "{}", base + i * 1000),
            )
        stats = await cons.consolidate_threads_v2(min_idle_sec=0)
        assert stats["memories"] >= 2
        rows = await db.fetchall(
            "SELECT memory_id, thread_id, parent_memory_id, source_msg_ids_json FROM memories "
            "WHERE legacy = 0 ORDER BY event_ts ASC"
        )
        cap = cons.config.app.memory.thread_max_pending
        assert len(rows[0]["source_msg_ids_json"]) > 0
        assert len(json.loads(rows[0]["source_msg_ids_json"])) == cap
        assert rows[0]["parent_memory_id"] is None
        assert len(json.loads(rows[1]["source_msg_ids_json"])) == min(cap, 45 - cap)
        assert rows[1]["parent_memory_id"] == rows[0]["memory_id"]
        assert rows[0]["thread_id"] == rows[1]["thread_id"]
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated = 0") == {"c": 0}
    finally:
        await db.close()


async def test_open_reset_watermark_adopts_continuation(tmp_path):
    """硬上限复位后（first_msg_ts=0）同一流唯一 open 线程，续聊消息必须接回该线程与上一条 memory。"""
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        prev = await indexer.write_memory(
            summary="群里热聊第一段达到 40 条硬上限落盘",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_prev", participants=[p.person_id],
            source_msg_ids=["old1"],
        )
        await indexer.upsert_thread_watermark(
            stream_id="qq:group:1", thread_id="th_prev", root_msg_id="old1", last_msg_id="old40",
            last_memory_id=prev, first_msg_ts=0, last_msg_ts=now - 600_000,
            pending_count=0, pending_msg_ids=[], state="open",
        )
        for j in range(3):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"cont{j}", "qq:group:1", p.person_id, "老王",
                 f"接着聊烤肉第{j}句，说说哪家自助靠谱", "{}", now - 620_000 + j * 1000),
            )
        stats = await cons.consolidate_threads_v2(min_idle_sec=0)
        assert stats["memories"] >= 1
        newest = await db.fetchone(
            "SELECT memory_id, thread_id, parent_memory_id, source_msg_ids_json FROM memories "
            "WHERE memory_id != ? ORDER BY event_ts DESC LIMIT 1",
            (prev,),
        )
        assert newest is not None
        assert newest["thread_id"] == "th_prev"
        assert newest["parent_memory_id"] == prev
        assert set(json.loads(newest["source_msg_ids_json"])) == {"cont0", "cont1", "cont2"}
    finally:
        await db.close()


async def test_cluster_flush_applies_supersedes_end_to_end(tmp_path, monkeypatch):
    """回归：整编落盘时 supersedes 必须真的生效（曾因在赋值前引用 mem_id 直接抛 UnboundLocalError）。"""
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "小博he")
        now = int(time.time() * 1000)
        old_id = await indexer.write_memory(
            summary="群友在讨论扣帽子相声的梗，SoulBot 猜是相声梗",
            entities=["扣帽子"], keywords_aliases="扣帽子 相声",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_old", participants=[p.person_id],
            source_msg_ids=["k1"], event_ts=now - 1_200_000, now_ms=now - 1_200_000,
        )
        for i, txt in enumerate(
            ["不是扣帽子，前面说的扣其实是谐音抠的荤话", "哈哈原来如此，难怪你当时笑成那样"]
        ):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"k2_{i}", "qq:group:1", p.person_id, "小博he", txt, "{}", now - 620_000 + i * 1000),
            )

        async def fake_extract(**kwargs):
            return {
                "summary": "小博he 澄清群里的“扣”其实是谐音“抠”的荤话，不是扣帽子相声梗",
                "entities": ["扣", "抠"],
                "keywords_aliases": "谐音 荤话",
                "category": "episode",
                "supersedes": [f"{old_id} (扣帽子相声梗)"],
                "importance": 0.6,
                "facts": [],
                # 模型常同时发一条指向同一条的 correction：绝不能把刚软失效的事件翻回 active
                "memory_corrections": [
                    {
                        "target_type": "hot_episode",
                        "target_id": old_id,
                        "action": "replace",
                        "corrected_text": "群里的扣是谐音抠的荤话",
                    }
                ],
                "_part_pids": [p.person_id],
                "_addressees": [],
            }

        monkeypatch.setattr(cons, "_extract_cluster", fake_extract)
        stats = await cons.consolidate_threads_v2(min_idle_sec=0)
        assert stats["memories"] == 1
        row = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id = ?", (old_id,))
        assert row["status"] == "superseded" and row["superseded_by"]
        fts = await db.fetchone("SELECT COUNT(*) AS c FROM memories_fts WHERE memory_id = ?", (old_id,))
        assert int(fts["c"]) == 0
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated = 0") == {"c": 0}
    finally:
        await db.close()


async def test_retired_engine_v1_flag_does_not_revive_legacy_hot_episodes(tmp_path):
    """V1 运行时已退役：engine=v1 只是旧的兼容配置值，不会再把热记忆层注回复盘。"""
    _, db, _, persons, indexer, _, recall = await _env(tmp_path)
    try:
        config = recall.config
        config.app.memory.strict_group_privacy = True
        config.app.memory.engine = "v1"  # 旧 flag 保持兼容，但不再启用 V1 召回
        wang = await persons.upsert_seen("qq", "1001", "老王")
        owner = await persons.upsert_seen("qq", "1000000003", "Alice", is_owner=True)
        fresh = await persons.upsert_seen("qq", "1003", "新来的")
        await indexer.add_hot_episode(
            summary="老王私聊说他查出脂肪肝，别跟群里说",
            source_stream="qq:private:1001",
            visibility_scope="private_confidential",
            participants=[wang.person_id],
        )
        await indexer.add_hot_episode(
            summary="主人私聊说了家里存款和体检结果",
            source_stream="qq:private:1000000003",
            visibility_scope="private_confidential",
            participants=[owner.person_id],
        )
        stranger_dm = await recall.gather(
            chat_type="private",
            participant_ids=[fresh.person_id],
            query_text="体检 存款 脂肪肝",
            stream_id="qq:private:1003",
            peer_pid=fresh.person_id,
            is_owner_context=False,
        )
        # 旧表仍可读（供审计/迁移），但召回永远不再返回 legacy 层。
        assert len(await indexer.list_hot_episodes(limit=10)) == 2
        assert stranger_dm.hot_episodes == []
        owner_dm = await recall.gather(
            chat_type="private",
            participant_ids=[owner.person_id],
            query_text="存款",
            stream_id="qq:private:1000000003",
            peer_pid=owner.person_id,
            is_owner_context=True,
        )
        assert owner_dm.hot_episodes == []
        assert owner_dm.fuzzy_pointers == []
    finally:
        await db.close()


async def test_memory_search_tool_uses_speaker_not_search_target_as_peer(tmp_path):
    """memory_search 的 person_id 是"搜谁"，可见域必须按"我在跟谁说话"算。"""
    from app.plugins.memory_tools import register_memory_tools
    from app.plugins.registry import ToolContext, ToolRegistry

    cm, db, vault, persons, indexer, _, _ = await _env(tmp_path)
    try:
        cm.app.memory.strict_group_privacy = True
        wang = await persons.upsert_seen("qq", "1001", "老王")
        stranger = await persons.upsert_seen("qq", "1002", "路人丙")
        await indexer.write_memory(
            summary="老王私聊说他体检出脂肪肝要戒奶茶",
            entities=["脂肪肝"],
            keywords_aliases="脂肪肝 戒奶茶",
            category="episode",
            source_scope="private",
            visibility=f"private:{wang.person_id}",
            stream_id="qq:private:1001",
            participants=[wang.person_id],
        )
        reg = ToolRegistry()
        register_memory_tools(reg, config=cm, vault=vault, indexer=indexer, persons=persons)
        ctx = ToolContext(
            stream_id="qq:private:1002",
            platform="qq",
            chat_type="private",
            sender_uid="1002",
            person_id=stranger.person_id,
            is_owner=False,
        )
        res = await reg.execute("memory_search", {"query": "脂肪肝 戒奶茶", "person_id": wang.person_id}, ctx)
        assert res["ok"] is True
        assert not any("脂肪肝" in m["summary"] for m in (res.get("memories") or []))
        # 拿到别人私密事件的 id 也不能归档它
        row = await db.fetchone("SELECT memory_id FROM memories WHERE summary LIKE '%脂肪肝%'")
        fg = await reg.execute("memory_forget", {"memory_id": row["memory_id"]}, ctx)
        assert fg["ok"] is False and "隐私" in str(fg.get("error", ""))
    finally:
        await db.close()


def test_parse_msg_reference_never_resolves_to_itself():
    """reply.data 只带 id 不带 seq 时，绝不能用本条消息自己的 message_seq 兜底（会自指）。"""
    from app.brain.thread_graph import parse_msg_reference

    msgs = [
        {"msg_id": "ob_a", "content_text": "老王说猪脚饭周二店休", "created_at": 1000,
         "raw_meta_json": json.dumps({"message_seq": 100})},
        {"msg_id": "ob_b", "content_text": "是啊我也记得", "created_at": 2000,
         "raw_meta_json": json.dumps({"message_seq": 101, "message": [
             {"type": "reply", "data": {"id": "1000000004"}}]})},
    ]
    by_id = {m["msg_id"]: m for m in msgs}
    by_seq = {100: msgs[0], 101: msgs[1]}
    qid, _snip, _body, _qseq, _ats = parse_msg_reference(msgs[1], by_id=by_id, by_seq=by_seq, window=msgs)
    assert qid != "ob_b"


async def test_knowledge_overwrite_only_kills_same_topic(tmp_path):
    """overwrite=True 只允许放宽"同主题"阈值，绝不能无差别软失效最近两条无关知识。"""
    from app.plugins.memory_tools import register_memory_tools
    from app.plugins.registry import ToolContext, ToolRegistry

    cm, db, vault, persons, indexer, _, _ = await _env(tmp_path)
    try:
        reg = ToolRegistry()
        register_memory_tools(reg, config=cm, vault=vault, indexer=indexer, persons=persons)
        ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web",
                          sender_uid="0", person_id="p_owner", is_owner=True)
        unrelated = await reg.execute(
            "verified_fact_save",
            {"topic": "宇树发布物理AI自进化计划", "fact": "宇树科技宣布启动内部物理AI模型自进化计划，属于长期研发方向。",
             "source": "上海证券报"},
            ctx,
        )
        target = await reg.execute(
            "verified_fact_save",
            {"topic": "香菜价格今年涨了多少", "fact": "今年香菜批发价同比上涨约三成，主要受夏季高温减产影响。",
             "source": "农业农村部"},
            ctx,
        )
        assert unrelated["ok"] and target["ok"]
        # 用 overwrite 更正"香菜"这一条
        fixed = await reg.execute(
            "verified_fact_save",
            {"topic": "香菜价格今年涨了多少", "fact": "今年香菜批发价同比上涨约两成（此前写的三成有误），主因夏季高温减产。",
             "source": "农业农村部", "overwrite": True},
            ctx,
        )
        assert fixed["ok"]
        rows = await db.fetchall(
            "SELECT memory_id, summary, status FROM memories WHERE category='knowledge' AND legacy=0"
        )
        by_summary = {r["summary"][:12]: r["status"] for r in rows}
        assert any("宇树" in s and st == "active" for s, st in by_summary.items()), rows
        assert sum(1 for st in by_summary.values() if st == "active") == 2  # 新香菜 + 宇树
    finally:
        await db.close()


async def test_skip_path_closes_watermark_instead_of_leaving_zombie(tmp_path, monkeypatch):
    """模型判定"这段没信息量"时，水位线必须跟着收口，不能留下永远 open 的僵尸行。"""
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        for i, txt in enumerate(["哈哈哈哈今天天气真好", "确实不错啊我也出去转了转", "回来累得不行直接睡了"]):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"z{i}", "qq:group:1", p.person_id, "老王", txt, "{}", now - 700_000 + i * 1000),
            )

        async def fake_extract(**kwargs):
            return None

        monkeypatch.setattr(cons, "_extract_cluster", fake_extract)
        stats = await cons.consolidate_threads_v2(min_idle_sec=0)
        assert stats["skipped"] == 1
        assert await db.fetchone("SELECT COUNT(*) AS c FROM memories WHERE legacy=0") == {"c": 0}
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}
        wms = await db.fetchall("SELECT state, pending_count FROM thread_watermarks")
        assert wms, "水位线行应当保留"
        assert all(w["state"] == "closed" and int(w["pending_count"]) == 0 for w in wms), wms
    finally:
        await db.close()


async def test_explicit_skip_json_is_honoured_without_retry(tmp_path):
    """模型返回 `{"skip": true}`（没有 summary 字段）是合法输出，不能被当成"空摘要"重试。

    这条以前没人测：`test_skip_path_closes_watermark_instead_of_leaving_zombie` 是直接
    monkeypatch `_extract_cluster` 返回 None，绕过了真正的"认 skip"判定。真实链路上
    `{"skip": true}` 会先撞上摘要校验 → 重试两次 → 抛 ConsolidationError，把本该归档的批次
    记成失败，进而污染线程水位线。
    """

    class _SkipRouter:
        def __init__(self) -> None:
            self.calls = 0

        def is_ready(self, role: str) -> bool:
            return True

        async def complete(self, role, messages, **kwargs):
            self.calls += 1
            return SimpleNamespace(content='{"skip": true}')

    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        now = int(time.time() * 1000)
        for i, txt in enumerate(["哈哈哈哈今天天气真好", "确实不错啊我也出去转了转", "回来累得不行直接睡了"]):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"sk{i}", "qq:group:1", p.person_id, "老王", txt, "{}", now - 700_000 + i * 1000),
            )

        router = _SkipRouter()
        cons.router = router
        stats = await cons.consolidate_threads_v2(min_idle_sec=0)
        assert router.calls == 1, "判 skip 就该一次调用收工，不该重试"
        assert stats["skipped"] == 1 and stats["failed"] == 0, stats
        assert await db.fetchone("SELECT COUNT(*) AS c FROM memories WHERE legacy=0") == {"c": 0}
        assert await db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated=0") == {"c": 0}
    finally:
        await db.close()


async def test_watermark_last_msg_ts_never_rewinds(tmp_path):
    """乱序补拉历史消息时，水位时间戳不能倒退。"""
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        now = int(time.time() * 1000)
        await indexer.upsert_thread_watermark(
            stream_id="qq:group:1", thread_id="th_x", root_msg_id="m1", last_msg_id="m9",
            last_msg_ts=now, first_msg_ts=now - 100_000, pending_count=1, pending_msg_ids=["m9"],
        )
        await indexer.upsert_thread_watermark(
            stream_id="qq:group:1", thread_id="th_x", root_msg_id="m1", last_msg_id="m0",
            last_msg_ts=now - 600_000, first_msg_ts=now - 700_000, pending_count=1, pending_msg_ids=["m0"],
        )
        row = await indexer.get_thread_watermark("qq:group:1", "th_x")
        assert int(row["last_msg_ts"]) == now
        assert int(row["first_msg_ts"]) == now - 700_000  # 跨度起点取更早的
        # 硬上限复位（first_msg_ts=0）必须能覆盖旧值
        await indexer.upsert_thread_watermark(
            stream_id="qq:group:1", thread_id="th_x", root_msg_id="m1", last_msg_id="m10",
            last_msg_ts=now + 1000, first_msg_ts=0, pending_count=0, pending_msg_ids=[], state="open",
        )
        row = await indexer.get_thread_watermark("qq:group:1", "th_x")
        assert int(row["first_msg_ts"]) == 0
    finally:
        await db.close()


async def test_third_party_relayed_fact_cannot_become_confirmed(tmp_path):
    """甲转述"乙的喜好"时，乙本段没开口 → 只能 tentative，不能升格成 confirmed。"""
    _, db, _, persons, indexer, cons, _ = await _env(tmp_path)
    try:
        a = await persons.upsert_seen("qq", "1001", "甲")
        b = await persons.upsert_seen("qq", "1002", "乙")
        parsed = {
            "summary": "甲在群里替乙说他最讨厌吃鱼",
            "facts": [
                {"person_id": b.person_id, "category": "taboo", "slot_key": "diet_dislike:鱼",
                 "content": "最讨厌吃鱼", "addressee_target": "PEER", "confidence": 0.9},
                {"person_id": a.person_id, "category": "preference", "slot_key": "drink_fav:咖啡",
                 "content": "每天必须喝一杯冰美式", "addressee_target": "PEER", "confidence": 0.9},
            ],
            "_part_pids": [a.person_id, b.person_id],
            "_addressees": [],
        }
        ids = await cons._write_cluster_facts(
            parsed, stream_id="qq:group:1", visibility="stream:qq:group:1",
            msg_ids=["m1"], name_to_pid={}, now=int(time.time() * 1000),
            authors={a.person_id},  # 本段只有甲开过口
        )
        assert len(ids) == 2
        rows = await db.fetchall(
            "SELECT person_id, slot_key, status FROM person_facts WHERE legacy=0 ORDER BY slot_key"
        )
        status = {r["slot_key"]: r["status"] for r in rows}
        assert status["diet_dislike:鱼"] == "tentative"
        assert status["drink_fav:咖啡"] == "confirmed"
    finally:
        await db.close()


async def test_nested_transaction_failure_never_commits(tmp_path):
    """内层事务失败但异常被外层吞掉时，最外层必须整体回滚而不是提交半截写入。"""
    _, db, _, _, indexer, *_ = await _env(tmp_path)
    try:
        with pytest.raises(RuntimeError):
            async with db.transaction():
                await indexer.write_memory(
                    summary="这条不该被提交",
                    category="episode", source_scope="chat", visibility="global",
                    stream_id="qq:group:1", participants=[],
                )
                try:
                    async with db.transaction():
                        await indexer.write_memory(
                            summary="嵌套里写的也不该提交",
                            category="episode", source_scope="chat", visibility="global",
                            stream_id="qq:group:1", participants=[],
                        )
                        raise RuntimeError("inner boom")
                except RuntimeError:
                    pass  # 故意吞掉内层异常
        assert await db.fetchone("SELECT COUNT(*) AS c FROM memories") == {"c": 0}
        assert await db.fetchone("SELECT COUNT(*) AS c FROM memories_fts") == {"c": 0}
    finally:
        await db.close()


# ---------------------------------------------------------------- 指代改写
def test_rewrite_cross_thread_query_borrows_nouns():
    window = [
        {"content_text": "昨天又去老街口那家猪脚饭店扑空了"},
        {"content_text": "笑死，自己记不住日子"},
    ]
    out = rewrite_cross_thread_query("他刚才说那家店周几关门来着？", window)
    assert "猪脚饭店" in out or "猪脚" in out
    # 没有代词线索时不改写（避免污染普通检索）
    assert rewrite_cross_thread_query("隆江猪脚饭好吃吗", window) == "隆江猪脚饭好吃吗"


# ---------------------------------------------------------------- 引擎回滚
async def test_engine_v1_rollback_is_retired_and_legacy_layers_stay_unread(tmp_path):
    """V1 rollback is retired: old tables stay readable, but the flag cannot switch recall back."""
    cm, db, _, persons, indexer, _, recall = await _env(tmp_path)
    try:
        await indexer.add_hot_episode(
            summary="群里聊了中国人能飞的三叶草梗", source_stream="qq:group:1"
        )
        ptr = await indexer.add_pointer(
            fuzzy_label="三叶草 老梗",
            keywords="三叶草 刷屏",
            file_ref="archive/2026-11-01_legacy.md",
            source_stream="qq:group:1",
            event_date="2026-11-01",
        )
        p = await persons.upsert_seen("qq", "1", "老王")
        await persons.apply_fact_operations(p.person_id, [{"op": "add", "tag": "规则", "fact": "规则一：少刷屏"}])
        cm.app.memory.engine = "v1"
        bundle = await recall.gather(
            chat_type="group", participant_ids=[p.person_id], query_text="三叶草 刷屏"
        )
        # 旧 flag 不再切换引擎：热记忆/指针/V1 Markdown profile 事实均不再注入；旧表本身仍可读。
        assert bundle.memories == []
        assert bundle.hot_episodes == []
        assert bundle.fuzzy_pointers == []
        assert bundle.core_highlights == []
        assert len(await indexer.list_hot_episodes(limit=10)) == 1
        assert any(x.pointer_id == ptr.pointer_id for x in await indexer.list_pointers(limit=10))
        assert not bundle.person_facts.get(p.person_id)
    finally:
        await db.close()


async def test_v2_run_cycle_stops_legacy_archive_and_pointer_writes(tmp_path, monkeypatch):
    """V2 run_cycle must not archive V1 hot rows or write V1 pointers. Old tables stay readable."""
    _, db, _, _, indexer, cons, _ = await _env(tmp_path)
    try:
        old = await indexer.add_hot_episode(
            summary="四十八小时之前的旧热记忆",
            source_stream="qq:group:1",
            created_at=int(time.time() * 1000) - 48 * 3600 * 1000,
        )

        async def _explode_add_pointer(*args, **kwargs):
            raise AssertionError("V2 run_cycle must not write V1 pointers")

        monkeypatch.setattr(indexer, "add_pointer", _explode_add_pointer)
        res = await cons.run_cycle(min_idle_sec=0)
        assert res["archived"] == 0
        row = await db.fetchone("SELECT archived FROM hot_episodes WHERE episode_id = ?", (old.episode_id,))
        assert row["archived"] == 0
        assert await db.fetchone("SELECT COUNT(*) AS c FROM memory_pointers") == {"c": 0}
        assert len(await indexer.list_hot_episodes(limit=10, include_archived=True)) == 1
    finally:
        await db.close()


async def test_engine_v2_exposes_memories_and_bridge_facts(tmp_path):
    cm, db, _, persons, indexer, _, recall = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "老王")
        await persons.apply_fact_operations(p.person_id, [{"op": "add", "tag": "规则", "fact": "规则一：少刷屏"}])
        mid = await indexer.write_memory(
            summary="老王说他上周去老街口吃了隆江猪脚饭",
            entities=["老王", "猪脚饭"], keywords_aliases="猪脚饭 老街口",
            category="episode", source_scope="chat", visibility="stream:qq:group:1",
            stream_id="qq:group:1", thread_id="th_1", participants=[p.person_id],
            source_msg_ids=["m1"],
        )
        bundle = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="猪脚饭",
            focus_text="那家猪脚饭咋样",
            focus_pids=[p.person_id],
            stream_id="qq:group:1",
        )
        assert any(m.memory_id == mid for m in bundle.memories)
        # V1 Markdown profile 事实不再进入 V2 召回（只保留 V2 person_facts）
        assert not any("少刷屏" in f for f in bundle.person_facts.get(p.person_id, []))
    finally:
        await db.close()


async def test_v2_recent_memories_respects_max_age_hours(tmp_path):
    """超过 max_age_hours 的陈旧群聊事件（如两天前的《养群友A指南》）绝不能借近期流水账无条件注入。"""
    _, db, _, persons, indexer, _, _ = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "小博he")
        now = int(time.time() * 1000)
        old_id = await indexer.write_memory(
            summary="小博he发了一个《养群友A指南》的图片调侃群友",
            stream_id="qq:group:1",
            participants=[p.person_id],
            event_ts=now - 48 * 3600 * 1000,
        )
        fresh_id = await indexer.write_memory(
            summary="大家刚在群里讨论晚上去吃火锅",
            stream_id="qq:group:1",
            participants=[p.person_id],
            event_ts=now - 3600 * 1000,
        )
        recent = await indexer.list_recent_memories(
            stream_id="qq:group:1",
            chat_type="group",
            limit=3,
            max_age_hours=6.0,
            now_ms=now,
        )
        ids = {m.memory_id for m in recent}
        assert fresh_id in ids
        assert old_id not in ids
    finally:
        await db.close()


async def test_v2_sticker_only_turn_skips_search_and_no_v1_fallback(tmp_path):
    """纯 [图片:[动画表情]] + [@我] 触发不该用“动画表情”去跨群拉旧吵架记录，更不能回退 V1 凑数。"""
    _, db, vault, persons, indexer, _, recall = await _env(tmp_path)
    try:
        p = await persons.upsert_seen("qq", "1", "Alice")
        now = int(time.time() * 1000)
        # 制造跨群旧记忆（带“动画表情”和拌嘴关键词），以及 V1 指针
        await indexer.write_memory(
            summary="Alice 连续发送多个默认[动画表情]调侃群友，SoulBot 回怼别翻来覆去就那两句",
            keywords_aliases="动画表情 默认表情 别翻来覆去",
            stream_id="qq:group:99",
            participants=[p.person_id],
            event_ts=now - 24 * 3600 * 1000,
        )
        md_ref = "archive/2026-11-21_noise.md"
        vault.write_markdown(md_ref, {"title": "旧事"}, "斗图记录")
        await indexer.add_pointer(
            fuzzy_label="动画表情斗图",
            keywords="动画表情 斗图 默认表情",
            file_ref=md_ref,
            source_stream="qq:group:99",
            participants=[p.person_id],
            event_date="2026-11-21",
        )

        # 1) 纯表情/引用 turn：应干脆跳过检索，且严禁回退 V1
        sticker_bundle = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="[引用:ob_1] [@我] [图片:[动画表情]]",
            focus_text="[@我] [图片:[动画表情]]",
            focus_pids=[p.person_id],
            stream_id="qq:group:1",
        )
        assert sticker_bundle.memories == []
        assert sticker_bundle.fuzzy_pointers == []
        assert sticker_bundle.hot_episodes == []
        assert sticker_bundle.recalled_refs == []

        # 2) 有明确实词查询且命中时，recalled_refs 必须填入供 WebUI Trace 展示
        hit_id = await indexer.write_memory(
            summary="Alice 说周末约着一起打黑神话悟空",
            entities=["黑神话悟空"],
            keywords_aliases="黑神话 悟空 周末",
            stream_id="qq:group:1",
            participants=[p.person_id],
            event_ts=now - 30 * 60 * 1000,
        )
        hit_bundle = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="黑神话悟空还打不打",
            focus_text="黑神话悟空还打不打",
            focus_pids=[p.person_id],
            stream_id="qq:group:1",
        )
        assert any(m.memory_id == hit_id for m in hit_bundle.memories)
        assert hit_id in hit_bundle.recalled_refs
    finally:
        await db.close()


async def test_consolidator_blocks_other_bot_suffix_and_debug_complaints(tmp_path):
    """整编写入和读出两道门禁都必须拦截 `:友方Bot` 后缀规则和调试抱怨，只留真实个人事实。"""
    from app.memory.bot_aliases import set_other_bot_aliases

    class _ExtractRouter:
        def is_ready(self, role: str) -> bool:
            return True

        async def complete(self, role, messages, **kwargs):
            payload = {
                "skip": False,
                "summary": "小博he吐槽其他机器人，顺带提到自己不吃香菜。",
                "entities": ["香菜"],
                "keywords_aliases": "香菜",
                "category": "episode",
                "importance": 0.6,
                "addressees": ["SELF", "OTHER_BOT"],
                "facts": [
                    {
                        "person_id": "小博he",
                        "category": "preference",
                        "slot_key": "reply_length_pref:友方Bot",
                        "content": "要求友方Bot以后回复短着点不超过十个字",
                        "visibility": "global",
                        "addressee_target": "OTHER_BOT",
                        "confidence": 0.9,
                        "is_banter": False,
                    },
                    {
                        "person_id": "小博he",
                        "category": "bot_meta",
                        "slot_key": "debug_complaint",
                        "content": "觉得机器人太人机感了，老出bug重启",
                        "visibility": "global",
                        "addressee_target": "SELF",
                        "confidence": 0.9,
                        "is_banter": False,
                    },
                    {
                        "person_id": "小博he",
                        "category": "taboo",
                        "slot_key": "diet_dislike:香菜",
                        "content": "绝对不吃香菜",
                        "visibility": "global",
                        "addressee_target": "SELF",
                        "confidence": 0.95,
                        "is_banter": False,
                    },
                ],
            }
            return SimpleNamespace(content=json.dumps(payload, ensure_ascii=False))

    _, db, _, persons, _, cons, _ = await _env(tmp_path)
    # _env() 会新建 ConfigManager 并按 persona 配置重置别名栈，所以要在它之后再设置。
    set_other_bot_aliases(["友方Bot"])
    try:
        cons.router = _ExtractRouter()
        await db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES "
            "('qq:group:1','qq','group','测试群')"
        )
        p = await persons.upsert_seen("qq", "1", "小博he")
        now = int(time.time() * 1000)
        for i, txt in enumerate(["别叫主人大人啦", "这也太人机感了每次出bug重启", "反正我绝对不吃香菜"]):
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, "
                "raw_meta_json, consolidated, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (f"c{i}", "qq:group:1", p.person_id, "小博he", txt, "{}", now - 600_000 + i * 1000),
            )
        await cons.consolidate_threads_v2(min_idle_sec=0)
        rows = await db.fetchall("SELECT slot_key, content FROM person_facts WHERE person_id = ?", (p.person_id,))
        assert len(rows) == 1 and rows[0]["slot_key"] == "diet_dislike:香菜", rows

        # 模拟历史上已写入库里的脏数据，召回门禁也要能兜底过滤掉
        await db.execute(
            "INSERT INTO person_facts (fact_id, person_id, category, slot_key, content, visibility, "
            "source_stream, addressee_scope, confidence, evidence_count, status, is_banter, valid_from, "
            "expires_at, superseded_by, source_msg_ids_json, legacy, created_at, updated_at) "
            "VALUES ('pf_dirty_1', ?, 'bot_meta', 'reply_length_pref:友方Bot', '友方Bot回复不超过十个字', "
            "'global', 'qq:group:1', 'SELF', 0.9, 1, 'confirmed', 0, ?, NULL, NULL, '[]', 0, ?, ?)",
            (p.person_id, now, now, now),
        )
        recalled = await persons.recall_facts_for_context(
            p.person_id, chat_type="group", stream_id="qq:group:1"
        )
        assert [f.slot_key for f in recalled] == ["diet_dislike:香菜"]
    finally:
        await db.close()


async def test_nested_tags_meta_noise_and_deep_image_lookback(tmp_path):
    """嵌套表情包标签剥离、R1/底模元噪音拦截、以及群聊 16 条跨折叠看图窗口回归。"""
    import io
    from PIL import Image
    from app.brain.prompt_builder import PromptBuilder
    from app.memory.indexer import strip_chat_noise_tags
    from app.memory.person_store import is_polluted_person_fact
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState
    from app.sensory.image_cache import ImageCache

    assert strip_chat_noise_tags("[图片:[动画表情]] [图片#img_064592d91aa6]") == ""
    assert is_polluted_person_fact("bot_meta", "SoulBot_default_style", "不喂限词默认就是贴吧腔，源于R1训练语料")
    assert is_polluted_person_fact("taboo", "taboo_word:行", "别老说行，换个说法")

    cm = ConfigManager(tmp_path)
    cache = ImageCache(tmp_path / "imgs", max_files=50, max_mb=50)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 180, 220)).save(buf, format="JPEG")
    rec = cache.save(buf.getvalue(), mime="image/jpeg", stream_id="qq:group:1", msg_id="m_img")

    now = int(time.time() * 1000)

    def _build(ask_text: str) -> list[dict]:
        # 先加 3 条连续相同消息以触发折叠，再放目标图片 + 10 条他人插话
        msgs = [
            {"msg_id": f"dup_{i}", "person_id": "p_1", "sender_name": "u1", "content_text": "哦", "created_at": now - 60_000 + i * 1000}
            for i in range(3)
        ]
        msgs.append(
            {"msg_id": "m_img", "person_id": "p_1", "sender_name": "u1", "content_text": f"[图片:[图片]] [图片#{rec.image_id}]", "created_at": now - 40_000}
        )
        for j in range(10):
            msgs.append(
                {"msg_id": f"f_{j}", "person_id": "p_2", "sender_name": "u2", "content_text": f"讨论第{j}轮", "created_at": now - 20_000 + j * 1000}
            )
        msgs.append(
            {"msg_id": "m_ask", "person_id": "p_1", "sender_name": "u1", "is_at_bot": True, "content_text": ask_text, "created_at": now}
        )
        return PromptBuilder(cm, image_cache=cache).build_planner_messages(
            self_state=SelfState(),
            stream=ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="群"),
            recall=RecallBundle(),
            recent_messages=msgs,
            trigger_type="at_mention",
        )

    # A019：攒够 10 条他人插话（>3）又只是纯文字追问 → 这张图早已不是焦点，不附像素
    plain = _build("[@我] 哪里写38块了")
    assert isinstance(plain[1]["content"], str)
    assert "焦点类型" not in plain[1]["content"]

    # 认知瘦身：跨 10 条路人插话的旧图不再靠「这图里」词表自动捞回（只保留硬关联图）；
    # 行内 #img_xxx 仍在，模型想看细节可以自己调 vision_read。
    with_img = _build("[@我] 这图里哪里写38块了")
    assert isinstance(with_img[1]["content"], str)
    assert "焦点类型" not in with_img[1]["content"]
    assert rec.image_id in with_img[1]["content"]
