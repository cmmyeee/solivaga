from __future__ import annotations

import asyncio
import time
from pathlib import Path

from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.brain.planner import CognitivePlanner
from app.brain.prompt_builder import _collapse_bot_template_spam
from app.brain.bubble_text import humanize_chat_bubbles, sanitize_bubbles
from app.config import ConfigManager
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker
from app.llm.gateway import LLMResponse
from app.memory.indexer import MemoryIndexer
from app.plugins.registry import ToolContext, ToolRegistry
from app.runtime import SoulFlowRuntime
from app.schemas import SpeechPlan, UnifiedMessageEvent


class _FixedRouter:
    def __init__(self, content: str) -> None:
        self._content = content

    def is_ready(self, role: str) -> bool:
        return True

    def resolve_provider(self, role: str):
        return None

    async def complete(self, role: str, messages, **kwargs):
        return LLMResponse(content=self._content)


async def test_planner_preserves_up_to_4_bubbles_and_web_keeps_all_4(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    payload = "第一句引子\n第二句实验做法\n第三句核心结论\n第四句简短感想"
    planner = CognitivePlanner(cm, _FixedRouter(payload), ToolRegistry())
    ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_owner", is_owner=True)
    dec, _raw = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert dec.action == "speak"
    assert dec.speech_plan is not None
    assert len(dec.speech_plan.bubbles) == 4
    assert sanitize_bubbles(dec.speech_plan.bubbles, max_bubbles=4) == [
        "第一句引子",
        "第二句实验做法",
        "第三句核心结论",
        "第四句简短感想",
    ]
    # Group cap merges tail into last bubble instead of silently dropping conclusions
    merged_grp = sanitize_bubbles(dec.speech_plan.bubbles, max_bubbles=2)
    assert len(merged_grp) == 2
    assert "第三句核心结论" in merged_grp[1] and "第四句简短感想" in merged_grp[1]


def test_url_bubble_merges_use_newline_instead_of_chinese_comma():
    url = "https://www.bilibili.com/video/BV1w4DXBVEEZ"
    assert sanitize_bubbles(["找到了", "https://www.bilibili.com/video/BV1w4DXBVEEZ", "王负枪！！！"], max_bubbles=2) == [
        "找到了",
        f"{url}\n王负枪！！！",
    ]
    assert sanitize_bubbles(["先看这个", "顺便发链接", "https://example.com/a"], max_bubbles=2) == [
        "先看这个",
        "顺便发链接\nhttps://example.com/a",
    ]


def test_humanize_chat_bubbles_over_cap_uses_newline_at_url_boundary():
    url = "https://www.bilibili.com/video/BV1w4DXBVEEZ"
    assert humanize_chat_bubbles(["找到了", url, "王负枪！！！"], max_bubbles=2) == [
        "找到了",
        f"{url}\n王负枪！！！",
    ]
    assert humanize_chat_bubbles(["第一句", "第二句", "第三句"], max_bubbles=2) == [
        "第一句",
        "第二句，第三句",
    ]


async def test_onebot_recall_marks_passive_notice_and_still_erases_original(tmp_path: Path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("我是 SoulBot。", encoding="utf-8")
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:group:10001"
        now = int(time.time() * 1000)
        rt.config.app.onebot.group_enabled = True
        rt.config.app.onebot.allowed_groups = ["10001"]
        # 这个用例手工写入 ob_77702；external 模式保持历史无会话前缀的消息 ID。
        rt.config.app.onebot.engine_mode = "external"
        await rt.heartflow.on_incoming_event(
            UnifiedMessageEvent(
                msg_id="ob_77701",
                stream_id=sid,
                platform="qq",
                chat_type="group",
                chat_name="测试群",
                sender_uid="20001",
                sender_name="群友A",
                is_self=False,
                is_owner=False,
                content_text="要撤回的文本",
                created_at=now - 3000,
            )
        )
        # Simulate recent bot speech so stream is inside followup window, then incoming msg schedules debounce
        await rt.db.execute("UPDATE chat_streams SET last_spoke_at = ? WHERE stream_id = ?", (now - 1000, sid))
        await rt.heartflow.on_incoming_event(
            UnifiedMessageEvent(
                msg_id="ob_77702",
                stream_id=sid,
                platform="qq",
                chat_type="group",
                chat_name="测试群",
                sender_uid="20001",
                sender_name="群友A",
                is_self=False,
                is_owner=False,
                content_text="刚发完就撤回的消息",
                created_at=now,
            )
        )
        assert sid in rt.heartflow._debounce_tasks

        captured: list[UnifiedMessageEvent] = []
        adapter = QQOneBotAdapter(
            rt.config,
            ContentFirewall(rt.config),
            RiskBreaker(),
            on_event=lambda e: captured.append(e) or asyncio.sleep(0),
        )
        await adapter.handle_raw_event_for_test(
            {
                "post_type": "notice",
                "notice_type": "group_recall",
                "group_id": 10001,
                "user_id": 20001,
                "operator_id": 20001,
                "message_id": "77702",
                "sender_name": "群友A",
                "operator_name": "群友A",
                "time": int(time.time()),
            }
        )
        assert len(captured) == 1
        assert captured[0].raw_meta.get("passive_notice") is True

        await rt.heartflow.on_incoming_event(captured[0])
        row = await rt.db.fetchone("SELECT content_text FROM raw_messages WHERE msg_id = ?", ("ob_77702",))
        assert row is not None and row["content_text"] == "[已撤回]"
        # Pending debounce scheduled by the recalled message MUST be cancelled, and recall itself must not schedule a new one
        assert sid not in rt.heartflow._debounce_tasks
    finally:
        await rt.stop()


def test_hardcoded_cadence_telemetry_is_gone():
    """认知瘦身：节奏自检整段删除，不再用 2~3 字切片禁词/限字数。"""
    import app.brain.prompt_builder as pb

    assert not hasattr(pb, "build_cadence_telemetry")
    assert not hasattr(pb, "_CADENCE_STOP_WORDS")


def test_collapse_bot_template_spam_folds_only_non_tail_spam_preserves_chat():
    msgs = [
        {"msg_id": "m1", "sender_name": "群友", "content_text": "/今日猪猪", "is_self": False, "is_at_bot": False},
        {"msg_id": "m2", "sender_name": "幽幽子", "content_text": "抓到一只新猪猪啦！累计抽猪5天", "is_self": False, "is_at_bot": False},
        {"msg_id": "m3", "sender_name": "友方Bot", "content_text": "哦哦——！主人大人开播了！", "is_self": False, "is_at_bot": False},
        {"msg_id": "m4", "sender_name": "友方Bot", "content_text": "主人大人下播了，这一播 49 分。", "is_self": False, "is_at_bot": False},
        {"msg_id": "m5", "sender_name": "Alice", "content_text": "今天吃啥", "is_self": False, "is_at_bot": False},
        {"msg_id": "m6", "sender_name": "友方Bot", "content_text": "吾觉得吃面不错", "is_self": False, "is_at_bot": False},
        {"msg_id": "m7", "sender_name": "群友", "content_text": "行", "is_self": False, "is_at_bot": False},
        {"msg_id": "m8", "sender_name": "群友", "content_text": "走吧", "is_self": False, "is_at_bot": False},
        {"msg_id": "m9", "sender_name": "群友", "content_text": "出发", "is_self": False, "is_at_bot": False},
        {"msg_id": "m10", "sender_name": "群友", "content_text": "冲", "is_self": False, "is_at_bot": False},
    ]
    out = _collapse_bot_template_spam(msgs, tail_keep=6, min_run=3)
    assert len(out) == 7  # 4 spam msgs collapsed into 1 + 6 tail msgs
    assert "已折叠" in out[0]["content_text"]
    assert any(m["content_text"] == "吾觉得吃面不错" for m in out)


async def test_indexer_knowledge_dedup_and_zombie_penalty(tmp_path: Path):
    db = Database(tmp_path / "test.sqlite")
    await db.connect()
    try:
        idx = MemoryIndexer(db)
        now = int(time.time() * 1000)
        # 1. Knowledge dedup supersedes near-duplicate within 14d
        m1 = await idx.write_memory(
            summary="Anthropic 纳斯达克上市创史上最大 IPO，代码 ANT 挂牌首日大涨",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now - 3600_000,
            now_ms=now - 3600_000,
        )
        m2 = await idx.write_memory(
            summary="Anthropic 纳斯达克上市创史上最大 IPO，以代码 ANT 挂牌首日收盘大涨",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            event_ts=now,
            now_ms=now,
        )
        r1 = await db.fetchone("SELECT status, superseded_by FROM memories WHERE memory_id = ?", (m1,))
        assert r1["status"] == "superseded" and r1["superseded_by"] == m2

        # 2. 瘦身后：被召回多次却没写 mem 不再被当作「僵尸」降权（两份同分）
        mz = await idx.write_memory(
            summary="量子计算芯片原型测试数据更新",
            category="episode",
            visibility="global",
            importance=0.6,
            event_ts=now,
            now_ms=now,
        )
        mf = await idx.write_memory(
            summary="量子计算芯片原型测试数据更新",
            category="episode",
            visibility="global",
            importance=0.6,
            event_ts=now,
            now_ms=now,
        )
        hits = await idx.search_memories("量子计算 芯片", chat_type="group", limit=2, now_ms=now, w_relevance=0.0)
        assert len(hits) == 2
        before = {h.memory_id: h.score for h in hits}
        await db.execute("UPDATE memories SET recall_count = 30, cited_count = 0 WHERE memory_id = ?", (mz,))
        again = await idx.search_memories("量子计算 芯片", chat_type="group", limit=2, now_ms=now, w_relevance=0.0)
        after = {h.memory_id: h.score for h in again}
        assert before == after, "recall_count 高绝不能给旧水话减分或加成"
    finally:
        await db.close()


def test_pick_target_idx_does_not_retarget_already_answered_at_mention():
    from app.brain.focus_images import pick_target_idx

    msgs = [
        {"msg_id": "m1", "is_self": False, "is_at_bot": True, "content_text": "[@我] 为什么啊"},
        {"msg_id": "b1", "is_self": True, "is_at_bot": False, "content_text": "因为懒得评"},
        {"msg_id": "m2", "is_self": False, "is_at_bot": False, "content_text": "[@友方Bot] 我为什么不吃牛肉"},
        {"msg_id": "m3", "is_self": False, "is_at_bot": False, "content_text": "[@Alice] 吾本子上没抄缘由"},
    ]
    # On heartflow_tick (no focus_msg_id/focus_person_id), must target latest msg (idx=3), NOT re-answer m1 (idx=0)
    assert pick_target_idx(msgs) == 3
