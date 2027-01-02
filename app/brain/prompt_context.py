"""Planner user-context assembly: history, memory, people, hints, images and delta turns."""
from __future__ import annotations

import base64
from datetime import datetime
import re
from typing import Any

from app.db.sqlite import to_search_tokens
from app.memory.compaction import select_kv_stable_tail_start
from app.memory.indexer import clip_memory_summary
from app.memory.person_store import clean_person_aliases
from app.memory.scopes import scope_is_private, scope_is_public_thread
from app.policy import privacy_mode_from_config
from app.schemas import format_time_gap
from .global_glance import (
    format_compact_relative_age,
    format_relative_time_label,
    global_note_stable_key,
)
from .prompt_types import PromptRuntimeEnv, TurnPromptInput
from .prompt_static import (
    build_planner_system_prompt,
    render_meme_palette,
    self_days_online_hint,
)
from .prompt_dialogue import (
    _IMG_TOKEN_RE,
    _collapse_bot_template_spam,
    _collapse_consecutive_sticker_spam,
    _looks_tall_screenshot,
    trigger_label,
)
from .thread_graph import escape_xml_delimiters, format_causal_group_dialogue

_CHAT_TYPE_CN = {
    "group": "群聊",
    "private": "私聊",
    "web": "直聊",
    "public_thread": "公开评论",
}


def _interleave_dialogue_with_images(
    lines: list[str],
    media_by_id: dict[str, dict[str, Any]],
    *,
    target_line_idx: int | None = None,
    id_meta: dict[str, dict[str, Any]] | None = None,
    id_to_msg_no: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """把本轮要直传的图片按时间线原位交错进对话行（冷启 <history> 与热增量 <delta_messages> 共用）。

    - 场景 1（常规内联）：某一行出现 #img_xxx → 该行文本之后紧跟极简中性锚点 + image_url；
    - 场景 2（跨热轮 same_sender_prev，图不在本轮 lines 里）→ 放在目标行之前，图在前、提问在后；
    - 场景 3（quoted，引用超出本轮窗口的旧图）→ 放在目标行正下方。
    只输出 [{"type":"text",...}, {"type":"image_url",...}] 交替的 parts，不再附带任何「催促看原图」文案。
    """
    meta = id_meta or {}
    parts: list[dict[str, Any]] = []
    buf: list[str] = []
    emitted: set[str] = set()
    inline_by_line: dict[int, list[str]] = {}
    assigned: set[str] = set()
    for _i, _ln in enumerate(lines):
        for iid in _IMG_TOKEN_RE.findall(str(_ln or "")):
            if iid not in media_by_id or iid in assigned:
                continue
            _srcs = set((meta.get(iid) or {}).get("sources") or ())
            # 引用旧图（仅 quoted 来源）即使出现在引用预览行里，也统一贴到引用它的目标行正下方，
            # 不当作该行自己的内联图（避免把「所引消息原图」错标成普通 [#img]）。
            if "quoted" in _srcs and "target" not in _srcs:
                continue
            inline_by_line.setdefault(_i, []).append(iid)
            assigned.add(iid)
    inline_ids = {iid for ids in inline_by_line.values() for iid in ids}
    before_ids: list[str] = []
    after_ids: list[str] = []
    for iid in media_by_id:
        if iid in inline_ids:
            continue
        srcs = set((meta.get(iid) or {}).get("sources") or ())
        if "quoted" in srcs:
            after_ids.append(iid)
        elif "same_sender_prev" in srcs:
            before_ids.append(iid)
        else:
            after_ids.append(iid)
    tidx = (
        target_line_idx
        if (target_line_idx is not None and 0 <= target_line_idx < len(lines))
        else (len(lines) - 1 if lines else -1)
    )

    def _flush() -> None:
        if not buf:
            return
        txt = "\n".join(buf)
        if parts and parts[-1].get("type") == "image_url":
            txt = "\n" + txt
        parts.append({"type": "text", "text": txt})
        buf.clear()

    def _anchor(iid: str, prefix: str = "") -> str:
        note = str((media_by_id.get(iid) or {}).get("anim_note") or "")
        return f"[{prefix}#{iid}{note}]"

    def _emit(iid: str, prefix: str = "") -> None:
        m = media_by_id.get(iid)
        if not m or iid in emitted:
            return
        emitted.add(iid)
        parts.append({"type": "text", "text": "\n" + _anchor(iid, prefix)})
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{m.get('mime') or 'image/jpeg'};base64,{m.get('b64') or ''}"},
            }
        )

    if not lines:
        for iid in before_ids:
            _emit(iid, "上条附图 ")
        for iid in after_ids:
            _emit(iid, "所引消息原图 ")
        return parts

    for i, ln in enumerate(lines):
        if i == tidx and before_ids:
            _flush()
            for iid in before_ids:
                _emit(iid, "上条附图 ")
        buf.append(str(ln))
        if i in inline_by_line:
            _flush()
            for iid in inline_by_line[i]:
                _emit(iid)
        if i == tidx and after_ids:
            _flush()
            for iid in after_ids:
                _emit(iid, "所引消息原图 ")
    _flush()
    return parts


def build_planner_messages(env: PromptRuntimeEnv, prompt: TurnPromptInput) -> list[dict[str, Any]]:
    """Build the two planner messages from typed input; mutates caller output dicts in place."""
    config = env.config
    self_state = prompt.self_state
    window = prompt.window
    hints = prompt.recall_hints
    recall = hints.recall
    hot = prompt.hot
    channel_hints = prompt.channel_hints
    outputs = prompt.outputs
    stream = window.stream
    recent_messages = window.recent_messages
    trigger_type = window.trigger_type
    sensor_summary = hints.sensor_summary
    sensor_hint = hints.sensor_hint
    compacted_diaries = window.compacted_diaries
    memewiki_hint = hints.memewiki_hint
    sticker_hint = hints.sticker_hint
    intentions_snapshot = hints.intentions_snapshot
    quote_map = window.quote_map
    bot_person_ids = window.bot_person_ids
    image_cache = hints.image_cache
    focus_person_id = window.focus_person_id
    focus_msg_id = window.focus_msg_id
    mem_index_out = outputs.mem_index_out
    focus_msg_ids = window.focus_msg_ids
    focus_addressee = window.focus_addressee
    other_streams = hints.other_streams
    global_recent_notes = hints.global_recent_notes
    local_prefetch_note = hints.local_prefetch_note
    focus_out = outputs.focus_out
    skip_memory_ids = hints.skip_memory_ids
    mem_index_start = hints.mem_index_start
    hot_since_msg_id = hot.hot_since_msg_id
    skip_delta_msg_ids = hot.skip_delta_msg_ids
    hot_handover_note = hot.hot_handover_note
    hot_meta_out = outputs.hot_meta_out
    hot_visual_cheatsheet_sent = hot.hot_visual_cheatsheet_sent
    hot_seen_image_ids = hot.hot_seen_image_ids
    hot_last_global_notes_sig = hot.hot_last_global_notes_sig
    hot_last_mood_sig = hot.hot_last_mood_sig
    focus_is_bot = window.focus_is_bot
    bot_exchange_turns = window.bot_exchange_turns
    hot_msg_index_map = hot.hot_msg_index_map
    hot_retained_image_ids = hot.hot_retained_image_ids
    planner_supports_vision = prompt.planner_supports_vision
    is_owner_context = prompt.is_owner_context
    channel_style_hint = channel_hints.channel_style_hint
    channel_label = str(channel_hints.channel_label or "").strip()
    include_meme_palette = bool(channel_hints.include_meme_palette)
    thread_context = window.thread_context
    skill_index = channel_hints.skill_index
    now_dt = datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M (%A)")
    now_ms = int(now_dt.timestamp() * 1000)
    privacy_mode = privacy_mode_from_config(config)
    is_public_thread = stream.chat_type == "public_thread"
    # Cache-prefix ordering: static/append-only blocks first (<history>: window,
    # compacted diaries, immutable chat log), volatile per-turn context (<context>)
    # and recency anchor (<turn>) last so KV-cache prefixes stay warm across turns.
    _window_name = stream.chat_name or stream.stream_id
    if channel_label:
        if stream.chat_type == "web" and channel_label == "网页":
            _window_header = f"【窗口】{_window_name}（网页直聊）"
        else:
            _type_cn = _CHAT_TYPE_CN.get(str(stream.chat_type or ""), str(stream.chat_type or ""))
            _window_header = f"【窗口】{_window_name}（{channel_label}·{_type_cn}）"
    else:
        # Legacy callers / direct unit tests without channel metadata keep the old format.
        _window_header = f"【窗口】{_window_name}({stream.chat_type})"
    history_blocks: list[str] = [_window_header]
    blocks: list[str] = []

    if is_public_thread and isinstance(thread_context, dict) and thread_context:
        tc_lines: list[str] = []
        if thread_context.get("title"):
            tc_lines.append(f"主题/视频：{escape_xml_delimiters(str(thread_context['title'])[:120])}")
        if thread_context.get("author"):
            tc_lines.append(f"作者/UP：{escape_xml_delimiters(str(thread_context['author'])[:48])}")
        if thread_context.get("source_url"):
            tc_lines.append(f"链接：{str(thread_context['source_url'])[:160]}")
        if thread_context.get("root_comment"):
            tc_lines.append(f"主楼评论：{escape_xml_delimiters(str(thread_context['root_comment'])[:260])}")
        if thread_context.get("parent_comment"):
            tc_lines.append(f"上一条父评论：{escape_xml_delimiters(str(thread_context['parent_comment'])[:260])}")
        if tc_lines:
            history_blocks.append("【公开评论现场】\n" + "\n".join(tc_lines))

    shown_diaries = list(compacted_diaries or [])
    max_shown_diaries = 2 if stream.chat_type == "group" else 4
    if len(shown_diaries) > max_shown_diaries:
        shown_diaries = shown_diaries[-max_shown_diaries:]

    if shown_diaries:
        d_chunks = [
            f"<compacted-diary id=\"{d.get('diary_id')}\" range=\"{d.get('time_range_label')}\" count=\"{d.get('source_count')}\""
            + (f" ref=\"{d.get('file_ref')}\"" if d.get("file_ref") else "")
            + ">\n"
            f"{escape_xml_delimiters(str(d.get('diary_text') or '').strip())}\n"
            f"</compacted-diary>"
            for d in shown_diaries
        ]
        history_blocks.append("【前情】\n" + "\n\n".join(d_chunks))

    m_cfg = config.app.memory
    single_cap = max(1_000, int(m_cfg.single_msg_max_chars or 1_200))
    # char_budget 按 2.8 chars/token 兜底，避免与 compaction 的真实 token 预算打架；
    # 真触顶时按 16 条块边界裁剪，避免逐条滑动把整段【近期对话】KV Cache 逐轮击穿。
    char_budget = max(16_000, int((m_cfg.context_budget_tokens or 10_000) * 2.8))
    fit_count = 0
    rem_budget = char_budget
    for m in reversed(recent_messages):
        raw_txt = str(m.get("content_text") or "")
        cost = min(len(raw_txt), single_cap) + 48
        if fit_count > 0 and rem_budget - cost < 0:
            break
        rem_budget -= cost
        fit_count += 1
    first_fit_idx = max(0, len(recent_messages) - fit_count)
    start_idx = select_kv_stable_tail_start(len(recent_messages), first_fit_idx, block=16, min_keep=12)
    kept_msgs: list[dict[str, Any]] = list(recent_messages[start_idx:])

    # 短期热窗口增量定位：若 hot_since_msg_id 仍在 kept_msgs 中，本轮仅发送该游标之后的增量消息，
    # 前文对话、前情日记与静态人物底档均已锁在热会话前半段，不再重复占用 token。
    hot_since_idx: int | None = None
    if hot_since_msg_id:
        for _i in range(len(kept_msgs) - 1, -1, -1):
            if str(kept_msgs[_i].get("msg_id") or "") == hot_since_msg_id:
                hot_since_idx = _i
                break
    is_hot_delta = hot_since_idx is not None
    # 冷启动长断档收口：仅保留最后一个 >= 24h 断档之前的最后 6 条作衔接，断档后活跃段完整保留；热增量绝不回改旧前缀。
    if not is_hot_delta and kept_msgs:
        _last_gap_idx: int | None = None
        for _i in range(len(kept_msgs) - 1, 0, -1):
            _prev_ts = int(kept_msgs[_i - 1].get("created_at") or 0)
            _cur_ts = int(kept_msgs[_i].get("created_at") or 0)
            if _prev_ts > 0 and _cur_ts > 0 and (_cur_ts - _prev_ts) >= 24 * 3_600_000:
                _last_gap_idx = _i
                break
        if _last_gap_idx is not None and _last_gap_idx > 6:
            kept_msgs = kept_msgs[_last_gap_idx - 6 :]
    _skip_dids = {str(x) for x in (skip_delta_msg_ids or ()) if x}
    delta_msgs: list[dict[str, Any]] = (
        [
            m
            for m in kept_msgs[hot_since_idx + 1 :]
            if not (m.get("is_self") and str(m.get("msg_id") or "") in _skip_dids)
        ]
        if is_hot_delta
        else []
    )

    # 跨轮稳定的消息序号（#N）：冷启动 #1..#K；热窗口增量轮从已有最大编号严格顺延。
    # 编号在折叠刷屏之前分配，折叠行保留末条 msg_id → 看到的 #N 就是真消息的稳定编号。
    msg_index_map: dict[int, str] = {}
    if is_hot_delta:
        for _k, _v in (hot_msg_index_map or {}).items():
            if str(_v or ""):
                msg_index_map[int(_k)] = str(_v)
        _next_no = (max(msg_index_map.keys()) + 1) if msg_index_map else 1
        _mapped_ids = set(msg_index_map.values())
        for _m in delta_msgs:
            _mid = str(_m.get("msg_id") or "")
            if _mid and _mid not in _mapped_ids:
                msg_index_map[_next_no] = _mid
                _mapped_ids.add(_mid)
                _next_no += 1
    else:
        _n = 1
        for _m in kept_msgs:
            _mid = str(_m.get("msg_id") or "")
            if _mid:
                msg_index_map[_n] = _mid
                _n += 1

    # 聚焦图（A019）：只认和目标消息真正相关的图，路人表情包不进 image_url。
    from app.brain.focus_images import pick_target_idx, resolve_focus_images

    target_idx = pick_target_idx(kept_msgs, focus_msg_id, focus_person_id)
    # 只在焦点落在尾部时才"保护"它：尾部每轮都在变，不额外破坏前缀；焦点在历史中间时
    # 若也保护，同一段历史会随焦点在「折叠/不折叠」两种形态间抖动，KV 前缀从那行起失效。
    _protect_idx = (
        target_idx
        if (target_idx is not None and target_idx >= max(0, len(kept_msgs) - 6))
        else None
    )
    from app.brain.person_ref import build_display_names

    window_display_names = build_display_names(kept_msgs, bot_person_ids)
    display_msgs = _collapse_consecutive_sticker_spam(kept_msgs, protected_idx=_protect_idx)
    display_msgs = _collapse_bot_template_spam(display_msgs, protected_idx=_protect_idx)
    if is_hot_delta:
        # 热增量轮的历史块不进入本轮 user 文本，仅用于前图速记等辅助信息；用独立编号
        # 避免给窗口边缘的旧消息补号而打乱增量编号的严格顺延。
        chat_lines, unread_count = format_causal_group_dialogue(
            display_msgs,
            quote_map=quote_map,
            bot_person_ids=bot_person_ids,
            single_cap=single_cap,
            gap_formatter=format_time_gap,
            last_spoke_at=stream.last_spoke_at,
            display_names=window_display_names,
        )
    else:
        chat_lines, unread_count = format_causal_group_dialogue(
            display_msgs,
            quote_map=quote_map,
            bot_person_ids=bot_person_ids,
            single_cap=single_cap,
            gap_formatter=format_time_gap,
            last_spoke_at=stream.last_spoke_at,
            msg_index_map=msg_index_map,
            display_names=window_display_names,
        )
    # 群里才有「路人图干扰」问题；私聊/网页 1:1 放宽窗口，免得追问时突然瞎了
    focus_imgs = resolve_focus_images(
        kept_msgs,
        target_idx,
        quote_map,
    )
    cache = image_cache if image_cache is not None else env.image_cache
    ordered_tail_imgs: list[str] = list(focus_imgs.ids)
    # 纯文本主脑收不到 image_url（gateway 会把它压成“已省略图片”），因此不要
    # 生成声称“已附原图”的提示，也不要把 ID 算进 attached，免得 vision_read 被
    # already_attached 误拦。焦点消息里的 #img_xxx 仍保留，模型可主动调用 vision_read。
    if not planner_supports_vision:
        ordered_tail_imgs = []

    media_by_id: dict[str, dict[str, Any]] = {}
    attached_ids: set[str] = set()
    _hot_retained_imgs = {str(x) for x in (hot_retained_image_ids or ()) if x}
    reused_retained_ids: list[str] = []
    if cache is not None and ordered_tail_imgs:
        from app.plugins.vision_tools import _prepare_image_with_meta, format_anim_attachment_note

        prepare = getattr(cache, "prepare_for_model", None)
        for iid in ordered_tail_imgs:
            if is_hot_delta and iid in _hot_retained_imgs:
                if iid not in reused_retained_ids:
                    reused_retained_ids.append(iid)
                continue
            _imeta = focus_imgs.id_meta.get(iid) or {}
            _srcs = set(_imeta.get("sources") or ())
            # 附加当轮按来源分级缩放（旧轮字节永不动，100% 保 KV-Cache）：
            # 目标/引用图且非纯动画表情 = 1024（看极小字走 vision_read）；顺手图/纯表情 = 640。
            _big = bool((("target" in _srcs) or ("quoted" in _srcs)) and not _imeta.get("is_sticker"))
            _max_edge = 1024 if _big else 640
            if prepare is not None:
                packed = prepare(iid, max_edge=_max_edge, prefer_jpeg=True)
                if packed is None:
                    continue
                rec, b64, out_mime, is_anim = packed
            else:
                got = cache.get(iid)
                if got is None:
                    continue
                rec, raw_bytes = got
                try:
                    prepared, out_mime, is_anim, _ = _prepare_image_with_meta(
                        raw_bytes, max_edge=_max_edge, prefer_jpeg=True
                    )
                    b64 = base64.b64encode(prepared).decode("ascii")
                except Exception:
                    continue
            is_owner_priv = bool(
                stream.chat_type == "web"
                or (stream.chat_type == "private" and is_owner_context)
            )
            if not is_owner_priv:
                vis_fn = getattr(rec, "visible_in_stream", None)
                if callable(vis_fn):
                    if not vis_fn(stream.stream_id):
                        continue
                elif not rec.stream_id or rec.stream_id != stream.stream_id:
                    continue
            attached_ids.add(iid)
            anim_note = (
                format_anim_attachment_note(
                    getattr(rec, "media_kind", "gif"),
                    int(getattr(rec, "n_frames", 1) or 1),
                    float(getattr(rec, "duration_sec", 0.0) or 0.0),
                )
                if is_anim
                else ""
            )
            # 不再堆在末尾：记下编码与极简锚点，稍后按时间线原位内联（见 _interleave_dialogue_with_images）
            media_by_id[iid] = {"mime": out_mime, "b64": b64, "anim_note": anim_note}

    if focus_out is not None:
        focus_out["ids"] = list(focus_imgs.ids)
        focus_out["attached_ids"] = [iid for iid in ordered_tail_imgs if iid in attached_ids]
        focus_out["mode"] = focus_imgs.mode
        focus_out["reason"] = focus_imgs.reason

    # 历史行保持原样：以前这里会把「本轮重新附图」那条历史消息改写成
    # 「|旧速记参考:」，改动落在稳定段中间，于是同一行在两种形态间逐轮抖动、KV 前缀从那里失效。
    # 现在只在后面的易变段补一句说明，历史文本一个字节都不动。
    rendered_chat_lines = list(chat_lines)

    history_blocks.append("【近期对话】\n" + ("\n".join(rendered_chat_lines) if rendered_chat_lines else "（暂无消息）"))
    if reused_retained_ids:
        blocks.append(
            "【前文已留原图（仍在当前对话中，可直接查看）】"
            + "、".join(f"#{iid}" for iid in reused_retained_ids[:4])
        )

    if is_hot_delta:
        prev_pids = {
            str(m.get("person_id") or "")
            for m in kept_msgs[: (hot_since_idx or 0) + 1]
            if m.get("person_id") and m.get("person_id") not in ("SELF", "UNKNOWN")
        }
        delta_pids = {
            str(m.get("person_id") or "")
            for m in delta_msgs
            if m.get("person_id") and m.get("person_id") not in ("SELF", "UNKNOWN")
        }
        new_delta_pids = delta_pids - prev_pids
        filtered_persons = [p for p in recall.persons if p.person_id in new_delta_pids] if new_delta_pids else []
    else:
        active_pids = {
            str(m.get("person_id") or "")
            for m in kept_msgs[-16:]
            if m.get("person_id") and m.get("person_id") not in ("SELF", "UNKNOWN")
        }
        filtered_persons = [p for p in recall.persons if not active_pids or p.person_id in active_pids] or recall.persons
    facts_map = getattr(recall, "person_facts", None) or {}
    is_public_surface = (
        stream.chat_type == "public_thread" or scope_is_public_thread(stream.stream_id)
    )
    person_lines = []
    for p in filtered_persons[:6]:
        rel_txt = "机器人" if p.relationship == "bot" else p.relationship
        if is_public_surface:
            # 公开广场（轨 A）：仅提供「认得出熟人/主人」的称呼与关系底色，
            # 绝不渲染无可见域隔离的 short_gist、私/群别名或细粒度事实。
            if p.relationship == "stranger":
                continue
            person_lines.append(
                f"- {escape_xml_delimiters(p.display_name)}(id={p.person_id}, {rel_txt})"
            )
            continue
        cur_name = (
            p.display_name_for_stream(stream.stream_id)
            if hasattr(p, "display_name_for_stream")
            else str(getattr(p, "display_name", "") or getattr(p, "canonical_name", "") or "")
        )
        other_cards: list[str] = []
        for card_stream, card_name in (getattr(p, "group_cards", None) or {}).items():
            nm = str(card_name or "").strip()
            if nm and card_stream != stream.stream_id and nm != cur_name and nm not in other_cards:
                other_cards.append(nm)
            if len(other_cards) >= 2:
                break
        gist_txt = (p.short_gist or "").strip()
        # 临时状态（"下周考科目三"）不是性格，别塞进人物画像抢注意力；
        # [性格] 槽单独提前，人物块才有"这个人是什么样"的一行。
        p_facts_all = [str(f).strip() for f in (facts_map.get(p.person_id) or []) if str(f).strip()]
        p_facts_all = [f for f in p_facts_all if not f.startswith("[临时")]
        p_personality = [f for f in p_facts_all if f.startswith("[性格]")][:2]
        p_facts = [f for f in p_facts_all if not f.startswith("[性格]")][:3]
        if p_personality:
            p_facts = [*p_personality, *p_facts][:4]
        clean_al = clean_person_aliases(
            p.aliases,
            display_name=cur_name,
            platform_uid=p.platform_uid,
            limit=2,
        )
        is_bare_stranger = p.relationship == "stranger" and not gist_txt and not p_facts and not clean_al
        if is_bare_stranger:
            continue
        aliases_txt = escape_xml_delimiters("/".join(clean_al))
        gist = escape_xml_delimiters(gist_txt or "刚混个脸熟")
        meta = f"{rel_txt}" + (f", 别名:{aliases_txt}" if aliases_txt else "")
        if other_cards:
            meta += ", 他群名片:" + escape_xml_delimiters("/".join(other_cards))
        safe_facts = [escape_xml_delimiters(f) for f in p_facts]
        fact_suffix = f" | 记住: {'；'.join(safe_facts)}" if safe_facts else ""
        person_lines.append(
            f"- {escape_xml_delimiters(cur_name)}(id={p.person_id}, {meta}): {gist}{fact_suffix}"
        )
    if person_lines:
        blocks.append("【认得的人】\n" + "\n".join(person_lines))

    # V2：`bot_meta` 槽位单独进行为微调区，不混进人物生平（以前它会把称呼和喜好全挤掉）
    bot_rule_lines: list[str] = []
    for pid, rules in (getattr(recall, "person_bot_rules", None) or {}).items():
        who = escape_xml_delimiters(
            next(
                (
                    (
                        p.display_name_for_stream(stream.stream_id)
                        if hasattr(p, "display_name_for_stream")
                        else p.display_name
                    )
                    if not is_public_surface
                    else p.display_name
                    for p in recall.persons if p.person_id == pid
                ),
                "",
            )
        )
        for r in list(rules or [])[:2]:
            txt = escape_xml_delimiters(str(r or "").strip())
            if txt:
                bot_rule_lines.append(f"- {f'{who}: ' if who else ''}{txt}")
    if bot_rule_lines and not is_hot_delta:
        blocks.append("【相处规矩】\n" + "\n".join(bot_rule_lines[:4]))

    raw_self_notes = list(getattr(recall, "self_notes", []) or [])
    living_self_preview = ""
    if env.self_model is not None and hasattr(env.self_model, "render_prompt_block"):
        try:
            living_self_preview = str(env.self_model.render_prompt_block() or "").strip()
        except Exception:
            living_self_preview = ""
    living_self_norm = re.sub(r"[\s，。！？、,.!?]", "", living_self_preview.lower()) if living_self_preview else ""
    # 单一自我：自我层不按窗口切分；已被吸收进静态 SELF.md 的短期草稿自动去重，不重复占上下文。
    note_lines: list[str] = []
    # 隐私档位＝完全隔离时，私域来源的自我认识不进其它窗口（历史遗留笔记也有 origin_scope 可查）
    _self_policy = str(getattr(config.app.memory, "private_self_policy", "abstracted") or "abstracted").strip().lower()
    for n in raw_self_notes:
        _n_src = str(n.get("source_stream") or "")
        if _n_src == "dsh_evolution":
            continue
        # 仅在严格隔离模式下于群聊屏蔽独处笔记；默认 unified 单脑模式共享极简自我备忘
        if privacy_mode == "strict" and stream.chat_type == "group" and _n_src == "autonomy:self":
            continue
        if (
            _self_policy == "isolated"
            and stream.chat_type != "web"
            and scope_is_private(str(n.get("origin_scope") or ""))
        ):
            continue
        narr_txt = str(n.get("narrative") or "").strip()
        if living_self_norm and narr_txt:
            probe = re.sub(r"[\s，。！？、,.!?]", "", narr_txt.lower())[:18]
            if len(probe) >= 8 and probe in living_self_norm:
                continue
        n_ts = int(n.get("updated_at") or n.get("created_at") or 0)
        age_lbl = format_compact_relative_age(n_ts, now_ms) if n_ts > 0 else ""
        age_prefix = f"({age_lbl}) " if age_lbl else ""
        note_lines.append(f"- [self:{n.get('note_id')}] {age_prefix}{narr_txt}")
    sn_lines = note_lines[:3]
    if not is_hot_delta and not is_public_thread and intentions_snapshot and intentions_snapshot.strip() not in ("", "（暂无未完成念头）", "（暂无）"):
        blocks.append(
            "【没闭环的事】\n"
            + intentions_snapshot.strip()
            + "\n（可用 intention_manage 的 action=complete/abandon 闭环；"
            "evolution_idea 仅作备忘参考，不自动生成成长提案。）"
        )
    if not is_hot_delta and not is_public_thread and sn_lines:
        blocks.append("【自我备忘】\n" + "\n".join(sn_lines))

    kept_ts_list = [int(m.get("created_at") or 0) for m in kept_msgs if m.get("created_at")]
    min_kept_ts = min(kept_ts_list) if kept_ts_list else 0
    max_kept_ts = max(kept_ts_list) if kept_ts_list else 0
    diary_ranges = [
        (int(d.get("start_ts") or 0), int(d.get("end_ts") or 0))
        for d in shown_diaries
        if d.get("start_ts") and d.get("end_ts")
    ]

    def _hot_ep_visible(ep: Any) -> bool:
        if stream.chat_type != "group":
            return True
        if ep.visibility_scope == "private_confidential" and config.app.memory.strict_group_privacy:
            return False
        if ep.source_stream == stream.stream_id:
            ep_ts = int(ep.created_at or 0)
            if min_kept_ts and (min_kept_ts - 60_000) <= ep_ts <= (max_kept_ts + 60_000):
                return False
            for d_start, d_end in diary_ranges:
                if (d_start - 60_000) <= ep_ts <= (d_end + 60_000):
                    return False
        return True

    # V2：概要用于定位，同时附原话铁证防整编摘要幻觉误导主脑
    mem_items = list(getattr(recall, "memories", None) or [])
    mem_evid_map = getattr(recall, "memory_evidence", None) or {}
    if mem_items:
        kept_msg_ids = {str(m.get("msg_id") or "") for m in kept_msgs if m.get("msg_id")}
        skip_mids = {str(x) for x in (skip_memory_ids or ()) if x}
        idx_base = max(1, int(mem_index_start or 1))
        mem_lines: list[str] = []
        for mu in mem_items:
            if skip_mids and str(mu.memory_id) in skip_mids:
                continue
            src_ids = [str(x) for x in (getattr(mu, "source_msg_ids", None) or [])]
            # 已经被【近期对话】原样呈现过的消息不再重复占预算
            if src_ids and kept_msg_ids and set(src_ids) <= kept_msg_ids:
                continue
            ts_val = int(getattr(mu, "event_ts", 0) or 0)
            when = datetime.fromtimestamp(ts_val / 1000).strftime("%m-%d %H:%M") if ts_val else ""
            vis = str(getattr(mu, "visibility", "") or "")
            if str(getattr(mu, "source_scope", "")) == "autonomy":
                where = "独处所见"
            elif vis.startswith("private:"):
                where = "私聊"
            elif vis == "owner_only":
                where = "私下"
            elif vis.startswith("stream:") and ":group:" in vis:
                where = "群聊"
            else:
                where = "别处"
            # 让模型填"编号"而不是抄 24 位 id：抄 id 是模型最容易放弃的动作，
            # 线上实测 0/1148 条记忆被回执过，反馈强化因此整条链路空转。
            mem_no = idx_base + len(mem_lines)
            if mem_index_out is not None:
                mem_index_out.setdefault("map", {})[mem_no] = str(mu.memory_id)
            tag = f"[#{mem_no}]"
            evid_list = [e for e in (mem_evid_map.get(mu.memory_id) or []) if e.get("text")]
            if evid_list:
                # Raw-First：有原始聊天记录时，摘要退居极短主题索引，以连续原话片段为唯一事实真相
                idx_label = escape_xml_delimiters(clip_memory_summary(mu.summary, 72))
                quote_lines = "\n".join(
                    f"  > {escape_xml_delimiters(str(e.get('who') or '群友'))}: "
                    f"{escape_xml_delimiters(str(e.get('text') or '').replace('[', '〔').replace(']', '〕'))}"
                    for e in evid_list[:4]
                )
                line = f"- {tag} ({when} · {where} · 原话片段) 索引:{idx_label}\n{quote_lines}"
            else:
                line = f"- {tag} ({when} · {where}) {escape_xml_delimiters(clip_memory_summary(mu.summary, 420))}"
            mem_lines.append(line)
            if len(mem_lines) >= max(1, min(8, int(getattr(config.app.memory, "max_v2_recall", 5) or 5))):
                break
        if mem_index_out is not None:
            mem_index_out["ids"] = [v for _, v in sorted((mem_index_out.get("map") or {}).items())]
        if mem_lines:
            blocks.append(
                "【背景记忆】\n"
                + "\n".join(mem_lines)
            )


    # 关闭日记注入且窗口里已有近期原话时，不再把十几小时前的陈旧 vibe_summary 标成【刚聊到哪】误导主脑。
    _diary_inject_on = bool(getattr(config.app.memory, "diary_inject_enabled", False))
    l1_summary = sensor_summary or (
        stream.vibe_summary
        if ((_diary_inject_on or not kept_msgs) and not compacted_diaries and not is_hot_delta)
        else ""
    )
    if l1_summary:
        blocks.append(
            f"【刚聊到哪】{escape_xml_delimiters(l1_summary)}"
            + (f" ({escape_xml_delimiters(sensor_hint)})" if sensor_hint else "")
        )

    if memewiki_hint and memewiki_hint.strip():
        blocks.append(memewiki_hint.strip())

    if channel_style_hint and channel_style_hint.strip():
        blocks.append(f"【当前场合分寸】{escape_xml_delimiters(channel_style_hint.strip()[:320])}")

    if not is_hot_delta and skill_index and skill_index.strip():
        blocks.append(skill_index.strip())

    has_meme_palette = bool(include_meme_palette and render_meme_palette(env.meme_vault))
    if not is_hot_delta and not is_public_thread and not has_meme_palette and sticker_hint and sticker_hint.strip():
        blocks.append(f"【可用表情包】{sticker_hint.strip()}")

    # Older unattached images inside the window get a brief cache caption near the bottom
    # so 【近期对话】 stays append-only immutable for KV-cache prefix hits.
    # 纯动画表情在退出当前焦点后只属于过眼云烟，不塞进【前图速记】，避免误把旧表情当吵架配图。
    target_raw_txt = str(kept_msgs[target_idx].get("content_text") or "") if target_idx is not None else ""
    from app.brain.focus_images import has_strong_visual_reference

    target_has_vref = has_strong_visual_reference(target_raw_txt)
    _hot_seen_imgs = {str(x) for x in (hot_seen_image_ids or ()) if x}
    emitted_older_img_ids: set[str] = set()
    if cache is not None and chat_lines:
        older_notes: list[str] = []
        seen_older: set[str] = set()
        # 热增量轮且本轮未明确提到图时，只扫描本轮新增消息里的图，避免 10 分钟前路人图异步补完速记后突然插队
        _scan_img_lines = (
            [str(m.get("content_text") or "") for m in delta_msgs]
            if (is_hot_delta and not target_has_vref)
            else chat_lines[-20:]
        )
        for ln in _scan_img_lines:
            if not target_has_vref and ("[动画表情" in ln or "[表情:" in ln):
                continue
            for iid in _IMG_TOKEN_RE.findall(ln):
                if iid in seen_older:
                    continue
                # 热窗口增量轮：前几轮已经直传看过或发过速记的旧图不再重复灌进 <context>
                if is_hot_delta and iid in _hot_seen_imgs:
                    if (
                        iid not in _hot_retained_imgs
                        and iid not in attached_ids
                        and callable(getattr(cache, "request_summary", None))
                    ):
                        try:
                            cache.request_summary(iid, stream.stream_id)
                        except Exception:
                            pass
                    continue
                # 已附原图的一般不再重复速记（原图优先）；但整屏长截图的像素里正文只有十几像素高，
                # 模型只能看清中间那张表情包——这类必须以速记里的转录为准，所以照样列出来。
                tall_shot = _looks_tall_screenshot(iid, cache)
                if iid in attached_ids and not tall_shot:
                    continue
                if f"{iid}|内容:" in ln and not tall_shot:
                    continue
                seen_older.add(iid)
                is_owner_priv_note = bool(
                    stream.chat_type == "web"
                    or (stream.chat_type == "private" and is_owner_context)
                )
                if not is_owner_priv_note:
                    meta_vis = cache.get_meta(iid) if hasattr(cache, "get_meta") else None
                    if meta_vis is None:
                        continue
                    vis_fn = getattr(meta_vis, "visible_in_stream", None)
                    if callable(vis_fn):
                        if not vis_fn(stream.stream_id):
                            continue
                    elif not getattr(meta_vis, "stream_id", "") or getattr(meta_vis, "stream_id", "") != stream.stream_id:
                        continue
                cap = ""
                if hasattr(cache, "summary_for"):
                    cap = str(cache.summary_for(iid) or "").strip()
                else:
                    meta = cache.get_meta(iid) if hasattr(cache, "get_meta") else None
                    raw_cap = str(getattr(meta, "summary", "") or "").strip() if meta is not None else ""
                    from app.sensory.image_cache import is_placeholder_summary

                    cap = "" if is_placeholder_summary(raw_cap) else raw_cap
                if cap:
                    safe_cap = escape_xml_delimiters(cap.replace("[", "〔").replace("]", "〕"))
                    tag = "（整屏截图·文字以速记为准）" if tall_shot else ""
                    older_notes.append(f"- #{iid}{tag}: {safe_cap}")
                    emitted_older_img_ids.add(iid)
                elif callable(getattr(cache, "request_summary", None)):
                    try:
                        cache.request_summary(iid, stream.stream_id)
                    except Exception:
                        pass
        if older_notes and not (focus_imgs.mode == "text_only" and target_raw_txt.startswith("[引用:") and not target_has_vref):
            blocks.append(
                "【前图速记】\n"
                + "\n".join(older_notes[-4:])
            )
    # 静态【视觉角色图鉴】已退役，不再注入上下文（认角色/找出处统一由 DeepSeek 官方搜图 search_image 按需完成）

    last_spoke_str = (
        datetime.fromtimestamp(stream.last_spoke_at / 1000).strftime("%m-%d %H:%M")
        if stream.last_spoke_at
        else "尚未发言"
    )
    _mid_to_no = {str(v): str(k) for k, v in msg_index_map.items() if str(v)}
    unread_anchor = ""
    if stream.last_spoke_at and unread_count > 0:
        unread_msgs = [
            um for um in kept_msgs
            if not um.get("is_self") and int(um.get("created_at") or 0) > stream.last_spoke_at
        ]
        if unread_msgs:
            u0 = unread_msgs[0]
            u0_who = str(u0.get("sender_name") or u0.get("person_id") or "网友")
            u0_mid = str(u0.get("msg_id") or "")
            u0_ref = f"#{_mid_to_no[u0_mid]}" if u0_mid in _mid_to_no else u0_mid
            unread_anchor = f" | 新未读自:{u0_ref} {u0_who}"
    earliest_hint = ""
    if kept_msgs:
        first_m = kept_msgs[0]
        first_mid = str(first_m.get("msg_id") or "")
        first_ts = int(first_m.get("created_at") or 0)
        if first_mid:
            f_time = datetime.fromtimestamp(first_ts / 1000).strftime("%m-%d %H:%M") if first_ts else ""
            f_ref = f"#{_mid_to_no[first_mid]}" if first_mid in _mid_to_no else first_mid
            earliest_hint = f" | 窗口最早:{f_ref} {f_time}".rstrip()
    mood_lbl = str(getattr(self_state, "mood_label", "") or "").strip()
    mood_tag = f" | 心境:{mood_lbl}" if mood_lbl else ""
    # 不再把上一轮 thought 原样以「上轮余韵」回灌进【此刻】：实测会跨小时把旧情绪/旧梗串进新对话，
    # 制造反复复读的回声室；连续性由 SELF.md + 心境标签 + 经历日记 + 背景记忆承载。
    if hot_handover_note and not is_hot_delta:
        blocks.append(str(hot_handover_note).strip())
    if is_hot_delta:
        # 热窗口增量轮去噪：消息行已带 [#N HH:MM] 和 [@我]，不再每轮重复发【此刻】/不变心境/常规触发；
        # 仅在心境实际变化或非显而易见的特殊触发（如戳一戳/定时巡检）时极简提示。
        _delta_meta_parts: list[str] = []
        if mood_lbl and mood_lbl != str(hot_last_mood_sig or "").strip():
            _delta_meta_parts.append(f"心境变化:{mood_lbl}")
        if trigger_type not in ("at_mention", "followup", "private_dm", "web_chat", "name_mention"):
            _delta_meta_parts.append(f"触发:{trigger_label(trigger_type)}")
        if _delta_meta_parts:
            blocks.append("【状态】" + " | ".join(_delta_meta_parts))
    else:
        blocks.append(
            f"【此刻】{now_str}{self_days_online_hint(config, env.self_timeline)}{mood_tag} | 触发:{trigger_label(trigger_type)} | "
            f"上次发言:{last_spoke_str}{earliest_hint} | 未读新消息:{unread_count}条{unread_anchor}"
        )

    # Window directory: one ego, several windows. Without this the mind has no idea other
    # conversations exist, so it can never go look up what was said elsewhere.
    if other_streams and not is_hot_delta:
        win_lines: list[str] = []
        for s in list(other_streams)[:6]:
            s_sid = str(getattr(s, "stream_id", "") or "")
            if not s_sid or s_sid == stream.stream_id:
                continue
            s_type = {"group": "群", "private": "私聊", "web": "网页"}.get(
                str(getattr(s, "chat_type", "") or ""), str(getattr(s, "chat_type", "") or "")
            )
            last_msg_ms = int(getattr(s, "last_msg_at", 0) or 0)
            last_spoke_ms = int(getattr(s, "last_spoke_at", 0) or 0)
            effective_ts = max(last_msg_ms, last_spoke_ms)
            if effective_ts:
                rel_str = format_relative_time_label(effective_ts, now_ms)
                tail = f"{rel_str} 我刚发" if last_spoke_ms > last_msg_ms else rel_str
            else:
                tail = "还没消息"
            unread_elsewhere = int(getattr(s, "unread_count", 0) or 0)
            if unread_elsewhere:
                tail += f" · {unread_elsewhere}条没看"
            win_lines.append(f"- {s_sid} · {str(getattr(s, 'chat_name', '') or s_sid)}（{s_type}）· {tail}")
        if win_lines:
            blocks.append(
                "【其他窗口】\n"
                + "\n".join(win_lines)
                + "\n（前情或答应过的事对不上时，用 chat_history_read(stream_id=窗口id 或 stream_hint=窗口名) 翻原话；翻到后记在心里，别把别处原话搬来当谈资。）"
            )

    global_notes_sig = ""
    if global_recent_notes:
        g_lines = [str(x).strip() for x in list(global_recent_notes)[:8] if str(x).strip()]
        if g_lines:
            keyed = [(global_note_stable_key(ln), ln) for ln in g_lines]
            if is_hot_delta and hot_last_global_notes_sig:
                prev_sigs = {tok for tok in str(hot_last_global_notes_sig).split("|") if tok}
                emit_lines = [ln for k, ln in keyed if k not in prev_sigs]
                all_sigs = sorted(dict.fromkeys([*prev_sigs, *(k for k, _ in keyed)]))
                global_notes_sig = "|".join(all_sigs)
            else:
                emit_lines = [ln for _, ln in keyed]
                global_notes_sig = "|".join(sorted(dict.fromkeys(k for k, _ in keyed)))
            if emit_lines:
                blocks.append(
                    "【最近这阵子】\n"
                    + "\n".join(emit_lines)
                )

    # ── 客观事实区：只呈现「本轮目标 + 显式工程事实」，不再用正则/词表/线程箭头替模型判断语义 ──
    anchor_parts: list[str] = []
    turn_facts: list[str] = []
    if target_idx is not None:
        last_target = kept_msgs[target_idx]
        t_who = escape_xml_delimiters(str(last_target.get("sender_name") or last_target.get("person_id") or "网友"))
        t_mid = str(last_target.get("msg_id") or "")
        _target_no = _mid_to_no.get(t_mid, "")
        _single_delta_same = bool(
            is_hot_delta and len(delta_msgs) == 1 and str(delta_msgs[0].get("msg_id") or "") == t_mid
        )
        if _target_no and not _single_delta_same:
            anchor_parts.append(f"本轮目标: #{_target_no} {t_who}")
        # 离线引用未命中（工程硬事实）：本地没有那条旧消息的任何内容
        _t_raw = str(last_target.get("content_text") or "")
        _q_m = re.match(
            r"^\[引用:(?P<qid>[^\]\s“\"']+)(?:\s*\([^)\]]+\))?(?:\s*[“\"'](?P<snip>.*?)[”\"'])?\]",
            _t_raw,
        )
        if _q_m:
            _rqid = (_q_m.group("qid") or "").strip()
            _rsnip = (_q_m.group("snip") or "").strip()
            _q_found = bool(
                (_rqid and quote_map and _rqid in quote_map)
                or (_rqid and any(str(km.get("msg_id") or "") == _rqid for km in kept_msgs))
            )
            if not _q_found and not _rsnip and not attached_ids:
                turn_facts.append("对方引用的那条旧消息本地缺失（可能在离线期间）：你没有看到那条原话或旧图。")

    # 同一批里另有「不同的人」点名我：只列客观消息序号（防漏回）
    primary_mid = str(kept_msgs[target_idx].get("msg_id") or "") if target_idx is not None else ""
    primary_pid = str(kept_msgs[target_idx].get("person_id") or "") if target_idx is not None else ""
    _extra_at_notes: list[str] = []
    for _mid in [str(x) for x in (focus_msg_ids or []) if str(x)][:4]:
        if not _mid or _mid == primary_mid:
            continue
        extra = next((m for m in kept_msgs if str(m.get("msg_id") or "") == _mid and not m.get("is_self")), None)
        if extra is None:
            continue
        if primary_pid and str(extra.get("person_id") or "") == primary_pid:
            continue
        _who = escape_xml_delimiters(str(extra.get("sender_name") or extra.get("person_id") or "网友"))
        _extra_at_notes.append(f"#{_mid_to_no.get(_mid, _mid)} {_who}")
    if _extra_at_notes:
        turn_facts.append("同一批里还有别人点名你：" + "、".join(_extra_at_notes) + "。")

    if focus_is_bot:
        _ex_hint = f"（已连续来回 {bot_exchange_turns} 拍）" if bot_exchange_turns >= 1 else ""
        turn_facts.append(f"对方是已登记的群机器人{_ex_hint}。")
    if trigger_type == "name_mention":
        turn_facts.append("正文里提到了你的名字，但没有 @ 你。")

    if local_prefetch_note and local_prefetch_note.strip():
        anchor_parts.append(
            "【本地预解析内容】\n"
            "<<EXTERNAL_DATA>>\n" + escape_xml_delimiters(local_prefetch_note.strip()) + "\n<<END_EXTERNAL_DATA>>"
        )
    if anchor_parts:
        blocks.append("\n".join(anchor_parts))
    turn_block = "\n".join(turn_facts)
    system_content, system_hash = build_planner_system_prompt(
        config, self_model=env.self_model, self_timeline=env.self_timeline, meme_vault=env.meme_vault,
        include_meme_palette=include_meme_palette,
    )
    if is_hot_delta:
        delta_display = _collapse_consecutive_sticker_spam(delta_msgs, protected_idx=None)
        delta_display = _collapse_bot_template_spam(delta_display, protected_idx=None)
        # 热增量轮把前文（含上一轮被跳过的我方气泡）并入 quote_map，确保引用前文或我方上一句能准确还原为「我」
        delta_qmap: dict[str, dict[str, Any]] = dict(quote_map or {})
        _delta_id_set = {str(m.get("msg_id") or "") for m in delta_display if m.get("msg_id")}
        for _km in kept_msgs:
            _kmid = str(_km.get("msg_id") or "")
            if _kmid and _kmid not in _delta_id_set and _kmid not in delta_qmap:
                delta_qmap[_kmid] = _km
        _prev_cursor_ts = int(kept_msgs[hot_since_idx].get("created_at") or 0) if hot_since_idx is not None else 0
        _delta_init_date = (
            datetime.fromtimestamp(_prev_cursor_ts / 1000).strftime("%Y-%m-%d")
            if _prev_cursor_ts
            else ""
        )
        delta_lines, _ = format_causal_group_dialogue(
            delta_display,
            quote_map=delta_qmap,
            bot_person_ids=bot_person_ids,
            single_cap=single_cap,
            gap_formatter=format_time_gap,
            last_spoke_at=stream.last_spoke_at,
            msg_index_map=msg_index_map,
            display_names=window_display_names,
            initial_date=_delta_init_date,
        )
        delta_body = "\n".join(delta_lines) if delta_lines else "（自上一拍后暂无新增聊天消息，结合上方热会话继续判断）"
        user_sections: list[str] = ["<delta_messages>\n【新增对话】\n" + delta_body + "\n</delta_messages>"]
    else:
        # KV-Cache 友好的三段式用户上下文：<history>（稳定/追加）→ <context>（易变参考）→ <turn>（本轮聚焦）
        user_sections = ["<history>\n" + "\n\n".join(history_blocks) + "\n</history>"]
    if blocks:
        user_sections.append("<context>\n" + "\n\n".join(blocks) + "\n</context>")
    # <turn> 仅在存在客观工程硬事实时才输出，常规空回合彻底省略，避免空标签稀释注意力。
    if turn_block.strip():
        user_sections.append("<turn>\n" + turn_block + "\n</turn>")
    user_text = "\n\n".join(user_sections)
    if attached_ids and media_by_id:
        # 有图：把图片按时间线原位交错进对话段（<history> 或 <delta_messages>），
        # 其余 <context>/<turn> 文本原样接在后面；末尾不再追加任何「看完附图后…」催促语。
        if is_hot_delta:
            _body_lines = delta_lines
            _body_str = delta_body
            _anchor_hdr = "【新增对话】\n"
        else:
            _body_lines = rendered_chat_lines
            _body_str = "\n".join(rendered_chat_lines) if rendered_chat_lines else "（暂无消息）"
            _anchor_hdr = "【近期对话】\n"
        _hpos = user_text.find(_anchor_hdr)
        _search_from = (_hpos + len(_anchor_hdr)) if _hpos >= 0 else 0
        _idx = user_text.find(_body_str, _search_from) if _body_str else -1
        if _idx >= 0:
            # 对话段前的文本（<history> 前缀…【近期对话】）照旧，对话正文改由交错 parts 输出。
            _head_text = user_text[: _idx]
            _tail_text = user_text[_idx + len(_body_str) :]
            _target_mid = str(kept_msgs[target_idx].get("msg_id") or "") if target_idx is not None else ""
            _target_line_idx: int | None = None
            if _target_mid:
                _tno = next((str(k) for k, v in msg_index_map.items() if str(v) == _target_mid), "")
                if _tno:
                    _pref = f"[#{_tno} "
                    for _i, _ln in enumerate(_body_lines):
                        if str(_ln).startswith(_pref):
                            _target_line_idx = _i
                            break
            _inter = _interleave_dialogue_with_images(
                list(_body_lines),
                media_by_id,
                target_line_idx=_target_line_idx,
                id_meta=focus_imgs.id_meta,
            )
            content_parts: list[dict[str, Any]] = []
            if _head_text:
                content_parts.append({"type": "text", "text": _head_text})
            content_parts.extend(_inter)
            if _tail_text:
                content_parts.append({"type": "text", "text": _tail_text})
            user_content: str | list[dict[str, Any]] = content_parts or user_text
        else:
            user_content = user_text
    else:
        user_content = user_text

    if hot_meta_out is not None:
        hot_meta_out["system_hash"] = system_hash
        hot_meta_out["system_msg"] = {"role": "system", "content": system_content}
        hot_meta_out["last_msg_id"] = str(kept_msgs[-1].get("msg_id") or "") if kept_msgs else ""
        hot_meta_out["msg_index_map"] = dict(msg_index_map)
        hot_meta_out["seen_msg_ids"] = [
            str(m.get("msg_id") or "")
            for m in (delta_msgs if is_hot_delta else kept_msgs)
            if m.get("msg_id")
        ]
        hot_meta_out["is_hot_delta"] = is_hot_delta
        hot_meta_out["visual_cheatsheet_sent"] = bool(hot_visual_cheatsheet_sent)
        hot_meta_out["seen_image_ids"] = sorted(attached_ids | emitted_older_img_ids)
        hot_meta_out["attached_image_ids"] = sorted(attached_ids)
        # 只有真正值得热留的信息图（目标图/引用图且非纯动画表情）才进 retainable_image_ids；
        # 顺手表情包/仅 same_sender_prev 的图在 commit 时一次性降级为轻存根（不改写旧轮字节）。
        hot_meta_out["retainable_image_ids"] = [
            iid
            for iid in ordered_tail_imgs
            if iid in attached_ids
            and bool(
                (("target" in set((focus_imgs.id_meta.get(iid) or {}).get("sources") or ()))
                 or ("quoted" in set((focus_imgs.id_meta.get(iid) or {}).get("sources") or ())))
                and not (focus_imgs.id_meta.get(iid) or {}).get("is_sticker")
            )
        ]
        hot_meta_out["global_notes_sig"] = global_notes_sig
        hot_meta_out["mood_sig"] = mood_lbl

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]
