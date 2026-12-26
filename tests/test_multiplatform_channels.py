from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.channels import BilibiliChannelAdapter, ChannelManager
from app.config import BrandingConfig, ConfigManager
from app.memory.scopes import (
    is_owner_surface,
    resolve_trust_tier,
    scope_is_group,
    scope_is_private,
    scope_is_public_thread,
    visibility_clause,
)
from app.plugins.registry import ToolContext
from app.runtime import SolivagaRuntime, SoulFlowRuntime
from app.schemas import PlannerDecision, SpeechPlan, UnifiedMessageEvent
from app.server.api import create_app


# =====================================================================
# 1. 四档信任域 & SQL 硬隔离
# =====================================================================
def test_trust_tier_and_sql_visibility_hard_lock() -> None:
    assert resolve_trust_tier(platform="web", chat_type="web", is_owner=True, stream_id="web:main") == "owner_private"
    assert resolve_trust_tier(platform="qq", chat_type="private", is_owner=True, stream_id="qq:private:1001") == "owner_private"
    assert resolve_trust_tier(platform="bilibili", chat_type="private", is_owner=True, stream_id="bilibili:private:2002") == "owner_private"
    assert resolve_trust_tier(platform="bilibili", chat_type="private", is_owner=False, stream_id="bilibili:private:3003") == "trusted_dm"
    assert resolve_trust_tier(platform="qq", chat_type="group", is_owner=True, stream_id="qq:group:8888") == "group_social"
    # 主人在公开评论区发言也绝不是 owner_private！
    assert resolve_trust_tier(platform="bilibili", chat_type="public_thread", is_owner=True, stream_id="bilibili:comment:1:999:11") == "public_square"
    assert not is_owner_surface(platform="bilibili", chat_type="public_thread", is_owner=True, stream_id="bilibili:comment:1:999:11")
    assert scope_is_private("bilibili:private:12345")
    assert scope_is_group("wecom:group:abc")
    assert scope_is_public_thread("bilibili:comment:1:999:11")

    # 公开广场即使 is_owner=True 也必须硬锁死仅 global
    sql_pub, params_pub = visibility_clause(
        chat_type="public_thread",
        stream_id="bilibili:comment:1:999:11",
        peer_pid="p_owner",
        is_owner=True,
        strict_group=False,
    )
    assert sql_pub == "(visibility = 'global')"
    assert params_pub == []

    # 非主人私聊宽松模式使用平台无关的 stream:%:group:% 而不是写死 qq
    sql_dm, params_dm = visibility_clause(
        chat_type="private",
        stream_id="bilibili:private:3003",
        peer_pid="p_friend",
        is_owner=False,
        strict_group=False,
    )
    assert "stream:%:group:%" in sql_dm
    assert "private:p_friend" in params_dm
    assert "owner_only" not in sql_dm


# =====================================================================
# 2. 双轨记忆（轨 A 熟人不失忆，轨 B 隐私不外泄，跨平台私聊贯通）
# =====================================================================
@pytest.mark.asyncio
async def test_dual_track_memory_public_square_and_cross_platform_dm(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        # 1) 建一个熟人 QQ 档案，并关联 TA 的 B 站 UID
        friend = await rt.persons.upsert_seen("qq", "777001", "阿晴", is_owner=False)
        await rt.persons.update_impression(friend.person_id, relationship="close_friend", short_gist="老损友，爱吐槽")
        link_res = await rt.persons.link_identity(friend.person_id, "bilibili", "555001", nickname="B站阿晴")
        assert link_res["ok"] is True

        # 2) 写入一条私聊秘密、一条群聊事件、一条公开自主知识
        await rt.persons.upsert_fact(
            person_id=friend.person_id,
            category="preference",
            slot_key="secret_hobby",
            content="私聊说过偷偷准备辞职去大理开店",
            visibility=f"private:{friend.person_id}",
            source_stream="qq:private:777001",
            confidence=0.95,
            require_corroboration=False,
        )
        await rt.indexer.write_memory(
            summary="阿晴在QQ私聊里透露下个月准备辞职去大理开民宿",
            entities=["阿晴", "大理"],
            keywords_aliases="辞职 大理 民宿",
            category="episode",
            source_scope="private",
            visibility=f"private:{friend.person_id}",
            stream_id="qq:private:777001",
            participants=[friend.person_id],
            importance=0.9,
        )
        await rt.indexer.write_memory(
            summary="群里大家聊到大理旅游和民宿避坑",
            entities=["大理", "民宿"],
            keywords_aliases="大理 民宿",
            category="episode",
            source_scope="chat",
            visibility="global",
            stream_id="qq:group:999001",
            participants=[friend.person_id],
            importance=0.8,
        )
        await rt.indexer.write_memory(
            summary="自主查资料发现大理洱海冬季海鸥最多在十一月到二月",
            entities=["大理", "洱海", "海鸥"],
            keywords_aliases="大理 洱海 海鸥",
            category="knowledge",
            source_scope="autonomy",
            visibility="global",
            stream_id="autonomy:self",
            importance=0.8,
        )

        # 3) 场景 A：阿晴在 B 站公开评论区 @ Solivaga
        ev_friend = UnifiedMessageEvent(
            msg_id="bili_at_1001",
            stream_id="bilibili:comment:1:88801:1001",
            platform="bilibili",
            chat_type="public_thread",
            chat_name="B站评论·大理攻略",
            sender_uid="555001",
            sender_name="B站阿晴",
            is_at_bot=True,
            content_text="大理这视频拍得挺好玩",
            created_at=int(time.time() * 1000),
        )
        # 先把 stream 停用避免真正触发后台 LLM，只测试入站身份解析与召回
        await rt.streams.ensure_stream(ev_friend.stream_id, platform="bilibili", chat_type="public_thread", chat_name="B站评论")
        await rt.streams.set_enabled(ev_friend.stream_id, False)
        await rt.heartflow.on_incoming_event(ev_friend)
        # 轨 A 生效：认出就是阿晴，没重复建档！
        assert ev_friend.person_id == friend.person_id

        # 场景 B：完全陌生的路人在 B 站评论，绝不污染 person_store
        before_persons = len(await rt.persons.list_all(limit=50))
        ev_stranger = UnifiedMessageEvent(
            msg_id="bili_at_1002",
            stream_id="bilibili:comment:1:88801:1002",
            platform="bilibili",
            chat_type="public_thread",
            chat_name="B站评论·大理攻略",
            sender_uid="999888",
            sender_name="路人甲",
            is_at_bot=True,
            content_text="路过围观",
            created_at=int(time.time() * 1000),
        )
        await rt.streams.ensure_stream(ev_stranger.stream_id, platform="bilibili", chat_type="public_thread", chat_name="B站评论")
        await rt.streams.set_enabled(ev_stranger.stream_id, False)
        await rt.heartflow.on_incoming_event(ev_stranger)
        assert ev_stranger.person_id.startswith("guest:bilibili:")
        assert len(await rt.persons.list_all(limit=50)) == before_persons

        # 公开广场召回检查：保轨 A (阿晴关系底色)，零私聊秘密、零群聊事件！
        pub_bundle = await rt.recall.gather(
            chat_type="public_thread",
            participant_ids=[friend.person_id],
            query_text="大理 辞职 民宿 海鸥",
            is_owner_context=True,  # 即使传 True 也不得穿透 public_square
            stream_id=ev_friend.stream_id,
            peer_pid=friend.person_id,
        )
        assert any(p.person_id == friend.person_id and p.relationship == "close_friend" for p in pub_bundle.persons)
        assert pub_bundle.person_facts == {}
        assert pub_bundle.self_notes == []
        mem_summaries = [m.summary for m in pub_bundle.memories]
        assert not any("辞职" in s for s in mem_summaries)
        assert not any("群里大家聊到" in s for s in mem_summaries)

        # 4) 场景 C：同一个阿晴在 B 站私信找 Solivaga —— 跨平台 1对1 私聊记忆无缝贯通！
        dm_bundle = await rt.recall.gather(
            chat_type="private",
            participant_ids=[friend.person_id],
            query_text="大理 辞职 民宿",
            is_owner_context=False,
            stream_id="bilibili:private:555001",
            peer_pid=friend.person_id,
        )
        assert any("辞职" in m.summary for m in dm_bundle.memories)
        assert any("大理开店" in f for f in dm_bundle.person_facts.get(friend.person_id, []))
    finally:
        await rt.stop()


# =====================================================================
# 3. 工具权限 fail-closed（公开评论区零写工具 / 零敏感工具）
# =====================================================================
@pytest.mark.asyncio
async def test_tool_registry_public_square_fail_closed(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        pub_ctx = ToolContext(
            stream_id="bilibili:comment:1:12345:678",
            platform="bilibili",
            chat_type="public_thread",
            sender_uid="555001",
            person_id="p_owner",
            is_owner=True,  # 哪怕发评论的是主人，公开评论区也严禁暴露敏感/写工具
        )
        pub_names = {s.name for s in rt.tools.available_for(pub_ctx)}
        # 只读核查工具放行
        assert "web_search" in pub_names
        assert "bili_open" in pub_names
        assert "search_meme_wiki" in pub_names
        # 记忆读写 / 自我编辑 / QQ 工具全部拦截
        for forbidden in ("remember", "memory_search", "self_model_edit", "qq_fetch_history", "save_intention"):
            assert forbidden not in pub_names
    finally:
        await rt.stop()


# =====================================================================
# 4. 跨平台人物合并（merge_persons）
# =====================================================================
@pytest.mark.asyncio
async def test_person_merge_unifies_identities_and_private_memories(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        p_qq = await rt.persons.upsert_seen("qq", "111222", "老周")
        p_bili = await rt.persons.upsert_seen("bilibili", "333444", "周老板B站")
        await rt.persons.update_impression(p_bili.person_id, relationship="friend", short_gist="爱看科技区")
        await rt.persons.upsert_fact(
            person_id=p_bili.person_id,
            category="preference",
            slot_key="food_fav:拉面",
            content="最爱吃豚骨拉面",
            visibility=f"private:{p_bili.person_id}",
            source_stream="bilibili:private:333444",
            confidence=0.9,
            require_corroboration=False,
        )
        await rt.indexer.write_memory(
            summary="周老板在B站私信推荐了一家拉面店",
            entities=["拉面"],
            category="episode",
            source_scope="private",
            visibility=f"private:{p_bili.person_id}",
            stream_id="bilibili:private:333444",
            participants=[p_bili.person_id],
        )

        res = await rt.persons.merge_persons(p_qq.person_id, p_bili.person_id)
        assert res["ok"] is True
        assert await rt.persons.get(p_bili.person_id) is None
        resolved = await rt.persons.resolve_existing("bilibili", "333444")
        assert resolved is not None and resolved.person_id == p_qq.person_id
        assert resolved.relationship == "friend"

        # 合并后，原 B 站私信记忆的 private:<pid> 自动归到合并后的 person_id
        dm_bundle = await rt.recall.gather(
            chat_type="private",
            participant_ids=[p_qq.person_id],
            query_text="拉面",
            stream_id="qq:private:111222",
            peer_pid=p_qq.person_id,
        )
        assert any("拉面" in m.summary for m in dm_bundle.memories)
        assert any("豚骨拉面" in f for f in dm_bundle.person_facts.get(p_qq.person_id, []))
    finally:
        await rt.stop()


# =====================================================================
# 5. B 站通道完整 Mock 闭环：轮询去重 + 审阅箱拦截 + 批准发帖 + 单楼熔断 + 限流 + 私信白名单
# =====================================================================
@pytest.mark.asyncio
async def test_bilibili_channel_poll_review_approve_breaker_and_dm(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        # 注入伪登录态（含 SESSDATA + bili_jct + DedeUserID）
        rt.bili_auth._account = {
            "sessdata": "fake_sess",
            "bili_jct": "fake_csrf",
            "dede_user_id": "100001",
            "uname": "SolivagaTest",
        }
        cfg = rt.config.app.model_copy(deep=True)
        cfg.channels.bilibili.enabled = True
        cfg.channels.bilibili.comments_enabled = True
        cfg.channels.bilibili.dm_enabled = True
        cfg.channels.bilibili.review_before_send = True
        cfg.channels.bilibili.max_turns_per_thread = 2
        cfg.channels.bilibili.max_replies_per_hour = 2
        cfg.channels.bilibili.reply_delay_min_sec = 0
        cfg.channels.bilibili.reply_delay_max_sec = 0
        cfg.channels.bilibili.owner_uid = "200002"
        cfg.channels.bilibili.allowed_dm_uids = ["200003"]
        rt.config.save_app(cfg)

        sent_calls: list[tuple[str, dict[str, Any]]] = []
        now_s = int(time.time()) + 100

        def _mock_handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if "/x/msgfeed/at" in u:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "id": 9001,
                                    "at_time": now_s,
                                    "user": {"mid": 300001, "nickname": "热心网友"},
                                    "item": {
                                        "business_id": 1,
                                        "subject_id": 778899,
                                        "source_id": 50001,
                                        "root_id": 50000,
                                        "target_id": 50000,
                                        "source_content": "@Solivaga 这个原理讲得对不对？",
                                        "title": "三分钟看懂量子纠缠",
                                        "uri": "https://www.bilibili.com/video/BV1xx411c7mD",
                                        "root_reply_content": "原楼评论内容",
                                    },
                                }
                            ]
                        },
                    },
                )
            if "/x/msgfeed/reply" in u:
                return httpx.Response(200, json={"code": 0, "data": {"items": []}})
            if "/session_svr/get_sessions" in u:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "session_list": [
                                {
                                    "talker_id": 200003,
                                    "session_ts": now_s,
                                    "account_info": {"name": "白名单好友"},
                                    "last_msg": {"timestamp": now_s},
                                },
                                {
                                    "talker_id": 999999,  # 不在白名单：必须被拦截！
                                    "session_ts": now_s,
                                    "account_info": {"name": "陌生推销"},
                                    "last_msg": {"timestamp": now_s},
                                },
                            ]
                        },
                    },
                )
            if "/svr_sync/fetch_session_msgs" in u:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "messages": [
                                {
                                    "sender_uid": 200003,
                                    "msg_type": 1,
                                    "msg_key": "88001",
                                    "timestamp": now_s,
                                    "content": json.dumps({"content": "在吗，B站私信测试"}, ensure_ascii=False),
                                }
                            ]
                        },
                    },
                )
            if "/x/v2/reply/add" in u:
                body_str = request.content.decode("utf-8", errors="ignore")
                sent_calls.append(("reply_add", {"raw": body_str}))
                return httpx.Response(200, json={"code": 0, "data": {"rpid_str": "60001"}})
            if "/web_im/v1/web_im/send_msg" in u:
                body_str = request.content.decode("utf-8", errors="ignore")
                sent_calls.append(("dm_send", {"raw": body_str}))
                return httpx.Response(200, json={"code": 0, "data": {"msg_key": "99001"}})
            return httpx.Response(404, json={"code": -404})

        captured_events: list[UnifiedMessageEvent] = []

        async def _capture(ev: UnifiedMessageEvent) -> None:
            captured_events.append(ev)

        rt.bilibili_channel._http_client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_mock_handler)
        )
        rt.bilibili_channel.on_event = _capture

        # 第一次轮询：拿到 1 条评论 @ + 1 条白名单私信（陌生人 999999 被拦）
        p1 = await rt.bilibili_channel.poll_once()
        assert p1["ok"] is True
        assert p1["count"] == 2
        assert len(captured_events) == 2
        ev_c = next(e for e in captured_events if e.chat_type == "public_thread")
        ev_dm = next(e for e in captured_events if e.chat_type == "private")
        assert ev_c.stream_id == "bilibili:comment:1:778899:50000"
        assert ev_c.thread_context["title"] == "三分钟看懂量子纠缠"
        assert ev_dm.stream_id == "bilibili:private:200003"

        # 第二次轮询同样数据：游标 + seen_event_ids 去重，零重复入站！
        p2 = await rt.bilibili_channel.poll_once()
        assert p2["count"] == 0

        # 测试 HeartFlow _deliver_plans 命中 review_before_send -> 进审阅箱而非直接发帖！
        await rt.streams.ensure_stream(ev_c.stream_id, platform="bilibili", chat_type="public_thread", chat_name=ev_c.chat_name)
        st = await rt.streams.get_stream(ev_c.stream_id)
        delivered, err = await rt.heartflow._deliver_plans(
            stream_id=ev_c.stream_id,
            stream=st,
            plans=[SpeechPlan(bubbles=["这个说法有一半对，另一半是科普简化了。"])],
            recent=[],
            trace_id="tr_bili_test",
            trigger_type="comment_mention",
            sensor_summary="",
            recalled_refs=[],
            tool_calls=[],
            planner_raw="{}",
            direct_sender_uid=ev_c.sender_uid,
            outbound_meta=ev_c.raw_meta,
            thread_context=ev_c.thread_context,
        )
        assert err == "queued_for_review"
        assert len(sent_calls) == 0  # 严禁绕过审阅箱偷发！

        pending = await rt.channels.outbox.list_items(status="pending")
        assert len(pending) == 1
        draft_id = pending[0].draft_id

        # 主人编辑文案并点击批准发送 -> 真实调 /x/v2/reply/add
        app_res = await rt.channels.approve_draft(draft_id, edited_text="大体对，但纠缠不能超光速传信息哈。")
        assert app_res["ok"] is True
        assert len(sent_calls) == 1
        assert sent_calls[0][0] == "reply_add"
        assert "csrf=fake_csrf" in sent_calls[0][1]["raw"]

        # 单向经历回流检查：day_stream 里出现脱敏见闻
        ds_items = rt.day_stream.list_active(limit=5)
        assert any("三分钟看懂量子纠缠" in str(x.get("text") or "") for x in ds_items)

        # 私信外发测试（消耗第 2/2 次小时配额）
        dm_rcpt = await rt.bilibili_channel.send_message("bilibili:private:200003", "收到啦", meta={"skip_delay": True})
        assert dm_rcpt.ok is True
        assert sent_calls[-1][0] == "dm_send"

        # 第 3 次发送触碰小时硬上限 (max_replies_per_hour=2) -> 被限流拦截！
        blocked = await rt.bilibili_channel.send_message("bilibili:private:200003", "超限测试", meta={"skip_delay": True})
        assert blocked.ok is False
        assert "bilibili_hourly_cap" in blocked.error

        # Consolidation 必须跳过 public_thread 流（设为 5 秒前时间戳以便命中 min_idle_sec=0 扫描）
        ev_c_old = ev_c.model_copy(update={"created_at": int(time.time() * 1000) - 5000})
        await rt.streams.ingest_message(ev_c_old)
        await rt.consolidator.run_cycle(min_idle_sec=0)
        row = await rt.db.fetchone("SELECT consolidated FROM raw_messages WHERE msg_id = ?", (ev_c_old.msg_id,))
        assert int(row["consolidated"]) == 2
    finally:
        await rt.stop()


# =====================================================================
# 6. REST API 端到端集成 + Solivaga 默认品牌与环境变量兼容
# =====================================================================
@pytest.mark.asyncio
async def test_channels_api_outbox_person_linking_and_solivaga_branding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOLIVAGA_DATA_DIR", str(tmp_path))
    cm = ConfigManager()
    assert cm.root_dir == tmp_path.resolve()
    assert BrandingConfig().console_title == "Solivaga"

    rt = SolivagaRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            # 1) 多通道总览 API
            r_ch = await client.get("/api/channels")
            assert r_ch.status_code == 200
            ch_ids = {c["platform_id"] for c in r_ch.json()["channels"]}
            assert {"web", "qq", "bilibili"} <= ch_ids

            # 2) 更新 B 站通道配置并确认 UID 掩码不泄露原文
            r_cfg = await client.put(
                "/api/channels/bilibili/config",
                json={
                    "enabled": False,
                    "review_before_send": True,
                    "max_replies_per_hour": 5,
                    "owner_uid": "123456789",
                    "allowed_dm_uids": "987654321",
                },
            )
            assert r_cfg.status_code == 200
            bc_masked = r_cfg.json()["bilibili_config"]
            assert bc_masked["max_replies_per_hour"] == 5
            assert "123456789" not in str(bc_masked["owner_uid"])
            assert "987654321" not in str(bc_masked["allowed_dm_uids"])

            # 3) 外发审阅箱入队 + 列表 + 丢弃 API
            draft = await rt.channels.enqueue_review_draft(
                platform="bilibili",
                stream_id="bilibili:comment:1:111:222",
                chat_type="public_thread",
                draft_text="草稿测试文案",
                target_meta={"title": "测试视频"},
            )
            assert draft is not None
            r_ob = await client.get("/api/channels/outbox?status=pending")
            assert r_ob.status_code == 200
            assert r_ob.json()["pending_count"] >= 1

            r_dis = await client.post(f"/api/channels/outbox/{draft.draft_id}/discard")
            assert r_dis.status_code == 200
            assert r_dis.json()["draft"]["status"] == "discarded"

            # 4) 人物跨平台绑定与合并 API
            p1 = await rt.persons.upsert_seen("qq", "800001", "小明")
            p2 = await rt.persons.upsert_seen("bilibili", "800002", "B站小明")
            r_link = await client.post(
                f"/api/persons/{p1.person_id}/identities/link",
                json={"platform": "weixin", "platform_uid": "wx_800003", "nickname": "微信小明"},
            )
            assert r_link.status_code == 200
            r_merge = await client.post(
                "/api/persons/merge",
                json={"target_person_id": p1.person_id, "source_person_id": p2.person_id},
            )
            assert r_merge.status_code == 200
            plats = {i["platform"] for i in r_merge.json()["identities"]}
            assert {"qq", "bilibili", "weixin"} <= plats
    finally:
        await rt.stop()
