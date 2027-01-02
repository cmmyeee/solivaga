"""Batch 1/2 回归：时间线内联图片、按来源分级缩放、热窗口选择性留存、群聊跨场温和换窗、表情包去重。"""
from __future__ import annotations

import io
import json
import re
from types import SimpleNamespace
from typing import Any

from PIL import Image

from app.brain.focus_images import resolve_focus_images
from app.brain.hot_session import HotSessionManager, hash_system_prompt
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager
from app.memory.recall import RecallBundle
from app.plugins.meme_vault import MemeVault
from app.schemas import ChatStreamState, SelfState
from app.sensory.image_cache import ImageCache

NOW = 1_760_000_000_000


def _cm(tmp_path):
    cm = ConfigManager(tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot，松弛随性的网友。", encoding="utf-8")
    return cm


def _png(w: int = 48, h: int = 48, color=(120, 160, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _cache(tmp_path, count: int = 1, stream_id: str = "qq:group:1"):
    ic = ImageCache(tmp_path / "data" / "images")
    ids: list[str] = []
    for i in range(count):
        rec = ic.save(_png(48, 48, (90 + i * 40, 130, 200)), "image/png", stream_id=stream_id, msg_id=f"m_img{i}")
        assert rec is not None
        ids.append(rec.image_id)
    return ic, ids


def _msg(mid, text, *, pid="p_a", name="群友A", ts=NOW, is_self=False, at_bot=False):
    return {
        "msg_id": mid,
        "created_at": ts,
        "is_self": is_self,
        "sender_name": "我" if is_self else name,
        "person_id": "SELF" if is_self else pid,
        "is_at_bot": at_bot,
        "content_text": text,
    }


def _planner(tmp_path, msgs, *, ic, focus_msg_id="", quote_map=None, **kw):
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
        **kw,
    )


def _full_text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text")


def _split_at_image(content):
    idx = next(i for i, p in enumerate(content) if isinstance(p, dict) and p.get("type") == "image_url")
    before = "\n".join(
        str(p.get("text") or "") for p in content[:idx] if isinstance(p, dict) and p.get("type") == "text"
    )
    after = "\n".join(
        str(p.get("text") or "") for p in content[idx + 1 :] if isinstance(p, dict) and p.get("type") == "text"
    )
    return idx, before, after


def _count_images(content) -> int:
    if not isinstance(content, list):
        return 0
    return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")


# --------------------------------------------------------------------------- 1. 时间线内联


def test_cold_prompt_interleaves_image_at_its_timeline_line(tmp_path):
    ic, ids = _cache(tmp_path, 1)
    iid = ids[0]
    msgs = [
        _msg("m1", f"[图片#{iid}]", ts=NOW - 5_000),
        _msg("m2", "我适合做Alice的妈妈吗", ts=NOW, at_bot=True),
    ]
    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m2")
    content = built[-1]["content"]
    assert isinstance(content, list), "有聚焦图时 user_content 应为 multipart"
    _idx, before, after = _split_at_image(content)
    assert "#1 " in before, "发图那一行应在图片之前"
    assert "我适合做Alice的妈妈吗" not in before
    assert "#2 " in after and "我适合做Alice的妈妈吗" in after, "提问文字应排在图片之后"
    assert "[#1 " not in after
    full = _full_text(content)
    for banned in (
        "看完附图后",
        "高清原图已附，直接看原图，勿轻信旧文字速记",
        "【本轮直传原图】",
    ):
        assert banned not in full


def test_hot_delta_puts_same_sender_prev_image_before_new_text_line(tmp_path):
    ic, ids = _cache(tmp_path, 1)
    iid = ids[0]
    msgs = [
        _msg("m1", f"[图片#{iid}]", ts=NOW - 5_000),
        _msg("m2", "我适合做Alice的妈妈吗", ts=NOW, at_bot=True),
    ]
    built = _planner(
        tmp_path, msgs, ic=ic, focus_msg_id="m2",
        hot_since_msg_id="m1", hot_msg_index_map={1: "m1"},
    )
    content = built[-1]["content"]
    assert isinstance(content, list)
    full = _full_text(content)
    assert "<delta_messages>" in full
    _idx, before, after = _split_at_image(content)
    assert "我适合做Alice的妈妈吗" not in before, "跨热轮的图必须排在新的文字行之前"
    assert "上条附图" in before
    assert "我适合做Alice的妈妈吗" in after


def test_hot_delta_puts_quoted_old_image_right_below_target_line(tmp_path):
    ic, ids = _cache(tmp_path, 1)
    iid = ids[0]
    msgs = [
        _msg("m0", f"[图片#{iid}]", pid="p_x", ts=NOW - 100_000),
        _msg("m1", "嗯", pid="p_x", ts=NOW - 90_000),
        _msg("m2", "看了", pid="SELF", ts=NOW - 80_000, is_self=True),
        _msg("m3", "[引用:m0 “看这个”] 这是什么", pid="p_x", ts=NOW, at_bot=True),
    ]
    built = _planner(
        tmp_path, msgs, ic=ic, focus_msg_id="m3",
        hot_since_msg_id="m2", hot_msg_index_map={1: "m0", 2: "m1", 3: "m2"},
    )
    content = built[-1]["content"]
    assert isinstance(content, list)
    _idx, before, after = _split_at_image(content)
    assert "这是什么" in before, "引用行本身在图片之前"
    assert "所引消息原图" in before
    assert before.index("这是什么") < before.index("所引消息原图"), "引用原图应贴在目标行正下方"
    assert "这是什么" not in after


def test_same_sender_prev_time_boundaries():
    def prev_msg(iid, *, sticker=False, ts=NOW - 10_000):
        txt = f"[图片:[动画表情]] [图片#{iid}]" if sticker else f"[图片#{iid}]"
        return _msg("m1", txt, ts=ts)

    target = _msg("m2", "看看", ts=NOW)
    # 普通图：<= 180s 附，> 180s 不附
    f_ok = resolve_focus_images([prev_msg("img_aaaaaaaa1111", ts=NOW - 180_000), target], 1, None)
    assert f_ok.ids == ["img_aaaaaaaa1111"]
    f_no = resolve_focus_images([prev_msg("img_aaaaaaaa1111", ts=NOW - 180_001), target], 1, None)
    assert f_no.ids == []
    # 动画表情：<= 45s 附，> 45s 不附
    s_ok = resolve_focus_images(
        [prev_msg("img_bbbbbbbb2222", sticker=True, ts=NOW - 45_000), target], 1, None
    )
    assert s_ok.ids == ["img_bbbbbbbb2222"]
    s_no = resolve_focus_images(
        [prev_msg("img_bbbbbbbb2222", sticker=True, ts=NOW - 45_001), target], 1, None
    )
    assert s_no.ids == []
    # 来源元数据：只靠 same_sender_prev 进来的图要带来源与原始消息号
    assert f_ok.id_meta["img_aaaaaaaa1111"]["sources"] == {"same_sender_prev"}
    assert f_ok.id_meta["img_aaaaaaaa1111"]["is_sticker"] is False
    assert f_ok.id_to_msg_id["img_aaaaaaaa1111"] == "m1"
    assert s_ok.id_meta["img_bbbbbbbb2222"]["is_sticker"] is True


def test_prompt_scales_by_source_and_marks_only_info_images_retainable(tmp_path):
    ic, ids = _cache(tmp_path, 2)
    real, sticker = ids
    calls: list[tuple[str, int]] = []

    class _Spy:
        def prepare_for_model(self, iid, *, max_edge=1280, prefer_jpeg=True):
            calls.append((iid, int(max_edge)))
            return ic.prepare_for_model(iid, max_edge=max_edge, prefer_jpeg=prefer_jpeg)

        def __getattr__(self, name):
            return getattr(ic, name)

    spy = _Spy()
    msgs = [
        _msg("m1", f"[图片:[动画表情]] [图片#{sticker}]", ts=NOW - 5_000),
        _msg("m2", f"[图片#{real}] 这张图里啥", ts=NOW, at_bot=True),
    ]
    hot_meta: dict[str, Any] = {}
    built = _planner(tmp_path, msgs, ic=spy, focus_msg_id="m2", hot_meta_out=hot_meta)
    content = built[-1]["content"]
    assert _count_images(content) == 2
    assert (real, 1024) in calls, "目标/引用图且非纯动画表情 → 1024"
    assert (sticker, 640) in calls, "顺手表情包 → 640"
    assert hot_meta["retainable_image_ids"] == [real]
    assert sticker not in hot_meta["retainable_image_ids"]


# --------------------------------------------------------------------------- 2. 热窗口选择性留存


def _hf_cfg(**kw):
    hf = SimpleNamespace(hot_session_max_tokens=50000, hot_session_max_turns=0, hot_session_max_retained_images=4, **kw)
    return SimpleNamespace(app=SimpleNamespace(heartflow=hf))


def _mm_user(ids, *, text: str = "<history>\n【近期对话】\n[#1 群友A: 发图]") -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for iid in ids:
        content.append({"type": "text", "text": f"\n[#{iid}]"})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}})
    return {"role": "user", "content": content}


def _commit(mgr, sid, user_msg, *, now=NOW, retainable=None, chat_type="group", last="m2", thought="刚才聊的那件事"):
    kwargs: dict[str, Any] = {}
    if retainable is not None:
        kwargs["retainable_image_ids"] = retainable
    return mgr.commit_turn(
        sid,
        chat_type=chat_type,
        system_msg={"role": "system", "content": "sys"},
        system_hash=hash_system_prompt("sys"),
        user_msg=user_msg,
        turn_exchange=[{"role": "assistant", "content": "ok"}],
        last_msg_id=last,
        seen_msg_ids=[last],
        now_ms=now,
        thought_summary=thought,
        **kwargs,
    )


def test_commit_keeps_only_retainable_info_images_and_never_rewrites_old_turns():
    real, sticker = "img_aaaaaaaa1111", "img_bbbbbbbb2222"
    mgr = HotSessionManager(_hf_cfg())
    assert _commit(mgr, "qq:group:1", _mm_user([real, sticker]), retainable=[real]) is True
    sess = mgr.get("qq:group:1")
    assert sess is not None
    assert sess.retained_image_ids == {real}
    assert sess.retained_image_count == 1
    first = sess.messages[1]
    assert _count_images(first["content"]) == 1
    full = _full_text(first["content"])
    assert sticker in full, "降级为轻存根后仍保留 #img 锚点与说明"
    assert "已看过，为省流略去原图" in full
    snapshot = json.dumps(first, ensure_ascii=False, sort_keys=True)

    # 下一轮提交绝不改写前一轮消息字节（KV-Cache 前缀不可变）
    assert _commit(mgr, "qq:group:1", _mm_user([real]), now=NOW + 5_000, retainable=[], last="m3") is True
    assert json.dumps(sess.messages[1], ensure_ascii=False, sort_keys=True) == snapshot


def test_commit_empty_retainable_downgrades_all_but_legacy_none_keeps_all():
    real = "img_aaaaaaaa1111"
    mgr = HotSessionManager(_hf_cfg())
    assert _commit(mgr, "qq:group:1", _mm_user([real]), retainable=[]) is True
    sess = mgr.get("qq:group:1")
    assert sess is not None
    assert sess.retained_image_count == 0 and not sess.retained_image_ids
    assert _count_images(sess.messages[1]["content"]) == 0
    assert isinstance(sess.messages[1]["content"], str), "全部降级为轻存根时应扁平化为纯字符串"
    assert real in sess.messages[1]["content"]

    legacy = HotSessionManager(_hf_cfg())
    assert _commit(legacy, "qq:group:1", _mm_user([real])) is True
    sess2 = legacy.get("qq:group:1")
    assert sess2 is not None and sess2.retained_image_count == 1
    assert real in sess2.retained_image_ids


# --------------------------------------------------------------------------- 3. 群聊跨场温和换窗


def _seed_group_turns(mgr, sid, n, *, chat_type="group", t0=NOW):
    last = ""
    for i in range(n):
        assert _commit(
            mgr, sid, {"role": "user", "content": f"u{i}"},
            now=t0 + i * 1000, chat_type=chat_type, last=f"m{i}",
        )
        last = f"m{i}"
    return last, t0 + (n - 1) * 1000


def test_group_topic_gap_rollover_matches_between_prepare_and_will_continue():
    mgr = HotSessionManager(
        _hf_cfg(
            hot_session_ttl_sec=7200,
            hot_session_group_topic_gap_sec=1800,
            hot_session_group_topic_gap_min_turns=6,
        )
    )
    sid = "qq:group:9"
    last, last_ts = _seed_group_turns(mgr, sid, 6)
    gap_now = last_ts + 1_800_000
    assert mgr.will_continue_hot(sid, chat_type="group", recent_msg_ids=[last], now_ms=gap_now) is False
    sess, handover = mgr.prepare_turn(
        sid, chat_type="group", system_hash=hash_system_prompt("sys"), recent_msg_ids=[last], now_ms=gap_now
    )
    assert sess is None
    assert "思路衔接" in handover, "温和换窗应带两行 handover_note"
    assert mgr.get(sid) is None


def test_group_topic_gap_not_triggered_below_thresholds_and_private_unaffected():
    # 静默 < 30 分钟：继续命中
    mgr = HotSessionManager(
        _hf_cfg(hot_session_group_topic_gap_sec=1800, hot_session_group_topic_gap_min_turns=6)
    )
    sid = "qq:group:9"
    last, last_ts = _seed_group_turns(mgr, sid, 6)
    assert mgr.will_continue_hot(sid, chat_type="group", recent_msg_ids=[last], now_ms=last_ts + 1_799_000) is True
    sess, _h = mgr.prepare_turn(
        sid, chat_type="group", system_hash=hash_system_prompt("sys"), recent_msg_ids=[last], now_ms=last_ts + 1_799_000
    )
    assert sess is not None

    # 轮数 < 6：即使静默 30 分钟也不换窗
    mgr2 = HotSessionManager(
        _hf_cfg(hot_session_group_topic_gap_sec=1800, hot_session_group_topic_gap_min_turns=6)
    )
    last2, ts2 = _seed_group_turns(mgr2, "qq:group:8", 3)
    assert mgr2.will_continue_hot("qq:group:8", chat_type="group", recent_msg_ids=[last2], now_ms=ts2 + 1_800_000) is True

    # 私聊静默 40 分钟（< 2h TTL）仍继续命中，不受群聊阈值影响
    mgr3 = HotSessionManager(
        _hf_cfg(hot_session_ttl_sec=7200, hot_session_group_topic_gap_sec=1800, hot_session_group_topic_gap_min_turns=6)
    )
    last3, ts3 = _seed_group_turns(mgr3, "qq:private:7", 6, chat_type="private")
    assert mgr3.will_continue_hot("qq:private:7", chat_type="private", recent_msg_ids=[last3], now_ms=ts3 + 2_400_000) is True


# --------------------------------------------------------------------------- 4. 表情包去重


def test_sticker_hints_exclude_palette_ids_and_palette_ids_match_rendered_palette(tmp_path):
    cfg = ConfigManager(tmp_path)
    mv = MemeVault(tmp_path / "memes", config=cfg)
    r1, _ = mv.save_meme_bytes(_png(64, 64, (200, 10, 10)), description="竖中指回怼", tags=["回怼", "嘲讽"], source="uploaded")
    r2, _ = mv.save_meme_bytes(_png(64, 64, (10, 200, 10)), description="流汗无语", tags=["无语", "流汗"], source="uploaded")
    palette = mv.render_palette_block(limit=12)
    ids = mv.palette_meme_ids(limit=12)
    assert ids == set(re.findall(r"m_[0-9a-f]+", palette))
    assert r1.meme_id in ids and r2.meme_id in ids
    # 常驻 palette 快照渲染完之后才上传的新表情：不在常驻清单里，可按话题补充
    r3, _ = mv.save_meme_bytes(_png(64, 64, (10, 10, 200)), description="震惊狗狗", tags=["震惊"], source="uploaded")

    # 已常驻 palette 的表情不再重复出现在【可用表情包】
    hints = mv.list_sticker_hints(limit=4, with_ids=True, query_text="回怼 嘲讽 无语 流汗", mood_label="", exclude_ids=ids)
    for iid in ids:
        assert iid not in hints
    # 没有额外匹配 → 直接空串（不塞重复菜单）
    assert hints == ""

    # 不在常驻清单里的新表情仍可按话题补充
    hints2 = mv.list_sticker_hints(limit=4, with_ids=True, query_text="震惊", mood_label="", exclude_ids=ids)
    assert r3.meme_id in hints2
    # 不传 exclude_ids 时保持旧行为（仍可出现常驻表情）
    hints3 = mv.list_sticker_hints(limit=12, with_ids=True, query_text="回怼")
    assert r1.meme_id in hints3


# --------------------------------------------------------------------------- 5. 审核补强回归


def test_hot_delta_multiline_preserves_order_before_same_sender_prev_image(tmp_path):
    """P1 回归：delta_lines 有多条消息且 tidx > 0 时，前面的别人发言必须仍在跨热轮附图之前。"""
    ic, ids = _cache(tmp_path, 1)
    iid = ids[0]
    msgs = [
        _msg("m1", f"[图片#{iid}]", pid="p_a", name="群友A", ts=NOW - 10_000),
        _msg("m2", "我适合做Alice的妈妈吗", pid="p_a", name="群友A", ts=NOW - 5_000, at_bot=True),
        _msg("m3", "哈哈先插一句", pid="p_b", name="群友B", ts=NOW - 1_000),
    ]
    # 故意把 m0 放在 delta 头部且 focus 落在第 2 行（tidx=1）
    msgs_multi = [
        _msg("m0", "前情", pid="p_b", name="群友B", ts=NOW - 20_000),
        _msg("m1", "路人先聊一句", pid="p_b", name="群友B", ts=NOW - 15_000),
        _msg("m2", f"[图片#{iid}]", pid="p_a", name="群友A", ts=NOW - 10_000),
        _msg("m3", "我适合做Alice的妈妈吗", pid="p_a", name="群友A", ts=NOW - 5_000, at_bot=True),
    ]
    # hot_since_msg_id=m2，但 m1 被跳着进入测试：构造直接调 _interleave_dialogue_with_images 覆盖 tidx > 0 + before_ids
    from app.brain.prompt_context import _interleave_dialogue_with_images

    parts = _interleave_dialogue_with_images(
        ["[#2 21:17] 群友B: 路人先聊一句", "[#3 21:17] 群友A: 我适合做Alice的妈妈吗"],
        {iid: {"mime": "image/jpeg", "b64": "AAAA", "anim_note": ""}},
        target_line_idx=1,
        id_meta={iid: {"sources": {"same_sender_prev"}, "is_sticker": False}},
    )
    _idx, before, after = _split_at_image(parts)
    assert "路人先聊一句" in before, "tidx 之前的对话行必须在跨热轮附图之前刷出"
    assert "我适合做Alice的妈妈吗" not in before
    assert "我适合做Alice的妈妈吗" in after
    assert "路人先聊一句" not in after
    # 顺带确认真实 build_planner_messages 正常场景仍保持正确
    built = _planner(tmp_path, msgs_multi, ic=ic, focus_msg_id="m3")
    _idx2, before2, after2 = _split_at_image(built[-1]["content"])
    assert "路人先聊一句" in before2 and "我适合做Alice的妈妈吗" in after2


def test_cold_interleave_anchors_inside_recent_dialogue_not_diary(tmp_path):
    """P1 回归：前情日记里出现与近期对话相同的短文本时，图片必须只插在【近期对话】内。"""
    ic, ids = _cache(tmp_path, 1)
    iid = ids[0]
    msgs = [
        _msg("m1", f"[图片#{iid}]", ts=NOW - 3_000),
        _msg("m2", "怎么看", ts=NOW, at_bot=True),
    ]
    # 构造一条前情日记包含相同文本，确认不会误命中日记区
    diaries = [
        {
            "diary_id": "d1",
            "time_range_label": "earlier",
            "source_count": 10,
            "diary_text": f"之前也出现过 [图片#{iid}] 和 怎么看",
        }
    ]
    built = _planner(tmp_path, msgs, ic=ic, focus_msg_id="m2", compacted_diaries=diaries)
    content = built[-1]["content"]
    _idx, before, after = _split_at_image(content)
    assert "</compacted-diary>" in before and "【近期对话】" in before
    assert "怎么看" in after


def test_assembled_prompt_nav_targets_and_concise_autonomy_note(tmp_path):
    """P1/P2 回归：完整拼接总览的跳转子标签精准，autonomy 夜间 note 简洁不铺全文，表情包条数准确。"""
    from app.brain.prompt_static import inspect_assembled_system_prompts

    cfg = _cm(tmp_path)
    mv = MemeVault(tmp_path / "memes", config=cfg)
    mv.save_meme_bytes(_png(64, 64, (200, 10, 10)), description="测试表情", tags=["开心"], source="uploaded")
    res = inspect_assembled_system_prompts(cfg, meme_vault=mv)
    planner = next(a for a in res["assemblies"] if a["id"] == "planner_chat")
    p_segs = {s["id"]: s for s in planner["segments"]}
    assert "self_model" not in p_segs and "voice_style" not in p_segs
    assert p_segs["persona_core"]["nav_target"] == "persona:identity"
    assert p_segs["meme_palette"]["nav_target"] == "extensions:memes"
    # 2.3：完整透视仍按全量展示，但 note 明确标注该段只在 supports_meme 通道拼接。
    assert p_segs["meme_palette"]["note"] == "1 条（仅 supports_meme 通道拼接）"

    auto = next(a for a in res["assemblies"] if a["id"] == "autonomy_explore")
    a_segs = {s["id"]: s for s in auto["segments"]}
    assert "self_model" not in a_segs
    assert a_segs["persona_core"]["nav_target"] == "persona:identity"
    assert len(a_segs["autonomy_system"]["note"]) <= 150
    assert "夜间" in a_segs["autonomy_system"]["note"]
    assert '"to_stream"' not in a_segs["autonomy_system"]["note"], "不应把整份 600 字模板塞进 note"
