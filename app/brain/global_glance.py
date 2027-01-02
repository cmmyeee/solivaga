"""Cross-stream global glance notes (extracted from heartflow, Phase 3)."""
from __future__ import annotations
from datetime import datetime
import hashlib
import json
import logging
import re
import time
from typing import Any

from app.sensory.stream_manager import StreamManager
from app.schemas import ChatStreamState
from app.memory.scopes import scope_is_group, scope_is_public_thread, scope_is_web
from app.policy import resolve_privacy_mode, resolve_surface

logger = logging.getLogger(__name__)

_REL_TIME_PREFIX_RE = re.compile(
    r"^-\s*(?:刚刚|\d+分钟前|今天|昨天|前天|\d+(?:天|周|个月)前)\s*(?:\(([^)]+)\)|(\d{2}:\d{2}))\s*·\s*"
)
_MAX_TIMELINE_CHARS = 650
_MERGE_WINDOW_MS = 20 * 60_000
_INTERNAL_SKIP_DECISIONS = frozenset({"preempted_by_chat", "blocked_by_guard", "reflected", "error"})
_INTERNAL_SKIP_GIST_PREFIXES = ("sensor_skip", "preempted_by_incoming_chat")
_AUTONOMY_JARGON_LEAD_RE = re.compile(
    r"^(?:(?:早上|上午|中午|下午|晚上|夜里|凌晨|目前|当前)?(?:没有|没|无)(?:可发言|发言)?窗口[，,、；;：\s]*)"
)
_AUTONOMY_JARGON_TAIL_RE = re.compile(
    r"[；;，,。\s]*(?:顺手|顺便)?(?:把|将)[^。；\n]{0,28}(?:小)?念头(?:闭环|清掉|收掉|关掉|留着)了?$"
)


def _clean_autonomy_gist(text: str) -> str:
    """Strip internal scheduler jargon ('没窗口', '念头闭环') before surfacing into timeline."""
    s = " ".join(str(text or "").split())
    if not s:
        return ""
    s = _AUTONOMY_JARGON_LEAD_RE.sub("", s).strip()
    s = _AUTONOMY_JARGON_TAIL_RE.sub("", s).strip("；;，, ")
    return s


def format_relative_time_label(ts_ms: int, now_ms: int | None = None) -> str:
    """Format a timestamp as a crisp relative anchor plus clock/date disambiguator."""
    ts = int(ts_ms or 0)
    if ts <= 0:
        return ""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    dt = datetime.fromtimestamp(ts / 1000)
    now_dt = datetime.fromtimestamp(now / 1000)
    diff_sec = max(0, (now - ts) // 1000)
    day_diff = (now_dt.date() - dt.date()).days
    if day_diff < 0:
        return dt.strftime("%m-%d %H:%M")
    if diff_sec < 3600:
        mins = diff_sec // 60
        if mins < 1:
            return f"刚刚 ({dt.strftime('%H:%M')})"
        return f"{mins}分钟前 ({dt.strftime('%H:%M')})"
    if day_diff == 0:
        return f"今天 {dt.strftime('%H:%M')}"
    if day_diff == 1:
        return f"昨天 {dt.strftime('%H:%M')}"
    if day_diff == 2:
        return f"前天 {dt.strftime('%H:%M')}"
    if day_diff < 7:
        return f"{day_diff}天前 ({dt.strftime('%m-%d')})"
    if day_diff < 30:
        return f"{day_diff // 7}周前 ({dt.strftime('%m-%d')})"
    return f"{day_diff // 30}个月前 ({dt.strftime('%m-%d')})"


def format_compact_relative_age(ts_ms: int, now_ms: int | None = None) -> str:
    """Short relative age without clock suffix (for self-notes headers)."""
    label = format_relative_time_label(ts_ms, now_ms)
    if not label:
        return ""
    return label.split(" ", 1)[0]


def global_note_stable_key(line: str) -> str:
    """Stable hash key for one timeline line, ignoring drifting relative words."""
    txt = str(line or "").strip()
    m = _REL_TIME_PREFIX_RE.match(txt)
    if m:
        abs_stamp = m.group(1) or m.group(2) or ""
        body = txt[m.end() :].strip()
        canon = f"{abs_stamp} · {body}"
    else:
        canon = txt
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:12]


def _clip_one_sentence(text: str, max_len: int = 48) -> str:
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    first = re.split(r"[。！？!?\n]", flat, maxsplit=1)[0].strip()
    out = first or flat
    return (out[:max_len] + "…") if len(out) > max_len else out


def _norm_dedup_key(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?\"'“”‘’：:；;—\-…·→（）()]+", "", str(text or "").lower())[:16]


async def build_global_recent_notes(
    *,
    streams: StreamManager,
    current_stream: ChatStreamState,
    other_streams: list[Any],
    strict_group_privacy: bool,
    is_owner_context: bool = False,
    image_cache: Any = None,
    now_ms: int | None = None,
    limit: int = 8,
    indexer: Any = None,
    unified_memory_pool: bool = True,
    horizon_hours: float = 48.0,
) -> list[str]:
    """构建统一单脑的「最近这阵子」时间轴（默认回看 48 小时，最多 8 行，<= 650 字）。

    - `unified` 模式：放行全部已启用窗口（group / private / web）及 `autonomy:self`；
    - `strict` 模式：仅主人私聊/Web 可见 `autonomy:self`、`web:*` 与已启用群；其余严格隔离；
    - `public_square`（公开评论区）：永远返回 `[]`。
    """
    surface = resolve_surface(
        {
            "platform": getattr(current_stream, "platform", ""),
            "chat_type": getattr(current_stream, "chat_type", ""),
            "stream_id": getattr(current_stream, "stream_id", ""),
            "is_owner": is_owner_context,
        }
    )
    if surface == "public_square":
        return []

    mode = resolve_privacy_mode(
        unified_memory_pool=unified_memory_pool,
        strict_group_privacy=strict_group_privacy,
    )
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    horizon_h = max(1.0, float(horizon_hours or 48.0))
    trace_floor = now - int(min(24.0, horizon_h) * 3_600_000)
    unread_floor = now - 30 * 60_000
    owner_global = surface == "owner_private"

    stream_meta: dict[str, tuple[str, str]] = {}
    for s in other_streams or []:
        sid = str(getattr(s, "stream_id", "") or "")
        if sid:
            stream_meta[sid] = (str(getattr(s, "chat_type", "") or ""), str(getattr(s, "chat_name", "") or sid))

    def _allowed_stream(sid: str, ctype: str) -> bool:
        if not sid or sid == current_stream.stream_id:
            return False
        if sid == "autonomy:self":
            return owner_global or mode == "unified" or surface in ("autonomy_solo", "autonomy_evolve")
        if ctype == "public_thread" or scope_is_public_thread(sid):
            return False
        # 严格白名单：只允许已启用且在 other_streams 里的窗口，已禁用群(enabled=0)的旧轨迹不漏入
        if sid not in stream_meta:
            return False
        if mode == "unified":
            return True
        # strict 模式下：只有主人私聊/Web 允许看 web:* 及已启用群，群聊与非主人私聊不跨窗
        if owner_global:
            return ctype in ("group", "web") or scope_is_web(sid) or scope_is_group(sid)
        return False

    def _short_stream_label(
        sid: str, ctype: str, cname: str, *, trigger_type: str = "", self_trace: bool = False
    ) -> str:
        if sid == "autonomy:self":
            return "独处刷网"
        if ctype == "web" or scope_is_web(sid):
            base = "网页"
        else:
            base = cname or sid
        if trigger_type == "proactive":
            return f"独处刷网→{base}"
        if self_trace:
            # 轨迹摘要永远是「我自己说/想的」：私聊若只写 `昵称：行，闭了` 会被模型误读成对方在说话。
            if ctype == "private":
                return f"私聊({base}) 我回"
            return f"{base} 我说"
        return base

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

    events: list[tuple[int, str, str, str]] = []  # (ts, stream_key, dedup_gist, line)

    # 1. 近期 thought_traces（近 24h，含 autonomy:self 静默冲浪与各窗口 spoke / proactive 分享）
    # 按桶查询（独处足迹 + 非当前窗口的其他窗口），避免单群连聊 30 轮就把独处和其他群冲出全局 LIMIT。
    traces: list[dict[str, Any]] = []
    s_db = getattr(streams, "db", None)
    if s_db is not None and hasattr(s_db, "fetchall"):
        try:
            auto_rows = await s_db.fetchall(
                "SELECT trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at "
                "FROM thought_traces "
                "WHERE (stream_id = 'autonomy:self' OR trigger_type = 'proactive') "
                "  AND created_at >= ? "
                "  AND decision NOT IN ('preempted_by_chat', 'blocked_by_guard', 'reflected', 'error') "
                "ORDER BY created_at DESC LIMIT 12",
                (trace_floor,),
            )
            other_rows = await s_db.fetchall(
                "SELECT trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, created_at "
                "FROM thought_traces "
                "WHERE stream_id != ? AND stream_id != 'autonomy:self' "
                "  AND created_at >= ? AND decision = 'spoke' "
                "ORDER BY created_at DESC LIMIT 24",
                (current_stream.stream_id, trace_floor),
            )
            seen_tids: set[str] = set()
            for r in [*(auto_rows or []), *(other_rows or [])]:
                tid = str(r.get("trace_id") or "")
                if tid and tid in seen_tids:
                    continue
                if tid:
                    seen_tids.add(tid)
                traces.append(dict(r))
            traces.sort(key=lambda r: int(r.get("created_at") or 0))
        except Exception as exc:
            logger.debug("global glance bucketed trace query fallback: %s", exc)
            traces = []
    if not traces:
        try:
            traces = await streams.recent_traces(limit=30)
        except Exception as exc:
            logger.debug("global glance traces skipped: %s", exc)
            traces = []
    trace_candidates: list[tuple[int, str, str, str]] = []
    for tr in traces or []:
        ts = int(tr.get("created_at") or 0)
        sid = str(tr.get("stream_id") or "")
        trig = str(tr.get("trigger_type") or "")
        if ts < trace_floor or not sid:
            continue
        ctype, cname = stream_meta.get(sid, ("autonomy" if sid == "autonomy:self" else "", sid))
        if not _allowed_stream(sid, ctype):
            continue
        dec = str(tr.get("decision") or "")
        if dec in _INTERNAL_SKIP_DECISIONS:
            continue
        if dec != "spoke" and sid != "autonomy:self":
            continue
        gist = ""
        raw_p = str(tr.get("planner_out") or "").strip()
        if raw_p.startswith("{"):
            try:
                pobj = json.loads(raw_p)
                gist = str(pobj.get("thought") or "").strip()
                if not gist:
                    rep = pobj.get("reply")
                    if isinstance(rep, list):
                        gist = " / ".join(str(x).strip() for x in rep if str(x).strip())
                    elif isinstance(rep, str):
                        gist = rep.strip()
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
        if sid == "autonomy:self" or trig == "proactive":
            gist = _clean_autonomy_gist(gist)
        gist = _clip_one_sentence(gist, max_len=48)
        if not gist or gist.startswith(_INTERNAL_SKIP_GIST_PREFIXES):
            continue
        label = _short_stream_label(sid, ctype, cname, trigger_type=trig, self_trace=True)
        rel = format_relative_time_label(ts, now)
        trace_candidates.append((ts, sid, gist, f"- {rel} · {label}：{gist}"))

    # 同一 stream_id 20 分钟内多条 trace 合并保留最新一条
    trace_candidates.sort(key=lambda item: item[0])
    merged_traces: list[tuple[int, str, str, str]] = []
    for item in trace_candidates:
        ts, sid, gist, line = item
        replaced = False
        for idx in range(len(merged_traces) - 1, -1, -1):
            m_ts, m_sid, _, _ = merged_traces[idx]
            if m_sid == sid and abs(ts - m_ts) <= _MERGE_WINDOW_MS:
                merged_traces[idx] = item
                replaced = True
                break
        if not replaced:
            merged_traces.append(item)
    for ts, sid, gist, line in merged_traces:
        events.append((ts, f"trace:{sid}", gist, line))

    # 2. 近期跨流 V2 memories（近 48h，limit=6）——补足昨天/前天发生过的关键事件
    if indexer is not None and hasattr(indexer, "list_recent_memories"):
        try:
            recent_mems = await indexer.list_recent_memories(
                stream_id=current_stream.stream_id,
                chat_type=current_stream.chat_type,
                is_owner=is_owner_context,
                strict_group=strict_group_privacy,
                unified=unified_memory_pool,
                limit=6,
                max_age_hours=horizon_h,
                now_ms=now,
                include_cross_stream_recent=True,
                exclude_current_stream=True,
            )
        except Exception as exc:
            logger.debug("global glance memories skipped: %s", exc)
            recent_mems = []
        for mu in recent_mems or []:
            m_ts = int(getattr(mu, "event_ts", 0) or getattr(mu, "created_at", 0) or 0)
            if m_ts <= 0:
                continue
            m_sid = str(getattr(mu, "stream_id", "") or "")
            m_scope = str(getattr(mu, "source_scope", "") or "")
            if not m_sid and m_scope == "autonomy":
                m_sid = "autonomy:self"
            if m_sid == current_stream.stream_id:
                continue
            ctype, cname = stream_meta.get(m_sid, ("autonomy" if m_sid == "autonomy:self" else "", m_sid))
            if not _allowed_stream(m_sid, ctype):
                continue
            gist = _clip_one_sentence(str(getattr(mu, "summary", "") or ""), max_len=48)
            if not gist:
                continue
            d_key = _norm_dedup_key(gist)
            dup = False
            for e_ts, e_sk, e_gist, _ in events:
                if e_sk.endswith(f":{m_sid}") and abs(e_ts - m_ts) <= 10 * 60_000:
                    dup = True
                    break
                if d_key and d_key == _norm_dedup_key(e_gist):
                    dup = True
                    break
            if dup:
                continue
            label = _short_stream_label(m_sid, ctype, cname)
            rel = format_relative_time_label(m_ts, now)
            events.append((m_ts, f"mem:{m_sid}", gist, f"- {rel} · {label}：{gist}"))

    # 3. 其他群近 30 分钟的新鲜未读余光（最多 2 条，避免挤占本人经历主线）
    unread_events: list[tuple[int, str, str, str]] = []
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
            rel = format_relative_time_label(newest_ts, now)
            cname = str(getattr(s, "chat_name", "") or sid)
            preview = " / ".join(snippets)
            unread_events.append((newest_ts, f"unread:{sid}", preview, f"- {rel} · {cname}（{unread_cnt}条未读）：{preview}"))
    unread_events.sort(key=lambda item: item[0])
    events.extend(unread_events[-2:])

    events.sort(key=lambda item: item[0])
    max_rows = max(1, int(limit or 8))
    # 当跨窗事件超过 max_rows 时，静默独处刷网最多占一半名额（默认 4 条），避免整晚刷 B 站把所有群/私聊事件全挤出时间轴。
    has_non_auto = any(sk != "trace:autonomy:self" for _, sk, _, _ in events)
    auto_cap = max(2, max_rows // 2) if (has_non_auto and len(events) > max_rows) else max_rows
    picked: list[str] = []
    used_chars = 0
    auto_used = 0
    for _, sk, _, line in reversed(events):
        if len(picked) >= max_rows:
            break
        if sk == "trace:autonomy:self" and auto_used >= auto_cap:
            continue
        add_len = len(line) + (1 if picked else 0)
        if picked and used_chars + add_len > _MAX_TIMELINE_CHARS:
            break
        picked.append(line)
        used_chars += add_len
        if sk == "trace:autonomy:self":
            auto_used += 1
    picked.reverse()
    return picked
