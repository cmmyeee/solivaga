"""High-signal cross-module regression boundaries (2026-12-27 audit)."""
from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from app.brain.day_stream import DayStreamStore
from app.brain.hot_session import HotSessionManager, hash_system_prompt
from app.brain.prompt_builder import PromptBuilder
from app.channels.bilibili import BilibiliChannelAdapter
from app.config import ConfigManager
from app.llm.gateway import LLMResponse, LLMToolCall
from app.memory.recall import RecallBundle
from app.plugins.registry import ToolContext
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, SelfState, UnifiedMessageEvent
from app.sensory.image_cache import ImageCache


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (80, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


async def test_web_remember_episode_stays_owner_only_and_is_not_group_recallable(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.memory.strict_group_privacy = True
        ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_owner", is_owner=True)
        res = await rt.tools.execute(
            "remember",
            {"pool": "episode", "content": "网页私聊里说体检要做胃镜，这是私密内容", "reason": "主人刚聊到体检"},
            ctx,
        )
        assert res["ok"] is True and res["visibility"] == "owner_only"
        row = await rt.db.fetchone("SELECT visibility FROM memories WHERE memory_id = ?", (res["memory_id"],))
        assert row == {"visibility": "owner_only"}
        group_bundle = await rt.recall.gather(
            chat_type="group", participant_ids=[], query_text="胃镜", stream_id="qq:group:1",
            peer_pid="", is_owner_context=False,
        )
        assert all(m.memory_id != res["memory_id"] for m in group_bundle.memories)
        owner_bundle = await rt.recall.gather(
            chat_type="web", participant_ids=[], query_text="胃镜", stream_id="web:main",
            peer_pid="", is_owner_context=True,
        )
        assert any(m.memory_id == res["memory_id"] for m in owner_bundle.memories)

        # Relaxed mode (strict_group_privacy=False) keeps web remembered episodes synced to groups
        # while still isolating them from public_square (Bilibili comments).
        rt.config.app.memory.strict_group_privacy = False
        res_lax = await rt.tools.execute(
            "remember",
            {"pool": "episode", "content": "网页里聊到最近新出的显卡评测", "reason": "跨窗口同步"},
            ctx,
        )
        assert res_lax["ok"] is True and res_lax["visibility"] == "stream:web:main"
        group_lax = await rt.recall.gather(
            chat_type="group", participant_ids=[], query_text="最近新出的显卡评测", stream_id="qq:group:1",
            peer_pid="", is_owner_context=False,
        )
        assert any(m.memory_id == res_lax["memory_id"] for m in group_lax.memories)
        pub_lax = await rt.recall.gather(
            chat_type="public_thread", participant_ids=[], query_text="最近新出的显卡评测",
            stream_id="bilibili:comment:1:999:11", peer_pid="", is_owner_context=True,
        )
        assert all(m.memory_id != res_lax["memory_id"] for m in pub_lax.memories)
        # Legacy non-unified lax mode keeps non-owner private DM isolated from owner web console episodes.
        rt.config.app.memory.unified_memory_pool = False
        dm_lax = await rt.recall.gather(
            chat_type="private", participant_ids=[], query_text="最近新出的显卡评测",
            stream_id="qq:private:22222", peer_pid="p_guest", is_owner_context=False,
        )
        assert all(m.memory_id != res_lax["memory_id"] for m in dm_lax.memories)
        # Strict mode group must also remain isolated even for the exact full phrase.
        rt.config.app.memory.strict_group_privacy = True
        group_strict = await rt.recall.gather(
            chat_type="group", participant_ids=[], query_text="最近新出的显卡评测", stream_id="qq:group:1",
            peer_pid="", is_owner_context=False,
        )
        assert all(m.memory_id != res_lax["memory_id"] for m in group_strict.memories)
    finally:
        await rt.stop()


async def _seed_review_trace(rt: SoulFlowRuntime, *, stream_id: str, platform: str, chat_type: str, tag: str, ts: int) -> None:
    await rt.streams.ensure_stream(stream_id, platform=platform, chat_type=chat_type, chat_name="复盘边界")
    await rt.streams.ingest_message(UnifiedMessageEvent(
        msg_id=f"{tag}_before", stream_id=stream_id, platform=platform, chat_type=chat_type, chat_name="复盘边界",
        sender_uid="30001", sender_name="甲", person_id="p_a", is_self=False, content_text=f"{tag} 这条是私密原话", created_at=ts - 5000,
    ))
    trigger = "web_chat" if chat_type == "web" else "at_mention"
    await rt.db.execute(
        "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, used_refs, created_at) "
        "VALUES (?, ?, ?, 'spoke', '{}', ?, '[]', ?)",
        (f"tr_{tag}", stream_id, trigger, f"{tag} 回复", ts),
    )
    await rt.streams.ingest_message(UnifiedMessageEvent(
        msg_id=f"{tag}_after", stream_id=stream_id, platform=platform, chat_type=chat_type, chat_name="复盘边界",
        sender_uid="30001", sender_name="甲", person_id="p_a", is_self=False, content_text="嗯", created_at=ts + 1000,
    ))


async def test_sleep_review_public_scope_excludes_web_private_turn(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.strict_group_privacy = True
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await _seed_review_trace(rt, stream_id="web:main", platform="web", chat_type="web", tag="web_secret", ts=now)
        await _seed_review_trace(rt, stream_id="qq:group:1", platform="qq", chat_type="group", tag="group_public", ts=now)
        public = await rt.heartflow.reflection._recent_review_turns(limit=6, scope="public")
        assert {t["trace"]["stream_id"] for t in public} == {"qq:group:1"}
        private = await rt.heartflow.reflection._recent_review_turns(limit=6, scope="private")
        assert "web:main" in {t["trace"]["stream_id"] for t in private}

        # Relaxed mode restores web turns into public self-reflection for single-ego continuity.
        rt.config.app.memory.strict_group_privacy = False
        public_lax = await rt.heartflow.reflection._recent_review_turns(limit=6, scope="public")
        assert {"qq:group:1", "web:main"} <= {t["trace"]["stream_id"] for t in public_lax}
        private_lax = await rt.heartflow.reflection._recent_review_turns(limit=6, scope="private")
        assert "web:main" not in {t["trace"]["stream_id"] for t in private_lax}
    finally:
        await rt.stop()


def test_strict_group_privacy_hides_group_day_stream_in_other_private_window(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.app.memory.strict_group_privacy = True
    store = DayStreamStore(tmp_path / "vault")
    now_ms = int(time.time() * 1000)
    marker = "A群来源的余温不能进入B窗口"
    assert store.append(
        kind="social", text=marker, source_stream="qq:group:88888", now_ms=now_ms
    ) is not None
    pb = PromptBuilder(cfg, day_stream=store)
    stream = ChatStreamState(stream_id="qq:private:22222", platform="qq", chat_type="private", chat_name="B私聊")
    msgs = [{"msg_id": "m1", "person_id": "p2", "sender_name": "乙", "content_text": "在吗", "is_self": False, "created_at": now_ms}]
    strict = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="private_dm")
    assert marker not in str(strict[-1]["content"])
    # Owner private DM retains group day_stream afterglow even when strict_group_privacy=True.
    owner_dm = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs,
        trigger_type="private_dm", is_owner_context=True,
    )
    assert marker in str(owner_dm[-1]["content"])
    cfg.app.memory.strict_group_privacy = False
    lax = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="private_dm")
    assert marker in str(lax[-1]["content"])


async def test_chat_history_read_unified_global_vs_strict_and_public_thread(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页主窗口")
        await rt.streams.ensure_stream("qq:private:20002", platform="qq", chat_type="private", chat_name="熟人私聊")
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="web_secret_history", stream_id="web:main", platform="web", chat_type="web", chat_name="网页主窗口",
            sender_uid="owner", sender_name="主人", person_id="p_owner", is_self=False, content_text="这段是主人网页端说过的话", created_at=now,
        ))
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="dm_secret_history", stream_id="qq:private:20002", platform="qq", chat_type="private", chat_name="熟人私聊",
            sender_uid="20002", sender_name="熟人甲", person_id="p_friend", is_self=False, content_text="私聊约定周五晚上开黑", created_at=now + 1,
        ))
        group_ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="20001", person_id="p_guest", is_owner=False, trust_tier="group_social")

        # 1) 默认统一单脑池（unified_memory_pool=True, strict_group_privacy=False）：群聊可跨窗核对 web / 私聊原话
        rt.config.app.memory.unified_memory_pool = True
        rt.config.app.memory.strict_group_privacy = False
        res_web = await rt.tools.execute("chat_history_read", {"stream_id": "web:main"}, group_ctx)
        assert res_web["ok"] is True
        assert any("主人网页端说过的话" in str(m.get("text") or m.get("content") or "") for m in (res_web.get("messages") or []))
        res_dm = await rt.tools.execute("chat_history_read", {"stream_id": "qq:private:20002"}, group_ctx)
        assert res_dm["ok"] is True
        assert any("周五晚上开黑" in str(m.get("text") or m.get("content") or "") for m in (res_dm.get("messages") or []))

        # 2) 公开评论区（public_thread）即使在统一池下也必须硬隔离（工具注册层 + handler 内层双闸）
        pub_ctx = ToolContext(stream_id="bilibili:comment:bv1", platform="bilibili", chat_type="public_thread", sender_uid="30001", person_id="p_pub", is_owner=False, trust_tier="public_square")
        res_pub = await rt.tools.execute("chat_history_read", {"stream_id": "web:main"}, pub_ctx)
        assert res_pub["ok"] is False
        hist_spec = next(s for s in rt.tools.list_specs() if s.name == "chat_history_read")
        res_pub_direct = await hist_spec.handler({"stream_id": "web:main"}, pub_ctx)
        assert res_pub_direct["ok"] is False and "隐私隔离" in res_pub_direct["error"]

        # 3) 显式关闭 unified_memory_pool 时，非主人群聊仍不可读 web/private 窗口
        rt.config.app.memory.unified_memory_pool = False
        res_closed = await rt.tools.execute("chat_history_read", {"stream_id": "web:main"}, group_ctx)
        assert res_closed["ok"] is False and "隐私隔离" in res_closed["error"]

        # 4) 显式开启 strict_group_privacy 时，跨窗全面拦截
        rt.config.app.memory.unified_memory_pool = True
        rt.config.app.memory.strict_group_privacy = True
        res_strict = await rt.tools.execute("chat_history_read", {"stream_id": "qq:private:20002"}, group_ctx)
        assert res_strict["ok"] is False and "隐私隔离" in res_strict["error"]
    finally:
        await rt.stop()


async def test_non_owner_private_strict_does_not_receive_other_window_directory(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.memory.strict_group_privacy = True
        sid = "qq:private:22222"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="private", chat_name="当前私聊")
        await rt.streams.ensure_stream("qq:private:33333", platform="qq", chat_type="private", chat_name="别人的秘密私聊")
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="主人网页")
        stream = await rt.streams.get_stream(sid)
        result = await rt.heartflow._gather_turn_recall(
            sid, stream=stream, trace_id="tr_private_dir", trigger_type="private_dm", direct_sender_uid="22222",
            direct_person_id="p_guest", direct_is_owner=False, focus_msg_id="", sensor_summary="",
        )
        _diaries, _recent, other_streams, _ctx, _bundle, _query = result
        assert other_streams == []
    finally:
        await rt.stop()


async def test_person_note_update_invalidates_stale_hot_window(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        sid = "qq:group:1"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="档案群")
        p = await rt.persons.upsert_seen("qq", "20001", "阿明")
        sys_msg = {"role": "system", "content": "sys"}
        hash_ = hash_system_prompt("sys")
        assert rt.heartflow.hot_sessions.commit_turn(
            sid, chat_type="group", system_msg=sys_msg, system_hash=hash_,
            user_msg={"role": "user", "content": f"【认得的人】{p.display_name}(id={p.person_id}): 旧速记"},
            turn_exchange=[{"role": "assistant", "content": "旧档案回复"}],
            last_msg_id="m_old_profile", seen_msg_ids=["m_old_profile"],
        )
        assert rt.heartflow.hot_sessions.get(sid) is not None
        ctx = ToolContext(stream_id=sid, platform="qq", chat_type="group", sender_uid="20001", person_id=p.person_id, is_owner=False, trust_tier="group_social")
        res = await rt.tools.execute("person_note_update", {"person_id": p.person_id, "short_gist": "更新后的新速记"}, ctx)
        assert res["ok"] is True
        assert rt.heartflow.hot_sessions.get(sid) is None
    finally:
        await rt.stop()


async def test_private_consolidation_cannot_write_cross_context_short_gist(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    rt.config.app.memory.strict_group_privacy = True
    await rt.start()
    try:
        person = await rt.persons.upsert_seen("qq", "20001", "阿明")
        msgs = [{"person_id": person.person_id, "sender_name": "阿明", "is_self": 0,
                 "content_text": "我最近体检发现胆固醇偏高，正在秘密跳槽", "created_at": 1}]
        parsed = {"person_updates": [{"person_id": person.person_id, "short_gist": "私聊提过胆固醇偏高、正在秘密跳槽"}]}
        await rt.consolidator._apply_side_effects(
            parsed, sid="qq:private:20001", chat_type="private", msgs=msgs,
            bot_pids=set(), bot_names=set(), name_to_pid={}, recent_eps=[], write_hot_episode=False,
        )
        refreshed = await rt.persons.get(person.person_id)
        assert refreshed is not None and refreshed.short_gist == ""

        # Relaxed mode allows private/web consolidation to maintain short_gist normally.
        rt.config.app.memory.strict_group_privacy = False
        await rt.consolidator._apply_side_effects(
            {"person_updates": [{"person_id": person.person_id, "short_gist": "平时爱聊摄影和咖啡的老朋友"}]},
            sid="qq:private:20001", chat_type="private", msgs=msgs,
            bot_pids=set(), bot_names=set(), name_to_pid={}, recent_eps=[], write_hot_episode=False,
        )
        refreshed_lax = await rt.persons.get(person.person_id)
        assert refreshed_lax is not None and "摄影和咖啡" in refreshed_lax.short_gist
    finally:
        await rt.stop()


async def test_private_identity_fact_revision_does_not_escalate_to_global(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        person = await rt.persons.upsert_seen("qq", "20001", "阿明")
        private_vis = f"private:{person.person_id}"
        fid = await rt.persons.upsert_fact(
            person_id=person.person_id, category="identity", slot_key="occupation",
            content="私聊里说自己在做保密项目", visibility=private_vis, source_stream="qq:private:20001",
            confidence=0.9, require_corroboration=False,
        )
        assert fid
        result = await rt.persons.revise_v2_fact(
            person.person_id, action="replace", fact_tag="身份", old_match="保密项目",
            new_text="私聊里说自己在做更保密的新项目", visibility=private_vis, source_stream="qq:private:20001",
        )
        assert result["ok"] is True
        assert result["updated_scopes"] == [private_vis]
        rows = await rt.db.fetchall(
            "SELECT visibility, content, status FROM person_facts WHERE person_id = ? AND slot_key = 'occupation'",
            (person.person_id,),
        )
        active = [row for row in rows if row["status"] in ("confirmed", "tentative")]
        assert active and all(row["visibility"] == private_vis for row in active)
        assert all("更保密的新项目" in row["content"] for row in active)

        # Non-private (group/public) identity revision keeps global synchronization matching upsert_fact.
        pub_fid = await rt.persons.upsert_fact(
            person_id=person.person_id, category="identity", slot_key="major",
            content="群里说自己是计算机系大学生", visibility="stream:qq:group:1", source_stream="qq:group:1",
            confidence=0.9, require_corroboration=False,
        )
        assert pub_fid
        pub_res = await rt.persons.revise_v2_fact(
            person.person_id, action="replace", fact_tag="身份", old_match="计算机系",
            new_text="群里说自己转去读设计系了", visibility="stream:qq:group:1", source_stream="qq:group:1",
        )
        assert pub_res["ok"] is True and pub_res["updated_scopes"] == ["global"]

        # Empty-target replace on a group identity fact also returns canonical ['global'] matching DB.
        new_pub = await rt.persons.revise_v2_fact(
            person.person_id, action="replace", fact_tag="身份", old_match="不存在的旧词",
            new_text="群里新提到自己是摄影社成员", visibility="stream:qq:group:1", source_stream="qq:group:1",
        )
        assert new_pub["ok"] is True and new_pub["updated_scopes"] == ["global"]
        db_row = await rt.db.fetchone(
            "SELECT visibility FROM person_facts WHERE fact_id = ?", (new_pub["fact_id"],)
        )
        assert db_row == {"visibility": "global"}
    finally:
        await rt.stop()


async def test_outbox_discard_is_rejected_while_approval_is_sending(tmp_path: Path):
    from app.schemas import DeliveryReceipt

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        started = asyncio.Event()
        release = asyncio.Event()

        class PausedAdapter:
            platform_id = "pausedtest"

            async def send_message(self, *args, **kwargs):
                started.set()
                await release.wait()
                return DeliveryReceipt(ok=True, message_id="external_1")

        rt.channels.register(PausedAdapter())
        draft = await rt.channels.enqueue_review_draft(
            platform="pausedtest", stream_id="paused:stream", chat_type="private", draft_text="正在发送的草稿",
        )
        assert draft is not None
        approval = asyncio.create_task(rt.channels.approve_draft(draft.draft_id))
        await asyncio.wait_for(started.wait(), timeout=3)
        discarded = await rt.channels.discard_draft(draft.draft_id)
        assert discarded["ok"] is False and "正在发送" in discarded["error"]
        release.set()
        result = await asyncio.wait_for(approval, timeout=3)
        assert result["ok"] is True and result["draft"]["status"] == "sent"
        final = await rt.channels.outbox.get(draft.draft_id)
        assert final is not None and final.status == "sent"
    finally:
        await rt.stop()


def _bili_at_item(source_id: int, at_time: int) -> dict:
    return {
        "id": source_id,
        "at_time": at_time,
        "user": {"mid": 300001, "nickname": "网友甲"},
        "item": {
            "business_id": 1, "subject_id": 778899, "source_id": source_id,
            "root_id": 50000, "target_id": 50000,
            "source_content": "@测试 这条评论怎么说", "title": "边界测试视频",
            "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
        },
    }


def _bili_adapter(tmp_path: Path, *, on_event=None) -> BilibiliChannelAdapter:
    cfg = ConfigManager(tmp_path)
    cfg.app.channels.bilibili.comments_enabled = True
    cfg.app.channels.bilibili.dm_enabled = True
    cfg.app.channels.bilibili.allowed_dm_uids = ["300003"]
    cfg.app.channels.bilibili.owner_uid = "200002"
    cfg.app.channels.bilibili.max_turns_per_thread = 5
    auth = SimpleNamespace(get_cookies_dict=lambda: {"SESSDATA": "fake", "bili_jct": "fake", "DedeUserID": "999001"})
    return BilibiliChannelAdapter(cfg, auth, db=None, on_event=on_event)


async def test_bilibili_same_second_comment_not_skipped_by_cursor(tmp_path: Path):
    seen_ids: list[str] = []

    async def on_event(ev: UnifiedMessageEvent) -> None:
        seen_ids.append(ev.msg_id)

    adapter = _bili_adapter(tmp_path, on_event=on_event)
    adapter._cursor_at_ts = 1000
    current = [_bili_at_item(50001, 1005)]

    def handler(request: httpx.Request) -> httpx.Response:
        if "/x/msgfeed/at" in str(request.url):
            return httpx.Response(200, json={"code": 0, "data": {"items": list(current)}})
        return httpx.Response(404, json={"code": -404})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await adapter._poll_comment_feed(client, kind="at", my_uid="999001")
        assert first == ["bili_at_50001"]
        current[:] = [_bili_at_item(50002, 1005)]  # same second, different source_id
        second = await adapter._poll_comment_feed(client, kind="at", my_uid="999001")
        assert second == ["bili_at_50002"]
        third = await adapter._poll_comment_feed(client, kind="at", my_uid="999001")
        assert third == []
    assert seen_ids == ["bili_at_50001", "bili_at_50002"]
    assert adapter._cursor_at_ts == 1005


async def test_bilibili_same_second_dm_not_skipped_by_cursor(tmp_path: Path):
    seen_ids: list[str] = []

    async def on_event(ev: UnifiedMessageEvent) -> None:
        seen_ids.append(ev.msg_id)

    adapter = _bili_adapter(tmp_path, on_event=on_event)
    adapter._cursor_dm_ts = 1000
    state = {"msg_key": "dm_a", "text": "同秒第一条"}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "get_sessions" in url:
            return httpx.Response(200, json={"code": 0, "data": {"session_list": [{
                "talker_id": 300003, "session_ts": 1005, "last_msg": {"timestamp": 1005},
                "account_info": {"name": "白名单好友"},
            }]}})
        if "fetch_session_msgs" in url:
            return httpx.Response(200, json={"code": 0, "data": {"messages": [{
                "sender_uid": 300003, "msg_type": 1, "msg_key": state["msg_key"], "timestamp": 1005,
                "content": json.dumps({"content": state["text"]}, ensure_ascii=False),
            }]}})
        return httpx.Response(404, json={"code": -404})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await adapter._poll_dms(client, my_uid="999001")
        assert first == ["bili_dm_dm_a"]
        state.update(msg_key="dm_b", text="同秒第二条")
        second = await adapter._poll_dms(client, my_uid="999001")
        assert second == ["bili_dm_dm_b"]
    assert seen_ids == ["bili_dm_dm_a", "bili_dm_dm_b"]
    assert adapter._cursor_dm_ts == 1005


async def test_bilibili_event_callback_failure_is_retried_before_marking_seen(tmp_path: Path):
    attempts: list[str] = []

    async def flaky(ev: UnifiedMessageEvent) -> None:
        attempts.append(ev.msg_id)
        if len(attempts) == 1:
            raise RuntimeError("transient central handler failure")

    adapter = _bili_adapter(tmp_path, on_event=flaky)
    adapter._cursor_at_ts = 1000
    current = [_bili_at_item(50001, 1005)]

    def handler(request: httpx.Request) -> httpx.Response:
        if "/x/msgfeed/at" in str(request.url):
            return httpx.Response(200, json={"code": 0, "data": {"items": list(current)}})
        return httpx.Response(404, json={"code": -404})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RuntimeError, match="transient"):
            await adapter._poll_comment_feed(client, kind="at", my_uid="999001")
        assert adapter._seen_set == set() and adapter._cursor_at_ts == 1000
        retried = await adapter._poll_comment_feed(client, kind="at", my_uid="999001")
        assert retried == ["bili_at_50001"]
    assert attempts == ["bili_at_50001", "bili_at_50001"]
    assert adapter._seen_set == {"at:50001"} and adapter._cursor_at_ts == 1005


def test_image_cache_tracks_each_message_reference_across_streams_and_reload(tmp_path: Path):
    cache = ImageCache(tmp_path / "images")
    raw = _png()
    rec = cache.save(raw, "image/png", stream_id="qq:group:1", msg_id="ob_m1")
    assert rec is not None
    same = cache.save(raw, "image/png", stream_id="qq:group:2", msg_id="m2")
    assert same is rec
    iid = rec.image_id
    assert rec.message_refs == {"ob_m1": "qq:group:1", "m2": "qq:group:2"}
    assert cache.find_by_msg_id("m1")[0].image_id == iid
    assert rec.visible_in_stream("qq:group:1") and rec.visible_in_stream("qq:group:2")
    assert cache.delete_by_msg_id("m1") == 0
    assert cache.get(iid) is not None
    assert cache.find_by_msg_id("m1") == [] and cache.find_by_msg_id("m2")[0].image_id == iid
    assert rec.message_refs == {"m2": "qq:group:2"}
    assert not rec.visible_in_stream("qq:group:1") and rec.visible_in_stream("qq:group:2")
    reloaded = ImageCache(tmp_path / "images")
    restored = reloaded.get_meta(iid)
    assert restored is not None and restored.message_refs == {"m2": "qq:group:2"}
    assert not restored.visible_in_stream("qq:group:1") and restored.visible_in_stream("qq:group:2")
    assert reloaded.find_by_msg_id("ob_m2")[0].image_id == iid
    filename = restored.filename
    assert reloaded.delete_by_msg_id("m2") == 1
    assert reloaded.get_meta(iid) is None
    assert not (reloaded.root / filename).exists()


async def _commit_big_tool_turn(mgr: HotSessionManager, number: int, now: int) -> None:
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    big_tool = "<<UNTRUSTED_TOOL_DATA name=web_search>>\n" + ("显卡价格行情参考数据" * 350) + "\n<<END_UNTRUSTED_TOOL_DATA>>"
    assert mgr.commit_turn(
        "qq:group:parity", chat_type="group", system_msg=sys_msg if number == 1 else None,
        system_hash=sys_hash, user_msg={"role": "user", "content": f"第 {number} 轮"},
        turn_exchange=[
            {"role": "assistant", "content": "", "tool_calls": [{"id": f"tc_{number}", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"tc_{number}", "content": big_tool},
            {"role": "assistant", "content": f"第{number}轮结束"},
        ],
        last_msg_id=f"m_{number}", seen_msg_ids=[f"m_{number}"], now_ms=now + number * 1000,
    )


def test_will_continue_hot_matches_prepare_after_micro_compaction_without_mutating():
    cfg = SimpleNamespace(
        app=SimpleNamespace(heartflow=SimpleNamespace(
            hot_session_max_tokens=6000, hot_session_max_turns=0, hot_session_tool_commit_max_chars=0,
        ))
    )
    mgr = HotSessionManager(cfg)
    now = 1_700_000_000_000
    for number in range(1, 4):
        asyncio.run(_commit_big_tool_turn(mgr, number, now))
    sess = mgr.get("qq:group:parity")
    assert sess is not None and sess.approx_tokens() >= 6000
    snapshot = json.dumps(sess.messages, ensure_ascii=False, sort_keys=True)
    stats_before = dict(mgr._stats)
    ok = mgr.will_continue_hot(
        "qq:group:parity", chat_type="group", system_hash=hash_system_prompt("sys"),
        recent_msg_ids=["m_1", "m_2", "m_3"], now_ms=now + 10_000,
    )
    assert ok is True
    assert json.dumps(sess.messages, ensure_ascii=False, sort_keys=True) == snapshot
    assert mgr._stats == stats_before
    prepared, handover = mgr.prepare_turn(
        "qq:group:parity", chat_type="group", system_hash=hash_system_prompt("sys"),
        recent_msg_ids=["m_1", "m_2", "m_3"], now_ms=now + 10_000,
    )
    assert prepared is sess and handover == ""
    assert sess.micro_compactions >= 1 and sess.approx_tokens() < 6000


async def test_same_stream_concurrent_turns_stay_serialized_through_delivery(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path / "rt_concurrent")
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.split_delay_min_ms = 0
        rt.config.app.guard.split_delay_max_ms = 0
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="并发测试")
        sent: list[str] = []
        first_send_started = asyncio.Event()
        release_first = asyncio.Event()

        async def send(stream_id: str, text: str, reply_to: str = "", mention_uid: str = ""):
            sent.append(text)
            if len(sent) == 1:
                first_send_started.set()
                await release_first.wait()
            return SimpleNamespace(ok=True, message_id=f"ob_concurrent_{len(sent)}", error="")

        rt.heartflow.send_handlers["web"] = send

        class Router:
            def __init__(self) -> None:
                self.payloads: list[list[dict]] = []

            def is_ready(self, role: str) -> bool:
                return role == "planner"

            async def complete(self, role: str, messages: list[dict], **kwargs):
                self.payloads.append([dict(m) for m in messages])
                return LLMResponse(content=f"reply-{len(self.payloads)}")

        router = Router()
        rt.heartflow.planner.router = router
        now = int(time.time() * 1000)
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="concurrent_m1", stream_id="web:main", platform="web", chat_type="web", chat_name="并发测试",
            sender_uid="owner", sender_name="主人", person_id="p_owner", is_self=False, content_text="第一条", created_at=now,
        ))
        first = asyncio.create_task(rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="concurrent_m1"))
        await asyncio.wait_for(first_send_started.wait(), timeout=3)
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="concurrent_m2", stream_id="web:main", platform="web", chat_type="web", chat_name="并发测试",
            sender_uid="owner", sender_name="主人", person_id="p_owner", is_self=False, content_text="第二条", created_at=now + 100,
        ))
        second = asyncio.create_task(rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="concurrent_m2"))
        await asyncio.sleep(0.05)
        assert len(router.payloads) == 1, "second turn planned from the uncommitted hot-session snapshot"
        release_first.set()
        r1, r2 = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        assert r1["decision"] == r2["decision"] == "spoke"
        assert sent == ["reply-1", "reply-2"] and len(router.payloads) == 2
        assert any(m.get("role") == "assistant" and m.get("content") == "reply-1" for m in router.payloads[1])
        sess = rt.heartflow.hot_sessions.get("web:main")
        assert sess is not None and sess.turn_count == 2
    finally:
        await rt.stop()


async def test_text_only_planner_does_not_claim_unseen_image_is_attached(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path / "rt_text_only")
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.split_delay_min_ms = 0
        rt.config.app.guard.split_delay_max_ms = 0
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="纯文本主脑")
        rec = rt.image_cache.save(_png(), "image/png", stream_id="web:main", summary="一张蓝色方块图")
        assert rec is not None
        iid = rec.image_id
        sent: list[str] = []

        async def send(stream_id: str, text: str, reply_to: str = "", mention_uid: str = ""):
            sent.append(text)
            return SimpleNamespace(ok=True, message_id=f"ob_to_{len(sent)}", error="")

        rt.heartflow.send_handlers["web"] = send

        class TextOnlyRouter:
            def __init__(self) -> None:
                self.roles: list[str] = []
                self.planner_payloads: list[list[dict]] = []

            def is_ready(self, role: str) -> bool:
                return role in ("planner", "vision")

            def resolve_provider(self, role: str):
                return SimpleNamespace(effective_supports_vision=(lambda: role == "vision"))

            def supports_multimodal_tool_output(self, role: str) -> bool:
                return role == "vision"

            async def complete(self, role: str, messages: list[dict], **kwargs):
                self.roles.append(role)
                if role == "vision":
                    return LLMResponse(content="图里是一张蓝色方块，写着测试文字。")
                self.planner_payloads.append([dict(m) for m in messages])
                if len(self.planner_payloads) == 1:
                    return LLMResponse(content="", tool_calls=[LLMToolCall(
                        id="tc_textonly_img", name="vision_read", arguments={"image_id": iid},
                        raw_arguments=json.dumps({"image_id": iid}),
                    )])
                return LLMResponse(content="图里是蓝色方块。")

        router = TextOnlyRouter()
        rt.heartflow.planner.router = router
        rt.vision_reader.router = router
        now = int(time.time() * 1000)
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id="textonly_img_msg", stream_id="web:main", platform="web", chat_type="web", chat_name="纯文本主脑",
            sender_uid="owner", sender_name="主人", person_id="p_owner", is_self=False,
            content_text=f"看看这张图 [图片#{iid}] 里面是什么", created_at=now,
        ))
        res = await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="textonly_img_msg")
        assert res["decision"] == "spoke" and sent == ["图里是蓝色方块。"]
        assert router.roles == ["planner", "vision", "planner"]
        first_payload = router.planner_payloads[0]
        assert not any(
            isinstance(p, dict) and p.get("type") == "image_url"
            for m in first_payload if isinstance(m.get("content"), list) for p in m["content"]
        )
        assert "本轮直传原图" not in json.dumps(first_payload, ensure_ascii=False)
        tool_messages = [m for m in router.planner_payloads[1] if m.get("role") == "tool"]
        assert len(tool_messages) == 1
        tool_content = str(tool_messages[0].get("content") or "")
        assert "already_attached" not in tool_content and '"mode": "vlm"' in tool_content
        sess = rt.heartflow.hot_sessions.get("web:main")
        assert sess is not None and sess.retained_image_count == 0
    finally:
        await rt.stop()