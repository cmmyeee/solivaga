from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.brain.focus_images import resolve_focus_images
from app.brain.hot_session import HotSessionManager
from app.brain.person_ref import build_person_refs, resolve_person_ref_async
from app.brain.planner import CognitivePlanner, _dumps_capped_trace
from app.brain.reflection import SelfReflectionEngine
from app.brain.self_core import MOOD_LABEL_DECAY_MIN, SelfCore
from app.brain.self_model import MAX_BELIEFS, SelfModelStore
from app.brain.social_outcome import _target_person_id
from app.brain.bubble_text import sanitize_bubbles
from app.brain.thread_graph import parse_msg_reference
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import LLMResponse
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore, _FACT_TAG_RE
from app.memory.vault import MemoryVault
from app.plugins.registry import ToolContext, ToolRegistry
from app.runtime import SoulFlowRuntime
from app.schemas import MoodDelta, UnifiedMessageEvent
from app.server.api import _recent_thoughts, create_app


# ---------------------------------------------------------------------------
# A0-1: 对话理解 (P1-04, P3-06, P2-02, P2-04)
# ---------------------------------------------------------------------------


def test_p1_04_and_p3_06_missing_qseq_fails_closed_and_focus_images_by_seq():
    kept = [
        {
            "msg_id": "ob_101",
            "sender_name": "甲",
            "person_id": "p1",
            "content_text": "[图片 #img_aaaaaaaa]",
            "raw_meta_json": json.dumps({"message_seq": 100}),
            "created_at": 1000,
        },
        {
            "msg_id": "ob_202",
            "sender_name": "乙",
            "person_id": "p2",
            "content_text": "这是新图 [图片 #img_bbbbbbbb]",
            "raw_meta_json": json.dumps({"message_seq": 555}),
            "created_at": 2000,
        },
    ]
    by_id = {m["msg_id"]: m for m in kept}
    by_seq = {100: kept[0], 555: kept[1]}

    # 显式带 qseq=999 但不在窗口内时，必须 fail-closed（返回原始未知 ob_999，不改写成 ob_101），
    # 绝不回退到通用 snippet "[图片]" 或 qname 错配旧图
    msg_missing = {
        "msg_id": "ob_301",
        "sender_name": "丙",
        "person_id": "p3",
        "content_text": "[引用:ob_999 (甲) “[图片]”] 这张图咋样",
        "raw_meta_json": json.dumps({"message": [{"type": "reply", "data": {"id": "999", "seq": "999", "name": "甲"}}]}),
        "created_at": 3000,
    }
    qid_missing, *_ = parse_msg_reference(msg_missing, by_id=by_id, by_seq=by_seq, window=kept)
    assert qid_missing != "ob_101"
    fi_missing = resolve_focus_images([*kept, msg_missing], target_idx=2)
    assert fi_missing.ids == []

    # qseq=555 在窗口内时，resolve_focus_images 应通过 by_seq 精确命中 ob_202 的 img_bbbbbbbb（P3-06）
    msg_hit = {
        "msg_id": "ob_303",
        "sender_name": "丙",
        "person_id": "p3",
        "content_text": "[引用:ob_alias_555 (乙) “这是新图”] 放大看",
        "raw_meta_json": json.dumps({"message": [{"type": "reply", "data": {"id": "alias_555", "seq": "555", "name": "乙"}}]}),
        "created_at": 3000,
    }
    fi_hit = resolve_focus_images([*kept, msg_hit], target_idx=2)
    assert fi_hit.ids == ["img_bbbbbbbb"]


@pytest.mark.asyncio
async def test_p2_02_plain_text_multiline_mentions_split_into_separate_plans(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    reg = ToolRegistry()

    class _PlainRouter:
        def __init__(self, text: str):
            self.text = text

        def is_ready(self, role: str) -> bool:
            return True

        def resolve_provider(self, role: str):
            return None

        async def complete(self, role, messages, **kwargs):
            return LLMResponse(content=self.text, reasoning_content="")

    ctx = ToolContext(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="1001",
        person_id="p_a",
        person_refs={"张三": "p_a", "李四": "p_b"},
    )

    p1 = CognitivePlanner(cm, _PlainRouter("哈哈\n[@李四] 你说啥"), reg)
    dec1, _ = await p1.decide([{"role": "user", "content": "hi"}], ctx)
    assert dec1.action == "speak"
    assert dec1.speech_plan is not None and dec1.speech_plan.mention_person_id is None
    assert dec1.speech_plan.bubbles == ["哈哈"]
    assert len(dec1.extra_plans) == 1
    assert dec1.extra_plans[0].mention_person_id == "p_b"
    assert dec1.extra_plans[0].bubbles == ["你说啥"]

    p2 = CognitivePlanner(cm, _PlainRouter("[@张三] 哈哈\n[@李四] 收到"), reg)
    dec2, _ = await p2.decide([{"role": "user", "content": "hi"}], ctx)
    assert dec2.speech_plan is not None and dec2.speech_plan.mention_person_id == "p_a"
    assert len(dec2.extra_plans) == 1 and dec2.extra_plans[0].mention_person_id == "p_b"


@pytest.mark.asyncio
async def test_p2_04_recall_filters_pending_focus_and_keeps_surviving_at(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path / "rt_recall")
    await rt.start()
    try:
        sid = "qq:group:88"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="撤回群")
        hf = rt.heartflow
        hf._pending_direct_meta[sid] = {
            "msg_id": "ob_m1",
            "person_id": "p_1",
            "is_owner": False,
            "focus": [
                {"msg_id": "ob_m1", "person_id": "p_1", "is_owner": False},
                {"msg_id": "ob_m2", "person_id": "p_2", "is_owner": False},
            ],
        }
        pending_task = asyncio.create_task(asyncio.sleep(60))
        hf._debounce_tasks[sid] = pending_task

        def _recall_ev(rid: str, mid: str) -> UnifiedMessageEvent:
            return UnifiedMessageEvent(
                msg_id=rid,
                stream_id=sid,
                platform="qq",
                chat_type="group",
                chat_name="撤回群",
                sender_uid="1001",
                sender_name="群友",
                content_text="[撤回了一条消息]",
                created_at=int(time.time() * 1000),
                raw_meta={"recalled_msg_id": mid},
            )

        # 撤回主聚焦 ob_m1：应保留 ob_m2 并提升为主聚焦，不取消防抖
        await hf.on_incoming_event(_recall_ev("recall_1", "ob_m1"))
        assert not pending_task.cancelled()
        meta = hf._pending_direct_meta.get(sid)
        assert meta is not None
        assert meta["msg_id"] == "ob_m2"
        assert [f["msg_id"] for f in meta["focus"]] == ["ob_m2"]

        # 再撤回最后一条 ob_m2：此时才清掉 pending 并取消防抖
        await hf.on_incoming_event(_recall_ev("recall_2", "ob_m2"))
        await asyncio.sleep(0)
        assert sid not in hf._pending_direct_meta
        assert pending_task.cancelled()
    finally:
        await rt.stop()


# ---------------------------------------------------------------------------
# A0-2: 人物记忆 (P1-05, P1-06, P3-01)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_05_duplicate_name_bare_ref_ambiguous_and_aN_bounds(tmp_path: Path):
    db = Database(tmp_path / "dup.sqlite")
    await db.connect()
    try:
        ps = PersonStore(db, MemoryVault(tmp_path / "vault_dup"))
        p1 = await ps.upsert_seen("qq", "1001", "小明")
        p2 = await ps.upsert_seen("qq", "1002", "小明")
        p3 = await ps.upsert_seen("qq", "1003", "小红")

        msgs = [
            {"person_id": p1.person_id, "sender_name": "小明"},
            {"person_id": p2.person_id, "sender_name": "小明"},
            {"person_id": p3.person_id, "sender_name": "小红"},
        ]
        refs = build_person_refs(messages=msgs, persons=[p1, p2, p3])
        assert "小明" not in refs, "重名裸称不应隐式映射到单一 person_id"
        assert refs["小红"] == p3.person_id
        assert refs["小明#a1"] in {p1.person_id, p2.person_id}
        assert refs["小明#a2"] in {p1.person_id, p2.person_id}
        assert refs["小明#a1"] != refs["小明#a2"]

        ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1001", person_id=p1.person_id, person_refs=refs)
        assert await resolve_person_ref_async("小明", ctx, ps) == ""
        assert await resolve_person_ref_async("小明#a1", ctx, ps) == refs["小明#a1"]
        assert await resolve_person_ref_async("小明#a2", ctx, ps) == refs["小明#a2"]
        assert await resolve_person_ref_async("小明#a0", ctx, ps) == ""
        assert await resolve_person_ref_async("小明#a99", ctx, ps) == ""
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_06_and_p3_01_person_fact_ambiguous_block_superseded_link_and_personality_tag(tmp_path: Path):
    # P3-01: 性格标签能被解析器识别
    m = _FACT_TAG_RE.match("[性格] 外冷内热")
    assert m is not None and m.group(1) == "性格"

    db = Database(tmp_path / "pf.sqlite")
    await db.connect()
    try:
        ps = PersonStore(db, MemoryVault(tmp_path / "vault_pf"))
        p = await ps.upsert_seen("qq", "30001", "林林")
        f1 = await ps.upsert_fact(
            person_id=p.person_id,
            category="personality",
            slot_key="trait:stranger",
            content="对陌生人很高冷",
            visibility="global",
            confidence=0.9,
            require_corroboration=False,
        )
        f2 = await ps.upsert_fact(
            person_id=p.person_id,
            category="personality",
            slot_key="temper:morning",
            content="没睡醒时显得高冷",
            visibility="stream:qq:group:1",
            confidence=0.9,
            require_corroboration=False,
        )
        f3 = await ps.upsert_fact(
            person_id=p.person_id,
            category="personality",
            slot_key="interaction_pattern:new",
            content="和不熟的人保持高冷距离",
            visibility=f"private:{p.person_id}",
            confidence=0.9,
            require_corroboration=False,
        )

        # 宽泛 old_match 命中三个不同基础槽位 -> 必须报歧义并零修改
        res_amb = await ps.revise_v2_fact(
            p.person_id,
            action="replace",
            old_match="高冷",
            new_text="其实只是慢热",
        )
        assert res_amb["ok"] is False and res_amb.get("ambiguous") is True
        assert len(res_amb.get("candidates") or []) == 3
        alive = await db.fetchall(
            "SELECT fact_id FROM person_facts WHERE person_id = ? AND status = 'confirmed'",
            (p.person_id,),
        )
        assert {r["fact_id"] for r in alive} == {f1, f2, f3}

        # 传精确 fact_id 仅替换目标一条，且旧记录保留 superseded_by 链路而非 forgotten:revised_by_self
        res_ok = await ps.revise_v2_fact(
            p.person_id,
            action="replace",
            fact_id=f1,
            new_text="其实只是慢热",
        )
        assert res_ok["ok"] is True and res_ok["changed"] == 1
        old_row = await db.fetchone(
            "SELECT status, superseded_by FROM person_facts WHERE fact_id = ?",
            (f1,),
        )
        assert old_row["status"] == "superseded"
        assert old_row["superseded_by"] == res_ok["fact_id"]
        # 另外两条不受影响
        still = await db.fetchall(
            "SELECT fact_id FROM person_facts WHERE fact_id IN (?, ?) AND status = 'confirmed'",
            (f2, f3),
        )
        assert {r["fact_id"] for r in still} == {f2, f3}
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# A0-3: 知识记忆 (P1-07)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_07_knowledge_dedup_keeps_distinct_models_and_specs_active(tmp_path: Path):
    db = Database(tmp_path / "know.sqlite")
    await db.connect()
    try:
        idx = MemoryIndexer(db)
        now = int(time.time() * 1000)

        m_pro = await idx.write_memory(
            summary="苹果发布 iPhone 17 Pro 起售价 8999 元，搭载新一代芯片",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now - 60_000,
            now_ms=now - 60_000,
        )
        m_max = await idx.write_memory(
            summary="苹果发布 iPhone 17 Pro Max 起售价 9999 元，搭载新一代芯片",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now,
            now_ms=now,
        )
        r_pro = await db.fetchone("SELECT status FROM memories WHERE memory_id = ?", (m_pro,))
        r_max = await db.fetchone("SELECT status FROM memories WHERE memory_id = ?", (m_max,))
        assert r_pro["status"] == "active" and r_max["status"] == "active"

        m_32 = await idx.write_memory(
            summary="Blackwell 新显卡显存 32GB 功耗 450W 面向旗舰市场发布",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now - 30_000,
            now_ms=now - 30_000,
        )
        m_24 = await idx.write_memory(
            summary="Blackwell 新显卡显存 24GB 功耗 350W 面向旗舰市场发布",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now,
            now_ms=now,
        )
        r_32 = await db.fetchone("SELECT status FROM memories WHERE memory_id = ?", (m_32,))
        r_24 = await db.fetchone("SELECT status FROM memories WHERE memory_id = ?", (m_24,))
        assert r_32["status"] == "active" and r_24["status"] == "active"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# A0-4: 自我连续 (P1-08, P3-03)
# ---------------------------------------------------------------------------


def test_p1_08_and_p3_03_self_model_lossless_upgrade_eviction_scrub_and_budget(tmp_path: Path):
    vault = MemoryVault(tmp_path / "vault_sm")
    self_dir = vault.root / "self"
    self_dir.mkdir(parents=True, exist_ok=True)
    legacy_active = [
        {
            "belief_id": f"sb_{i:08d}",
            "section": "identity",
            "statement": f"我是旧信念第{i}条需要被完整保留",
            "confidence": 0.6 + i * 0.02,
            "helpful": i,
            "harmful": 0,
            "evidence_ids": [],
            "status": "active",
            "created_at": 1000 + i,
            "updated_at": 1000 + i,
            "origin_scope": "web:main",
        }
        for i in range(1, 11)
    ]
    legacy_retired = [
        {
            "belief_id": f"sr_{i:08d}",
            "section": "identity",
            "statement": f"旧退任信念{i}",
            "confidence": 0.4,
            "helpful": 0,
            "harmful": 1,
            "evidence_ids": [],
            "status": "retired",
            "created_at": 500 + i,
            "updated_at": 500 + i,
            "origin_scope": "web:main",
        }
        for i in range(1, 13)
    ]
    raw_state = {
        "version": 5,
        "updated_at": 2000,
        "last_attempt_at": 0,
        "char_budget": 400,
        "sections": {"identity": "；".join(b["statement"] for b in legacy_active[:MAX_BELIEFS])},
        "section_locks": {},
        "beliefs": [*legacy_active, *legacy_retired],
        "snapshots": [],
    }
    (self_dir / "self_model.json").write_text(json.dumps(raw_state, ensure_ascii=False), encoding="utf-8")

    # (a) 加载 10 条旧 active 不应静默截断，mark_attempt 写盘后仍保持 10 条
    sm = SelfModelStore(vault)
    assert sum(1 for b in sm._data["beliefs"] if b.get("status") == "active") == 10
    sm.mark_attempt()
    sm2 = SelfModelStore(vault)
    assert sum(1 for b in sm2._data["beliefs"] if b.get("status") == "active") == 10

    # (b) & (c) 触发 apply_deltas 降额时：先写 pre_cap_backup 快照、新淘汰的条目不丢失、且正文同步清洗
    res = sm2.apply_deltas(
        [{"op": "add", "section": "identity", "statement": "这是第十一条新信念用于验证无损降额", "confidence": 0.95}],
        summary="test_add",
    )
    assert res["changed"] is True
    active_after = [b for b in sm2._data["beliefs"] if b.get("status") == "active"]
    retired_after = [b for b in sm2._data["beliefs"] if b.get("status") == "retired"]
    assert len(active_after) == MAX_BELIEFS
    assert any(s.get("source") == "pre_cap_backup" for s in sm2._data["snapshots"])
    # 最低分的 sb_00000001 应进入 retired（即使原本已有 12 条旧 retired 也绝不丢），且不再出现在正文渲染中
    retired_ids = {b["belief_id"] for b in retired_after}
    assert "sb_00000001" in retired_ids
    rendered = sm2.render_markdown()
    assert "我是旧信念第1条需要被完整保留" not in rendered

    # P3-03: 单行无换行超长正文也必须严格遵守 budget
    sm2._data["sections"]["identity"] = "甲乙丙丁戊己庚辛壬癸" * 40
    block = sm2.render_prompt_block(max_chars=120)
    assert len(block) <= 120


# ---------------------------------------------------------------------------
# A0-5: 纠错一致与热窗终态 (P1-03, P2-05)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_03_memory_mutation_and_api_invalidate_hot_session(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path / "rt_hot_inv")
    await rt.start()
    try:
        mid = await rt.indexer.write_memory(
            summary="旧记忆：阿明讨厌香菜",
            category="episode",
            source_scope="group",
            visibility="global",
            stream_id="qq:group:55",
        )
        sid_hit = "qq:group:55"
        sid_other = "qq:group:66"
        for sid, mmap in ((sid_hit, {1: mid}), (sid_other, {1: "mem_unrelated"})):
            ok = rt.heartflow.hot_sessions.commit_turn(
                sid,
                chat_type="group",
                system_msg={"role": "system", "content": "sys"},
                system_hash="h1",
                user_msg={"role": "user", "content": f"【背景记忆】[1] {mmap[1]}"},
                turn_exchange=[{"role": "assistant", "content": "好"}],
                last_msg_id="ob_1",
                seen_msg_ids=["ob_1"],
                injected_mem_map=mmap,
            )
            assert ok is True

        # 1) memory_correct 工具应精确失效命中流，不误伤无关流
        ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_owner", is_owner=True)
        res = await rt.tools.execute(
            "memory_correct",
            {"target_id": mid, "action": "replace", "corrected_text": "新记忆：阿明其实很爱吃香菜"},
            ctx,
            enforce_context_filter=False,
        )
        assert res["ok"] is True
        assert rt.heartflow.hot_sessions.get(sid_hit) is None
        assert rt.heartflow.hot_sessions.get(sid_other) is not None

        # 2) 重新建立热窗后，Web API PATCH / DELETE 也应失效命中流
        rt.heartflow.hot_sessions.commit_turn(
            sid_hit,
            chat_type="group",
            system_msg={"role": "system", "content": "sys"},
            system_hash="h1",
            user_msg={"role": "user", "content": "hi"},
            turn_exchange=[{"role": "assistant", "content": "ok"}],
            last_msg_id="ob_2",
            seen_msg_ids=["ob_2"],
            injected_mem_map={1: mid},
        )
        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            r_patch = await client.patch(f"/api/memory/units/{mid}", json={"summary": "再改一次：阿明只吃熟香菜"})
            assert r_patch.status_code == 200
            assert rt.heartflow.hot_sessions.get(sid_hit) is None

            rt.heartflow.hot_sessions.commit_turn(
                sid_hit,
                chat_type="group",
                system_msg={"role": "system", "content": "sys"},
                system_hash="h1",
                user_msg={"role": "user", "content": "hi"},
                turn_exchange=[{"role": "assistant", "content": "ok"}],
                last_msg_id="ob_3",
                seen_msg_ids=["ob_3"],
                injected_mem_map={1: mid},
            )
            r_del = await client.delete(f"/api/memory/units/{mid}")
            assert r_del.status_code == 200
            assert rt.heartflow.hot_sessions.get(sid_hit) is None
    finally:
        await rt.stop()


def test_p2_05_hot_session_invalidated_when_exchange_missing():
    mgr = HotSessionManager(SimpleNamespace(app=SimpleNamespace(heartflow=SimpleNamespace(hot_session_enabled=True))))
    assert mgr.commit_turn(
        "qq:group:1",
        chat_type="group",
        system_msg={"role": "system", "content": "sys"},
        system_hash="h1",
        user_msg={"role": "user", "content": "u1"},
        turn_exchange=[{"role": "assistant", "content": "a1"}],
        last_msg_id="m1",
        seen_msg_ids=["m1"],
    )
    assert mgr.get("qq:group:1") is not None
    assert mgr.invalidate_if_contains_memory(["mem_xyz"], stream_id="qq:group:1", reason="non_committable") == 1
    assert mgr.get("qq:group:1") is None


# ---------------------------------------------------------------------------
# A1: 长期状态 (P2-03, P2-06, P2-01, P2-09)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_03_plain_text_trace_attributes_target_person_from_reply_to(tmp_path: Path):
    db = Database(tmp_path / "so.sqlite")
    await db.connect()
    try:
        sid = "qq:group:77"
        now = int(time.time() * 1000)
        await db.execute(
            """INSERT INTO raw_messages (msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at)
               VALUES (?, ?, '触发者', 'p_trig', 0, '冒泡一下', ?),
                      (?, ?, '被回复者', 'p_other', 0, '今天吃啥好呢', ?)""",
            ("ob_trig", sid, now - 5000, "ob_other", sid, now - 2000),
        )
        # 新版纯文本单计划 trace 带 "to": "ob_other"
        planner_out = _dumps_capped_trace({"to": "ob_other", "reply": ["吃麻辣烫吧"]})
        pid = await _target_person_id(
            db,
            stream_id=sid,
            trace_ts=now,
            followups=[],
            planner_out=planner_out,
            trigger_msg_id="ob_trig",
        )
        assert pid == "p_other"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p2_06_busy_group_with_25_pre_messages_still_enters_reflection(tmp_path: Path):
    db = Database(tmp_path / "refl.sqlite")
    await db.connect()
    try:
        sid = "qq:group:busy"
        trace_ts = int(time.time() * 1000) - 60_000
        await db.execute(
            """INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at)
               VALUES ('tr_busy', ?, 'at_mention', 'spoke', '{"reply":["哈哈"]}', '["哈哈"]', ?)""",
            (sid, trace_ts),
        )
        for i in range(25):
            await db.execute(
                """INSERT INTO raw_messages (msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at)
                   VALUES (?, ?, '刷屏友', 'p_1', 0, ?, ?)""",
                (f"ob_pre_{i}", sid, f"发前刷屏第{i}条", trace_ts - 60_000 + i * 1000),
            )
        await db.execute(
            """INSERT INTO raw_messages (msg_id, stream_id, sender_name, person_id, is_self, content_text, created_at)
               VALUES ('ob_post_1', ?, '真人回复', 'p_2', 0, '确实挺有意思', ?)""",
            (sid, trace_ts + 5000),
        )

        eng = SelfReflectionEngine(
            db=db,
            config=ConfigManager(tmp_path),
            router=SimpleNamespace(),
            tools=ToolRegistry(),
            streams=SimpleNamespace(),
            planner=SimpleNamespace(),
        )
        turns = await eng._recent_review_turns(limit=4)
        assert len(turns) == 1
        assert any(m["msg_id"] == "ob_post_1" for m in turns[0]["messages"])
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p2_01_mood_label_decays_despite_repeated_empty_delta_turns(tmp_path: Path):
    db = Database(tmp_path / "mood.sqlite")
    await db.connect()
    try:
        sc = SelfCore(db)
        await sc.load()
        t0 = 1_700_000_000_000
        await sc.apply_delta(MoodDelta(valence=-0.28, arousal=0.25, label="气死了"), now_ms=t0)
        assert sc.state.mood_label == "气死了"

        # 30 分钟后（< 45 min）：effective_state 与 apply_delta(None) 口径一致，都不提前跳变
        t30 = t0 + 30 * 60_000
        assert sc.effective_state(now_ms=t30).mood_label == "气死了"
        await sc.apply_delta(None, now_ms=t30)
        assert sc.state.mood_label == "气死了"

        # 到 60 分钟（>= MOOD_LABEL_DECAY_MIN）：尽管 30 分钟时做过一次无 mood 回合，标签仍正常回落，不再锁死
        t60 = t0 + int((MOOD_LABEL_DECAY_MIN + 15) * 60_000)
        eff60 = sc.effective_state(now_ms=t60)
        assert eff60.mood_label != "气死了"
        await sc.apply_delta(None, now_ms=t60)
        assert sc.state.mood_label == eff60.mood_label
        assert sc.state.mood_label != "气死了"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p2_09_autonomy_proactive_blocks_self_note_while_self_evolve_allows(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path / "rt_p2_09")
    await rt.start()
    try:
        ctx_browse = ToolContext(
            stream_id="autonomy:self",
            platform="web",
            chat_type="web",
            sender_uid="SELF",
            person_id="SELF",
            is_owner=True,
            trigger_type="proactive",
        )
        blocked = await rt.tools.execute(
            "remember",
            {"pool": "self_note", "content": "我觉得我以后要多发长篇科普", "reason": "逛网感想"},
            ctx_browse,
            enforce_context_filter=False,
        )
        assert blocked["ok"] is False
        assert "knowledge" in str(blocked.get("error") or "")

        ctx_evolve = ToolContext(
            stream_id="autonomy:self",
            platform="web",
            chat_type="web",
            sender_uid="SELF",
            person_id="SELF",
            is_owner=True,
            trigger_type="self_evolve",
        )
        allowed = await rt.tools.execute(
            "remember",
            {
                "pool": "self_note",
                "content": "复盘发现太长回复容易冷场",
                "trigger": "群友两次没接长回复",
                "evidence_msg_ids": ["ob_1"],
                "reason": "证据复盘结论",
            },
            ctx_evolve,
            enforce_context_filter=False,
        )
        assert allowed["ok"] is True
    finally:
        await rt.stop()


# ---------------------------------------------------------------------------
# A2: 可观测性与低风险 (P2-08, P2-10, P3-02, P3-04)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_08_p2_10_p3_02_p3_04_trace_json_recalled_refs_bubbles_and_forward_schema(tmp_path: Path):
    # P2-08: 超长 trace payload 序列化后始终为合法 JSON 且 <= max_chars
    huge = {
        "thought": "长思考" * 300,
        "to": "ob_999",
        "reply": ["长气泡甲" * 120, "长气泡乙" * 120],
        "mood": "开心",
    }
    dumped = _dumps_capped_trace(huge, max_chars=500)
    assert len(dumped) <= 500
    parsed = json.loads(dumped)
    assert isinstance(parsed, dict) and parsed.get("to") == "ob_999"

    # P2-08 + P2-10: _recent_thoughts 兼容历史截断 JSON 并返回 recalled_refs
    db = Database(tmp_path / "obs.sqlite")
    await db.connect()
    try:
        now = int(time.time() * 1000)
        truncated_json = '{"thought":"历史截断思考测试","reply":["第一句气泡"],"extra":"' + ("x" * 200)
        await db.execute(
            """INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, recalled_refs, used_refs, created_at)
               VALUES ('tr_trunc', 'qq:group:123456', 'at_mention', 'spoke', ?, ?, ?, ?)""",
            (truncated_json, json.dumps(["mem_1", "mem_2"]), json.dumps(["mem_1"]), now),
        )
        thoughts = await _recent_thoughts(SimpleNamespace(db=db), limit=5)
        assert len(thoughts) == 1
        assert "历史截断思考测试" in thoughts[0]["thought"]
        assert thoughts[0]["bubbles"] == ["第一句气泡"]
        assert thoughts[0]["recalled_refs"] == ["mem_1", "mem_2"]
        assert thoughts[0]["used_refs"] == ["mem_1"]
    finally:
        await db.close()

    # P3-02: sanitize_bubbles 合并 6 行输入时不静默丢弃第 5-6 项
    merged = sanitize_bubbles(["一", "二", "三", "四", "五", "六"], max_bubbles=3)
    assert len(merged) == 3
    joined_all = "".join(merged)
    for ch in ("一", "二", "三", "四", "五", "六"):
        assert ch in joined_all

    # P3-04: qq_read_forward schema 包含 groupId / userId
    rt = SoulFlowRuntime(tmp_path / "rt_qq_schema")
    await rt.start()
    try:
        spec = {s.name: s for s in rt.tools.list_specs()}["qq_read_forward"]
        props = spec.parameters.get("properties") or {}
        assert "groupId" in props and "userId" in props
    finally:
        await rt.stop()


# =====================================================================
# 2026-12-21 测试群实战问题回归测试
# =====================================================================


class _SeqRouter:
    def __init__(self, payloads: list[str]) -> None:
        self.payloads = list(payloads)

    def is_ready(self, role: str) -> bool:
        return True

    def resolve_provider(self, role: str):
        return None

    async def complete(self, role: str, messages, **kwargs):
        return LLMResponse(content=self.payloads.pop(0))


@pytest.mark.asyncio
async def test_plain_text_bare_at_mention_resolves_and_splits_plans(tmp_path):
    """行首裸 @梅菲斯特 /猜ego 或多行中的 @梅菲斯特 必须转为真 mention_person_id，陌生 @ 不误切。"""
    cm = ConfigManager(tmp_path)
    router = _SeqRouter([
        "@梅菲斯特 /猜ego",
        "行吧\n@梅菲斯特 格里高尔·LCB 罪人",
        "@不存在的人 你好",
    ])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    ctx = ToolContext(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="u1",
        person_id="p_u1",
        trigger_type="at_mention",
        focus_msg_id="ob_10",
        focus_is_adjacent=True,
        person_refs={"梅菲斯特": "p_mephisto", "小博he": "p_xh"},
    )
    d1, _ = await planner.decide([{"role": "user", "content": "来猜"}], ctx)
    assert d1.action == "speak" and d1.speech_plan is not None
    assert d1.speech_plan.mention_person_id == "p_mephisto"
    assert d1.speech_plan.bubbles == ["/猜ego"]

    d2, _ = await planner.decide([{"role": "user", "content": "继续"}], ctx)
    assert d2.action == "speak" and d2.speech_plan is not None
    assert d2.speech_plan.mention_person_id is None
    assert d2.speech_plan.bubbles == ["行吧"]
    assert len(d2.extra_plans) == 1
    assert d2.extra_plans[0].mention_person_id == "p_mephisto"
    assert d2.extra_plans[0].bubbles == ["格里高尔·LCB 罪人"]

    d3, _ = await planner.decide([{"role": "user", "content": "测试"}], ctx)
    assert d3.action == "speak" and d3.speech_plan is not None
    assert d3.speech_plan.mention_person_id is None
    assert d3.speech_plan.bubbles == ["@不存在的人 你好"]


@pytest.mark.asyncio
async def test_plain_text_cot_and_html_break_leak_filtered_and_quoted_dash_preserved(tmp_path):
    """</br> 与中文元旁白（其实我是想调侃。短回复即可）必须在 Planner 与 sanitize_bubbles 双层剥离，且保留引号内破折号。"""
    from app.brain.bubble_text import sanitize_bubbles

    cm = ConfigManager(tmp_path)
    router = _SeqRouter([
        "发出来看看？\n</br>\n其实我是想调侃。短回复即可。发出来看看",
    ])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    ctx = ToolContext(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="u1",
        person_id="p_u1",
        trigger_type="followup",
        focus_msg_id="ob_11",
        focus_is_adjacent=True,
    )
    dec, _ = await planner.decide([{"role": "user", "content": "我有照片"}], ctx)
    assert dec.action == "speak" and dec.speech_plan is not None
    assert dec.speech_plan.bubbles == ["发出来看看？"]

    cleaned = sanitize_bubbles([
        "发出来看看？",
        "</br>",
        "其实我是想调侃。短回复即可。发出来看看",
        "行，看了那个47秒的，“吾去！录晚矣——”，标题比视频还燃",
        "普通句——破折号仍转逗号",
    ])
    assert cleaned == [
        "发出来看看？",
        "行，看了那个47秒的，“吾去！录晚矣——”，标题比视频还燃",
        "普通句，破折号仍转逗号",
    ]


def test_hot_delta_omits_empty_turn_and_unchanged_mood(tmp_path):
    """热增量轮次：空 <turn> 不发送，未变化的心境和重复【此刻】不发送；心境变化或特殊触发才发送。"""
    from app.brain.hot_session import HotSessionManager
    from app.brain.prompt_builder import PromptBuilder
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState

    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    mgr = HotSessionManager(cm)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")
    now = int(time.time() * 1000)

    msgs1 = [
        {"msg_id": "m1", "person_id": "p1", "sender_name": "Alice", "is_self": False, "is_at_bot": True, "content_text": "[@我] 在吗", "created_at": now - 5000},
    ]
    meta1: dict = {}
    out1 = pb.build_planner_messages(
        self_state=SelfState(mood_label="平静 摸鱼中"),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs1,
        trigger_type="at_mention",
        focus_msg_id="m1",
        hot_meta_out=meta1,
    )
    u1 = str(out1[1]["content"])
    assert "【此刻】" in u1 and "心境:平静 摸鱼中" in u1
    assert "<turn>" not in u1
    assert meta1["mood_sig"] == "平静 摸鱼中"

    assert mgr.commit_turn(
        "qq:group:1",
        chat_type="group",
        system_msg=meta1["system_msg"],
        system_hash=meta1["system_hash"],
        user_msg=out1[1],
        turn_exchange=[{"role": "assistant", "content": "在"}],
        last_msg_id=meta1["last_msg_id"],
        seen_msg_ids=meta1["seen_msg_ids"],
        msg_index_map=meta1["msg_index_map"],
        mood_sig=meta1["mood_sig"],
    )
    sess = mgr.get("qq:group:1")
    assert sess is not None and sess.last_mood_sig == "平静 摸鱼中"

    msgs2 = msgs1 + [
        {"msg_id": "m2", "person_id": "p1", "sender_name": "Alice", "is_self": False, "is_at_bot": True, "content_text": "[@我] 🐷", "created_at": now},
    ]
    meta2: dict = {}
    out2 = pb.build_planner_messages(
        self_state=SelfState(mood_label="平静 摸鱼中"),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs2,
        trigger_type="at_mention",
        focus_msg_id="m2",
        hot_since_msg_id=sess.last_msg_id,
        hot_msg_index_map=dict(sess.msg_index_map),
        hot_last_mood_sig=sess.last_mood_sig,
        hot_meta_out=meta2,
    )
    u2 = str(out2[1]["content"])
    assert "<delta_messages>" in u2
    assert "<context>" not in u2, "心境未变且无其他上下文时应彻底省略 <context>"
    assert "<turn>" not in u2, "无工程硬事实时应彻底省略 <turn>"
    assert "【此刻】" not in u2 and "心境" not in u2

    # 心境变化时才发极简变化提示
    out3 = pb.build_planner_messages(
        self_state=SelfState(mood_label="有点好笑"),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs2,
        trigger_type="at_mention",
        focus_msg_id="m2",
        hot_since_msg_id=sess.last_msg_id,
        hot_msg_index_map=dict(sess.msg_index_map),
        hot_last_mood_sig=sess.last_mood_sig,
    )
    u3 = str(out3[1]["content"])
    assert "心境变化:有点好笑" in u3
    assert "<turn>" not in u3


@pytest.mark.asyncio
async def test_background_compaction_preserves_hot_session_when_cursor_not_compacted(tmp_path):
    """后台日记压缩只压掉早年老消息时，不作废正在进行的热会话；只有热窗游标本身被压掉时才作废。"""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:group:999"
        rt.heartflow.hot_sessions.commit_turn(
            sid,
            chat_type="group",
            system_msg={"role": "system", "content": "sys"},
            system_hash="h1",
            user_msg={"role": "user", "content": "u1"},
            turn_exchange=[{"role": "assistant", "content": "a1"}],
            last_msg_id="m_recent",
            seen_msg_ids=["m_old_1", "m_recent"],
        )
        assert rt.heartflow.hot_sessions.get(sid) is not None

        async def _fake_compact_old(stream_id: str, *, force: bool = False):
            return {"compacted": True, "compacted_msg_ids": ["m_old_1", "m_old_2"]}

        rt.heartflow.compaction.compact_stream_if_needed = _fake_compact_old  # type: ignore[method-assign]
        rt.heartflow._schedule_background_compaction(sid)
        task = rt.heartflow._compaction_tasks.get(sid)
        assert task is not None
        await task
        assert rt.heartflow.hot_sessions.get(sid) is not None, "只压旧消息不应清空活跃热窗"

        async def _fake_compact_cursor(stream_id: str, *, force: bool = False):
            return {"compacted": True, "compacted_msg_ids": ["m_old_1", "m_recent"]}

        rt.heartflow.compaction.compact_stream_if_needed = _fake_compact_cursor  # type: ignore[method-assign]
        rt.heartflow._schedule_background_compaction(sid)
        task2 = rt.heartflow._compaction_tasks.get(sid)
        assert task2 is not None
        await task2
        assert rt.heartflow.hot_sessions.get(sid) is None, "热窗游标被压进日记时必须作废"
    finally:
        await rt.stop()


def test_self_message_quote_resolves_despite_synthetic_id_and_missing_seq():
    """群友引用 SoulBot 自发消息（无 message_seq、reply 合成 id 不同）必须能精确还原回 #N 我，同时不影响离线空洞 fail-closed。"""
    from app.brain.thread_graph import format_causal_group_dialogue

    msgs = [
        {
            "msg_id": "ob_9000000001",
            "person_id": "SELF",
            "sender_name": "SoulBot",
            "is_self": True,
            "content_text": "行吧，我光看标题脑补了，没点进去看，算我瞎说",
            "raw_meta_json": "{}",
            "message_seq": 0,
            "created_at": 10_000,
        },
        {
            "msg_id": "ob_900000002",
            "person_id": "p_xh",
            "sender_name": "小博he",
            "is_self": False,
            "is_at_bot": True,
            "content_text": "[引用:ob_9000000003 (SoulBot) “行吧，我光看标题脑补了，没点进去看，算我瞎说”] [@我] 糖丸了",
            "raw_meta_json": json.dumps({
                "message_seq": 907,
                "message": [
                    {
                        "type": "reply",
                        "data": {
                            "id": "9000000003",
                            "text": "行吧，我光看标题脑补了，没点进去看，算我瞎说",
                            "name": "SoulBot",
                            "seq": "906",
                        },
                    }
                ],
            }),
            "message_seq": 907,
            "created_at": 20_000,
        },
    ]
    by_id = {m["msg_id"]: m for m in msgs}
    by_seq = {907: msgs[1]}
    qid, _, _, qseq, _ = parse_msg_reference(msgs[1], by_id=by_id, by_seq=by_seq, window=msgs)
    assert qseq == 906
    assert qid == "ob_9000000001", "非占位符长文本引用应回指无 seq 的我方自发消息"

    idx: dict[int, str] = {}
    lines, _ = format_causal_group_dialogue(msgs, msg_index_map=idx)
    joined = "\n".join(lines)
    assert "[引用 #1 我: “行吧，我光看标题脑补了，没点进去看，算我瞎说”]" in joined


def test_consolidator_double_bracket_sticker_is_filtered_as_low_signal():
    """`[图片:[动画表情]] [图片#img_xxx]` 双括号纯表情必须被识别为低信号/纯水，不得凑数入库或污染摘要。"""
    from app.memory.consolidator import _is_low_signal_text, _is_meaningful_batch, _strip_pure_media_placeholders

    stk = "[图片:[动画表情]] [图片#img_15fdb6767efc]"
    assert _is_low_signal_text(stk) is True
    assert _strip_pure_media_placeholders(stk) == ""
    assert _is_meaningful_batch([
        {"msg_id": "m1", "person_id": "p1", "sender_name": "甲", "content_text": "我有她的照片"},
        {"msg_id": "m2", "person_id": "p1", "sender_name": "甲", "content_text": stk},
    ]) is False
    # 带 `|内容:` 的真实识图结果仍保留
    with_cap = "[图片:[图片]] [图片#img_15fdb6767efc|内容:这是一张详细的比赛规则截图]"
    assert _is_low_signal_text(with_cap) is False


@pytest.mark.asyncio
async def test_planner_strips_think_block_and_hot_delta_skips_stale_bystander_image_notes(tmp_path):
    """<think>...</think> 吐进 content 时必须剥离收进 thought，且热增量纯文字轮不突然插队旧路人图速记。"""
    from app.brain.prompt_builder import PromptBuilder
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState
    from app.sensory.image_cache import ImageCache

    cm = ConfigManager(tmp_path)
    router = _SeqRouter(["<think>先想一下怎么回</think>\n行啊，来吧"])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    ctx = ToolContext(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="u1",
        person_id="p1",
        trigger_type="at_mention",
        focus_msg_id="m2",
        focus_is_adjacent=True,
    )
    dec, _ = await planner.decide([{"role": "user", "content": "来吗"}], ctx)
    assert dec.action == "speak" and dec.speech_plan is not None
    assert dec.speech_plan.bubbles == ["行啊，来吧"]
    assert "先想一下怎么回" in dec.thought

    # 热增量纯文字轮：旧路人图异步补完速记也不应突然插进 <context>
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    pb = PromptBuilder(cm)
    ic = ImageCache(tmp_path / "img_cache")
    rec = ic.save(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "image/png", stream_id="qq:group:1", msg_id="m1")
    assert rec is not None
    ic.update_summary(rec.image_id, "十年前的路人截图")
    now = int(time.time() * 1000)
    msgs = [
        {"msg_id": "m1", "person_id": "p_other", "sender_name": "路人", "is_self": False, "content_text": f"[图片:[图片]] [图片#{rec.image_id}]", "created_at": now - 60_000},
        {"msg_id": "m2", "person_id": "p1", "sender_name": "Alice", "is_self": False, "is_at_bot": True, "content_text": "[@我] 今晚吃啥", "created_at": now},
    ]
    out = pb.build_planner_messages(
        self_state=SelfState(mood_label="平静"),
        stream=ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群"),
        recall=RecallBundle(),
        recent_messages=msgs,
        trigger_type="at_mention",
        focus_msg_id="m2",
        image_cache=ic,
        hot_since_msg_id="m1",
        hot_last_mood_sig="平静",
    )
    delta_user = str(out[1]["content"])
    assert "十年前的路人截图" not in delta_user
    assert "【前图速记】" not in delta_user
