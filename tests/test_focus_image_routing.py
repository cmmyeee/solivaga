"""认知瘦身后的聚焦图路由：只保留硬关联图。

新口径（2026-12-20）：
  a) 目标消息自己带的图；
  b) 目标消息显式引用的那条消息里的图；
  c) 同一发言人紧邻 target 的上一条消息里带的图。
其余靠「你看 / 上面 / 认识 / 这张」词表或跨人时间窗捞旧图的行为全部拆除；
历史图仍以 #img_xxx 留在对话行里，模型想看就自己调 vision_read。
"""

from __future__ import annotations

import io
import time

from PIL import Image

from app.brain.focus_images import pick_target_idx, plain_text, resolve_focus_images
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager, ProviderConfig, RolesConfig
from app.memory.recall import RecallBundle
from app.schemas import ChatStreamState, SelfState
from app.sensory.image_cache import ImageCache

NOW = int(time.time() * 1000)


def _msg(mid, text, *, pid="p_1", name="小明", ago=0, is_self=False, at_bot=False):
    return {
        "msg_id": mid,
        "created_at": NOW - ago,
        "is_self": is_self,
        "sender_name": "SoulBot" if is_self else name,
        "person_id": "SELF" if is_self else pid,
        "is_at_bot": at_bot,
        "content_text": text,
    }


def _cm(tmp_path) -> ConfigManager:
    cm = ConfigManager(tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot，松弛随性的网友。", encoding="utf-8")
    cm.models.providers = [ProviderConfig(id="m", base_url="http://mock", api_key="k", model="m")]
    cm.models.roles = RolesConfig(planner="m")
    return cm


def _cache(tmp_path, *, count=1, stream_id="qq:group:1"):
    ic = ImageCache(tmp_path / "data" / "images")
    ids: list[str] = []
    for i in range(count):
        buf = io.BytesIO()
        Image.new("RGB", (48, 48), (90 + i * 40, 130, 200)).save(buf, format="JPEG")
        rec = ic.save(buf.getvalue(), "image/jpeg", stream_id=stream_id, msg_id=f"m_img{i}")
        assert rec is not None
        ids.append(rec.image_id)
    return ic, ids


# ---------------------------------------------------------------- 纯函数层


def test_passersby_image_never_becomes_focus():
    msgs = [
        _msg("m1", "[图片#img_aaaaaaaa1111]", pid="p_9", name="路人", ago=40_000),
        _msg("m2", "今晚吃啥", pid="p_2", name="小美", ago=10_000, at_bot=True),
    ]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m2"), None)
    assert focus.ids == []
    assert focus.mode == "text_only"


def test_immediate_prev_same_sender_image_is_attached():
    msgs = [
        _msg("m1", "[图片#img_aaaaaaaa1111]", pid="p_1", ago=50_000),
        _msg("m2", "认识吗", pid="p_1", ago=20_000, at_bot=True),
    ]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m2"), None)
    assert focus.ids == ["img_aaaaaaaa1111"]
    assert "same_sender_prev" in focus.reason


def test_cross_interjection_breaks_hard_link():
    """中间夹了别人一句，就不再是「紧邻上一条」；不再跨时间窗回捞同人旧图。"""
    msgs = [
        _msg("m1", "[图片#img_aaaaaaaa1111]", pid="p_1", ago=50_000),
        _msg("m2", "哎你们看我刚买的", pid="p_3", name="插话哥", ago=40_000),
        _msg("m3", "认识吗", pid="p_1", ago=20_000, at_bot=True),
    ]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m3"), None)
    assert focus.ids == []
    assert focus.mode == "text_only"


def test_word_reference_no_longer_fetches_old_image():
    """「这啥东西啊」之类的视觉指代词表已拆：不同发言人、无显式引用 → 不附原图。"""
    msgs = [
        _msg("m1", "[图片#img_cccccccc3333]", pid="p_5", name="晒图的", ago=60_000),
        _msg("m2", "这啥东西啊", pid="p_1", ago=3_000, at_bot=True),
    ]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m2"), None)
    assert focus.ids == []
    assert focus.mode == "text_only"


def test_quoted_old_image_is_attached_even_outside_window():
    msgs = [_msg("m1", "[引用:m0 那张图] 这谁啊", pid="p_1", at_bot=True)]
    quote_map = {
        "m0": {
            "msg_id": "m0",
            "created_at": NOW - 3_600_000,
            "person_id": "p_4",
            "sender_name": "老图",
            "content_text": "[图片#img_bbbbbbbb2222]",
        }
    }
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m1"), quote_map)
    assert focus.ids == ["img_bbbbbbbb2222"]
    assert "quoted" in focus.reason


def test_long_text_with_image_is_attached():
    long_text = "我昨天在B站看到一个特别离谱的整活视频，讲的是用大模型给自己写简历，然后投了三百家公司"
    msgs = [_msg("m1", f"[图片#img_aaaaaaaa1111] {long_text}", pid="p_1", at_bot=True)]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m1"), None)
    assert focus.ids == ["img_aaaaaaaa1111"]
    assert plain_text(f"[图片#img_aaaaaaaa1111] {long_text}") == long_text


# ---------------------------------------------------------------- Planner 集成


def _planner(tmp_path, msgs, *, ic, quote_map=None, focus_msg_id=""):
    pb = PromptBuilder(_cm(tmp_path), image_cache=ic)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="水群")
    return pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs,
        trigger_type="at_mention",
        quote_map=quote_map,
        focus_msg_id=focus_msg_id,
        image_cache=ic,
    )


def test_planner_text_only_turn_has_no_focus_mode_sermon(tmp_path):
    ic, _ids = _cache(tmp_path, count=1)
    msgs = [
        _msg("m1", f"[图片#{_ids[0]}]", pid="p_9", name="路人", ago=40_000),
        _msg("m2", "今晚吃啥", pid="p_2", name="小美", ago=10_000, at_bot=True),
    ]
    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m2")
    user = built[-1]["content"]
    assert isinstance(user, str), "没聚焦图就不该拼多模态 content"
    assert "焦点类型" not in user
    assert "假装看过图" not in user
    assert "<turn>" not in user, "常规对话无工程硬事实时应彻底省略 <turn>"


def test_planner_target_own_image_is_attached(tmp_path):
    ic, ids = _cache(tmp_path, count=1)
    msgs = [_msg("m1", f"[图片#{ids[0]}] 这张图里啥", pid="p_1", at_bot=True)]
    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m1")
    user = built[-1]["content"]
    assert isinstance(user, list)
    urls = [p["image_url"]["url"] for p in user if p.get("type") == "image_url"]
    assert len(urls) == 1
    assert "焦点类型" not in str(user[0])
    # 新口径：图片原位内联，锚点是极简中性 [#img_xxx]（不再有「附图 · 高清原图已附…」大喇叭文案）
    assert any(f"[#{ids[0]}]" in str(p.get("text") or "") for p in user if p.get("type") == "text")


def test_explicit_text_quote_does_not_pull_old_sticker_across_turns(tmp_path):
    """复现 11-25 群聊事故：引用的纯文字没有图 → 不附旧动画表情。"""
    ic, ids = _cache(tmp_path, count=1)
    stk_id = ids[0]
    ic.update_summary(stk_id, "黑发长角动漫女孩举牌写着祝，左侧竖排黑字回应了你的消息")
    msgs = [
        _msg("m_stk", f"[图片:[动画表情]] [图片#{stk_id}]", pid="p_x", name="小博he", ago=81_000),
        _msg("m_s1", "发群里还不让人说啊", pid="SELF", is_self=True, ago=76_000),
        _msg("m_q1", "[引用:m_s1 “发群里还不让人说啊”] [@我] 这群是你的吗", pid="p_x", name="小博he", ago=67_000, at_bot=True),
        _msg("m_s2", "说两句就急", pid="SELF", is_self=True, ago=42_000),
        _msg("m_q2", "[引用:m_s2 “说两句就急”] [@我] 你从哪看出来的", pid="p_x", name="小博he", ago=0, at_bot=True),
    ]
    focus = resolve_focus_images(msgs, pick_target_idx(msgs, "m_q2", "p_x"), None)
    assert focus.ids == []
    assert focus.mode == "text_only"

    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m_q2")
    user = built[-1]["content"]
    assert isinstance(user, str), "纯文字引用回合不该附带原图"
    assert "焦点类型" not in user
    assert "回应了你的消息" not in user, "旧动画表情速记不该在纯文字引用回合透进前图速记"


def test_immediate_same_turn_sticker_is_still_visible(tmp_path):
    ic, ids = _cache(tmp_path, count=1)
    stk_id = ids[0]
    msgs1 = [
        _msg("m1", f"[图片:[动画表情]] [图片#{stk_id}]", pid="p_x", name="小博he", ago=10_000),
        _msg("m2", "笑死", pid="p_x", name="小博he", ago=2_000, at_bot=True),
    ]
    focus1 = resolve_focus_images(msgs1, pick_target_idx(msgs1, "m2", "p_x"), None)
    assert focus1.ids == [stk_id]
    assert "same_sender_prev" in focus1.reason
    built = _planner(tmp_path, msgs1, ic=ic, focus_msg_id="m2")
    user = built[-1]["content"]
    assert isinstance(user, list)
    assert any(p.get("type") == "image_url" for p in user)


def test_old_private_stickers_never_pile_up():
    msgs = [
        _msg("p1", "[图片:[动画表情]] [图片#img_111111111111|GIF动图·61帧·1.2秒]", pid="p_alice", name="Alice", ago=240_000),
        _msg("s1", "笑出残影了", pid="SELF", is_self=True, ago=232_000),
        _msg("p2", "你觉得怎么说话算有情商", pid="p_alice", name="Alice", ago=80_000),
        _msg("s2", "大概是别人递台阶就顺着下吧", pid="SELF", is_self=True, ago=72_000),
        _msg("p3", "行", pid="p_alice", name="Alice", ago=10_000),
    ]
    idx = pick_target_idx(msgs, "p3")
    fi = resolve_focus_images(msgs[: idx + 1], idx, None)
    assert fi.ids == []


async def test_self_core_recovers_faster_from_negative_mood(tmp_path):
    from app.brain.self_core import SelfCore
    from app.db.sqlite import Database
    from app.schemas import MoodDelta

    db = Database(tmp_path / "mood.sqlite")
    await db.connect()
    try:
        sc = SelfCore(db)
        await sc.load()
        sc.state.mood_valence = -1.0
        st = await sc.apply_delta(MoodDelta(valence=0.15, arousal=-0.1, label="松弛"))
        assert st.mood_valence > -0.65
        sc.state.mood_valence = 0.0
        st2 = await sc.apply_delta(MoodDelta(valence=-0.9, arousal=0.3, label="烦"))
        assert st2.mood_valence >= -0.30
    finally:
        await db.close()


def test_older_unattached_image_requests_lazy_summary_but_focus_image_does_not(tmp_path):
    ic, ids = _cache(tmp_path, count=1)
    calls: list[tuple[str, str]] = []
    ic.set_summary_requester(lambda image_id, stream_id: calls.append((image_id, stream_id)) or True)
    msgs = [
        _msg("m1", f"[图片#{ids[0]}]", pid="p_1", ago=40_000),
        _msg("m2", "今晚吃啥", pid="p_2", ago=10_000, at_bot=True),
    ]
    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m2")
    assert calls == [(ids[0], "qq:group:1")]
    assert isinstance(built[-1]["content"], str)

    calls.clear()
    ic_focus, ids_focus = _cache(tmp_path / "focus", count=1)
    ic_focus.set_summary_requester(lambda image_id, stream_id: calls.append((image_id, stream_id)) or True)
    focus_msgs = [_msg("m1", f"[图片#{ids_focus[0]}] 这张图里啥", at_bot=True)]
    built_focus = _planner(tmp_path, focus_msgs, ic=ic_focus, focus_msg_id="m1")
    assert isinstance(built_focus[-1]["content"], list)
    assert calls == [], "直接附原图的焦点消息不应再请求后台 VLM"
