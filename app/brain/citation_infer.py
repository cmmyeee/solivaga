"""Deterministic memory citation inference for plain-text and autonomy turns.

Explicit `[mem:N]` / JSON `mem` tags always win when present.  When models skip
optional trailing tags (observed 0/355 traces after switching to plain-text),
this module attributes citations conservatively ONLY on delivered non-silent turns:
1. Memory IDs explicitly returned by `memory_search` during the same turn;
2. Injected memories whose concrete entity (>=2 chars, non-stopword) appears
   verbatim in the spoken reply, OR that share >=2 distinct 2-char content tokens
   with a substantive spoken reply (>=6 chars).
"""
from __future__ import annotations

import re
from typing import Any, Iterable

_CLEAN_RE = re.compile(r"[\s，。！？、；：,.!?;…\"'“”‘’()（）\[\]【】<>《》·]+")
_MEME_LINE_RE = re.compile(r"\[(?:meme|QQ表情|图片|动画表情)[^\]]*\]", re.IGNORECASE)
_STOP_BIGRAMS = frozenset({
    "今天", "明天", "昨天", "刚才", "现在", "觉得", "知道", "就是", "不是", "还是",
    "可以", "没有", "什么", "怎么", "为什", "这个", "那个", "一个", "一样", "已经",
    "真的", "感觉", "应该", "可能", "自己", "我们", "你们", "他们", "群里", "群友",
    "老板", "大家", "一下", "一点", "这么", "那么", "不要", "不能", "不会", "不过",
    "所以", "因为", "但是", "然后", "或者", "如果", "而且", "比较", "其实", "反正",
    "哈哈", "呵呵", "确实", "行吧", "好吧", "算了", "没事", "直接", "出来", "进去",
    "看到", "听到", "说到", "聊到", "提到", "问我", "让我", "跟我", "对吧", "是吧",
})
_GENERIC_ENTITIES = frozenset({"我", "你", "他", "她", "群聊", "群友", "大家", "机器人", "自己", "QQ", "B站", "AI"})


def _normalize_text(text: str) -> str:
    stripped = _MEME_LINE_RE.sub(" ", str(text or ""))
    return _CLEAN_RE.sub("", stripped).lower()


def _content_bigrams(norm_text: str) -> set[str]:
    if len(norm_text) < 2:
        return set()
    return {
        norm_text[i : i + 2]
        for i in range(len(norm_text) - 1)
        if norm_text[i : i + 2] not in _STOP_BIGRAMS
    }


def _match_memory(reply_norm: str, reply_bgs: set[str], mem: Any) -> bool:
    if len(reply_norm) < 4:
        return False
    raw_entities = getattr(mem, "entities", None) or []
    for ent in raw_entities:
        es = str(ent or "").strip()
        if es in _GENERIC_ENTITIES:
            continue
        en = _CLEAN_RE.sub("", es).lower()
        if len(en) >= 2 and en not in _STOP_BIGRAMS and en in reply_norm:
            return True
    if len(reply_norm) < 6 or not reply_bgs:
        return False
    summary = str(getattr(mem, "summary", "") or "")
    kw = str(getattr(mem, "keywords_aliases", "") or "")
    mem_bgs = _content_bigrams(_CLEAN_RE.sub("", f"{summary} {kw}").lower())
    return len(reply_bgs & mem_bgs) >= 2


def infer_used_memory_ids(
    *,
    explicit_ids: Iterable[str] = (),
    searched_ids: Iterable[str] = (),
    injected_ids: Iterable[str] = (),
    spoken_texts: Iterable[str] = (),
    memories: Iterable[Any] = (),
    max_inferred: int = 4,
) -> list[str]:
    """Return deduplicated memory IDs genuinely used by a delivered turn."""
    explicit = list(dict.fromkeys(str(x).strip() for x in (explicit_ids or ()) if str(x).strip()))
    if explicit:
        return explicit[:12]

    joined_texts = [str(t or "") for t in (spoken_texts or ()) if str(t or "").strip()]
    if not joined_texts:
        return []

    cap = max(1, int(max_inferred))
    out: list[str] = []
    seen: set[str] = set()

    for mid in searched_ids or ():
        ms = str(mid or "").strip()
        if ms and ms not in seen:
            seen.add(ms)
            out.append(ms)
            if len(out) >= cap:
                return out

    reply_norm = _normalize_text(" ".join(joined_texts))
    reply_bgs = _content_bigrams(reply_norm)
    inj_set = {str(x).strip() for x in (injected_ids or ()) if str(x).strip()}
    if not inj_set or len(reply_norm) < 4:
        return out

    for mem in memories or ():
        mid = str(getattr(mem, "memory_id", "") or "").strip()
        if not mid or mid in seen or mid not in inj_set:
            continue
        if _match_memory(reply_norm, reply_bgs, mem):
            seen.add(mid)
            out.append(mid)
            if len(out) >= cap:
                break
    return out
