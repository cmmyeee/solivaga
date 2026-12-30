"""Structural bubble hygiene and delivery cleanup for outbound chat bubbles."""

from __future__ import annotations

import json
import random
import re
import time
from typing import Any

_RP_STAGE_DIR_RE = re.compile(
    r"^(?:\*[^*\n]{1,30}\*|[（(](?:笑|低笑|轻笑|微笑|叹气|点头|摇头|托腮|翻白眼|摸头|摆手|沉默|盯|捂脸|撇嘴)[^）)\n]{0,16}[）)]|安静地笑|轻轻叹气|微笑着)$"
)
_POISON_PATTERN_RE = re.compile(
    r"您好|抱歉|不好意思|[\*:：#`]|\[图片加载失败|https?://|主人大人|吾[不没也]|笑点(?:在于?|就是|压根不在)|最大的感想|反差笑点|二创原型|气泡尾巴|合体版|提示词|如图所示|寒酸得有点可爱|一律不接|也不认输|爱复读同一问题"
)
# 混进气泡里的「写作指令 / 思考过程」痕迹：宁可少说一句，也不能把内心旁白念出来。
_COT_LEAK_RE = re.compile(
    r"用户想让我|改写成|输出格式|示例\d|JSON\s*数组|拆成单字|要表达[:：]"
    r"|我们需要回答|我们需要(?:先)?思考|让我(?:先)?想想|思考[:：]"
    r"|短回复即可|简短回(?:一句|复)?|保持极短|回一句短的|回复要短|不要太啰嗦|用大白话回|顺着回一句"
    r"|其实我是想(?:调侃|吐槽|问|说|接|回)[^。！？\n]{0,20}[。\.!！]\s*(?:短回复|简短|保持|回|发)"
    r"|^\s*(?:We need to|Let me think|The user (?:is asking|wants))",
    re.IGNORECASE,
)
_HTML_BREAK_TAG_RE = re.compile(r"<\s*/?\s*(?:br|hr)\s*/?\s*>", re.IGNORECASE)
_QUOTED_SPAN_RE = re.compile(r'(“[^”\n]*”|「[^」\n]*」|『[^』\n]*』|《[^》\n]*》|"[^"\n]*")')


def _replace_unquoted_em_dash(text: str) -> str:
    """只把引号外的破折号（AI 书面腔）收成逗号，保留引号/书名号内的原标题原字（如“吾去！录晚矣——”）。"""
    parts = _QUOTED_SPAN_RE.split(text)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"\s*[—─]{2,}\s*", "，", parts[i])
    return "".join(parts)


def _unwrap_jsonish_line(s: str) -> list[str]:
    """Unwraps accidental JSON array/object text so raw brackets never leak to chat."""
    txt = s.strip()
    if re.fullmatch(r"\[QQ表情(?::[^\[\]]{1,16}|#\d{1,4})\]", txt):
        return [txt]
    if txt.startswith("[") and txt.endswith("]"):
        try:
            arr = json.loads(txt)
            if isinstance(arr, list):
                return [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            # 只有内部不含 `]` 时才当作单个错括号容器剥外框，绝不破坏 `[标签] 正文 [标签]` 结构
            if "]" not in txt[1:-1]:
                inner = txt[1:-1].strip().strip("\"'")
                return [inner] if inner else []
            return [txt]
    if txt.startswith("{") and txt.endswith("}"):
        try:
            obj = json.loads(txt)
            if isinstance(obj, dict):
                for key in ("bubbles", "messages", "replies"):
                    if isinstance(obj.get(key), list):
                        return [str(x).strip() for x in obj[key] if str(x).strip()]
                for key in ("text", "content", "reply", "msg", "message", "intent"):
                    if isinstance(obj.get(key), str) and obj[key].strip():
                        return [obj[key].strip()]
        except Exception:
            pass
    return [txt]


def _extract_bubbles(content: str) -> list[str]:
    from app.llm.gateway import extract_json_array, extract_json_object

    arr = extract_json_array(content)
    if arr:
        return arr
    obj = extract_json_object(content)
    if obj:
        for key in ("bubbles", "messages", "replies"):
            if isinstance(obj.get(key), list):
                vals = [str(x).strip() for x in obj[key] if str(x).strip()]
                if vals:
                    return vals
        for key in ("text", "content", "reply", "msg", "message"):
            if isinstance(obj.get(key), str) and obj[key].strip():
                return [obj[key].strip()]
    out: list[str] = []
    for ln in str(content or "").splitlines():
        stripped = ln.strip()
        if not stripped or stripped.startswith("```") or _COT_LEAK_RE.search(stripped):
            continue
        out.extend(_unwrap_jsonish_line(stripped))
    return out


_SPACE_CLAUSE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


def _join_clauses_with_comma(parts: list[str]) -> str:
    if not parts:
        return ""
    acc = parts[0].strip()
    for p in parts[1:]:
        p_clean = p.strip()
        if not p_clean:
            continue
        if not acc:
            acc = p_clean
            continue
        if re.search(r"https?://\S+$", acc) or re.match(r"^https?://", p_clean):
            acc = f"{acc}\n{p_clean}"
        elif acc[-1] in "，,。！？!?；;：:…~～":
            acc = f"{acc}{p_clean}"
        else:
            acc = f"{acc}，{p_clean}"
    return acc


def _normalize_cjk_space_clauses(line: str, *, allow_split: bool) -> list[str]:
    """Preserves natural QQ CJK space-pauses without forcing artificial commas; only splits genuinely long lines."""
    parts = [p.strip() for p in _SPACE_CLAUSE_RE.split(line) if p.strip()]
    if len(parts) <= 1:
        return [line]
    total_len = sum(len(p) for p in parts)
    if allow_split and len(parts) >= 2 and total_len >= 28:
        mid = max(1, len(parts) // 2)
        first = " ".join(parts[:mid]).strip()
        second = " ".join(parts[mid:]).strip()
        if first and second:
            return [first, second]
    return [line]


# 出站气泡绝不能带出内部协议/上下文标记（保留 [QQ表情:xxx] / [QQ表情#123]）
_LEAKED_DELIM_RE = re.compile(r"<<(?:END_)?(?:EXTERNAL_DATA|UNTRUSTED_TOOL_DATA[^>\n]*)>>", re.IGNORECASE)
_LEAKED_THREAD_PREFIX_RE = re.compile(
    r"^\[T\d+\s*\|[^\]]{1,120}\]\s*(?:[^:\n]{1,24}\s*->\s*[^:\n]{1,24}:\s*)?"
)
_LEAKED_LEADING_TAG_RE = re.compile(
    r"^(?:"
    r"\[(?:引用|二级引用|回复|群动态|id=|@|图片#|视频#|合并转发)[^\]]{0,160}\]"
    r"|\[[^\[\]|]{1,24}\|[^\[\]]{1,100}\]"
    r")\s*"
)
_LEAKED_INLINE_TOKEN_RE = re.compile(
    r"\[(?:id=ob_[0-9A-Za-z_]+|图片#img_[0-9a-f]{8,16}(?:\|[^\]]*)?|视频#img_[0-9a-f]{8,16}(?:\|[^\]]*)?"
    r"|(?:to|meme|mood|mem)\s*[:：][^\]]{1,48})\]",
    re.IGNORECASE,
)


def _strip_leaked_internal_tags(text: str) -> str:
    s = _LEAKED_DELIM_RE.sub("", str(text or "")).strip()
    s = _LEAKED_THREAD_PREFIX_RE.sub("", s).strip()
    for _ in range(3):
        nxt = _LEAKED_LEADING_TAG_RE.sub("", s).strip()
        if nxt == s:
            break
        s = nxt
    s = _LEAKED_INLINE_TOKEN_RE.sub("", s).strip()
    return s


def sanitize_bubbles(raw_lines: list[str], *, max_bubbles: int = 3) -> list[str]:
    """Minimal structural cleanup: unwrap leaked JSON/markdown/RP stage directions, normalize CJK space-commas, and cap at <=max_bubbles short bubbles."""
    cap = max(1, min(6, int(max_bubbles or 3)))
    cleaned_raw: list[str] = []
    expanded: list[str] = []
    # 不在展开前按 max(4, cap) 提前截断，让所有有效行进入后续合并逻辑，避免第 5+ 项静默丢字（P3-02）
    for item in raw_lines[:24]:
        for sub in str(item or "").splitlines():
            if sub.strip():
                expanded.extend(_unwrap_jsonish_line(sub))

    for item in expanded:
        s = _HTML_BREAK_TAG_RE.sub("", item.strip()).strip()
        if not s or _COT_LEAK_RE.search(s):
            continue
        s = _strip_leaked_internal_tags(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)
        s = re.sub(r"\*([^*\n]{1,24})\*", "", s).strip()
        s = re.sub(r"^(?:[-*•]+|\d+[.、)）])\s+", "", s)
        s = s.replace("\\n", " ").strip()
        s = _strip_leaked_internal_tags(s)
        if not s or _COT_LEAK_RE.search(s):
            continue
        if _RP_STAGE_DIR_RE.match(s):
            continue
        if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
            # Never emit unparsed JSON containers as raw chat messages
            if not re.search(r"表情|图片|引用", s):
                continue
        if (
            (s.startswith("{") and any(k in s for k in ('"thought"', '"speech_plan"', '"action"', '"mood_delta"', '"bubbles"')))
            or ('"action"' in s and '"speech_plan"' in s and "{" in s)
            or re.search(r"对方[「『\"].{1,40}[」』\"]\s*(?:→|->)\s*\{", s)
            or re.search(r"<\s*[｜|]*\s*DSML", s, re.IGNORECASE)
        ):
            # Never emit truncated/malformed planner JSON, echoed example lines, or raw DSML tool tags
            continue
        s = _replace_unquoted_em_dash(s)
        s = re.sub(r"^，+|，+$", "", s)
        s = re.sub(r"，{2,}", "，", s)
        s = re.sub(r"\s{2,}", " ", s).strip()
        if s:
            cleaned_raw.append(s[:320])

    if not cleaned_raw:
        return []

    if len(cleaned_raw) == 1:
        return _normalize_cjk_space_clauses(cleaned_raw[0], allow_split=True)[:cap]

    # cap 条以内的短气泡原样放行（真人就是「啊」「真的？」「笑死」连着发），
    # 只有超过 cap 条才把多出来的尾巴并进最后一口气，不再静默丢字。
    out: list[str] = []
    for line in cleaned_raw[:cap]:
        norm = _normalize_cjk_space_clauses(line, allow_split=False)
        if norm and norm[0]:
            out.append(norm[0][:320])
    if len(cleaned_raw) > cap:
        tail = _join_clauses_with_comma(cleaned_raw[cap - 1 :])
        out = [*out[: cap - 1], tail]
    return [b for b in out if b][:cap]


_SENT_SPLIT_RE = re.compile(r"(?<=[。；！？!?])\s*|(?<=，)\s*")


def _strip_casual_period(text: str) -> str:
    """Drops stiff trailing Chinese periods while preserving ellipsis, ?, !, ~."""
    s = text.strip()
    if s.endswith("。") and not s.endswith("。。"):
        s = s[:-1].strip()
    return s


def humanize_chat_bubbles(
    bubbles: list[str],
    *,
    max_bubbles: int = 3,
    split_threshold: int = 34,
) -> list[str]:
    """Breaks genuinely long dense AI paragraphs into 1~2 natural QQ bursts without force-splitting normal single sentences."""
    out: list[str] = []
    for raw in bubbles:
        s = _strip_casual_period(str(raw or ""))
        if not s:
            continue
        if len(s) >= max(24, int(split_threshold)) and not re.search(r"https?://", s):
            pieces = [p.strip("，,。；; ") for p in _SENT_SPLIT_RE.split(s) if p.strip("，,。；; ")]
            merged: list[str] = []
            for p in pieces:
                if merged and (len(p) < 5 or len(merged[-1]) + len(p) + 1 <= 24):
                    merged[-1] = f"{merged[-1]}，{p}"
                else:
                    merged.append(p)
            if 2 <= len(merged) <= max_bubbles:
                out.extend(_strip_casual_period(m) for m in merged if m)
                continue
        out.append(s)

    if len(out) > max_bubbles:
        tail = _join_clauses_with_comma(out[max_bubbles - 1 :])
        out = [*out[: max_bubbles - 1], _strip_casual_period(tail)]
    return [b for b in out if b][:max_bubbles]
