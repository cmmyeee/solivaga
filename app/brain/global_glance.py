"""Cross-stream global glance notes (extracted from heartflow, Phase 3)."""
from __future__ import annotations
from app.sensory.stream_manager import StreamManager
from app.schemas import ChatStreamState

import json
import logging
import re
import time
from typing import Any

from app.memory.scopes import scope_is_private, scope_is_public_thread, scope_is_web

logger = logging.getLogger(__name__)


async def build_global_recent_notes(
    *,
    streams: StreamManager,
    current_stream: ChatStreamState,
    other_streams: list[Any],
    strict_group_privacy: bool,
    is_owner_context: bool = False,
    image_cache: Any = None,
    now_ms: int | None = None,
    limit: int = 5,
) -> list[str]:
    """构建单一大脑的「跨群余光」工作记忆条（近45分钟，最多5行，严格隔离私聊隐私）。

    保持单一心流全局观测：主人在私聊或网页端始终能看到已启用群与独处冲浪的近况余光；
    群聊与非主人私聊在严格隐私模式下不跨群串流。
    """
    from datetime import datetime
    from app.memory.scopes import scope_is_private, scope_is_public_thread, scope_is_web

    if current_stream.chat_type == "public_thread" or scope_is_public_thread(current_stream.stream_id):
        return []

    now = int(now_ms if now_ms is not None else time.time() * 1000)
    trace_floor = now - 45 * 60_000
    unread_floor = now - 30 * 60_000
    in_group = current_stream.chat_type == "group"
    owner_global = bool(is_owner_context or current_stream.chat_type == "web")

    stream_meta: dict[str, tuple[str, str]] = {}
    for s in other_streams or []:
        sid = str(getattr(s, "stream_id", "") or "")
        if sid:
            stream_meta[sid] = (str(getattr(s, "chat_type", "") or ""), str(getattr(s, "chat_name", "") or sid))

    def _allowed_stream(sid: str, ctype: str) -> bool:
        if not sid or sid == current_stream.stream_id:
            return False
        if sid == "autonomy:self":
            return True
        # 严格白名单：只允许已启用且在 other_streams 里的公开群，已禁用群(enabled=0)的旧轨迹不漏入
        if sid not in stream_meta:
            return False
        # 任何窗口都绝不把别人的 private/web/public_thread 内容直接摊到别的群或私聊里
        if (
            ctype in ("private", "web", "public_thread")
            or scope_is_private(sid)
            or scope_is_web(sid)
            or scope_is_public_thread(sid)
        ):
            return False
        if strict_group_privacy and (in_group or not owner_global):
            return False
        return True

    def _compact_msg_preview(txt: str) -> str:
        s = re.sub(r"^\[引用:[^\]]*\]\s*", "", str(txt or "")).strip()
        s = re.sub(r"\[@[^\]]+\]\s*", "", s).strip()
        if "[图片#img_" in s and image_cache is not None and hasattr(image_cache, "summary_for"):
            m_img = re.search(r"\b(img_[0-9a-f]{8,16})\b", s)
            if m_img:
                cap = str(image_cache.summary_for(m_img.group(1)) or "").strip()
                if cap:
                    s = re.sub(r"\[图片(?::[^\]]*)?\]\s*\[图片#img_[^\]]+\]", f"[图:{cap[:26]}]", s)
        s = re.sub(r"\[图片#img_[^\]]+\]", "[图片]", s)
        s = " ".join(s.split())
        return (s[:42] + "…") if len(s) > 42 else s

    events: list[tuple[int, str, str]] = []  # (ts, stream_key, line)

    # 1. 最近自己在别处刚聊过/刚冲浪看到的动态
    try:
        traces = await streams.recent_traces(limit=14)
    except Exception as exc:
        logger.debug("global glance traces skipped: %s", exc)
        traces = []
    latest_trace_by_stream: dict[str, tuple[int, str]] = {}
    for tr in traces or []:
        ts = int(tr.get("created_at") or 0)
        sid = str(tr.get("stream_id") or "")
        if ts < trace_floor or not sid:
            continue
        ctype, cname = stream_meta.get(sid, ("autonomy" if sid == "autonomy:self" else "", sid))
        if not _allowed_stream(sid, ctype):
            continue
        dec = str(tr.get("decision") or "")
        if dec != "spoke" and sid != "autonomy:self":
            continue
        gist = ""
        raw_p = str(tr.get("planner_out") or "").strip()
        if raw_p.startswith("{"):
            try:
                pobj = json.loads(raw_p)
                gist = str(pobj.get("thought") or "").strip()
            except Exception as exc:
                logger.debug("global glance planner_out parse skipped: %s", exc)
                gist = ""
        if not gist:
            raw_e = str(tr.get("expressor_out") or "").strip()
            if raw_e.startswith("["):
                try:
                    arr = json.loads(raw_e)
                    if isinstance(arr, list):
                        gist = " / ".join(str(x).strip() for x in arr if str(x).strip())
                except Exception as exc:
                    logger.debug("global glance expressor_out parse skipped: %s", exc)
                    gist = raw_e
            else:
                gist = raw_e
        gist = " ".join(gist.split())
        if not gist or gist.startswith("sensor_skip"):
            continue
        gist = (gist[:54] + "…") if len(gist) > 54 else gist
        t_str = datetime.fromtimestamp(ts / 1000).strftime("%H:%M")
        label = "独处冲浪" if sid == "autonomy:self" else cname
        verb = "刚看到" if sid == "autonomy:self" else "刚聊过"
        prev = latest_trace_by_stream.get(sid)
        if prev is None or ts > prev[0]:
            latest_trace_by_stream[sid] = (ts, f"- [{t_str} · {label}] 我{verb}：{gist}")

    for sid, (ts, line) in latest_trace_by_stream.items():
        events.append((ts, f"trace:{sid}", line))

    # 2. 其他群近 30 分钟的新鲜未读余光（不依赖 consolidator 延迟）
    for s in other_streams or []:
        sid = str(getattr(s, "stream_id", "") or "")
        ctype = str(getattr(s, "chat_type", "") or "")
        if ctype != "group" or not _allowed_stream(sid, ctype):
            continue
        unread_cnt = int(getattr(s, "unread_count", 0) or 0)
        last_ts = int(getattr(s, "last_msg_at", 0) or 0)
        if unread_cnt < 1 or last_ts < unread_floor:
            continue
        try:
            u_msgs = await streams.unread_messages(sid, limit=6)
        except Exception as exc:
            logger.debug("global glance unread fetch skipped: %s", exc)
            u_msgs = []
        snippets: list[str] = []
        newest_ts = last_ts
        for um in reversed(u_msgs):
            raw_txt = str(um.get("content_text") or "").strip()
            if not raw_txt or "[已撤回]" in raw_txt[:16] or "[动画表情" in raw_txt:
                continue
            who = str(um.get("sender_name") or "群友")[:12]
            prev_txt = _compact_msg_preview(raw_txt)
            if prev_txt:
                snippets.append(f"{who}:{prev_txt}")
                newest_ts = max(newest_ts, int(um.get("created_at") or 0))
            if len(snippets) >= 2:
                break
        if snippets:
            snippets.reverse()
            t_str = datetime.fromtimestamp(newest_ts / 1000).strftime("%H:%M")
            cname = str(getattr(s, "chat_name", "") or sid)
            events.append((newest_ts, f"unread:{sid}", f"- [{t_str} · {cname} · {unread_cnt}条未读] {' / '.join(snippets)}"))

    events.sort(key=lambda item: item[0])
    return [line for _, _, line in events[-max(1, limit) :]]


