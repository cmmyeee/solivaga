"""Regression tests for 2027-01-02 continuity, autonomy, context bloat, and voice hardening."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.brain.delivery import DeliveryContext, deliver_plans
from app.brain.global_glance import build_global_recent_notes
from app.brain.persona_store import PersonaEvolutionStore
from app.brain.prompt_builder import PromptBuilder
from app.brain.prompt_overrides import DEFAULT_AUTONOMY_SYSTEM, DEFAULT_VOICE_ANCHORS
from app.config import ConfigManager
from app.llm.gateway import LLMResponse
from app.memory.recall import RecallBundle
from app.memory.self_note_store import SelfNoteStore
from app.memory.vault import MemoryVault
from app.plugins.meme_vault import MemeVault
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, DeliveryReceipt, SelfState, SpeechPlan, UnifiedMessageEvent


async def test_1_chat_history_read_autonomy_returns_newest_not_oldest(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        base_ms = int(datetime(2027, 1, 1, 8, 0).timestamp() * 1000)
        # Insert 45 autonomy traces across 45 hours: index 0 is oldest, index 44 is newest.
        for i in range(45):
            ts = base_ms + i * 3600_000
            await rt.db.execute(
                "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
                "VALUES (?, 'autonomy:self', 'proactive', 'silent', ?, '', ?)",
                (
                    f"tr_auto_{i:02d}",
                    json.dumps({"thought": f"第{i:02d}次独处刷网记录"}, ensure_ascii=False),
                    ts,
                ),
            )
        ctx = ToolContext(
            stream_id="qq:private:10001",
            platform="qq",
            chat_type="private",
            sender_uid="10001",
            person_id="p_owner",
            is_owner=True,
            trust_tier="owner_private",
        )
        res = await rt.tools.execute("chat_history_read", {"stream_id": "autonomy:self", "limit": 5}, ctx)
        assert res["ok"] is True and res["mode"] == "autonomy_trace"
        texts = [m["text"] for m in res["messages"]]
        # Must return the NEWEST 5 (40..44) in chronological order, NOT oldest (00..04).
        assert texts == [f"第{i:02d}次独处刷网记录" for i in range(40, 45)]

        # Date string query and `keyword` alias both match formatted trace timestamps.
        res_date = await rt.tools.execute(
            "chat_history_read", {"stream_id": "autonomy:self", "keyword": "01-03", "limit": 10}, ctx
        )
        assert res_date["ok"] is True and res_date["count"] >= 1
        assert all("01-03" in m["time"] for m in res_date["messages"])
    finally:
        await rt.stop()


async def test_2_global_glance_survives_35_chat_turns_labels_speaker_and_strips_jargon(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(datetime(2027, 1, 2, 11, 5).timestamp() * 1000)
        await rt.streams.ensure_stream("qq:group:20001", platform="qq", chat_type="group", chat_name="测试群")
        await rt.streams.ensure_stream("qq:private:10001", platform="qq", chat_type="private", chat_name="主人")

        # Autonomy surfing 2h ago with internal jargon that should be cleaned
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_auto_morning', 'autonomy:self', 'proactive', 'silent', ?, '', ?)",
            (
                json.dumps(
                    {"thought": "早上没窗口，翻了热榜看到自创姓氏科普；顺手把55篇论文念头闭环了"},
                    ensure_ascii=False,
                ),
                now - 2 * 3600_000,
            ),
        )
        # Private DM reply 10m ago
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_priv_reply', 'qq:private:10001', 'private_dm', 'spoke', ?, ?, ?)",
            (
                json.dumps({"reply": ["行，闭了"]}, ensure_ascii=False),
                json.dumps(["行，闭了"], ensure_ascii=False),
                now - 10 * 60_000,
            ),
        )
        # 40 rapid traces in the current group would evict everything from a global LIMIT 30 query
        for i in range(40):
            await rt.db.execute(
                "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
                "VALUES (?, 'qq:group:20001', 'followup', 'spoke', ?, ?, ?)",
                (
                    f"tr_flood_{i}",
                    json.dumps({"reply": [f"水群{i}"]}, ensure_ascii=False),
                    json.dumps([f"水群{i}"], ensure_ascii=False),
                    now - (40 - i) * 5_000,
                ),
            )

        grp = await rt.streams.get_stream("qq:group:20001")
        others = [s for s in await rt.streams.list_streams() if s.stream_id != grp.stream_id]
        lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=grp,
            other_streams=others,
            strict_group_privacy=False,
            is_owner_context=False,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        joined = "\n".join(lines)
        assert "自创姓氏科普" in joined
        assert "早上没窗口" not in joined
        assert "念头闭环" not in joined
        # Private trace explicitly attributes self as speaker (prevents misreading as "主人 said 行，闭了")
        assert "私聊(主人) 我回：行，闭了" in joined
    finally:
        await rt.stop()


async def test_3_global_glance_caps_autonomy_rows_so_other_streams_keep_slots(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(datetime(2027, 1, 2, 11, 5).timestamp() * 1000)
        await rt.streams.ensure_stream("qq:private:10001", platform="qq", chat_type="private", chat_name="主人")
        await rt.streams.ensure_stream("qq:group:20001", platform="qq", chat_type="group", chat_name="一班群")
        await rt.streams.ensure_stream("qq:group:20002", platform="qq", chat_type="group", chat_name="二班群")
        # 2 earlier group traces + 8 newer autonomy:self silent traces (spaced 30m apart so they don't merge)
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_g1', 'qq:group:20001', 'followup', 'spoke', ?, '', ?)",
            (json.dumps({"reply": ["一班群昨晚聊通宵"]}, ensure_ascii=False), now - 11 * 3600_000),
        )
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_g2', 'qq:group:20002', 'followup', 'spoke', ?, '', ?)",
            (json.dumps({"reply": ["二班群聊火锅"]}, ensure_ascii=False), now - 10 * 3600_000),
        )
        for i in range(8):
            await rt.db.execute(
                "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
                "VALUES (?, 'autonomy:self', 'proactive', 'silent', ?, '', ?)",
                (
                    f"tr_a_{i}",
                    json.dumps({"thought": f"独处刷到第{i}个视频"}, ensure_ascii=False),
                    now - (8 - i) * 35 * 60_000,
                ),
            )
        priv = await rt.streams.get_stream("qq:private:10001")
        others = [s for s in await rt.streams.list_streams() if s.stream_id != priv.stream_id]
        lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=priv,
            other_streams=others,
            strict_group_privacy=False,
            is_owner_context=True,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
            limit=6,
        )
        joined = "\n".join(lines)
        assert "一班群 我说：一班群昨晚聊通宵" in joined
        assert "二班群 我说：二班群聊火锅" in joined
        assert sum(1 for ln in lines if "独处刷网：" in ln) <= 3
    finally:
        await rt.stop()


def test_4_autonomy_prompt_renders_recent_autonomy_lines_and_anti_hallucination_rule(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    pb = PromptBuilder(cfg)
    msgs = pb.build_autonomy_messages(
        self_state=SelfState(mood_label="摸鱼中"),
        recall=RecallBundle(),
        intentions_snapshot="（暂无）",
        candidate_streams=[{"stream_id": "web:main", "chat_name": "网页", "chat_type": "web"}],
        recent_traces=[{"decision": "speak", "stream_id": "s", "planner_out": "不应直出"}],
        recent_chat_topics=["[测试群] 甲: 横行霸道", "[测试群] 我: 横着走的是螃蟹"],
        recent_autonomy_lines=["[06:24] 翻了热榜看到禁止自创姓氏"],
    )
    sys_txt = str(msgs[0]["content"])
    usr_txt = str(msgs[1]["content"])
    assert "绝不编造亲历" in DEFAULT_AUTONOMY_SYSTEM and "绝不编造亲历" in sys_txt
    assert "节奏别锁死在同一句式" in DEFAULT_VOICE_ANCHORS and "节奏别锁死在同一句式" in sys_txt
    assert "【今天独处逛过（别重复逛同一话题）】" in usr_txt
    assert "[06:24] 翻了热榜看到禁止自创姓氏" in usr_txt
    assert "[测试群] 我: 横着走的是螃蟹" in usr_txt
    assert "不应直出" not in usr_txt


def test_5_legacy_sop_rules_filtered_from_persona_store_voice_style(tmp_path: Path):
    vault = MemoryVault(tmp_path / "memory")
    legacy_path = vault.root / "self" / "persona_traits.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "speaking_habits": [
                    "自己造的梗被追问时直接认账，别先否认再改口",
                    "被说抽象时立刻停梗，换一句具体、贴人近况的正经话",
                    "少现编离谱段子，多聊点真实日常或天气预报",
                    "平时讲话干脆利落",
                ],
                "attitude_notes": [
                    "被吐槽说话没逻辑时先停住，别硬编离谱场景",
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = PersonaEvolutionStore(vault)
    block = store.render_voice_style_block()
    assert "天气预报" not in block
    assert "立刻停梗" not in block
    assert "别先否认再改口" not in block
    assert "别硬编离谱场景" not in block
    assert "平时讲话干脆利落" in block


async def test_6_group_verbatim_cap_and_vibe_summary_suppressed_without_diaries(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:group:20099"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="大群")
        rt.config.app.memory.diary_inject_enabled = False
        rt.config.app.memory.context_budget_tokens = 18000
        rt.config.app.memory.group_keep_verbatim_messages = 64
        rt.config.app.memory.group_max_verbatim_messages = 120
        base_ts = 1_700_000_000_000
        for i in range(300):
            await rt.db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, content_text, message_seq, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"gm_{i}", sid, "p_u1", "群友", 0, f"短消息 {i}", i + 1, base_ts + i * 1000),
            )
        pack = await rt.compaction.assemble_stream_context(sid)
        assert 64 <= len(pack["verbatim_messages"]) <= 120

        st = ChatStreamState(
            stream_id=sid,
            platform="qq",
            chat_type="group",
            chat_name="大群",
            vibe_summary="十小时前问过今年什么时候过年",
        )
        msgs = rt.prompt_builder.build_planner_messages(
            self_state=SelfState(),
            stream=st,
            recall=RecallBundle(),
            recent_messages=pack["verbatim_messages"][-4:],
            trigger_type="at_mention",
        )
        assert "十小时前问过今年什么时候过年" not in str(msgs[1]["content"])

        msgs_sensor = rt.prompt_builder.build_planner_messages(
            self_state=SelfState(),
            stream=st,
            recall=RecallBundle(),
            recent_messages=pack["verbatim_messages"][-4:],
            trigger_type="at_mention",
            sensor_summary="刚聊到晚饭吃啥",
        )
        assert "【刚聊到哪】刚聊到晚饭吃啥" in str(msgs_sensor[1]["content"])
    finally:
        await rt.stop()


async def test_7_self_notes_skip_stale_unused_fallback_when_irrelevant(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        store = SelfNoteStore(rt.db, rt.vault, max_active=6)
        old_ms = int(time.time() * 1000) - 30 * 86_400_000
        n_old = await store.add_note(
            "看完 Anthropic 假遗忘论文觉得挺有启发", source_stream="autonomy:self", trigger="刷论文"
        )
        await rt.db.execute(
            "UPDATE self_notes SET created_at = ?, updated_at = ?, used_count = 0 WHERE note_id = ?",
            (old_ms, old_ms, n_old["note_id"]),
        )
        # Unrelated casual query must NOT pull the 30-day-old unused essay note
        picked_irrelevant = await store.select_relevant("中午吃啥呀", limit=3)
        assert picked_irrelevant == []

        # Directly relevant query STILL retrieves the matching old note
        picked_relevant = await store.select_relevant("聊聊 Anthropic 假遗忘研究", limit=3)
        assert [n["note_id"] for n in picked_relevant] == [n_old["note_id"]]

        # Fresh note (<14d) still available as light fallback
        n_fresh = await store.add_note("最近喜欢看手工复原视频", source_stream="autonomy:self", trigger="刷视频")
        picked_fresh = await store.select_relevant("中午吃啥呀", limit=3)
        assert [n["note_id"] for n in picked_fresh] == [n_fresh["note_id"]]
    finally:
        await rt.stop()


async def test_8_meme_cooldown_throttles_mixed_text_meme_but_allows_meme_only(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.plugins.memes.enabled = True
        rt.config.app.plugins.memes.cooldown_turns = 2
        rt.config.app.plugins.memes.send_probability = 0.0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.split_delay_min_ms = 0
        rt.config.app.guard.split_delay_max_ms = 0
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0

        from io import BytesIO
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (32, 32), (200, 120, 80)).save(buf, format="PNG")
        rec, _ = rt.meme_vault.save_meme_bytes(buf.getvalue(), description="偷笑", tags=["笑"], source="uploaded")

        sid = "qq:private:10001"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="private", chat_name="主人")
        st = await rt.streams.get_stream(sid)
        sent_texts: list[str] = []
        sent_memes: list[str] = []

        async def fake_send(_sid, text, _reply=""):
            sent_texts.append(text)
            return DeliveryReceipt(ok=True, message_id=f"m_{len(sent_texts)}")

        async def fake_meme(_sid, _raw, **_kw):
            sent_memes.append("meme")
            return DeliveryReceipt(ok=True, message_id=f"mm_{len(sent_memes)}")

        async def fake_trace(**_kw):
            return None

        async def fake_emit(*_a, **_k):
            return None

        dctx = DeliveryContext(
            config=rt.config,
            guard=rt.guard,
            streams=rt.streams,
            persons=rt.persons,
            self_core=rt.self_core,
            channel_manager=rt.channels,
            send_handlers={"qq": fake_send},
            meme_handlers={"qq": fake_meme},
            meme_vault=rt.meme_vault,
            _stream_send_locks={},
            _record_trace=fake_trace,
            _emit=fake_emit,
            _log=lambda *_a: None,
        )

        # Turn 1: text + explicit meme -> allowed (starts cooldown)
        await deliver_plans(
            dctx, stream_id=sid, stream=st,
            plans=[SpeechPlan(bubbles=["第一句"], meme_id=rec.meme_id)],
            recent=[], trace_id="t1", trigger_type="private_dm",
            sensor_summary="", recalled_refs=[], tool_calls=[], planner_raw="", is_owner=True,
        )
        assert len(sent_texts) == 1 and len(sent_memes) == 1
        assert rt.meme_vault.in_cooldown() is True

        # Turn 2: immediate text + explicit meme -> text delivers, meme throttled by cooldown_turns=2
        await deliver_plans(
            dctx, stream_id=sid, stream=st,
            plans=[SpeechPlan(bubbles=["第二句"], meme_id=rec.meme_id)],
            recent=[], trace_id="t2", trigger_type="private_dm",
            sensor_summary="", recalled_refs=[], tool_calls=[], planner_raw="", is_owner=True,
        )
        assert len(sent_texts) == 2 and len(sent_memes) == 1

        # Turn 3: pure meme_only (no text) -> still allowed even during cooldown
        await deliver_plans(
            dctx, stream_id=sid, stream=st,
            plans=[SpeechPlan(bubbles=[], meme_id=rec.meme_id, meme_only=True)],
            recent=[], trace_id="t3", trigger_type="private_dm",
            sensor_summary="", recalled_refs=[], tool_calls=[], planner_raw="", is_owner=True,
        )
        assert len(sent_texts) == 2 and len(sent_memes) == 2
    finally:
        await rt.stop()


async def test_9_sleep_consolidate_multi_day_sampling_and_standalone_note_retirement(tmp_path: Path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:group:20001"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="测试群")
        # 3 turns on Jan 3, 2 turns on Jan 2, 2 turns on Jan 1 (same group)
        for day, cnt in ((3, 3), (2, 2), (1, 2)):
            for idx in range(cnt):
                ts = int(datetime(2027, 1, day, 12 + idx, 0).timestamp() * 1000)
                tid = f"tr_d{day}_{idx}"
                await rt.db.execute(
                    "INSERT INTO thought_traces(trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
                    "VALUES(?, ?, 'followup', 'spoke', '测试回话', ?)",
                    (tid, sid, ts),
                )
                await rt.db.execute(
                    "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
                    "VALUES(?, ?, 'p_u1', '甲', 0, '人类后续回复', ?)",
                    (f"msg_{tid}", sid, ts + 5000),
                )

        turns = await rt.heartflow.reflection._recent_review_turns(
            limit=6, consumer="sleep_public", multi_day=True
        )
        days_covered = {
            datetime.fromtimestamp(int(t["trace"]["created_at"]) / 1000).strftime("%Y-%m-%d")
            for t in turns
        }
        assert len(days_covered) >= 2, f"expected multi-day sampling, got {days_covered}"

        # Standalone retire_note_ids with deltas=[] archives unused note even when pr_required=True
        rt.config.app.growth.proposal_review_required = True
        unused = await rt.self_notes.add_note("一条从未用过的陈旧笔记", source_stream="autonomy:self", trigger="旧事")
        used = await rt.self_notes.add_note("一条常用过的自我笔记", source_stream="autonomy:self", trigger="常用")
        await rt.self_notes.record_use([used["note_id"]])

        class _RetireOnlyRouter:
            def is_ready(self, role: str) -> bool:
                return role in ("planner", "consolidator")

            async def complete(self, role, messages, **kwargs):
                return LLMResponse(
                    content=json.dumps(
                        {
                            "thought": "无新信念，仅清理陈旧未用笔记",
                            "deltas": [],
                            "retire_note_ids": [unused["note_id"], used["note_id"]],
                        },
                        ensure_ascii=False,
                    )
                )

        monkeypatch.setattr(rt.heartflow.reflection, "router", _RetireOnlyRouter())
        res = await rt.heartflow.reflection._sleep_consolidate_once(force_compile=True)
        assert res["decision"] == "retired_notes"
        assert res["retired_notes"] == [unused["note_id"]]
        r_unused = await rt.db.fetchone("SELECT archived FROM self_notes WHERE note_id = ?", (unused["note_id"],))
        r_used = await rt.db.fetchone("SELECT archived FROM self_notes WHERE note_id = ?", (used["note_id"],))
        assert int(r_unused["archived"]) == 1
        assert int(r_used["archived"]) == 0
    finally:
        await rt.stop()
