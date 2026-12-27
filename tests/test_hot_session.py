from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from app.brain.hot_session import (
    HotSessionManager,
    hash_system_prompt,
    sanitize_message_for_hot_history,
)
from app.brain.planner import CognitivePlanner
from app.llm.gateway import LLMResponse, LLMToolCall
from app.plugins.registry import ToolContext, ToolRegistry
from app.runtime import SoulFlowRuntime
from app.schemas import DeliveryReceipt, UnifiedMessageEvent
from app.server.api import create_app


def _hot_image_user(image_id: str, *, text: str = "", url: str = "", detail: str | None = None) -> dict[str, Any]:
    image: dict[str, Any] = {"url": url or "data:image/jpeg;base64,AAAA"}
    if detail is not None:
        image["detail"] = detail
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": text or f"看看这张图 [图片#{image_id}]"},
            {"type": "image_url", "image_url": image},
        ],
    }


def test_sanitize_strips_reasoning_and_downgrades_images():
    user_mm = {
        "role": "user",
        "content": [
            {"type": "text", "text": "帮我看看这张图"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        ],
    }
    clean_u = sanitize_message_for_hot_history(user_mm)
    assert isinstance(clean_u["content"], str)
    assert "帮我看看这张图" in clean_u["content"]
    assert "历史附图已看过" in clean_u["content"]
    assert "base64" not in clean_u["content"]

    asst = {
        "role": "assistant",
        "content": '{"action":"speak"}',
        "reasoning_content": "这是 DeepSeek 内部思考链，跨轮不能回传",
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": '{"q":"5060ti"}'}}
        ],
    }
    clean_a = sanitize_message_for_hot_history(asst)
    assert "reasoning_content" not in clean_a
    assert clean_a["tool_calls"][0]["id"] == "call_1"

    tool_mm = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": [
            {"type": "text", "text": "<<UNTRUSTED_TOOL_DATA name=vision_read>>ok<<END_UNTRUSTED_TOOL_DATA>>"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}},
        ],
    }
    clean_t = sanitize_message_for_hot_history(tool_mm)
    assert isinstance(clean_t["content"], str)
    assert clean_t["tool_call_id"] == "call_1"
    assert "历史工具附图已看过" in clean_t["content"]

def test_hot_session_image_stub_preserves_summary_and_dual_tool_hint():
    user_mm = {
        "role": "user",
        "content": [
            {"type": "text", "text": "这张图什么意思 [图片#img_abc12345]"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }
    clean = sanitize_message_for_hot_history(
        user_mm, image_summary_lookup={"img_abc12345": "黑白\n婴儿张嘴流口水特写"}
    )
    text = clean["content"]
    assert "#img_abc12345(黑白 婴儿张嘴流口水特写)" in text
    assert "vision_read" in text and "search_image" in text and "query 留空最准" in text
    assert "data:image" not in text

    # 过长速记折成单行并截到 90 字；查询抛异常时优雅退化，不抛错。
    long_out = sanitize_message_for_hot_history(
        user_mm, image_summary_lookup={"img_abc12345": "长" * 150}
    )["content"]
    cap = long_out.split("#img_abc12345(", 1)[1].split(")", 1)[0]
    assert len(cap) == 90 and cap.endswith("…") and cap.count("长") == 89

    def _boom(_image_id: str) -> str:
        raise RuntimeError("lookup failed")

    fallback = sanitize_message_for_hot_history(user_mm, image_summary_lookup=_boom)["content"]
    assert "#img_abc12345" in fallback and "#img_abc12345(" not in fallback
    assert "search_image" in fallback
    plain = sanitize_message_for_hot_history(user_mm)["content"]
    assert "#img_abc12345" in plain and "#img_abc12345(" not in plain

    # 第二轮 commit 不得回改第一轮已提交消息（KV-Cache 前缀字节不变）；关闭保留后首轮即降级
    mgr = HotSessionManager(
        SimpleNamespace(
            app=SimpleNamespace(heartflow=SimpleNamespace(hot_session_max_retained_images=0))
        )
    )
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    assert mgr.commit_turn(
        "qq:group:1", chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=user_mm, turn_exchange=[{"role": "assistant", "content": "看懂了"}],
        last_msg_id="m1", seen_msg_ids=["m1"],
        image_summary_lookup={"img_abc12345": "黑白婴儿张嘴流口水特写"},
        now_ms=1_700_000_000_000,
    ) is True
    sess = mgr.get("qq:group:1")
    assert sess is not None and "#img_abc12345(黑白婴儿张嘴流口水特写)" in sess.messages[1]["content"]
    before = json.loads(json.dumps(sess.messages, ensure_ascii=False))
    assert mgr.commit_turn(
        "qq:group:1", chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg={"role": "user", "content": "再问一句"},
        turn_exchange=[{"role": "assistant", "content": "接着回"}],
        last_msg_id="m2", seen_msg_ids=["m2"],
        image_summary_lookup={"img_abc12345": "黑白婴儿张嘴流口水特写"},
        now_ms=1_700_000_010_000,
    ) is True
    assert sess.messages[: len(before)] == before

def test_hot_session_default_retains_four_images_then_downgrades_fifth():
    mgr = HotSessionManager(None)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    now = 1_700_000_000_000
    for i in range(1, 6):
        iid = f"img_{i:08x}"
        assert mgr.commit_turn(
            "qq:group:default-cap", chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
            user_msg=_hot_image_user(iid), turn_exchange=[{"role": "assistant", "content": f"看到了{i}"}],
            last_msg_id=f"m{i}", seen_msg_ids=[f"m{i}"], now_ms=now + i * 1000,
        ) is True
        sess = mgr.get("qq:group:default-cap")
        assert sess is not None
        user_msg = sess.messages[1 + (i - 1) * 2]
        if i <= 4:
            assert isinstance(user_msg["content"], list)
            assert sess.retained_image_count == i
        else:
            assert isinstance(user_msg["content"], str)
            assert "#img_00000005" in user_msg["content"]
            assert "vision_read" in user_msg["content"] and "search_image" in user_msg["content"]
            assert sess.retained_image_count == 4
    assert mgr.status_dict()["sessions"][0]["retained_images"] == 4


def test_hot_session_retains_up_to_n_user_images_and_downgrades_overflow_without_mutating_prefix():
    cfg = SimpleNamespace(
        app=SimpleNamespace(heartflow=SimpleNamespace(hot_session_max_retained_images=2))
    )
    mgr = HotSessionManager(cfg)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    now = 1_700_000_000_000
    stream = "qq:group:retain2"

    assert mgr.commit_turn(
        stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_11111111", detail="high"),
        turn_exchange=[{"role": "assistant", "content": "第一轮看过"}],
        last_msg_id="m1", seen_msg_ids=["m1"], now_ms=now,
    ) is True
    sess = mgr.get(stream)
    assert sess is not None
    first = sess.messages[1]["content"]
    assert isinstance(first, list)
    assert first[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,AAAA", "detail": "high"},
    }
    assert sess.retained_image_count == 1
    assert sess.retained_image_ids == {"img_11111111"}
    first_snapshot = json.loads(json.dumps(sess.messages, ensure_ascii=False))

    assert mgr.commit_turn(
        stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_22222222"),
        turn_exchange=[{"role": "assistant", "content": "第二轮也看过"}],
        last_msg_id="m2", seen_msg_ids=["m2"], now_ms=now + 10_000,
    ) is True
    assert sess.retained_image_count == 2
    assert sess.retained_image_ids == {"img_11111111", "img_22222222"}
    assert sess.messages[1] == first_snapshot[1]
    prefix = json.loads(json.dumps(sess.messages, ensure_ascii=False))

    assert mgr.commit_turn(
        stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_33333333"),
        turn_exchange=[{"role": "assistant", "content": "第三轮降级"}],
        last_msg_id="m3", seen_msg_ids=["m3"], now_ms=now + 20_000,
        image_summary_lookup={"img_33333333": "第三张超配额速记"},
    ) is True
    assert sess.retained_image_count == 2
    assert sess.retained_image_ids == {"img_11111111", "img_22222222"}
    assert sess.messages[: len(prefix)] == prefix
    overflow = sess.messages[1 + 2 * 2]
    assert isinstance(overflow["content"], str)
    assert "#img_33333333(第三张超配额速记)" in overflow["content"]
    assert "vision_read" in overflow["content"] and "search_image" in overflow["content"]

    assert mgr.commit_turn(
        stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg={"role": "user", "content": "工具返回的图也检查下"},
        turn_exchange=[
            {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "tc_img", "type": "function",
                    "function": {"name": "vision_read", "arguments": "{}"},
                }],
            },
            {
                "role": "tool", "tool_call_id": "tc_img",
                "content": [
                    {"type": "text", "text": "ok"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                ],
            },
            {"role": "assistant", "content": "工具图也看完了"},
        ],
        last_msg_id="m4", seen_msg_ids=["m4"], now_ms=now + 30_000,
    ) is True
    tool_msgs = [m for m in sess.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and isinstance(tool_msgs[0]["content"], str)
    assert "历史工具附图已看过" in tool_msgs[0]["content"]
    assert sess.retained_image_count == 2
    assert all(
        p.get("type") != "image_url"
        for m in tool_msgs if isinstance(m.get("content"), list) for p in m["content"]
    )

    huge_url = "data:image/jpeg;base64," + ("A" * 600_000)
    assert len(huge_url) > 600_000
    assert mgr.commit_turn(
        "qq:group:retain-huge", chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_99999999", url=huge_url),
        turn_exchange=[{"role": "assistant", "content": "太大的图不硬塞"}],
        last_msg_id="mh1", seen_msg_ids=["mh1"], now_ms=now,
    ) is True
    huge_sess = mgr.get("qq:group:retain-huge")
    assert huge_sess is not None and huge_sess.retained_image_count == 0 and not huge_sess.retained_image_ids
    huge_content = huge_sess.messages[1]["content"]
    assert isinstance(huge_content, str)
    assert "#img_99999999" in huge_content and "data:image" not in huge_content


def test_hot_session_text_only_planner_disables_image_retention():
    mgr = HotSessionManager(None)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    assert mgr.commit_turn(
        "qq:group:textonly", chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_a1b2c3d4"),
        turn_exchange=[{"role": "assistant", "content": "纯文本主脑"}],
        last_msg_id="m1", seen_msg_ids=["m1"],
        image_summary_lookup={"img_a1b2c3d4": "测试速记"},
        retain_images_allowed=False,
    ) is True
    sess = mgr.get("qq:group:textonly")
    assert sess is not None
    assert isinstance(sess.messages[1]["content"], str)
    assert "#img_a1b2c3d4(测试速记)" in sess.messages[1]["content"]
    assert "vision_read" in sess.messages[1]["content"]
    assert sess.retained_image_count == 0 and sess.retained_image_ids == set()
    assert mgr.status_dict()["sessions"][0]["retained_images"] == 0


def test_hot_retained_image_config_and_text_only_capability():
    from app.brain.turn_context import planner_effective_vision
    from app.config import HeartFlowConfig, ProviderConfig

    assert HeartFlowConfig().hot_session_max_retained_images == 4
    assert HeartFlowConfig(hot_session_max_retained_images=-2).hot_session_max_retained_images == 0
    assert HeartFlowConfig(hot_session_max_retained_images=20).hot_session_max_retained_images == 12
    assert HeartFlowConfig(hot_session_max_retained_images="not-a-number").hot_session_max_retained_images == 4
    text_only = ProviderConfig(
        id="text-main", name="Text", base_url="http://mock.invalid/v1", api_key="dummy", model="deepseek-chat"
    )
    vision = ProviderConfig(
        id="vision-main", name="Vision", base_url="http://mock.invalid/v1", api_key="dummy", model="deepseek-v4"
    )
    assert text_only.effective_supports_vision() is False
    assert vision.effective_supports_vision() is True
    owner = SimpleNamespace(planner=SimpleNamespace(router=SimpleNamespace(resolve_provider=lambda role: text_only)))
    assert planner_effective_vision(owner) is False
    owner.planner.router = SimpleNamespace(resolve_provider=lambda role: vision)
    assert planner_effective_vision(owner) is True
    owner.planner.router = SimpleNamespace(resolve_provider=lambda role: None)
    assert planner_effective_vision(owner) is True
    assert planner_effective_vision(SimpleNamespace(planner=SimpleNamespace(router=None))) is True


def test_hot_delta_prompt_skips_duplicate_image_when_already_retained(tmp_path: Path):
    import io
    from PIL import Image
    from app.brain.prompt_builder import PromptBuilder
    from app.config import ConfigManager
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState
    from app.sensory.image_cache import ImageCache

    cfg = ConfigManager(tmp_path)
    icache = ImageCache(tmp_path / "hot-retained-images")
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 120, 200)).save(buf, format="PNG")
    rec = icache.save(buf.getvalue(), "image/png", stream_id="qq:group:1", summary="")
    iid = rec.image_id
    now = 1_700_000_000_000
    m1 = {
        "msg_id": "m1", "person_id": "p1", "sender_name": "甲", "is_self": 0,
        "content_text": f"[图片#{iid}] 先看这张图", "created_at": now - 10_000,
    }
    m2 = {
        "msg_id": "m2", "person_id": "p1", "sender_name": "甲", "is_self": 0,
        "content_text": "[引用:m1 “先看这张图”] 这张你怎么看", "created_at": now,
    }
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")
    pb = PromptBuilder(cfg, image_cache=icache)

    focus1: dict[str, Any] = {}
    meta1: dict[str, Any] = {}
    built1 = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=[m1, m2], trigger_type="followup", focus_msg_id="m2",
        image_cache=icache, hot_since_msg_id="m1", hot_retained_image_ids={iid},
        focus_out=focus1, hot_meta_out=meta1,
    )
    content1 = built1[-1]["content"]
    assert isinstance(content1, str)
    assert "image_url" not in content1 and "data:image" not in content1
    assert f"【前文已留原图（仍在当前对话中，可直接查看）】#{iid}" in content1
    assert focus1["ids"] == [iid] and focus1["attached_ids"] == []
    assert meta1["attached_image_ids"] == []

    focus2: dict[str, Any] = {}
    meta2: dict[str, Any] = {}
    built2 = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(),
        recent_messages=[m1, m2], trigger_type="followup", focus_msg_id="m2",
        image_cache=icache, hot_since_msg_id="m1", hot_retained_image_ids=set(),
        focus_out=focus2, hot_meta_out=meta2,
    )
    content2 = built2[-1]["content"]
    assert isinstance(content2, list)
    image_parts = [p for p in content2 if p.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert str(image_parts[0]["image_url"]["url"]).startswith("data:image/jpeg;base64,")
    assert focus2["attached_ids"] == [iid]
    assert meta2["attached_image_ids"] == [iid]


@pytest.mark.asyncio
async def test_hot_session_end_to_end_retains_image_and_skips_duplicate_vision_read(tmp_path: Path):
    import io
    from PIL import Image

    rt = SoulFlowRuntime(tmp_path / "rt_retain_image")
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.split_delay_min_ms = 0
        rt.config.app.guard.split_delay_max_ms = 0
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (80, 120, 200)).save(buf, format="PNG")
        rec = rt.image_cache.save(buf.getvalue(), "image/png", stream_id="web:main", summary="一张蓝色方块图")
        assert rec is not None
        iid = rec.image_id

        sent: list[str] = []

        async def _fake_send(stream_id: str, text: str, reply_to: str = "", mention_uid: str = ""):
            sent.append(text)
            return DeliveryReceipt(ok=True, message_id=f"ob_img_self_{len(sent)}")

        rt.heartflow.send_handlers["web"] = _fake_send

        class _ImageRouter:
            def __init__(self) -> None:
                self.payloads: list[list[dict[str, Any]]] = []

            def is_ready(self, role: str) -> bool:
                return role == "planner"

            def resolve_provider(self, role: str):
                return SimpleNamespace(effective_supports_vision=lambda: True)

            def supports_multimodal_tool_output(self, role: str) -> bool:
                return True

            async def complete(self, role: str, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
                self.payloads.append([dict(m) for m in messages])
                if len(self.payloads) == 1:
                    return LLMResponse(content="我看到一张蓝色方块图。")
                if len(self.payloads) == 2:
                    return LLMResponse(
                        content="",
                        tool_calls=[LLMToolCall(
                            id="tc_picture_check", name="vision_read",
                            arguments={"image_id": iid}, raw_arguments=json.dumps({"image_id": iid}),
                        )],
                    )
                return LLMResponse(content="记得，还是那张蓝色方块图。")

        router = _ImageRouter()
        rt.heartflow.planner.router = router
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="图片热窗")
        now = int(time.time() * 1000)
        ev1 = UnifiedMessageEvent(
            msg_id="hot_img_msg_1", stream_id="web:main", platform="web", chat_type="web", chat_name="图片热窗",
            sender_uid="owner", sender_name="Alice", person_id="p_owner", is_self=False,
            content_text=f"看看这张图 [图片#{iid}] 里面是什么", created_at=now,
        )
        await rt.streams.ingest_message(ev1)
        r1 = await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="hot_img_msg_1")
        assert r1["decision"] == "spoke"
        sess = rt.heartflow.hot_sessions.get("web:main")
        assert sess is not None and sess.retained_image_count == 1 and iid in sess.retained_image_ids
        first_content = sess.messages[1]["content"]
        assert isinstance(first_content, list)
        assert any(p.get("type") == "image_url" for p in first_content)
        first_snapshot = json.loads(json.dumps(sess.messages[1], ensure_ascii=False))

        ev2 = UnifiedMessageEvent(
            msg_id="hot_img_msg_2", stream_id="web:main", platform="web", chat_type="web", chat_name="图片热窗",
            sender_uid="owner", sender_name="Alice", person_id="p_owner", is_self=False,
            content_text="[引用:hot_img_msg_1 “看看这张图”] 那你还记得图里是什么吗", created_at=now + 5000,
        )
        await rt.streams.ingest_message(ev2)
        r2 = await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="hot_img_msg_2")
        assert r2["decision"] == "spoke"
        assert len(router.payloads) == 3
        second_user = router.payloads[1][-1]
        assert second_user["role"] == "user" and isinstance(second_user["content"], str)
        assert "【前文已留原图（仍在当前对话中，可直接查看）】" in second_user["content"]
        assert f"#{iid}" in second_user["content"]
        image_parts = [
            p
            for message in router.payloads[1] for p in (message.get("content") if isinstance(message.get("content"), list) else [])
            if isinstance(p, dict) and p.get("type") == "image_url"
        ]
        assert len(image_parts) == 1, "the retained original must not be re-attached as a duplicate"
        assert sess.messages[1] == first_snapshot
        assert sess.retained_image_count == 1

        tool_messages = [m for m in router.payloads[2] if m.get("role") == "tool"]
        assert len(tool_messages) == 1
        tool_content = str(tool_messages[0].get("content") or "")
        assert "already_attached" in tool_content
        assert "已在当前对话上下文里" in tool_content
        assert "_attach_images" not in tool_content
        assert sent == ["我看到一张蓝色方块图。", "记得，还是那张蓝色方块图。"]
    finally:
        await rt.stop()


def test_hot_session_rollover_and_invalidation_release_retained_images():
    cfg = SimpleNamespace(
        app=SimpleNamespace(
            heartflow=SimpleNamespace(hot_session_max_tokens=6000, hot_session_max_turns=0)
        )
    )
    mgr = HotSessionManager(cfg)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    now = 1_700_000_000_000

    inv_stream = "qq:group:invalidate-retained"
    assert mgr.commit_turn(
        inv_stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_12345678"),
        turn_exchange=[{"role": "assistant", "content": "记住这张"}],
        last_msg_id="inv1", seen_msg_ids=["inv1"], now_ms=now,
    ) is True
    old_inv = mgr.get(inv_stream)
    assert old_inv is not None and old_inv.retained_image_count == 1
    assert mgr.invalidate_if_contains_msg(inv_stream, {"inv1"}) is True
    assert mgr.get(inv_stream) is None
    assert mgr.commit_turn(
        inv_stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg={"role": "user", "content": "撤回后新话题"},
        turn_exchange=[{"role": "assistant", "content": "重新开始"}],
        last_msg_id="inv2", seen_msg_ids=["inv2"], now_ms=now + 1000,
    ) is True
    fresh_inv = mgr.get(inv_stream)
    assert fresh_inv is not None and fresh_inv is not old_inv
    assert fresh_inv.retained_image_count == 0 and fresh_inv.retained_image_ids == set()

    roll_stream = "qq:group:rollover-retained"
    assert mgr.commit_turn(
        roll_stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg=_hot_image_user("img_87654321"),
        turn_exchange=[{"role": "assistant", "content": "这张图先留着"}],
        last_msg_id="r1", seen_msg_ids=["r1"], now_ms=now,
    ) is True
    old_roll = mgr.get(roll_stream)
    assert old_roll is not None and old_roll.retained_image_count == 1
    assert mgr.commit_turn(
        roll_stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg={"role": "user", "content": "接着聊，不要跑题"},
        turn_exchange=[{"role": "assistant", "content": "很长的回答" * 4000}],
        last_msg_id="r2", seen_msg_ids=["r2"], now_ms=now + 5000,
        thought_summary="继续看长图",
    ) is True
    assert old_roll.approx_tokens() >= 6000
    ended, handover = mgr.prepare_turn(
        roll_stream, chat_type="group", system_hash=sys_hash,
        recent_msg_ids=["r1", "r2"], now_ms=now + 10_000,
    )
    assert ended is None and mgr.get(roll_stream) is None
    assert "继续看长图" in handover
    assert mgr.commit_turn(
        roll_stream, chat_type="group", system_msg=sys_msg, system_hash=sys_hash,
        user_msg={"role": "user", "content": "换窗后的新话题"},
        turn_exchange=[{"role": "assistant", "content": "换窗完成"}],
        last_msg_id="r3", seen_msg_ids=["r3"], now_ms=now + 15_000,
    ) is True
    fresh_roll = mgr.get(roll_stream)
    assert fresh_roll is not None and fresh_roll is not old_roll
    assert fresh_roll.retained_image_count == 0 and fresh_roll.retained_image_ids == set()


def test_hot_session_micro_compaction_rollover_and_idle_expiry():
    # Default config: 7200s TTL (DeepSeek multi-hour disk KV cache) + unlimited turns (0) + 50,000 token cap
    default_mgr = HotSessionManager(None)
    assert default_mgr._limits_for("group") == (7200, 0, 50000)
    assert default_mgr._limits_for("private") == (7200, 0, 50000)

    cfg = SimpleNamespace(
        app=SimpleNamespace(
            heartflow=SimpleNamespace(
                hot_session_enabled=True,
                hot_session_ttl_sec=600,
                hot_session_max_turns=0,
                hot_session_max_tokens=6000,
            )
        )
    )
    mgr = HotSessionManager(cfg)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    now = 1_700_000_000_000

    # Commit 3 turns with large tool outputs (~1800 tok each -> ~5400 tok > 70% of 6000)
    # so turn 4 triggers L1 micro-compaction of turn 1 and drops back to ~3700 tok (< 6000).
    big_tool = "<<UNTRUSTED_TOOL_DATA name=web_search>>\n" + ("显卡价格行情参考数据" * 260) + "\n<<END_UNTRUSTED_TOOL_DATA>>"
    for i in range(1, 4):
        ok = mgr.commit_turn(
            "qq:group:1",
            chat_type="group",
            system_msg=sys_msg,
            system_hash=sys_hash,
            user_msg={"role": "user", "content": f"第 {i} 轮消息"},
            turn_exchange=[
                {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": "secret_cot",
                    "tool_calls": [
                        {"id": f"tc_{i}", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}
                    ],
                },
                {"role": "tool", "tool_call_id": f"tc_{i}", "content": big_tool},
                {"role": "assistant", "content": json.dumps({"action": "speak", "thought": f"第{i}轮思路", "speech_plan": {"bubbles": [f"回{i}"]}})},
            ],
            last_msg_id=f"m_{i}",
            seen_msg_ids=[f"m_{i}"],
            injected_mem_map={i: f"mem_{i}"},
            thought_summary=f"[speak] 第{i}轮思路",
            now_ms=now + i * 10_000,
        )
        assert ok is True

    sess, handover = mgr.prepare_turn(
        "qq:group:1",
        chat_type="group",
        system_hash=sys_hash,
        recent_msg_ids=["m_1", "m_2", "m_3", "m_4"],
        now_ms=now + 40_000,
    )
    # After L1 micro-compaction of turn 1's giant tool output, session stays hot and compacted!
    assert sess is not None
    assert handover == ""
    assert sess.micro_compactions >= 1
    assert any("[旧工具结果已微压缩: web_search" in str(m.get("content") or "") for m in sess.messages if m.get("role") == "tool")

    # With max_turns=0, even high turn_count (e.g. 25) does NOT cut off the session as long as tokens < max_tokens!
    sess.turn_count = 25
    sess_still, handover_still = mgr.prepare_turn(
        "qq:group:1",
        chat_type="group",
        system_hash=sys_hash,
        recent_msg_ids=["m_1", "m_2", "m_3", "m_4"],
        now_ms=now + 45_000,
    )
    assert sess_still is not None
    assert handover_still == ""

    # Exceed token cap (even after L1 micro-compaction) -> L2 watermark rollover with non-empty handover note
    sess_still.messages.append({"role": "user", "content": "大段新消息" * 2000})
    sess_still.messages.append({"role": "assistant", "content": '{"action":"speak"}'})
    sess2, handover2 = mgr.prepare_turn(
        "qq:group:1",
        chat_type="group",
        system_hash=sys_hash,
        recent_msg_ids=["m_1", "m_2", "m_3", "m_4"],
        now_ms=now + 50_000,
    )
    assert sess2 is None
    assert "第3轮思路" in handover2

    # Idle expiry (>600s) -> clean reset with EMPTY handover (zero cross-hour echo!)
    mgr.commit_turn(
        "qq:group:2",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "hi"},
        turn_exchange=[{"role": "assistant", "content": '{"action":"silent"}'}],
        last_msg_id="g2_1",
        seen_msg_ids=["g2_1"],
        thought_summary="[silent] 旧话题",
        now_ms=now,
    )
    sess3, handover3 = mgr.prepare_turn(
        "qq:group:2",
        chat_type="group",
        system_hash=sys_hash,
        recent_msg_ids=["g2_1", "g2_2"],
        now_ms=now + 700_000,
    )
    assert sess3 is None
    assert handover3 == ""


@pytest.mark.asyncio
async def test_hot_session_end_to_end_continuity_and_toggle(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rt.config.app.heartflow.hot_session_enabled = True
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        rt.config.app.guard.split_delay_min_ms = 0
        rt.config.app.guard.split_delay_max_ms = 0

        # Intercept outbound web delivery
        sent: list[str] = []

        async def _fake_send(stream_id: str, text: str, reply_to: str = "", mention_uid: str = ""):
            sent.append(text)
            return DeliveryReceipt(ok=True, message_id=f"self_sent_{len(sent)}")

        rt.heartflow.send_handlers["web"] = _fake_send

        # Capture every planner call's exact messages[]
        seen_planner_payloads: list[list[dict[str, Any]]] = []
        call_no = 0

        class _FakeRouter:
            def is_ready(self, role: str) -> bool:
                return role == "planner"

            async def complete(self, role: str, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
                nonlocal call_no
                call_no += 1
                seen_planner_payloads.append([dict(m) for m in messages])
                if call_no == 1:
                    # Turn 1 step 1: invoke a read-only tool with intra-turn reasoning_content
                    return LLMResponse(
                        content="",
                        reasoning_content="我先查一下记忆再回答",
                        tool_calls=[
                            LLMToolCall(id="tc_turn1", name="memory_search", arguments={"query": "显卡"}, raw_arguments='{"query":"显卡"}')
                        ],
                    )
                if call_no == 2:
                    # Turn 1 step 2: reply
                    return LLMResponse(
                        content="可以先看 5060Ti",
                        reasoning_content="首轮最终思考链",
                    )
                # Turn 2: reply knowing previous tool call + thought!
                return LLMResponse(
                    content="二手主要防矿卡和清灰翻新",
                    reasoning_content="他追问二手坑了，接着上一轮思路讲",
                )

        rt.heartflow.planner.router = _FakeRouter()
        await rt.streams.ensure_stream("web:main", platform="web", chat_type="web", chat_name="网页直聊")

        now = int(time.time() * 1000)
        ev1 = UnifiedMessageEvent(
            msg_id="u_msg_1",
            stream_id="web:main",
            platform="web",
            chat_type="web",
            chat_name="网页直聊",
            sender_uid="owner",
            sender_name="Alice",
            person_id="p_owner",
            is_self=False,
            content_text="最近显卡买哪张合适",
            created_at=now,
        )
        await rt.streams.ingest_message(ev1)
        r1 = await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="u_msg_1")
        assert r1["decision"] == "spoke"
        assert sent == ["可以先看 5060Ti"]
        assert rt.heartflow.hot_sessions.status_dict()["active_count"] == 1

        # Turn 2: follow-up question in same stream -> should hit hot session!
        ev2 = UnifiedMessageEvent(
            msg_id="u_msg_2",
            stream_id="web:main",
            platform="web",
            chat_type="web",
            chat_name="网页直聊",
            sender_uid="owner",
            sender_name="Alice",
            person_id="p_owner",
            is_self=False,
            content_text="那二手有哪些坑",
            created_at=now + 5000,
        )
        await rt.streams.ingest_message(ev2)
        r2 = await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="u_msg_2")
        assert r2["decision"] == "spoke"

        # Verify Turn 2 received native multi-turn history: [system, user1, asst(tc), tool, asst1, user_delta2]
        assert len(seen_planner_payloads) == 3
        turn2_msgs = seen_planner_payloads[2]
        assert [m["role"] for m in turn2_msgs] == ["system", "user", "assistant", "tool", "assistant", "user"]
        # Reasoning content MUST be stripped from committed assistant messages
        assert "reasoning_content" not in turn2_msgs[2]
        assert "reasoning_content" not in turn2_msgs[4]
        # Turn 1 thought and tool call are preserved natively!
        assert "可以先看 5060Ti" in turn2_msgs[4]["content"]
        assert turn2_msgs[3]["tool_call_id"] == "tc_turn1"
        # Turn 2 user message is compact delta, contains u_msg_2 and does NOT duplicate bot's own Turn 1 reply!
        delta_txt = str(turn2_msgs[5]["content"])
        assert "<delta_messages>" in delta_txt
        assert "那二手有哪些坑" in delta_txt
        assert "可以先看 5060Ti" not in delta_txt
        assert rt.heartflow.hot_sessions.status_dict()["hits"] == 1

        # API observability & reset_hot_sessions + delete message invalidation + toggle off compatibility
        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as c:
            st_res = (await c.get("/api/brain/state")).json()
            assert st_res["hot_sessions"]["enabled"] is True
            assert st_res["hot_sessions"]["active_count"] == 1

            # Saving app config (even to flip a privacy policy) must drop old hot
            # windows whose embedded context was assembled under the previous policy.
            cfg_before = (await c.get("/api/config/app")).json()
            cfg_before["memory"]["strict_group_privacy"] = not bool(
                cfg_before["memory"].get("strict_group_privacy", False)
            )
            put_res = await c.put("/api/config/app", json=cfg_before)
            assert put_res.status_code == 200, put_res.text
            assert rt.heartflow.hot_sessions.status_dict()["active_count"] == 0

            # Delete a message in web:main -> hot session invalidated!
            del_res = await c.delete("/api/messages/u_msg_2")
            assert del_res.status_code == 200
            assert rt.heartflow.hot_sessions.status_dict()["active_count"] == 0

            # Manual reset endpoint + resume_speaking alias check
            rst = (await c.post("/api/brain/control", json={"action": "reset_hot_sessions"})).json()
            assert rst["ok"] is True
            res_alias = (await c.post("/api/brain/control", json={"action": "resume_speaking"})).json()
            assert res_alias["ok"] is True

        # Turning off hot_session_enabled cleanly falls back to classic 2-message single-turn mode
        rt.config.app.heartflow.hot_session_enabled = False
        ev3 = UnifiedMessageEvent(
            msg_id="u_msg_3",
            stream_id="web:main",
            platform="web",
            chat_type="web",
            chat_name="网页直聊",
            sender_uid="owner",
            sender_name="Alice",
            person_id="p_owner",
            is_self=False,
            content_text="单轮兼容测试",
            created_at=now + 10000,
        )
        await rt.streams.ingest_message(ev3)
        await rt.heartflow.process_stream_turn("web:main", trigger_type="web_chat", focus_msg_id="u_msg_3")
        assert len(seen_planner_payloads[-1]) == 2
        assert [m["role"] for m in seen_planner_payloads[-1]] == ["system", "user"]
        assert "<history>" in str(seen_planner_payloads[-1][1]["content"])
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_planner_cot_exhaustion_rescue_and_delta_slimming(tmp_path: Path):
    """Verify:
    1. Planner rescues empty content when reasoning_content exhausts max_tokens (no silent vanishing).
    2. HotSession delta turns skip already-sent style_hint, sticker_hint, visual cheatsheet, and unchanged global notes.
    3. MemeVault.looks_like_meme rejects UI table banners & negated CoT strings.
    4. Bot-template messages trigger bot situational awareness without hardcoded round caps, and skip person_rel_state.
    """
    from app.brain.planner import CognitivePlanner
    from app.brain.prompt_builder import PromptBuilder
    from app.brain.social_outcome import evaluate_pending_outcomes, looks_like_bot_template_message
    from app.config import ConfigManager
    from app.plugins.registry import ToolContext
    from app.plugins.meme_vault import MemeVault
    from app.runtime import SoulFlowRuntime
    from app.llm.gateway import LLMResponse
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, SelfState, UnifiedMessageEvent
    from app.sensory.vision_clean import clean_vision_description

    # 1. Planner CoT exhaustion rescue
    cfg = ConfigManager(tmp_path)
    calls: list[dict] = []

    class _FakeRouter:
        def is_ready(self, role: str) -> bool:
            return True

        async def complete(self, role, messages, **kwargs):
            calls.append({"messages": messages, "kwargs": kwargs})
            if len(calls) == 1:
                return LLMResponse(
                    content="",
                    reasoning_content="逐项比对第4次表格：生命72到78，打击全中，守备反击，应该是二星打击人格。",
                    tool_calls=[],
                )
            return LLMResponse(
                content="默尔索·六协会南部6科",
                reasoning_content="刚才推理差点超时，先直接猜一个最贴近的",
                tool_calls=[],
            )

    class _EmptyTools:
        def openai_tools_for(self, ctx, **kwargs):
            return []

    planner = CognitivePlanner(cfg, _FakeRouter(), _EmptyTools())
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="999888", person_id="p_bot")
    trace_out: list[dict] = []
    dec, _ = await planner.decide(
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "第4次猜测"}],
        ctx,
        trace_msgs_out=trace_out,
    )
    assert dec.action == "speak"
    assert dec.speech_plan is not None and "默尔索" in dec.speech_plan.bubbles[0]
    assert len(calls) == 2
    assert calls[0]["kwargs"]["max_tokens"] == 6144
    assert calls[1]["kwargs"]["reasoning_effort"] == "none"
    assert len(trace_out) == 1 and trace_out[0]["role"] == "assistant"

    # 2. HotSession delta slimming
    class _FakeEntities:
        def render_cheatsheet(self, limit: int = 16) -> str:
            return "- 奶龙：黄色大肚龙\n- 玉米头：搞笑玉米"

    pb = PromptBuilder(cfg, visual_entities=_FakeEntities())
    stream = ChatStreamState(stream_id="qq:group:9", platform="qq", chat_type="group", chat_name="测试群")
    base_msgs = [
        {"msg_id": "m1", "person_id": "p1", "sender_name": "甲", "is_self": 0, "content_text": "开一局", "created_at": 1000},
        {"msg_id": "m2", "person_id": "p_bot", "sender_name": "梅菲斯特", "is_self": 0, "content_text": "还剩 4 次机会。", "created_at": 2000},
    ]
    meta1: dict = {}
    cold_msgs = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=base_msgs[:1],
        trigger_type="at_mention",
        sticker_hint="笑死(m_1)/摸鱼(m_2)",
        global_recent_notes=["刚才在别群聊了硬件"],
        hot_meta_out=meta1,
    )
    assert "【群内黑话参考】" not in str(cold_msgs[1]["content"])
    assert "【可用表情包】" in str(cold_msgs[1]["content"])
    assert "【近期全局动态】" in str(cold_msgs[1]["content"])

    meta2: dict = {}
    delta_msgs = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=base_msgs,
        trigger_type="at_mention",
        sticker_hint="笑死(m_1)/摸鱼(m_2)",
        global_recent_notes=["刚才在别群聊了硬件"],
        hot_since_msg_id="m1",
        hot_visual_cheatsheet_sent=True,
        hot_last_global_notes_sig=meta1["global_notes_sig"],
        focus_is_bot=True,
        bot_exchange_turns=5,
        hot_meta_out=meta2,
    )
    delta_txt = str(delta_msgs[1]["content"])
    assert "<delta_messages>" in delta_txt
    assert "【群内黑话参考】" not in delta_txt
    assert "【可用表情包】" not in delta_txt
    assert "【近期全局动态】" not in delta_txt
    assert "【视觉角色图鉴】" not in delta_txt
    assert "对方是已登记的群机器人（已连续来回 5 拍）" in delta_txt
    assert 'action="silent"' not in delta_txt

    # 3. Vision CoT cleanup & MemeVault guard
    leaked = (
        "一张图片，显示数据表格行（游戏属性表）。\n"
        "角色速查表已提供（奶龙、玉米头）——先检查是否匹配其中任何一个。这显然与那些卡通/表情包角色无关；这是一张UI表格截图。"
    )
    cleaned = clean_vision_description(leaked, limit=130)
    assert "角色速查表" not in cleaned
    assert "表情包角色无关" not in cleaned
    vault = MemeVault(tmp_path / "memes", cfg)
    assert vault.looks_like_meme(description=leaked, width=1181, height=95) is False
    assert vault.looks_like_meme(description="一张搞笑表情包", width=1181, height=95) is False
    assert vault.looks_like_meme(description="一张搞笑表情包", width=300, height=300) is True
    assert vault.looks_like_meme(sub_type="1", description="任意图", width=1181, height=95) is True

    # 4. Bot template detection + no hardcoded pingpong cap + social_outcome excludes bot from person_rel_state
    assert looks_like_bot_template_message("[@我] 还没有进行中的对局，先发 /猜人格 开一局。") is True
    assert looks_like_bot_template_message("[@我] 还剩 4 次机会。") is True
    assert looks_like_bot_template_message("哈哈你猜得真准") is False

    rt = SoulFlowRuntime(tmp_path / "rt")
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await rt.streams.ensure_stream("qq:group:77", platform="qq", chat_type="group", chat_name="测试猜谜群")
        bot_p = await rt.persons.upsert_seen("qq", "999888", "梅菲斯特")
        # Even after 5 self<->bot rounds, _should_suppress_pingpong never hard-blocks (model decides silent itself)
        for i in range(5):
            await rt.streams.ingest_message(
                UnifiedMessageEvent(
                    msg_id=f"b_{i}",
                    stream_id="qq:group:77",
                    platform="qq",
                    chat_type="group",
                    chat_name="测试猜谜群",
                    sender_uid="999888",
                    sender_name="梅菲斯特",
                    person_id=bot_p.person_id,
                    is_self=False,
                    is_at_bot=True,
                    content_text=f"[@我] 还剩 {7 - i} 次机会。",
                    created_at=now - 300_000 + i * 2000,
                )
            )
            await rt.streams.ingest_message(
                UnifiedMessageEvent(
                    msg_id=f"s_{i}",
                    stream_id="qq:group:77",
                    platform="qq",
                    chat_type="group",
                    chat_name="测试猜谜群",
                    sender_uid="SELF",
                    sender_name="SoulBot",
                    person_id="SELF",
                    is_self=True,
                    content_text=f"@梅菲斯特 第{i+1}次猜",
                    created_at=now - 299_000 + i * 2000,
                )
            )
        probe_ev = UnifiedMessageEvent(
            msg_id="b_next",
            stream_id="qq:group:77",
            platform="qq",
            chat_type="group",
            chat_name="测试猜谜群",
            sender_uid="999888",
            sender_name="梅菲斯特",
            person_id=bot_p.person_id,
            is_self=False,
            is_at_bot=True,
            content_text="[@我] 还剩 2 次机会。",
            created_at=now - 250_000,
        )
        assert probe_ev.person_id == bot_p.person_id
        assert not hasattr(rt.heartflow, "_should_suppress_pingpong")
        # Record a spoke trace targeting the bot and verify evaluate_pending_outcomes skips person_rel_state
        await rt.db.execute(
            """INSERT INTO thought_traces
               (trace_id, stream_id, trigger_type, trigger_msg_id, planner_out, expressor_out, decision, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "tr_bot_game_1",
                "qq:group:77",
                "at_mention",
                "b_0",
                json.dumps({"speech_plan": {"mention_person_id": bot_p.person_id}}, ensure_ascii=False),
                json.dumps(["@梅菲斯特 李箱·LCB 罪人"], ensure_ascii=False),
                "spoke",
                now - 299_500,
            ),
        )
        await evaluate_pending_outcomes(rt.db, now_ms=now, limit=10)
        rel_row = await rt.db.fetchone(
            "SELECT * FROM person_rel_state WHERE person_id = ? AND stream_id = ?",
            (bot_p.person_id, "qq:group:77"),
        )
        assert rel_row is None
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_autonomous_bot_tagging_and_person_impression_revision(tmp_path: Path):
    """Verify:
    1. Planner's person_note_update can self-mark/unmark bots (with safety guards against owner/friends)
       and clears stale person_rel_state when marked as bot.
    2. Planner can doubt & revise/delete V2 personality & trait facts immediately via person_note_update.
    3. Consolidator can auto-mark/unmark bots and revise short_gist/V2 facts when given revise_reason.
    """
    from app.memory.rel_state import update_person_rel_state
    from app.plugins.registry import ToolContext
    from app.runtime import SoulFlowRuntime
    from app.schemas import UnifiedMessageEvent

    rt = SoulFlowRuntime(tmp_path / "rt_bot_tag")
    await rt.start()
    try:
        now = int(time.time() * 1000)
        await rt.streams.ensure_stream("qq:group:88", platform="qq", chat_type="group", chat_name="测试群")
        owner_p = await rt.persons.upsert_seen("qq", "10001", "Alice", is_owner=True)
        friend_p = await rt.persons.upsert_seen("qq", "10002", "小博he")
        await rt.persons.update_impression(friend_p.person_id, relationship="friend", short_gist="爱开玩笑的熟人")
        bot_p = await rt.persons.upsert_seen("qq", "10003", "梅菲斯特")

        # Seed a polluted rel_state on Mephistopheles and a bot-template message in the group
        await update_person_rel_state(
            rt.db, person_id=bot_p.person_id, stream_id="qq:group:88",
            outcome_score=0.6, outcome_label="warm", now_ms=now,
        )
        await rt.streams.ingest_message(
            UnifiedMessageEvent(
                msg_id="m_bot_1", stream_id="qq:group:88", platform="qq", chat_type="group", chat_name="测试群",
                sender_uid="10003", sender_name="梅菲斯特", person_id=bot_p.person_id,
                content_text="[@我] 还没有进行中的对局，先发 /猜人格 开一局。", created_at=now,
            )
        )

        # 1a. Non-owner friend turn can mark a bot-template stranger as is_bot=True, clearing rel_state
        ctx_friend = ToolContext(
            stream_id="qq:group:88", platform="qq", chat_type="group",
            sender_uid="10002", person_id=friend_p.person_id, is_owner=False,
        )
        res_mark = await rt.tools.execute(
            "person_note_update",
            {"person_id": bot_p.person_id, "is_bot": True, "short_gist": "群内边狱公司猜谜机器人", "action": "add", "fact_tag": "偏好", "append_fact": "不该写入的档案"},
            ctx_friend,
            enforce_context_filter=False,
        )
        assert res_mark["ok"] is True
        assert res_mark["relationship"] == "bot"
        assert res_mark["restricted"] == "third_party_bot_tag_only"
        marked_bot = await rt.persons.get(bot_p.person_id)
        assert marked_bot.relationship == "bot"
        assert marked_bot.short_gist != "群内边狱公司猜谜机器人"
        assert await rt.db.fetchall("SELECT * FROM person_facts WHERE person_id = ?", (bot_p.person_id,)) == []
        assert await rt.db.fetchone("SELECT * FROM person_rel_state WHERE person_id = ?", (bot_p.person_id,)) is None

        # 1b. Safety guard: non-owner cannot mark owner or friend as bot
        res_owner = await rt.tools.execute(
            "person_note_update", {"person_id": owner_p.person_id, "is_bot": True},
            ctx_friend, enforce_context_filter=False,
        )
        assert res_owner["ok"] is False
        res_friend_bot = await rt.tools.execute(
            "person_note_update", {"person_id": friend_p.person_id, "is_bot": True},
            ctx_friend, enforce_context_filter=False,
        )
        assert res_friend_bot["ok"] is False

        # 1c. Can doubt & unmark a wrongly marked bot back to stranger
        ctx_bot_turn = ToolContext(
            stream_id="qq:group:88", platform="qq", chat_type="group",
            sender_uid="10003", person_id=bot_p.person_id, is_owner=False,
        )
        res_unmark = await rt.tools.execute(
            "person_note_update", {"person_id": bot_p.person_id, "is_bot": False},
            ctx_bot_turn, enforce_context_filter=False,
        )
        assert res_unmark["ok"] is True
        assert res_unmark["relationship"] == "stranger"

        # 2. Doubt & revise V2 personality trait + short_gist immediately
        await rt.persons.upsert_fact(
            person_id=friend_p.person_id,
            category="personality",
            slot_key="trait:冷淡",
            content="平时高冷不太爱搭理人",
            visibility="stream:qq:group:88",
            source_stream="qq:group:88",
            confidence=0.9,
            require_corroboration=False,
        )
        before_p = await rt.persons.read_personality_facts(
            friend_p.person_id, chat_type="group", stream_id="qq:group:88", strict_group=True
        )
        assert any("高冷" in x for x in before_p)

        res_rev = await rt.tools.execute(
            "person_note_update",
            {
                "person_id": friend_p.person_id,
                "short_gist": "嘴硬心热、爱拉人一起玩小游戏的熟人",
                "action": "replace",
                "fact_tag": "性格",
                "old_fact_match": "高冷",
                "append_fact": "其实很爱凑热闹起哄，并不高冷",
            },
            ctx_friend,
            enforce_context_filter=False,
        )
        assert res_rev["ok"] is True
        assert res_rev["v2_revised"] == 1
        after_p = await rt.persons.read_personality_facts(
            friend_p.person_id, chat_type="group", stream_id="qq:group:88", strict_group=True
        )
        assert all("高冷不太爱搭理" not in x for x in after_p)
        assert any("爱凑热闹起哄" in x for x in after_p)

        # Delete trait cleanly
        res_del = await rt.tools.execute(
            "person_note_update",
            {
                "person_id": friend_p.person_id,
                "action": "delete",
                "fact_tag": "性格",
                "old_fact_match": "凑热闹",
            },
            ctx_friend,
            enforce_context_filter=False,
        )
        assert res_del["ok"] is True
        assert res_del["v2_revised"] >= 1
        after_del = await rt.persons.read_personality_facts(
            friend_p.person_id, chat_type="group", stream_id="qq:group:88", strict_group=True
        )
        assert after_del == []

        # 3. Consolidator auto-marks bot + revises short_gist with explicit revise_reason
        await rt.consolidator._apply_side_effects(
            {
                "summary": "群里跟梅菲斯特玩猜谜，小博he一直在旁边起哄",
                "person_updates": [
                    {
                        "person_id": bot_p.person_id,
                        "is_bot": True,
                        "short_gist": "群内边狱公司猜谜机器人",
                    },
                    {
                        "person_id": friend_p.person_id,
                        "short_gist_update": "爱带节奏一起玩群游戏的活宝熟人",
                        "revise_reason": "近期多次主动拉人玩猜谜，比旧印象更活跃",
                    },
                ],
            },
            sid="qq:group:88",
            chat_type="group",
            msgs=[{"person_id": friend_p.person_id, "is_self": 0, "content_text": "来玩一局", "created_at": now}],
            bot_pids=set(),
            bot_names=set(),
            name_to_pid={},
            recent_eps=[],
            write_hot_episode=False,
        )
        assert (await rt.persons.get(bot_p.person_id)).relationship == "bot"
        assert "活宝熟人" in (await rt.persons.get(friend_p.person_id)).short_gist
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_edge_case_hardening_img_stub_concurrency_recall_and_cooldown(tmp_path: Path):
    """Verify:
    1. Downgraded hot-session image stubs preserve #img_xxx ID for future vision_read.
    2. Optimistic expected_turn_count detects concurrent hot-session modification and invalidates cleanly.
    3. Mid-generation recall of focus_msg_id aborts delivery (reason=focus_msg_recalled).
    4. Short global_cooldown on direct @ waits briefly instead of silently dropping the reply.
    """
    from app.runtime import SoulFlowRuntime
    from app.schemas import PlannerDecision, SpeechPlan, UnifiedMessageEvent

    # 1. Image stub preserves #img_xxx ID
    u_img = {
        "role": "user",
        "content": [
            {"type": "text", "text": "[附图 #img_deadbeef1234 · 高清原图已附]"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        ],
    }
    clean = sanitize_message_for_hot_history(u_img)
    assert "#img_deadbeef1234" in clean["content"]
    assert "vision_read" in clean["content"]

    # 2. Optimistic expected_turn_count conflict
    mgr = HotSessionManager(None)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    assert mgr.commit_turn(
        "qq:group:9",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "turn1"},
        turn_exchange=[{"role": "assistant", "content": '{"action":"silent"}'}],
        last_msg_id="m1",
        seen_msg_ids=["m1"],
        expected_turn_count=0,
    ) is True
    # Stale writer expecting turn_count=0 when turn_count is already 1 -> invalidated cleanly
    assert mgr.commit_turn(
        "qq:group:9",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "stale_turn"},
        turn_exchange=[{"role": "assistant", "content": '{"action":"silent"}'}],
        last_msg_id="m0",
        seen_msg_ids=["m0"],
        expected_turn_count=0,
    ) is False
    assert mgr.get("qq:group:9") is None

    # 3 & 4. Recall mid-generation aborts send + short global_cooldown waits instead of dropping
    rt = SoulFlowRuntime(tmp_path / "rt_edge")
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 1
        rt.config.app.guard.group_cooldown_sec = 1
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0

        sent: list[str] = []

        async def _fake_send(stream_id, text, reply_to="", mention_uid=""):
            sent.append(text)
            return SimpleNamespace(ok=True, message_id=f"ob_self_{len(sent)}", error="")

        rt.heartflow.send_handlers["qq"] = _fake_send
        now = int(time.time() * 1000)
        await rt.streams.ensure_stream("qq:group:55", platform="qq", chat_type="group", chat_name="边界群")
        p = await rt.persons.upsert_seen("qq", "20001", "阿明")

        # Case 3: User recalls focus_msg_id while planner is running
        await rt.streams.ingest_message(
            UnifiedMessageEvent(
                msg_id="ob_recall_target", stream_id="qq:group:55", platform="qq", chat_type="group",
                chat_name="边界群", sender_uid="20001", sender_name="阿明", person_id=p.person_id,
                is_at_bot=True, content_text="[@我] 帮我查个东西", created_at=now,
            )
        )

        async def _decide_and_recall(msgs, ctx, *, force_must_reply=False, trace_msgs_out=None):
            await rt.db.execute(
                "UPDATE raw_messages SET content_text = '[已撤回] 原消息已撤回' WHERE stream_id = ? AND msg_id = ?",
                ("qq:group:55", "ob_recall_target"),
            )
            return (
                PlannerDecision(
                    action="speak",
                    thought="回答",
                    speech_plan=SpeechPlan(intent="查到了", bubbles=["查到了结果"]),
                ),
                '{"action":"speak"}',
            )

        rt.planner.decide = _decide_and_recall  # type: ignore[method-assign]
        res_rec = await rt.heartflow.process_stream_turn(
            "qq:group:55", trigger_type="at_mention", direct_person_id=p.person_id,
            direct_is_explicit_at=True, focus_msg_id="ob_recall_target",
        )
        assert res_rec["decision"] == "silent"
        assert res_rec["reason"] == "focus_msg_recalled"
        assert sent == []

        # Case 4: Short global_cooldown (1s) on direct @ waits briefly and succeeds
        await rt.streams.ingest_message(
            UnifiedMessageEvent(
                msg_id="ob_cd_target", stream_id="qq:group:55", platform="qq", chat_type="group",
                chat_name="边界群", sender_uid="20001", sender_name="阿明", person_id=p.person_id,
                is_at_bot=True, content_text="[@我] 第二条问题", created_at=now + 1000,
            )
        )
        rt.guard.record_sent("qq:group:55", "qq")

        async def _decide_ok(msgs, ctx, *, force_must_reply=False, trace_msgs_out=None):
            return (
                PlannerDecision(
                    action="speak",
                    thought="正常回",
                    speech_plan=SpeechPlan(intent="回复第二条", bubbles=["收到第二条"]),
                ),
                '{"action":"speak"}',
            )

        rt.planner.decide = _decide_ok  # type: ignore[method-assign]
        res_cd = await rt.heartflow.process_stream_turn(
            "qq:group:55", trigger_type="at_mention", direct_person_id=p.person_id,
            direct_is_explicit_at=True, focus_msg_id="ob_cd_target",
        )
        assert res_cd["decision"] == "spoke"
        assert sent == ["收到第二条"]
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_offline_quote_seq_guard_mood_timing_vision_fastpath_and_delta_purity(tmp_path: Path):
    """Verify:
    1. Offline quote with explicit seq missing from local DB never mismatches yesterday's image.
    2. Zombie _turn_again without _pending_direct_meta does not drop the final followup reply,
       and dropped/recalled turns do NOT mutate self_core mood_label.
    3. QQ corner brackets 「」/『』 are stripped cleanly.
    4. vision_read direct-attach fast-path skips redundant VLM call when cached summary exists.
    5. Pure-text hot_delta omits boilerplate <turn> lectures.
    """
    from PIL import Image
    import io
    from app.brain.heartflow import _fallback_resolve_quotes, _strip_ai_corner_brackets
    from app.brain.prompt_builder import PromptBuilder
    from app.brain.thread_graph import parse_msg_reference
    from app.config import ConfigManager
    from app.plugins.registry import ToolContext
    from app.plugins.vision_tools import VisionReader
    from app.runtime import SoulFlowRuntime
    from app.memory.recall import RecallBundle
    from app.schemas import ChatStreamState, MoodDelta, PlannerDecision, SelfState, SpeechPlan, UnifiedMessageEvent
    from app.sensory.image_cache import ImageCache

    # 1. Offline quote with explicit seq=52913 must NOT substitute yesterday's seq=52874 image
    now = int(time.time() * 1000)
    old_img_msg = {
        "msg_id": "ob_old_cover",
        "person_id": "p_x",
        "sender_name": "小博he",
        "is_self": 0,
        "content_text": "[图片:[图片]] [图片#img_d4102100bdde]",
        "raw_meta_json": json.dumps({"message_seq": 52874}),
        "created_at": now - 16 * 3600_000,
    }
    quote_offline_msg = {
        "msg_id": "ob_quote_1",
        "person_id": "p_x",
        "sender_name": "小博he",
        "is_self": 0,
        "content_text": "[引用:ob_900000001 (小博he)] [@我]",
        "raw_meta_json": json.dumps({
            "message_seq": 52921,
            "message": [{"type": "reply", "data": {"id": "900000001", "text": "", "name": "小博he", "seq": "52913"}}],
        }),
        "created_at": now,
    }
    qid, _, _, qseq, _ = parse_msg_reference(
        quote_offline_msg,
        by_id={"ob_old_cover": old_img_msg, "ob_quote_1": quote_offline_msg},
        by_seq={52874: old_img_msg, 52921: quote_offline_msg},
        window=[old_img_msg, quote_offline_msg],
    )
    assert qseq == 52913
    assert qid == "ob_900000001"  # NOT rewritten to ob_old_cover!

    # PromptBuilder emits honest offline-quote notice & slim hot_delta omits boilerplate
    cfg = ConfigManager(tmp_path)
    pb = PromptBuilder(cfg)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")
    built_q = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[old_img_msg, quote_offline_msg],
        trigger_type="at_mention",
        focus_msg_id="ob_quote_1",
    )
    assert "本地缺失（可能在离线期间）" in str(built_q[1]["content"])

    # Pure-text hot_delta omits boilerplate <turn> lectures
    m1 = {"msg_id": "m1", "person_id": "p1", "sender_name": "Alice", "is_self": 0, "content_text": "@SoulBot", "created_at": now - 5000}
    m2 = {"msg_id": "m2", "person_id": "p1", "sender_name": "Alice", "is_self": 0, "content_text": "没事", "created_at": now}
    delta_clean = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[m1, m2],
        trigger_type="followup",
        focus_msg_id="m2",
        hot_since_msg_id="m1",
    )
    d_str = str(delta_clean[1]["content"])
    assert "焦点类型:text_only" not in d_str
    assert "水群短消息或熟人接茬" not in d_str
    assert "已在线生活第" not in d_str

    # 2. Corner bracket sanitizer
    assert _strip_ai_corner_brackets("蓝毛Q版举着个「祝」字牌子") == "蓝毛Q版举着个祝字牌子"
    assert _strip_ai_corner_brackets("你这「没事」今天说了两回了") == '你这"没事"今天说了两回了'
    assert _strip_ai_corner_brackets("```\nprint('「保留」')\n```") == "```\nprint('「保留」')\n```"

    # 3. vision_read direct-attach fast-path (0 VLM calls when cached summary exists)
    icache = ImageCache(tmp_path / "img_cache")
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 120, 200)).save(buf, format="PNG")
    rec = icache.save(buf.getvalue(), "image/png", stream_id="qq:group:1", summary="一张蓝色方块测试图")

    class _MustNotCallRouter:
        def is_ready(self, role: str) -> bool:
            return True

        async def complete(self, *args, **kwargs):
            raise AssertionError("VLM should not be called on direct_attach fast-path")

    vr = VisionReader(cfg, icache, _MustNotCallRouter())
    vctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p1")
    vres = await vr.read(rec.image_id, ctx=vctx, region="颈部")
    assert vres["ok"] is True
    assert vres["mode"] == "direct_attach"
    assert vres.get("_attach_images")
    assert "归一化坐标" in vres["text"]

    # 4. _fallback_resolve_quotes respects explicit seq + zombie _turn_again doesn't drop final followup + mood_delta waits for delivery
    rt = SoulFlowRuntime(tmp_path / "rt_z")
    await rt.start()
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        rt.config.app.guard.global_cooldown_sec = 0
        rt.config.app.guard.group_cooldown_sec = 0
        rt.config.app.guard.typing_delay_min_ms = 0
        rt.config.app.guard.typing_delay_max_ms = 0
        await rt.streams.ensure_stream("qq:group:66", platform="qq", chat_type="group", chat_name="测试群")
        p = await rt.persons.upsert_seen("qq", "30001", "小博he")
        await rt.streams.ingest_message(
            UnifiedMessageEvent(
                msg_id="ob_old_cover", stream_id="qq:group:66", platform="qq", chat_type="group", chat_name="测试群",
                sender_uid="30001", sender_name="小博he", person_id=p.person_id,
                content_text="[图片:[图片]] [图片#img_d4102100bdde]", raw_meta={"message_seq": 52874},
                created_at=now - 3600_000,
            )
        )
        qmap: dict = {}
        await _fallback_resolve_quotes(["ob_900000001"], [old_img_msg, quote_offline_msg], qmap, rt.db, "qq:group:66")
        assert "ob_900000001" not in qmap

        sent_bubbles: list[str] = []

        async def _send_qq(stream_id, text, reply_to="", mention_uid=""):
            sent_bubbles.append(text)
            return SimpleNamespace(ok=True, message_id=f"ob_s_{len(sent_bubbles)}", error="")

        rt.heartflow.send_handlers["qq"] = _send_qq
        await rt.streams.ingest_message(
            UnifiedMessageEvent(
                msg_id="ob_fu_1", stream_id="qq:group:66", platform="qq", chat_type="group", chat_name="测试群",
                sender_uid="30001", sender_name="小博he", person_id=p.person_id,
                content_text="那是阴影", created_at=now,
            )
        )
        # Simulate zombie _turn_again=True with empty _pending_direct_meta -> MUST still deliver!
        rt.heartflow._turn_again["qq:group:66"] = True
        rt.heartflow._pending_direct_meta.pop("qq:group:66", None)

        async def _decide_apology(msgs, ctx, *, force_must_reply=False, trace_msgs_out=None):
            return (
                PlannerDecision(
                    action="speak",
                    thought="认栽",
                    mood_delta=MoodDelta(valence=-0.05, arousal=0.0, label="认栽"),
                    speech_plan=SpeechPlan(intent="认错", bubbles=["那就是「阴影」，我看岔了"]),
                ),
                '{"action":"speak"}',
            )

        rt.planner.decide = _decide_apology  # type: ignore[method-assign]
        res_fu = await rt.heartflow.process_stream_turn(
            "qq:group:66", trigger_type="followup", direct_person_id=p.person_id, focus_msg_id="ob_fu_1",
        )
        assert res_fu["decision"] == "spoke"
        assert sent_bubbles == ['那就是"阴影"，我看岔了']
        assert rt.self_core.state.mood_label == "认栽"

        # If a newer turn IS genuinely queued in _pending_direct_meta -> dropped AND mood NOT mutated!
        rt.heartflow._pending_direct_meta["qq:group:66"] = {"msg_id": "ob_fu_2"}

        async def _decide_stale(msgs, ctx, *, force_must_reply=False, trace_msgs_out=None):
            return (
                PlannerDecision(
                    action="speak",
                    thought="幻觉心境",
                    mood_delta=MoodDelta(valence=0.1, arousal=0.1, label="未发出的假心境"),
                    speech_plan=SpeechPlan(intent="旧回复", bubbles=["旧草稿"]),
                ),
                '{"action":"speak"}',
            )

        rt.planner.decide = _decide_stale  # type: ignore[method-assign]
        res_st = await rt.heartflow.process_stream_turn(
            "qq:group:66", trigger_type="followup", direct_person_id=p.person_id, focus_msg_id="ob_fu_1",
        )
        assert res_st["decision"] == "silent"
        assert res_st["reason"] == "stale_newer_turn_queued"
        assert rt.self_core.state.mood_label == "认栽"  # NOT overwritten by unsent draft!
    finally:
        await rt.stop()


@pytest.mark.asyncio
async def test_consolidator_person_fact_revision_syncs_v2_without_crashing(tmp_path):
    """Model-issued fact revisions must reach V2 person_facts with the event's visibility.

    Regression for a missing _event_visibility helper: the side-effect pass crashed after
    updating the legacy profile, leaving raw messages unconsolidated for every retry.
    """
    rt = SoulFlowRuntime(tmp_path / "rt_fact_sync")
    await rt.start()
    try:
        sid = "qq:group:90"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="档案同步群")
        person = await rt.persons.upsert_seen("qq", "20001", "阿梨")
        await rt.persons.apply_fact_operations(
            person.person_id,
            [{"op": "add", "tag": "偏好", "fact": "目前住在杭州西湖区"}],
        )
        await rt.persons.upsert_fact(
            person_id=person.person_id,
            category="preference",
            slot_key="interest",
            content="目前住在杭州西湖区",
            visibility="stream:qq:group:90",
            source_stream=sid,
            confidence=0.9,
            require_corroboration=False,
        )
        now = int(time.time() * 1000)
        await rt.consolidator._apply_side_effects(
            {
                "summary": "阿梨告知自己已经搬到上海徐汇工作",
                "person_updates": [
                    {
                        "person_id": person.person_id,
                        "short_gist": "现在住在上海徐汇的阿梨",
                        "fact_ops": [
                            {"op": "replace", "tag": "偏好", "match": "杭州西湖区", "fact": "已搬到上海徐汇工作"}
                        ],
                    }
                ],
            },
            sid=sid,
            chat_type="group",
            msgs=[{"person_id": person.person_id, "is_self": 0, "content_text": "我搬到上海徐汇了", "created_at": now}],
            bot_pids=set(),
            bot_names=set(),
            name_to_pid={},
            recent_eps=[],
            write_hot_episode=False,
        )
        rows = await rt.db.fetchall(
            "SELECT content FROM person_facts WHERE person_id = ? AND status IN ('confirmed', 'tentative')",
            (person.person_id,),
        )
        active_texts = [str(r.get("content") or "") for r in rows]
        assert any("上海徐汇" in t for t in active_texts)
        assert not any("杭州西湖区" in t for t in active_texts)
        assert "上海徐汇" in (await rt.persons.get(person.person_id)).short_gist
    finally:
        await rt.stop()


def test_hot_session_mid_turn_invalidation_never_resurrects_delta_only_window():
    mgr = HotSessionManager(None)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    assert mgr.commit_turn(
        "qq:group:race",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "<history>full first turn</history>"},
        turn_exchange=[{"role": "assistant", "content": '{"action":"silent"}'}],
        last_msg_id="m1",
        seen_msg_ids=["m1"],
        expected_turn_count=0,
    )
    sess, _ = mgr.prepare_turn(
        "qq:group:race",
        chat_type="group",
        system_hash="",
        recent_msg_ids=["m1", "m2"],
    )
    assert sess is not None and sess.turn_count == 1
    old_session_id = sess.session_id
    delta_user = {"role": "user", "content": "<delta_messages>only new line</delta_messages>"}
    delta_exchange = [{"role": "assistant", "content": '{"action":"speak"}'}]

    # Invalidation while the planner is thinking (recall/diary compaction/prompt edit):
    # the late commit must be dropped instead of creating [system, delta-only, assistant].
    mgr.invalidate("qq:group:race", reason="test_mid_turn")
    assert mgr.commit_turn(
        "qq:group:race",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg=delta_user,
        turn_exchange=delta_exchange,
        last_msg_id="m2",
        seen_msg_ids=["m2"],
        expected_turn_count=1,
        expected_session_id=old_session_id,
    ) is False
    assert mgr.get("qq:group:race") is None

    # ABA guard: a fresh session may reuse the same turn_count; the old session id still loses.
    assert mgr.commit_turn(
        "qq:group:race",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "<history>fresh cold context</history>"},
        turn_exchange=delta_exchange,
        last_msg_id="m2",
        seen_msg_ids=["m2"],
        expected_turn_count=0,
    )
    fresh = mgr.get("qq:group:race")
    assert fresh is not None and fresh.session_id != old_session_id and fresh.turn_count == 1
    assert mgr.commit_turn(
        "qq:group:race",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg=delta_user,
        turn_exchange=delta_exchange,
        last_msg_id="m3",
        seen_msg_ids=["m3"],
        expected_turn_count=1,
        expected_session_id=old_session_id,
    ) is False
    assert mgr.get("qq:group:race").session_id == fresh.session_id
    assert mgr.get("qq:group:race").messages[1]["content"] == "<history>fresh cold context</history>"


@pytest.mark.asyncio
async def test_person_fact_revisions_stay_coherent_across_scopes_and_keep_old_fact_on_rejected_replace(tmp_path):
    rt = SoulFlowRuntime(tmp_path / "rt_fact_scope")
    await rt.start()
    try:
        sid = "qq:group:91"
        await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="隐私边界群")
        p = await rt.persons.upsert_seen("qq", "20003", "阿然")
        await rt.persons.upsert_fact(
            person_id=p.person_id,
            category="preference",
            slot_key="interest",
            content="喜欢喝奶茶",
            visibility=f"stream:{sid}",
            source_stream=sid,
            confidence=0.9,
            require_corroboration=False,
        )
        await rt.persons.upsert_fact(
            person_id=p.person_id,
            category="preference",
            slot_key="interest",
            content="喜欢喝奶茶的猫",
            visibility=f"private:{p.person_id}",
            source_stream=f"qq:private:{p.person_id}",
            confidence=0.9,
            require_corroboration=False,
        )
        ctx_group = ToolContext(
            stream_id=sid,
            platform="qq",
            chat_type="group",
            sender_uid="20003",
            person_id=p.person_id,
            is_owner=False,
        )
        res = await rt.tools.execute(
            "person_note_update",
            {
                "person_id": p.person_id,
                "action": "replace",
                "fact_tag": "偏好",
                "old_fact_match": "奶茶",
                "append_fact": "现在改喝黑咖啡",
            },
            ctx_group,
            enforce_context_filter=False,
        )
        assert res["ok"] is True and res["v2_revised"] == 1
        rows = await rt.db.fetchall(
            "SELECT content, visibility FROM person_facts WHERE person_id = ? AND status IN ('confirmed', 'tentative')",
            (p.person_id,),
        )
        stream_active = [r["content"] for r in rows if r["visibility"] == f"stream:{sid}"]
        private_active = [r["content"] for r in rows if r["visibility"] == f"private:{p.person_id}"]
        assert any("黑咖啡" in c for c in stream_active)
        assert not any("喝奶茶" in c for c in stream_active)
        # The same correction is propagated to the private copy, but stays private: no split identity.
        assert private_active == ["现在改喝黑咖啡"]

        # Owner-edited third-party preferences stay shared, not siloed to the current console/DM.
        web_target = await rt.persons.upsert_seen("qq", "20004", "小周")
        ctx_web = ToolContext(
            stream_id="web:main", platform="web", chat_type="web",
            sender_uid="owner", person_id="p_owner", is_owner=True,
        )
        res_web = await rt.tools.execute(
            "person_note_update",
            {"person_id": web_target.person_id, "action": "add", "fact_tag": "偏好", "append_fact": "喜欢喝冰美式"},
            ctx_web,
            enforce_context_filter=False,
        )
        assert res_web["ok"] is True
        web_rows = await rt.db.fetchall(
            "SELECT visibility FROM person_facts WHERE person_id = ? AND status IN ('confirmed', 'tentative')",
            (web_target.person_id,),
        )
        assert [r["visibility"] for r in web_rows] == ["global"]

        owner = await rt.persons.upsert_seen("qq", "30001", "主人", is_owner=True)
        private_target = await rt.persons.upsert_seen("qq", "20005", "阿梨")
        ctx_private = ToolContext(
            stream_id="qq:private:30001", platform="qq", chat_type="private",
            sender_uid="30001", person_id=owner.person_id, is_owner=True,
        )
        res_priv = await rt.tools.execute(
            "person_note_update",
            {"person_id": private_target.person_id, "action": "add", "fact_tag": "偏好", "append_fact": "喜欢打羽毛球"},
            ctx_private,
            enforce_context_filter=False,
        )
        assert res_priv["ok"] is True
        priv_rows = await rt.db.fetchall(
            "SELECT visibility FROM person_facts WHERE person_id = ? AND status IN ('confirmed', 'tentative')",
            (private_target.person_id,),
        )
        assert [r["visibility"] for r in priv_rows] == ["global"]

        # A rejected tiny replacement must not retire the existing validated fact first.
        old_fid = await rt.persons.upsert_fact(
            person_id=private_target.person_id,
            category="personality",
            slot_key="trait:冷淡",
            content="平时高冷不爱理人",
            visibility=f"stream:{sid}",
            source_stream=sid,
            confidence=0.9,
            require_corroboration=False,
        )
        bad = await rt.persons.revise_v2_fact(
            private_target.person_id,
            action="replace",
            fact_tag="性格",
            old_match="高冷",
            new_text="啊",
            visibility=f"stream:{sid}",
            source_stream=sid,
        )
        assert bad["ok"] is False and bad["changed"] == 0
        old_row = await rt.db.fetchone("SELECT status FROM person_facts WHERE fact_id = ?", (old_fid,))
        assert old_row["status"] == "confirmed"
        good = await rt.persons.revise_v2_fact(
            private_target.person_id,
            action="replace",
            fact_tag="性格",
            old_match="高冷",
            new_text="其实很爱凑热闹，只是慢热",
            visibility=f"stream:{sid}",
            source_stream=sid,
        )
        assert good["ok"] is True and good["changed"] == 1 and good["fact_id"] != old_fid
        personality_rows = await rt.db.fetchall(
            "SELECT content FROM person_facts WHERE person_id = ? AND category = 'personality' "
            "AND status IN ('confirmed', 'tentative')",
            (private_target.person_id,),
        )
        assert [r["content"] for r in personality_rows] == ["其实很爱凑热闹，只是慢热"]
    finally:
        await rt.stop()


def test_bot_template_heuristic_ignores_quoted_bot_text():
    from app.brain.social_outcome import looks_like_bot_template_message

    assert looks_like_bot_template_message("还剩 4 次机会。") is True
    assert looks_like_bot_template_message("刚才没人回复我，本局结束，答案是李箱") is True
    # A human replying to (quoting) a bot warning is not herself a bot.
    assert looks_like_bot_template_message("[引用:ob_123 “还剩 4 次机会。”] 哈哈哈这题我会") is False
    assert looks_like_bot_template_message("我先发/你看下这个链接") is False


@pytest.mark.asyncio
async def test_planner_defaults_quote_to_focus_message_when_model_omits_reply_id(tmp_path):
    """Structured Planner JSON omitted reply_to_msg_id and QQ replies lost their quote."""
    from app.brain.planner import CognitivePlanner
    from app.config import ConfigManager
    from app.plugins.registry import ToolContext, ToolRegistry

    class _SeqRouter:
        def __init__(self, payloads):
            self.payloads = list(payloads)

        def is_ready(self, role: str) -> bool:
            return True

        def resolve_provider(self, role: str):
            return None

        async def complete(self, role, messages, **kwargs):
            return LLMResponse(content=self.payloads.pop(0))

    cm = ConfigManager(tmp_path)
    router = _SeqRouter([
        "嗯",
        "[to:ob_90000002] 知道",
    ])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    ctx = ToolContext(
        stream_id="qq:group:42",
        platform="qq",
        chat_type="group",
        sender_uid="20001",
        person_id="p_test",
        trigger_type="at_mention",
        focus_msg_id="ob_12345678",
    )
    msgs = [{"role": "user", "content": "在吗"}]
    dec, _ = await planner.decide(msgs, ctx)
    assert dec.speech_plan is not None and dec.speech_plan.reply_to_msg_id == "ob_12345678"

    dec2, _ = await planner.decide(msgs, ctx)
    assert dec2.speech_plan is not None and dec2.speech_plan.reply_to_msg_id == "ob_90000002"
