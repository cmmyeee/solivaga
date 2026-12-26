"""Dialogue/window helpers for prompt construction (moved verbatim from prompt_builder)."""
from __future__ import annotations

import re
from typing import Any

__all__ = [
    "_TRIGGER_LABELS",
    "_looks_tall_screenshot",
    "trigger_label",
    "_collapse_consecutive_sticker_spam",
    "_collapse_bot_template_spam",
]

_IMG_TOKEN_RE = re.compile(r"\b(img_[0-9a-f]{8,16})\b")

# 触发标签：把内部枚举翻成人话，并且只说真话——真的 @ 我 与被提到名字必须分开，
# 否则模型会把「触发:@我」当成事实，去答一条其实冲着别人说的话。
_TRIGGER_LABELS: dict[str, str] = {
    "at_mention": "@我(直接冲你)",
    "name_mention": "提到我名(本条没有@你,未必在叫你)",
    "followup": "接话(你刚说过话,群里接着聊)",
    "poke": "戳一戳(只碰了你一下,不是提问)",
    "private_dm": "私聊",
    "web_chat": "网页对话",
    "heartflow_tick": "旁听巡检(无人点名你)",
    "proactive": "你自己起的头",
    "bili_done": "视频看完了",
}


def _looks_tall_screenshot(image_id: str, cache: Any) -> bool:
    """整屏长截图（手机截图那种）：像素里正文太小，靠得住的是速记里的转录文本。"""
    if cache is None or not image_id:
        return False
    try:
        meta = cache.get_meta(image_id) if hasattr(cache, "get_meta") else None
        w = int(getattr(meta, "width", 0) or 0)
        h = int(getattr(meta, "height", 0) or 0)
        if not w or not h:
            got = cache.get(image_id) if hasattr(cache, "get") else None
            raw = got[1] if got else b""
            import io as _io

            from PIL import Image as _Image

            with _Image.open(_io.BytesIO(raw)) as im:
                w, h = im.size
        return bool(w and h and (h / float(w)) >= 1.9 and h >= 1400)
    except Exception:
        return False


def trigger_label(trigger_type: str) -> str:
    """渲染给模型看的触发说明；未知类型原样透出，别悄悄改口径。"""
    key = str(trigger_type or "")
    return _TRIGGER_LABELS.get(key, key)


def _collapse_consecutive_sticker_spam(
    messages: list[dict[str, Any]],
    *,
    protected_idx: int | None = None,
    min_run: int = 3,
) -> list[dict[str, Any]]:
    """本地折叠同一个人连续 >=3 条纯动画表情刷屏（保留其原群昵称与最新 img_id，绝不归一化昵称）。"""
    if len(messages) < min_run:
        return messages
    from app.brain.focus_images import _ids_in, is_sticker_msg, plain_text

    def _is_pure_sticker(idx: int, m: dict[str, Any]) -> bool:
        if idx == protected_idx or m.get("is_self") or m.get("is_at_bot"):
            return False
        raw = str(m.get("content_text") or "")
        if "[引用:" in raw or "[已撤回]" in raw:
            return False
        return is_sticker_msg(m) and not plain_text(raw)

    out: list[dict[str, Any]] = []
    i = 0
    n = len(messages)
    while i < n:
        if not _is_pure_sticker(i, messages[i]):
            out.append(messages[i])
            i += 1
            continue
        pid = str(messages[i].get("person_id") or "")
        sname = str(messages[i].get("sender_name") or "")
        j = i + 1
        while (
            j < n
            and _is_pure_sticker(j, messages[j])
            and str(messages[j].get("person_id") or "") == pid
            and str(messages[j].get("sender_name") or "") == sname
        ):
            j += 1
        run_len = j - i
        if run_len >= min_run:
            last_m = dict(messages[j - 1])
            ids = _ids_in(str(last_m.get("content_text") or ""))
            tail_id = f"，最新为 [图片#{ids[-1]}]" if ids else ""
            last_m["content_text"] = f"[连续发送了 {run_len} 个动画表情{tail_id}]"
            out.append(last_m)
        else:
            out.extend(messages[i:j])
        i = j
    return out


_BOT_CMD_RE = re.compile(r"^(?:\[@[^\]]+\]\s*)?/(?:今日猪猪|猪猪加抽|帮助|签到|菜单|抽签|运势|占卜)\b")
_BOT_TEMPLATE_CARD_RE = re.compile(
    r"抓到一只新猪猪|今天已经抽过了|累计抽猪|不需要@就可以玩|幽幽子菜单|的猪圈|主人大人开播了|主人大人下播了|这一播\s*\d+|天亮了，吾醒了|今日就到这儿，改日再续"
)


def _collapse_bot_template_spam(
    messages: list[dict[str, Any]],
    *,
    protected_idx: int | None = None,
    tail_keep: int = 6,
    min_run: int = 3,
) -> list[dict[str, Any]]:
    """折叠距离尾部超过 tail_keep 条的机器人斜杠指令/抽卡/开播报时刷屏（保 KV-Cache，不误折正常群聊互动）。"""
    n = len(messages)
    cutoff = max(0, n - max(0, int(tail_keep)))
    if cutoff < min_run:
        return messages

    def _is_template_spam(idx: int, m: dict[str, Any]) -> bool:
        if idx >= cutoff or idx == protected_idx or m.get("is_self") or m.get("is_at_bot"):
            return False
        raw = str(m.get("content_text") or "").strip()
        if not raw or "[引用:" in raw or "[已撤回]" in raw:
            return False
        return bool(_BOT_CMD_RE.search(raw) or _BOT_TEMPLATE_CARD_RE.search(raw))

    out: list[dict[str, Any]] = []
    i = 0
    while i < n:
        if not _is_template_spam(i, messages[i]):
            out.append(messages[i])
            i += 1
            continue
        j = i + 1
        while j < n and _is_template_spam(j, messages[j]):
            j += 1
        run_len = j - i
        if run_len >= min_run:
            last_m = dict(messages[j - 1])
            last_m["content_text"] = f"[群内机器人抽卡/指令/开播报时刷屏共 {run_len} 条已折叠]"
            out.append(last_m)
        else:
            out.extend(messages[i:j])
        i = j
    return out
