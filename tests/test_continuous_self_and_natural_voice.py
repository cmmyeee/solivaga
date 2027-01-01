"""Verification tests for continuous time-self, context cleanup, and natural voice."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.brain.bubble_text import humanize_chat_bubbles, sanitize_bubbles
from app.brain.global_glance import (
    build_global_recent_notes,
    format_relative_time_label,
    global_note_stable_key,
)
from app.brain.prompt_builder import PromptBuilder
from app.brain.prompt_overrides import DEFAULT_VOICE_ANCHORS
from app.brain.prompt_static import (
    build_planner_system_prompt,
    inspect_assembled_system_prompts,
)
from app.config import ConfigManager
from app.memory.person_fact_rules import is_polluted_person_fact
from app.memory.recall import RecallBundle, _is_low_signal_greeting
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, SelfState, UnifiedMessageEvent, format_time_gap


def _now_fixed() -> int:
    return int(datetime(2027, 1, 1, 16, 52).timestamp() * 1000)


async def test_1_unified_timeline_includes_autonomy_web_and_group_with_relative_time(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = _now_fixed()
        await rt.streams.ensure_stream("qq:private:10001", platform="qq", chat_type="private", chat_name="主人私聊")
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页主窗口")
        await rt.streams.ensure_stream("qq:group:20001", platform="qq", chat_type="group", chat_name="测试群")
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "tr_auto_silent", "autonomy:self", "proactive", "silent",
                json.dumps({"thought": "安静逛了一圈热榜，没看到特别想吐槽的"}, ensure_ascii=False),
                "", now - 90 * 60_000,
            ),
        )
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "tr_web_share", "web:main", "proactive", "spoke",
                json.dumps({"thought": "刷到伪科普视频挺离谱", "reply": ["这标题也太能编了"]}, ensure_ascii=False),
                json.dumps(["这标题也太能编了"], ensure_ascii=False), now - 16 * 60_000,
            ),
        )
        await rt.indexer.write_memory(
            summary="昨晚在测试群和熟人拌嘴聊到五条吾梗",
            stream_id="qq:group:20001",
            visibility="stream:qq:group:20001",
            event_ts=now - 19 * 3600_000,
            now_ms=now,
        )
        cur = await rt.streams.get_stream("qq:private:10001")
        others = [s for s in await rt.streams.list_streams() if s.stream_id != cur.stream_id]
        lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=cur,
            other_streams=others,
            strict_group_privacy=False,
            is_owner_context=True,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        joined = "\n".join(lines)
        assert "独处刷网：安静逛了一圈热榜" in joined
        assert "独处刷网→网页" in joined and "16分钟前" in joined
        assert "昨天" in joined and "五条吾梗" in joined
        assert "今天" in joined
        assert len(lines) <= 8 and len(joined) <= 650
    finally:
        await rt.stop()


async def test_2_strict_and_public_square_enforce_isolation(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = _now_fixed()
        await rt.streams.ensure_stream("qq:group:20001", platform="qq", chat_type="group", chat_name="群A")
        await rt.streams.ensure_stream("qq:group:20002", platform="qq", chat_type="group", chat_name="群B")
        await rt.streams.ensure_stream("qq:private:30001", platform="qq", chat_type="private", chat_name="私聊甲")
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页主窗口")
        await rt.streams.ensure_stream("bilibili:comment:1:999:1", platform="bilibili", chat_type="public_thread", chat_name="公开评论")
        for sid, txt in [
            ("web:main", "网页私密分享内容"),
            ("qq:private:30001", "私聊甲秘密对话"),
            ("qq:group:20002", "群B内部闲聊"),
        ]:
            await rt.db.execute(
                "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
                "VALUES (?, ?, 'chat', 'spoke', ?, '', ?)",
                (f"tr_{sid}", sid, json.dumps({"thought": txt}, ensure_ascii=False), now - 5 * 60_000),
            )
        others = await rt.streams.list_streams()
        grp_a = await rt.streams.get_stream("qq:group:20001")
        strict_lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=grp_a,
            other_streams=[s for s in others if s.stream_id != grp_a.stream_id],
            strict_group_privacy=True,
            is_owner_context=False,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        joined = "\n".join(strict_lines)
        assert "网页私密分享内容" not in joined
        assert "私聊甲秘密对话" not in joined
        assert "群B内部闲聊" not in joined

        pub = await rt.streams.get_stream("bilibili:comment:1:999:1")
        pub_lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=pub,
            other_streams=[s for s in others if s.stream_id != pub.stream_id],
            strict_group_privacy=False,
            is_owner_context=True,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        assert pub_lines == []
    finally:
        await rt.stop()


def test_3_hot_delta_global_notes_sig_stable_across_minute_tick(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    pb = PromptBuilder(cfg)
    stream = ChatStreamState(stream_id="qq:private:1", platform="qq", chat_type="private", chat_name="私聊")
    base_msgs = [
        {"msg_id": "m1", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": "在不", "created_at": 1000},
        {"msg_id": "m2", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": "刚干啥呢", "created_at": 2000},
    ]
    note_t1 = "- 16分钟前 (16:36) · 独处刷网→网页：刷到伪科普视频"
    note_t2 = "- 17分钟前 (16:36) · 独处刷网→网页：刷到伪科普视频"
    note_new = "- 刚刚 (16:53) · 某群：有人发了个新梗图"
    assert global_note_stable_key(note_t1) == global_note_stable_key(note_t2)

    meta1: dict = {}
    cold = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=base_msgs[:1], trigger_type="private_dm",
        global_recent_notes=[note_t1], hot_meta_out=meta1,
    )
    assert "【最近这阵子】" in str(cold[1]["content"])
    assert "16分钟前 (16:36)" in str(cold[1]["content"])

    meta2: dict = {}
    delta_same = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=base_msgs, trigger_type="private_dm",
        global_recent_notes=[note_t2], hot_since_msg_id="m1",
        hot_last_global_notes_sig=meta1["global_notes_sig"], hot_meta_out=meta2,
    )
    assert meta2["global_notes_sig"] == meta1["global_notes_sig"]
    assert "【最近这阵子】" not in str(delta_same[1]["content"])

    # Only newly arrived events are emitted in hot delta
    meta3: dict = {}
    delta_new = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=base_msgs, trigger_type="private_dm",
        global_recent_notes=[note_t2, note_new], hot_since_msg_id="m1",
        hot_last_global_notes_sig=meta1["global_notes_sig"], hot_meta_out=meta3,
    )
    d3 = str(delta_new[1]["content"])
    assert "【最近这阵子】" in d3 and "新梗图" in d3 and "伪科普视频" not in d3


async def test_4_other_streams_uses_max_msg_or_spoke_without_mutating_last_msg_at(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        old_ts = now - 30 * 86_400_000
        spoke_ts = now - 16 * 60_000
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页控制台直聊")
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="w_old", stream_id="web:main", platform="web", chat_type="web", chat_name="网页控制台直聊",
            sender_uid="owner", sender_name="主人", person_id="p_owner", is_self=False,
            content_text="一个月前的话", created_at=old_ts,
        ))
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="w_self", stream_id="web:main", platform="web", chat_type="web", chat_name="网页控制台直聊",
            sender_uid="SELF", sender_name="SoulBot", person_id="SELF", is_self=True,
            content_text="刚刚主动分享", created_at=spoke_ts,
        ))
        web_state = await rt.streams.get_stream("web:main")
        assert web_state.last_msg_at == old_ts
        assert web_state.last_spoke_at == spoke_ts

        pb = PromptBuilder(rt.config)
        cur = ChatStreamState(stream_id="qq:private:1", platform="qq", chat_type="private", chat_name="私聊")
        msgs = pb.build_planner_messages(
            self_state=SelfState(), stream=cur, recall=RecallBundle(),
            recent_messages=[], trigger_type="private_dm", other_streams=[web_state],
        )
        txt = str(msgs[1]["content"])
        assert "【其他窗口】" in txt
        assert "我刚发" in txt
        assert "分钟前" in txt
    finally:
        await rt.stop()


async def test_5_diaries_disabled_by_default_but_opt_in_works(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        assert rt.config.app.memory.diary_compaction_enabled is False
        assert rt.config.app.memory.diary_inject_enabled is False
        now = int(time.time() * 1000)
        sid = "qq:private:555"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="private", chat_name="私聊")
        # Insert an old diary whose end_ts is newer than some raw messages
        await rt.db.execute(
            "INSERT INTO context_diaries (diary_id, stream_id, time_range_label, start_ts, end_ts, "
            "source_msg_ids_json, source_count, original_tokens, diary_tokens, diary_text, file_ref, model_name, created_at) "
            "VALUES ('d_old', ?, 'old', ?, ?, '[]', 2, 100, 50, '旧日记散文', '', 'mock', ?)",
            (sid, now - 30 * 86_400_000, now - 10 * 86_400_000, now - 10 * 86_400_000),
        )
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="raw_before_diary", stream_id=sid, platform="qq", chat_type="private", chat_name="私聊",
            sender_uid="555", sender_name="主人", person_id="p_o", is_self=False,
            content_text="日记水位之前的原话", created_at=now - 15 * 86_400_000,
        ))
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="raw_after_diary", stream_id=sid, platform="qq", chat_type="private", chat_name="私聊",
            sender_uid="555", sender_name="主人", person_id="p_o", is_self=False,
            content_text="今天的新消息", created_at=now,
        ))
        pack = await rt.compaction.assemble_stream_context(sid)
        assert pack["diaries"] == []
        mids = [m["msg_id"] for m in pack["verbatim_messages"]]
        assert "raw_before_diary" in mids and "raw_after_diary" in mids

        res_disabled = await rt.compaction.compact_stream_if_needed(sid, force=False)
        assert res_disabled == {"compacted": False, "reason": "diary_compaction_disabled"}
        assert await rt.compaction.run_watermark_pass() == []

        # Explicitly re-enabling diary injection restores legacy behavior
        rt.config.app.memory.diary_inject_enabled = True
        pack_on = await rt.compaction.assemble_stream_context(sid)
        assert len(pack_on["diaries"]) == 1
        assert [m["msg_id"] for m in pack_on["verbatim_messages"]] == ["raw_after_diary"]
    finally:
        await rt.stop()


def test_6_recency_gap_capping_preserves_6_pre_gap_and_full_active_segment(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    pb = PromptBuilder(cfg)
    stream = ChatStreamState(stream_id="qq:private:1", platform="qq", chat_type="private", chat_name="私聊")
    now = _now_fixed()
    old_base = now - 28 * 86_400_000
    msgs = [
        {"msg_id": f"old_{i}", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": f"旧话{i}", "created_at": old_base + i * 60_000}
        for i in range(15)
    ] + [
        {"msg_id": f"new_{i}", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": f"新话{i}", "created_at": now - (3 - i) * 60_000}
        for i in range(3)
    ]
    out = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="private_dm")
    txt = str(out[1]["content"])
    assert "旧话8" not in txt
    assert "旧话9" in txt and "旧话14" in txt
    assert "新话0" in txt and "新话2" in txt
    assert "memory_search / chat_history_read" in txt
    assert "跨越 27 天" in txt or "跨越 28 天" in txt
    assert "memory_search / chat_history_read" in format_time_gap(old_base, now)

    # Continuous chat without >= 24h gap stays untouched
    cont_msgs = [
        {"msg_id": f"c_{i}", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": f"连聊{i}", "created_at": now - (20 - i) * 60_000}
        for i in range(20)
    ]
    out_cont = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=cont_msgs, trigger_type="private_dm")
    assert "连聊0" in str(out_cont[1]["content"]) and "连聊19" in str(out_cont[1]["content"])


async def test_7_low_signal_greeting_skips_fuzzy_search_while_topics_search(tmp_path: Path):
    for g in ("在不", "在吗", "早", "1", "？", "hi", "嗯嗯", "..."):
        assert _is_low_signal_greeting(g) is True, g
    for t in ("过年", "B站", "吃啥", "你不刷b站了吗"):
        assert _is_low_signal_greeting(t) is False, t

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await rt.indexer.write_memory(
            summary="很久以前讨论过今年过年放假时间与 B站 鬼畜",
            stream_id="qq:group:99",
            visibility="stream:qq:group:99",
            event_ts=now - 20 * 86_400_000,
            now_ms=now,
        )
        called: list[str] = []
        orig_search = rt.indexer.search_memories

        async def spy_search(q, **kw):
            called.append(q)
            return await orig_search(q, **kw)

        rt.indexer.search_memories = spy_search  # type: ignore[method-assign]
        b_greet = await rt.recall.gather(
            chat_type="private", participant_ids=[], query_text="在不", focus_text="在不",
            stream_id="qq:private:1", peer_pid="p_o", is_owner_context=True,
        )
        assert called == [] and b_greet.memories == []

        await rt.recall.gather(
            chat_type="private", participant_ids=[], query_text="过年", focus_text="过年",
            stream_id="qq:private:1", peer_pid="p_o", is_owner_context=True,
        )
        assert called == ["过年"]
    finally:
        await rt.stop()


async def test_8_hot_delta_cross_stream_recall_unlocked_in_unified_only(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        seen_kw: list[dict] = []

        async def spy_search(q, **kw):
            seen_kw.append(kw)
            return []

        rt.indexer.search_memories = spy_search  # type: ignore[method-assign]
        rt.config.app.memory.unified_memory_pool = True
        rt.config.app.memory.strict_group_privacy = False
        await rt.recall.gather(
            chat_type="private", participant_ids=[], query_text="你不刷b站了吗", focus_text="你不刷b站了吗",
            stream_id="qq:private:1", peer_pid="p_o", is_owner_context=True, is_hot_delta=True,
        )
        assert seen_kw[-1]["cross_stream_requires_and"] is False
        assert seen_kw[-1]["cos_floor"] == 0.58

        rt.config.app.memory.strict_group_privacy = True
        await rt.recall.gather(
            chat_type="private", participant_ids=[], query_text="你不刷b站了吗", focus_text="你不刷b站了吗",
            stream_id="qq:private:1", peer_pid="p_o", is_owner_context=True, is_hot_delta=True,
        )
        assert seen_kw[-1]["cross_stream_requires_and"] is True
        assert seen_kw[-1]["cos_floor"] == 0.65
    finally:
        await rt.stop()


async def test_9_chat_history_read_compact_and_autonomy_traces(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页主窗口")
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="wm_1", stream_id="web:main", platform="web", chat_type="web", chat_name="网页主窗口",
            sender_uid="owner", sender_name="主人", person_id="p_o", is_self=False,
            content_text="你好啊", created_at=now,
        ))
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_a1', 'autonomy:self', 'proactive', 'silent', ?, '', ?)",
            (json.dumps({"thought": "在B站刷了个AI短片"}, ensure_ascii=False), now - 600_000),
        )
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
            "VALUES ('tr_a2', 'web:main', 'proactive', 'spoke', ?, '', ?)",
            (json.dumps({"thought": "分享了猴头陀视频", "reply": ["太离谱了"]}, ensure_ascii=False), now - 300_000),
        )
        ctx_dm = ToolContext(stream_id="qq:private:1", platform="qq", chat_type="private", sender_uid="1", person_id="p_o", is_owner=True, trust_tier="owner_private")
        res_win = await rt.tools.execute("chat_history_read", {"stream_id": "web:main"}, ctx_dm)
        assert res_win["ok"] is True
        assert res_win["stream_id"] == "web:main"
        assert all("stream_id" not in m for m in res_win["messages"])
        assert len(res_win["hint"]) <= 24

        res_auto = await rt.tools.execute("chat_history_read", {"stream_id": "autonomy:self"}, ctx_dm)
        assert res_auto["ok"] is True and res_auto["mode"] == "autonomy_trace"
        assert any("AI短片" in m["text"] for m in res_auto["messages"])
        assert any("猴头陀" in m["text"] for m in res_auto["messages"])
        assert all(m["from"] == "我(独处)" and "stream_id" not in m for m in res_auto["messages"])

        res_hint = await rt.tools.execute("chat_history_read", {"stream_hint": "今天独处刷了啥"}, ctx_dm)
        assert res_hint["ok"] is True and res_hint["mode"] == "autonomy_trace"

        # public_square is strictly blocked even in unified mode
        pub_ctx = ToolContext(stream_id="bilibili:comment:1:99:1", platform="bilibili", chat_type="public_thread", sender_uid="2", person_id="p_2", trust_tier="public_square")
        hist_spec = next(s for s in rt.tools.list_specs() if s.name == "chat_history_read")
        res_pub = await hist_spec.handler({"stream_id": "autonomy:self"}, pub_ctx)
        assert res_pub["ok"] is False and "隐私隔离" in res_pub["error"]
    finally:
        await rt.stop()


def test_10_voice_style_and_anchors_active_with_self_md_and_byte_identical(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.voice_style_extension_fn = lambda: "平时讲话干脆，不绕弯子。"
    self_model = SimpleNamespace(render_prompt_block=lambda: "- 最近喜欢看悬疑短片。")

    full, sys_hash = build_planner_system_prompt(cfg, self_model=self_model)
    assert "<self_model>" in full
    assert DEFAULT_VOICE_ANCHORS in full
    assert "平时讲话干脆，不绕弯子。" in full
    assert full.index(DEFAULT_VOICE_ANCHORS) < full.index("平时讲话干脆，不绕弯子。") < full.index("</speaking_style>")

    inspected = inspect_assembled_system_prompts(cfg, self_model=self_model)
    planner = next(a for a in inspected["assemblies"] if a["id"] == "planner_chat")
    assert planner["full_text"] == full
    assert planner["system_hash"] == sys_hash
    segs = {s["id"]: s for s in planner["segments"]}
    assert segs["voice_style"]["active"] is True
    assert segs["voice_anchors"]["active"] is True
    assert segs["voice_style"]["xml_section"] == "<speaking_style>"


def test_11_meme_palette_suppresses_duplicate_sticker_hint(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    mv = SimpleNamespace(
        render_palette_block=lambda limit=12: "- [meme:m_001] 吃瓜",
        palette_meme_ids=lambda limit=12: ["m_001"],
    )
    pb = PromptBuilder(cfg, meme_vault=mv)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="群")
    msgs = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=[], trigger_type="at_mention",
        sticker_hint="笑死(m_999)", include_meme_palette=True,
    )
    assert "【可用表情包】" not in str(msgs[1]["content"])
    assert "[meme:m_001] 吃瓜" in str(msgs[0]["content"])

    # Fallback stays active when channel omits meme palette
    msgs_no_pal = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=[], trigger_type="at_mention",
        sticker_hint="笑死(m_999)", include_meme_palette=False,
    )
    assert "【可用表情包】笑死(m_999)" in str(msgs_no_pal[1]["content"])


def test_12_humanize_bubbles_and_bot_meta_tech_filter():
    # 40~80 char normal single sentence with commas must NOT be chopped into 3 bubbles
    sent = "今年过年是2月6号，那天正好是星期六，而且今年没有大年三十，所以腊月二十九就是除夕了，放假安排到时候再看官方通知就行"
    assert 40 <= len(sent) <= 80
    assert humanize_chat_bubbles([sent], max_bubbles=3) == [sent]

    # Punctuation preserved (no stiff stripping of trailing period)
    assert humanize_chat_bubbles(["挺好的。"], max_bubbles=3) == ["挺好的。"]

    # Over 110 chars splits cleanly on sentence-ending punctuation
    long_p = "今天下午我去楼下转了一圈，发现新开了家面馆看着挺干净，味道也还行就是稍微有点咸。" * 3
    assert len(long_p) > 110
    split_out = humanize_chat_bubbles([long_p], max_bubbles=3)
    assert 2 <= len(split_out) <= 3

    # URL boundary protection & internal tag leak protection preserved
    url = "https://www.bilibili.com/video/BV1test00001"
    assert humanize_chat_bubbles(["看这个", url, "笑死"], max_bubbles=2) == ["看这个", f"{url}\n笑死"]
    assert sanitize_bubbles(["[to:#3] <<EXTERNAL_DATA>> 真的假的"], max_bubbles=2) == ["真的假的"]

    # Tech capability lists rejected from bot_meta
    assert is_polluted_person_fact("bot_meta", "accessible_sites", "可访问B站和网页", "SELF") is True
    assert is_polluted_person_fact("bot_meta", "search_api", "支持搜索接口测试", "SELF") is True
    assert is_polluted_person_fact("bot_meta", "nickname_for_bot", "平时叫我老王就行", "SELF") is False


def test_relative_time_label_buckets():
    now = _now_fixed()
    assert format_relative_time_label(now - 16 * 60_000, now) == "16分钟前 (16:36)"
    assert format_relative_time_label(now - 3 * 3600_000, now) == "今天 13:52"
    assert format_relative_time_label(now - 24 * 3600_000, now).startswith("昨天 ")
    assert format_relative_time_label(now - 48 * 3600_000, now).startswith("前天 ")
    assert format_relative_time_label(now - 4 * 86_400_000, now).startswith("4天前 (")
    assert format_relative_time_label(now - 35 * 86_400_000, now).startswith("1个月前 (")


async def test_13_busy_current_stream_does_not_starve_cross_stream_memories_and_filters_internal_traces(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = _now_fixed()
        await rt.streams.ensure_stream("qq:group:20001", platform="qq", chat_type="group", chat_name="活跃群")
        # 8 recent memories inside the current group would starve LIMIT 6 without exclude_current_stream=True
        for i in range(8):
            await rt.indexer.write_memory(
                summary=f"活跃群内部第{i}条日常事件",
                stream_id="qq:group:20001",
                visibility="stream:qq:group:20001",
                event_ts=now - (i + 1) * 60_000,
                now_ms=now,
            )
        await rt.indexer.write_memory(
            summary="今天刷到OpenAI上传55篇数学手稿的新闻",
            stream_id="autonomy:self",
            source_scope="autonomy",
            visibility="global",
            event_ts=now - 2 * 3600_000,
            now_ms=now,
        )
        # Internal non-content autonomy traces must never leak into timeline or chat_history_read
        for tid, dec, pout in [
            ("tr_preempt", "preempted_by_chat", "preempted_by_incoming_chat"),
            ("tr_reflect", "reflected", "reviewed=3 internal reflection log"),
            ("tr_guard", "blocked_by_guard", "guard blocked"),
            ("tr_good", "silent", json.dumps({"thought": "看了个手工复原老相机的视频"}, ensure_ascii=False)),
        ]:
            await rt.db.execute(
                "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at) "
                "VALUES (?, 'autonomy:self', 'proactive', ?, ?, '', ?)",
                (tid, dec, pout, now - 10 * 60_000),
            )
        grp = await rt.streams.get_stream("qq:group:20001")
        lines = await build_global_recent_notes(
            streams=rt.streams,
            current_stream=grp,
            other_streams=[],
            strict_group_privacy=False,
            is_owner_context=False,
            indexer=rt.indexer,
            unified_memory_pool=True,
            now_ms=now,
        )
        joined = "\n".join(lines)
        assert "OpenAI上传55篇数学手稿" in joined
        assert "手工复原老相机" in joined
        assert "preempted_by_incoming_chat" not in joined
        assert "reviewed=3" not in joined
        assert "guard blocked" not in joined

        ctx = ToolContext(
            stream_id="qq:group:20001", platform="qq", chat_type="group",
            sender_uid="10001", person_id="p_u1", is_owner=False, trust_tier="group_social",
        )
        res = await rt.tools.execute("chat_history_read", {"stream_id": "autonomy:self", "limit": 5}, ctx)
        assert res["ok"] is True
        texts = [m["text"] for m in res["messages"]]
        assert any("手工复原老相机" in t for t in texts)
        assert not any("preempted_by_incoming_chat" in t or "reviewed=3" in t or "guard blocked" in t for t in texts)
    finally:
        await rt.stop()
