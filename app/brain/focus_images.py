"""聚焦图解析（认知瘦身后）：只附「硬关联」的图，其余交给模型自己决定。

    resolve_focus_images(kept_msgs, target_idx, quote_map) -> FocusImages

只收三类客观关系（其余不附 image_url，历史图仍以 #img_xxx 留在对话行里，
模型想看细节可自己调 vision_read）：
  a) 目标消息自己带的图；
  b) 目标消息显式引用的那条消息里的图；
  c) 同一发言人紧邻 target 的上一条消息里带的图。

不再使用「你看/上面/认识」等视觉指代词表或时间窗兜底——语义判断权全部还给大模型。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

_IMG_TOKEN_RE = re.compile(r"\b(img_[0-9a-f]{8,16})\b")
_QUOTE_PREFIX_RE = re.compile(r"^\[引用:[^\]]*\]\s*")
# 行内噪音：引用块、图片/动画表情占位符、图片速记、@ 标记、撤回标记——判断「有没有真文字/视觉指代」时要先去掉
_PLAIN_NOISE_RE = re.compile(
    r"\[(?:引用:[^\]]*|图片:(?:\[[^\]]*\]|[^\]])*|动画表情(?::(?:\[[^\]]*\]|[^\]])*|#[^\]]*)|图片#[^\]]*|视频#[^\]]*|表情:[^\]]*|QQ表情[^\]]*|超级表情:[^\]]*|群动态:[^\]]*|@[^\]]*|已撤回[^\]]*)\]"
)

# 强视觉指代词：明确指向一张图/截图/动图/表情包本身
STRONG_VISUAL_REF_WORDS: tuple[str, ...] = (
    "动图",
    "gif",
    "GIF",
    "这张",
    "那张",
    "看这张",
    "看这图",
    "仔细看",
    "再看",
    "画的",
    "截屏",
    "截图",
    "原图",
    "照片",
    "图里",
    "表情包",
    "里的是谁",
    "那个手",
    "那只手",
    "啥东西",
)
# 弱语境指代词：日常口语高频词（如“你看明天几点”“你认识周杰伦吗”“图个乐”），
# 仅在极短时间窗内且无纯文字引用锚点时作为无路由器兜底参考。
WEAK_VISUAL_REF_WORDS: tuple[str, ...] = (
    "图",
    "上面",
    "你看",
    "认识",
    "表情",
    "谁啊",
)
VISUAL_REF_WORDS: tuple[str, ...] = STRONG_VISUAL_REF_WORDS + WEAK_VISUAL_REF_WORDS
_WEAK_FALSE_POSITIVE_RE = re.compile(
    r"图个|企图|意图|地图|蓝图|拼图|版图|试图|妄图|贪图|力图|上面说|上面通知|上面写着"
)
_STICKER_REF_RE = re.compile(r"表情包|动图|gif|贴纸", re.IGNORECASE)
_INFO_IMG_REF_RE = re.compile(r"截图|截屏|照片|原图|图里|这张图|那张图|画的")

# 元讨论“表情包”这个概念、或追问机器人自己刚发的表情包，不是要重看对方的旧入站图
_META_STICKER_TALK_RE = re.compile(
    r"(?:对待|针对|对于)(?:这种|这类|这些)?表情包"
    r"|对(?:我发的)?表情包.{0,8}(?:注意力|太认真|认真|执着|较真)"
    r"|你发的(?:那个|这个)?(?:表情包|图)"
    r"|(?:少发|别发|不要发|不用(?:那么)?认真.{0,6})表情包",
    re.IGNORECASE,
)
# 视觉纠错（仅用于语义微路由不可用时的确定性兜底）：
# - 强反驳/纠错（这不是/不对/看错/不是这个意思）可跨多轮回溯非表情信息图，或抓紧邻上一轮的活跃贴纸；
# - 弱断言（不是X/这是X，且排除“不是，明天几点吃饭”逗号转折）仅在有确定性 focused_imgs 或紧邻原图时生效。
_EXPLICIT_VISUAL_DENIAL_RE = re.compile(
    r"^(?:这不是|不对|看错|回答.{0,2}不好|不是这个意思)|(?:不是这个意思|看错了|不对啊|不对吧)"
)
_SOFT_CORRECTION_RE = re.compile(r"^(?:不是|这是)[^，,。？！?!]{1,14}$")

SAME_SENDER_WINDOW_MS = 180_000
STICKER_PREV_WINDOW_MS = 45_000
STICKER_SENDER_WINDOW_MS = 25_000
MAX_INTERLEAVED_OTHERS = 3
VISUAL_FALLBACK_WINDOW_MS = 120_000
WEAK_VISUAL_FALLBACK_WINDOW_MS = 90_000
FOLLOWUP_IMAGE_WINDOW_MS = 120_000
PRIVATE_VISUAL_FALLBACK_WINDOW_MS = 480_000

_VISUAL_CONTINUATION_RE = re.compile(
    r"横着读|竖着读|倒着读|怎么读|怎么念|那几个字|上面写|字写|最后那个|左下角|右下角|左上角|右上角|放大看|看清"
)
_CHALLENGE_CUE_RE = re.compile(
    r"是什么东西|那.{1,8}是什么|到底是什么|真的吗|真的假的|不对吧|不对啊|也不对|确定吗|看错|横着读|竖着读|怎么可能|哪有这|胡说|瞎编"
)
_QUESTION_CUE_RE = re.compile(r"[?？]|什么|啥|哪|怎么|吗|呢|不对|确定")
_OVERLAP_STOP_BIGRAMS = frozenset({
    "什么", "东西", "怎么", "这个", "那个", "不是", "意思", "看看", "出来",
    "知道", "自己", "觉得", "可以", "真的", "没有", "就是", "一下", "这么",
    "那么", "所以", "因为", "但是", "还是", "或者", "如果", "已经", "刚才",
    "现在", "今天", "明天", "昨天", "大家", "你们", "我们", "他们", "哈哈",
})


def _content_bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", plain_text(text)).lower()
    if len(clean) < 2:
        return set()
    return {
        clean[i : i + 2]
        for i in range(len(clean) - 1)
        if clean[i : i + 2] not in _OVERLAP_STOP_BIGRAMS
    }


def _find_recent_self_burst(
    kept_msgs: list[dict[str, Any]],
    target_idx: int,
    *,
    max_age_ms: int = FOLLOWUP_IMAGE_WINDOW_MS,
) -> tuple[int | None, int | None, str]:
    """定位目标消息前最近一段连续 self 回复：(burst_start, burst_end, merged_text)。"""
    t_ts = _ts_of(kept_msgs[target_idx])
    others_between = 0
    burst_end: int | None = None
    idx = target_idx - 1
    while idx >= 0:
        m = kept_msgs[idx]
        if t_ts and _ts_of(m) and (t_ts - _ts_of(m)) > max_age_ms:
            break
        if _is_self(m):
            burst_end = idx
            break
        others_between += 1
        if others_between > 2:
            break
        idx -= 1
    if burst_end is None:
        return None, None, ""
    burst_start = burst_end
    end_ts = _ts_of(kept_msgs[burst_end])
    while burst_start > 0:
        prev_m = kept_msgs[burst_start - 1]
        if _is_self(prev_m) and (not end_ts or not _ts_of(prev_m) or abs(end_ts - _ts_of(prev_m)) <= 30_000):
            burst_start -= 1
        else:
            break
    merged = " ".join(plain_text(_text_of(kept_msgs[i])) for i in range(burst_start, burst_end + 1)).strip()
    return burst_start, burst_end, merged


def is_followup_challenge_turn(
    kept_msgs: list[dict[str, Any]],
    target_idx: int | None,
) -> bool:
    """判定目标消息是否正在紧接着追问或质疑机器人上一轮刚说过的话。"""
    if not kept_msgs or target_idx is None or not (0 <= target_idx < len(kept_msgs)):
        return False
    target = kept_msgs[target_idx]
    if _is_self(target):
        return False
    body = plain_text(_text_of(target))
    if not body or len(body) < 3:
        return False
    burst_start, _burst_end, self_txt = _find_recent_self_burst(kept_msgs, target_idx)
    if burst_start is None or not self_txt:
        return False
    if _CHALLENGE_CUE_RE.search(body):
        return True
    if _QUESTION_CUE_RE.search(body) and (_content_bigrams(body) & _content_bigrams(self_txt)):
        return True
    return False


def _self_focused_imgs(msg: Mapping[str, Any] | None) -> list[str]:
    """读取 self 气泡落库时记录的聚焦图 ID（确定性状态，替代靠动物/画面词表猜谜）。"""
    if not msg or not _is_self(msg):
        return []
    raw = msg.get("raw_meta")
    if raw is None:
        raw = msg.get("raw_meta_json")
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, dict):
        return []
    fimgs = raw.get("focused_imgs")
    if not isinstance(fimgs, list):
        return []
    out: list[str] = []
    for item in fimgs:
        iid = str(item or "").strip()
        if iid and _IMG_TOKEN_RE.fullmatch(iid) and iid not in out:
            out.append(iid)
    return out


def recent_self_focused_images(
    kept_msgs: list[dict[str, Any]],
    target_idx: int | None,
    *,
    max_age_ms: int = PRIVATE_VISUAL_FALLBACK_WINDOW_MS,
) -> list[str]:
    """返回目标消息前最近一段连续 self 回复里实际看过的聚焦图 ID 列表。"""
    if not kept_msgs or target_idx is None or not (0 <= target_idx < len(kept_msgs)):
        return []
    burst_start, burst_end, _self_txt = _find_recent_self_burst(
        kept_msgs, target_idx, max_age_ms=max_age_ms
    )
    if burst_start is None or burst_end is None:
        return []
    out: list[str] = []
    for i in range(burst_start, burst_end + 1):
        for iid in _self_focused_imgs(kept_msgs[i]):
            if iid not in out:
                out.append(iid)
    return out


def _images_of_msg_or_quote(
    m: Mapping[str, Any],
    qmap: Mapping[str, dict[str, Any]],
    by_id: Mapping[str, dict[str, Any]],
    by_seq: Mapping[int, dict[str, Any]] | None = None,
    kept_msgs: list[dict[str, Any]] | None = None,
) -> tuple[list[str], bool]:
    """返回单条消息自身或它显式引用的消息里携带的图片 `(img_ids, is_sticker)`。"""
    m_txt = _text_of(m)
    if not m_txt or "[已撤回]" in m_txt[:16]:
        return [], False
    own_ids = _ids_in(m_txt)
    if own_ids:
        return own_ids[-1:], is_sticker_msg(m)
    m_qid = quoted_msg_id(m_txt)
    q_ref = (qmap.get(m_qid) or by_id.get(m_qid)) if m_qid else None
    if q_ref is None and (m_qid or "[引用:" in m_txt) and kept_msgs is not None:
        from app.brain.thread_graph import parse_msg_reference

        resolved_qid, _snip, _body, _qseq, _ats = parse_msg_reference(
            dict(m), by_id=dict(by_id), by_seq=dict(by_seq or {}), window=kept_msgs
        )
        if resolved_qid:
            q_ref = qmap.get(resolved_qid) or by_id.get(resolved_qid)
    if q_ref is not None and q_ref is not m and "[已撤回]" not in _text_of(q_ref)[:16]:
        q_ids = _ids_in(_text_of(q_ref))
        if q_ids:
            return q_ids[-1:], is_sticker_msg(q_ref)
    return [], False


def _find_followup_info_image(
    kept_msgs: list[dict[str, Any]],
    target_idx: int,
    qmap: Mapping[str, dict[str, Any]],
    by_id: Mapping[str, dict[str, Any]],
    *,
    by_seq: Mapping[int, dict[str, Any]] | None = None,
    allow_active_sticker: bool = False,
    active_self_focused: list[str] | None = None,
) -> list[str]:
    """确定性兜底（仅在语义微路由未启用或超时时使用）：延续上一轮刚看过的图。"""
    target = kept_msgs[target_idx]
    body = plain_text(_text_of(target))
    if not body or _META_STICKER_TALK_RE.search(body):
        return []
    burst_start, _burst_end, self_txt = _find_recent_self_burst(kept_msgs, target_idx)
    if burst_start is None or not self_txt:
        return []

    has_layout_cue = bool(_VISUAL_CONTINUATION_RE.search(body))
    has_term_followup = bool(_QUESTION_CUE_RE.search(body) and (_content_bigrams(body) & _content_bigrams(self_txt)))
    has_explicit_denial = bool(len(body) >= 3 and _EXPLICIT_VISUAL_DENIAL_RE.search(body))
    has_soft_correction = bool(len(body) >= 3 and _SOFT_CORRECTION_RE.search(body))
    if not (has_layout_cue or has_term_followup or has_explicit_denial or has_soft_correction):
        return []

    # 1. 最优先使用上一轮 self 气泡落库记录的确定性聚焦图（不挑动物/画风词表，换话题后自动清空）
    if active_self_focused:
        return active_self_focused[-1:]

    # 2. 兼容历史无 raw_meta.focused_imgs 的旧消息：
    #    - 紧邻上一轮 self 回复前若直接是一张图（含私聊活跃动图），优先返回；
    #    - 仅弱断言（“这是我刚买的键盘”等）绝不越过纯文字回合翻旧账；
    #    - 明确布局追问/术语追问/强反驳（“不对啊不是这个意思”）可回溯最多 12 条找非表情信息图/引用图。
    self_ts = _ts_of(kept_msgs[burst_start])
    if has_explicit_denial or has_soft_correction:
        cursor = burst_start - 1
        while cursor >= 0:
            m = kept_msgs[cursor]
            if _is_self(m):
                break
            mts = _ts_of(m)
            if self_ts and mts and (self_ts - mts) > 60_000:
                break
            ids, is_stk = _images_of_msg_or_quote(m, qmap, by_id, by_seq, kept_msgs)
            if ids:
                if not is_stk or allow_active_sticker:
                    return ids[-1:]
                break
            if plain_text(_text_of(m)):
                break
            cursor -= 1
        if has_soft_correction and not (has_layout_cue or has_term_followup or has_explicit_denial):
            return []

    max_lookback_ms = PRIVATE_VISUAL_FALLBACK_WINDOW_MS if allow_active_sticker else 240_000
    cursor = burst_start - 1
    scanned = 0
    while cursor >= 0 and scanned < 12:
        m = kept_msgs[cursor]
        scanned += 1
        mts = _ts_of(m)
        if self_ts and mts and (self_ts - mts) > max_lookback_ms:
            break
        if _is_self(m):
            cursor -= 1
            continue
        ids, is_stk = _images_of_msg_or_quote(m, qmap, by_id, by_seq, kept_msgs)
        if ids and not is_stk:
            return ids[-1:]
        cursor -= 1
    return []

def is_sticker_msg(msg: Mapping[str, Any] | None) -> bool:
    """判断一条消息是否主要是动画表情/表情包（短半衰期情绪标点），区别于截图/立绘。"""
    txt = _text_of(msg)
    return "[动画表情" in txt or "[表情:" in txt or "|QQ备注:" in txt
# 私聊/网页 1:1：仅放宽非表情图的时间窗，动画表情依然短半衰期且过话题即截断
PRIVATE_SENDER_WINDOW_MS = 180_000
MAX_FOCUS_IMAGES = 4


@dataclass(slots=True)
class FocusImages:
    """一轮对话的聚焦图结果：ids 为空即「这轮没有图」。"""

    ids: list[str] = field(default_factory=list)
    mode: str = "text_only"  # text_only | image_primary | text_and_image
    reason: str = ""
    # 每张图对应的来源集合与是否纯表情包，例如 {"img_abc": {"sources": {"target"}, "is_sticker": False}}
    id_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 每张图归属的原始消息 msg_id（用于精确锚定到对话行）
    id_to_msg_id: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.ids)


def _text_of(msg: Mapping[str, Any] | None) -> str:
    if not msg:
        return ""
    return str(msg.get("content_text") or "")


def _ids_in(text: str) -> list[str]:
    return _IMG_TOKEN_RE.findall(str(text or ""))


def _ts_of(msg: Mapping[str, Any]) -> int:
    try:
        return int(msg.get("created_at") or 0)
    except Exception:
        return 0


def _pid_of(msg: Mapping[str, Any]) -> str:
    return str(msg.get("person_id") or "")


def _is_self(msg: Mapping[str, Any]) -> bool:
    return bool(msg.get("is_self")) or _pid_of(msg) == "SELF"


def quoted_msg_id(text: str) -> str:
    """取出行首 [引用:id ...] 里的被引消息号（没有则空串）。"""
    m = re.match(r"^\[引用:([^\]\s“\"']+)", str(text or ""))
    return m.group(1).strip() if m else ""


def plain_text(text: str) -> str:
    """去掉引用块/图片速记/@/撤回标记后的纯文字。"""
    body = _QUOTE_PREFIX_RE.sub("", str(text or ""))
    return _PLAIN_NOISE_RE.sub(" ", body).strip()


def has_strong_visual_reference(text: str) -> bool:
    body = plain_text(text)
    if not body or _META_STICKER_TALK_RE.search(body):
        return False
    return any(word in body for word in STRONG_VISUAL_REF_WORDS)


def has_visual_reference(text: str) -> bool:
    body = plain_text(text)
    if not body or _META_STICKER_TALK_RE.search(body):
        return False
    if any(word in body for word in STRONG_VISUAL_REF_WORDS):
        return True
    cleaned = _WEAK_FALSE_POSITIVE_RE.sub("", body)
    return any(word in cleaned for word in WEAK_VISUAL_REF_WORDS)


def pick_target_idx(
    kept_msgs: list[dict[str, Any]],
    focus_msg_id: str | None = None,
    focus_person_id: str | None = None,
) -> int | None:
    """定位「这一轮真正要回的那条消息」的下标（Planner 与 Talker 共用同一套判定）。"""
    if not kept_msgs:
        return None
    if focus_msg_id:
        for idx in range(len(kept_msgs) - 1, -1, -1):
            m = kept_msgs[idx]
            if not m.get("is_self") and str(m.get("msg_id") or "") == str(focus_msg_id):
                return idx
    search_floor = max(0, len(kept_msgs) - 6)
    if focus_person_id:
        for idx in range(len(kept_msgs) - 1, search_floor - 1, -1):
            m = kept_msgs[idx]
            if (
                not m.get("is_self")
                and str(m.get("person_id") or "") == str(focus_person_id)
                and m.get("is_at_bot")
            ):
                return idx
        for idx in range(len(kept_msgs) - 1, search_floor - 1, -1):
            m = kept_msgs[idx]
            if not m.get("is_self") and str(m.get("person_id") or "") == str(focus_person_id):
                return idx
    for idx in range(len(kept_msgs) - 1, max(-1, len(kept_msgs) - 5), -1):
        m = kept_msgs[idx]
        if m.get("is_self"):
            # 我已经回复过的旧 @我 不再越过我的回复重新捞成当前目标消息
            break
        if m.get("is_at_bot"):
            return idx
    for idx in range(len(kept_msgs) - 1, -1, -1):
        if not kept_msgs[idx].get("is_self"):
            return idx
    return None


def _within_same_sender_window(
    target: Mapping[str, Any],
    prev: Mapping[str, Any],
    *,
    same_sender_window_ms: int,
    sticker_prev_window_ms: int,
) -> bool:
    """同发言人上一条图是否还在合理时间边界内（缺时间戳时保持旧行为：允许）。"""
    target_ts = _ts_of(target)
    prev_ts = _ts_of(prev)
    if not (target_ts > 0 and prev_ts > 0 and target_ts >= prev_ts):
        return True
    gap_ms = target_ts - prev_ts
    limit = sticker_prev_window_ms if is_sticker_msg(prev) else same_sender_window_ms
    return gap_ms <= int(limit)


def resolve_focus_images(
    kept_msgs: list[dict[str, Any]],
    target_idx: int | None,
    quote_map: Mapping[str, dict[str, Any]] | None = None,
    *,
    same_sender_window_ms: int = SAME_SENDER_WINDOW_MS,
    sticker_prev_window_ms: int = STICKER_PREV_WINDOW_MS,
    max_interleaved_others: int = MAX_INTERLEAVED_OTHERS,
    visual_fallback_window_ms: int = VISUAL_FALLBACK_WINDOW_MS,
    max_images: int = MAX_FOCUS_IMAGES,
) -> FocusImages:
    """纯机械解析：只附「硬关联」的图，不再用任何词表/时间窗猜测「他是不是在说图」。

    只收三类：
      a) 目标消息自己带的图；
      b) 目标消息显式引用的那条旧消息里的图；
      c) 同一发言人紧邻 target 的上一条消息里带的图。

    (c) 保留时间边界：纯动画表情超过 `sticker_prev_window_ms`（默认 45 秒）、普通图片/截图超过
    `same_sender_window_ms`（默认 3 分钟）就不再拉进本轮，防止隔夜旧图被拽进新场次。
    5 秒~45 秒前随手发的表情包或 3 分钟内发的图仍允许进入 focus_imgs——因果区分交给时间线原位内联。

    其余图片仍以 `#img_xxx` 留在对话行里，模型想看细节随时可以调 vision_read。
    """
    if not kept_msgs or target_idx is None or not (0 <= target_idx < len(kept_msgs)):
        return FocusImages([], "text_only", "no_target")

    qmap = quote_map or {}
    target = kept_msgs[target_idx]
    t_text = _text_of(target)
    ordered: list[str] = []
    source_map: dict[str, set[str]] = {}
    sticker_map: dict[str, bool] = {}
    msg_id_map: dict[str, str] = {}

    def _push(ids: list[str], source: str, msg: Mapping[str, Any] | None) -> None:
        mid = str((msg or {}).get("msg_id") or "")
        stk = is_sticker_msg(msg)
        for iid in ids:
            if iid in ordered:
                ordered.remove(iid)
            ordered.append(iid)
            source_map.setdefault(iid, set()).add(source)
            sticker_map[iid] = bool(sticker_map.get(iid)) or stk
            if mid:
                msg_id_map[iid] = mid

    # a) 目标自己带的图（引用前缀里的占位符不算本条自己的图）
    own = _ids_in(_QUOTE_PREFIX_RE.sub("", t_text))
    _push(own, "target", target)

    # b) 目标显式引用的那条消息里的图
    quoted_ids: list[str] = []
    by_id: dict[str, dict[str, Any]] = {
        str(m.get("msg_id") or ""): m for m in kept_msgs if m.get("msg_id")
    }
    qid = quoted_msg_id(t_text)
    q_msg = (qmap.get(qid) or by_id.get(qid)) if qid else None
    if q_msg is None:
        try:
            from app.brain.thread_graph import parse_msg_reference

            by_seq: dict[int, dict[str, Any]] = {}
            for _km in kept_msgs:
                _rm = _km.get("raw_meta_json") or _km.get("raw_meta")
                if not _rm:
                    continue
                try:
                    _md = json.loads(_rm) if isinstance(_rm, str) else _rm
                except Exception:
                    _md = None
                if isinstance(_md, dict):
                    _raw_seq = _md.get("message_seq") or _md.get("real_seq")
                    if _raw_seq is not None and str(_raw_seq).isdigit():
                        _seq_i = int(_raw_seq)
                        if _seq_i > 0:
                            by_seq[_seq_i] = _km
            resolved_qid, _snip, _body, _qseq, _ats = parse_msg_reference(
                dict(target), by_id=by_id, by_seq=by_seq, window=kept_msgs
            )
            if resolved_qid:
                q_msg = qmap.get(resolved_qid) or by_id.get(resolved_qid)
        except Exception:
            q_msg = None
    if q_msg is not None and q_msg is not target and "[已撤回]" not in _text_of(q_msg)[:16]:
        quoted_ids = _ids_in(_text_of(q_msg))
        _push(quoted_ids, "quoted", q_msg)

    # c) 同一发言人紧邻上一条消息的图（严格紧邻，不跨别人的插话搜索）
    same_sender_prev = False
    if target_idx > 0 and not _is_self(target):
        prev = kept_msgs[target_idx - 1]
        if not _is_self(prev) and _pid_of(prev) == _pid_of(target) and _pid_of(target):
            prev_ids = _ids_in(_text_of(prev))
            if prev_ids and _within_same_sender_window(
                target,
                prev,
                same_sender_window_ms=same_sender_window_ms,
                sticker_prev_window_ms=sticker_prev_window_ms,
            ):
                _push(prev_ids, "same_sender_prev", prev)
                same_sender_prev = True

    ids = ordered[-max_images:] if max_images > 0 else []
    if not ids:
        return FocusImages([], "text_only", "no_image")
    mode = "image_primary" if (own or quoted_ids) else "text_and_image"
    reasons: list[str] = []
    if own:
        reasons.append("target")
    if quoted_ids:
        reasons.append("quoted")
    if same_sender_prev:
        reasons.append("same_sender_prev")
    id_meta = {
        iid: {
            "sources": set(source_map.get(iid) or ()),
            "is_sticker": bool(sticker_map.get(iid)),
        }
        for iid in ids
    }
    id_to_msg_id = {iid: msg_id_map.get(iid, "") for iid in ids}
    return FocusImages(ids, mode, "+".join(reasons) or "image", id_meta, id_to_msg_id)
