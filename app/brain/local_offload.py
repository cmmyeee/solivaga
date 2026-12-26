"""Local deterministic offloading helpers to cut LLM round-trips and eliminate repeat proactive noise.

Two zero-style-impact local subsystems:
1. `prefetch_turn_references`: Detects explicit Bilibili BV / b23.tv links or QQ merged-forward IDs
   in the triggering message and prefetches compact metadata locally before Planner runs (saving a
   full multi-thousand-token tool-call round-trip).
2. `extract_proactive_dedup_state` + `filter_proactive_duplicates`: Extracts BV IDs, normalized URLs,
   and shared prose from the last 24h `proactive` `spoke` traces (including `tool_calls_json`) and
   deterministically filters them out of `bili_trending` / `bili_following` / `bili_search` / `web_search`
   before the autonomy model ever sees them.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import urlparse

_BV_RE = re.compile(r"\b(BV[1-9A-HJ-NP-Za-km-z]{10})\b")
_B23_RE = re.compile(r"https?://(?:www\.)?b23\.tv/[0-9A-Za-z]+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\]\"'<>]+", re.IGNORECASE)
_FORWARD_ID_RE = re.compile(
    r"\[合并转发[^\]]*#([A-Za-z0-9_.:/-]{3,80})\]",
    re.IGNORECASE,
)


def _norm_url(raw: str) -> str:
    s = str(raw or "").strip().rstrip(".,;:!?)]}）】，。！？")
    if not s:
        return ""
    try:
        p = urlparse(s)
        host = (p.hostname or "").lower()
        path = (p.path or "").rstrip("/")
        if not host:
            return ""
        return f"{host}{path}"
    except Exception:
        return ""


def _norm_chars(text: Any) -> str:
    return "".join(ch for ch in str(text or "") if ch.isalnum() or "\u4e00" <= ch <= "\u9fff").lower()


def _bigrams(text: str) -> set[str]:
    clean = _norm_chars(text)
    if len(clean) < 2:
        return set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def extract_proactive_dedup_state(rows: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    """Collect 24h proactive shared keys (BV IDs + normalized URLs) and prose texts from traces."""
    keys: set[str] = set()
    texts: list[str] = []

    def _scan_blob(blob: str) -> None:
        if not blob:
            return
        for m in _BV_RE.finditer(blob):
            keys.add(m.group(1).lower())
        for m in _URL_RE.finditer(blob):
            nu = _norm_url(m.group(0))
            if nu:
                keys.add(nu)

    for row in rows or []:
        raw_out = str(row.get("expressor_out") or "").strip()
        if raw_out.startswith("["):
            try:
                arr = json.loads(raw_out)
                if isinstance(arr, list):
                    raw_out = " / ".join(str(x).strip() for x in arr if str(x).strip())
            except Exception:
                pass
        if raw_out:
            texts.append(raw_out[:240])
            _scan_blob(raw_out)
        raw_tc = str(row.get("tool_calls_json") or "").strip()
        if raw_tc:
            _scan_blob(raw_tc)
        raw_plan = str(row.get("planner_out") or "").strip()
        if raw_plan:
            _scan_blob(raw_plan)
    return keys, texts


def _title_matches_recent(title: str, dedup_texts: list[str]) -> bool:
    norm_t = _norm_chars(title)
    if len(norm_t) < 6:
        return False
    t_bg = _bigrams(norm_t)
    if not t_bg:
        return False
    for prev in dedup_texts:
        norm_p = _norm_chars(prev)
        if len(norm_p) < 6:
            continue
        # Direct substring match for distinctive core titles (>= 8 normalized chars)
        if len(norm_t) >= 8 and norm_t[:14] in norm_p:
            return True
        p_bg = _bigrams(norm_p)
        if not p_bg:
            continue
        inter = len(t_bg & p_bg)
        # Overlap coefficient against the shorter string catches paraphrased/quoted titles cleanly
        overlap = inter / min(len(t_bg), len(p_bg))
        if inter >= 5 and overlap >= 0.48:
            return True
    return False


def filter_proactive_duplicates(
    items: list[dict[str, Any]],
    *,
    dedup_keys: set[str],
    dedup_texts: list[str],
    bvid_key: str = "bvid",
    url_key: str = "url",
    title_key: str = "title",
) -> tuple[list[dict[str, Any]], int]:
    """Deterministically drop items already shared in the last 24h proactive traces."""
    if not items or (not dedup_keys and not dedup_texts):
        return items, 0
    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        bv = str(item.get(bvid_key) or "").strip().lower()
        if bv and bv in dedup_keys:
            dropped += 1
            continue
        url = _norm_url(str(item.get(url_key) or ""))
        if url and url in dedup_keys:
            dropped += 1
            continue
        title = str(item.get(title_key) or "").strip()
        if title and dedup_texts and _title_matches_recent(title, dedup_texts):
            dropped += 1
            continue
        kept.append(item)
    return kept, dropped


def extract_prefetch_targets(text: str) -> tuple[str | None, str | None]:
    """Return `(bili_target, forward_id)` from a single triggering message text."""
    s = str(text or "")
    bili_target: str | None = None
    m_bv = _BV_RE.search(s)
    if m_bv:
        bili_target = m_bv.group(1)
    else:
        m_b23 = _B23_RE.search(s)
        if m_b23:
            bili_target = m_b23.group(0).rstrip(".,;:!?)]}）】，。！？")

    fwd_id: str | None = None
    m_fwd = _FORWARD_ID_RE.search(s)
    if m_fwd:
        fwd_id = (m_fwd.group(1) or "").strip() or None
    return bili_target, fwd_id


async def prefetch_turn_references(
    target_text: str,
    *,
    tools: Any,
    ctx: Any,
    timeout_sec: float = 3.0,
) -> str:
    """Deterministically prefetch explicit BV/b23.tv links or QQ merged forwards before Planner runs.

    Runs concurrently under a single timeout budget and isolates `trace_calls` per prefetch so a
    failed/timed-out prefetch NEVER pollutes `ctx.trace_calls` or blocks Planner's own retry.
    """
    if tools is None or not target_text:
        return ""
    bili_target, fwd_id = extract_prefetch_targets(target_text)
    if not bili_target and not fwd_id:
        return ""

    from copy import copy as _shallow_copy

    avail = {s.name for s in tools.available_for(ctx)} if hasattr(tools, "available_for") else set()

    def _isolated_ctx() -> Any:
        c = _shallow_copy(ctx)
        c.trace_calls = []
        return c

    async def _fetch_bili() -> tuple[str, list[dict[str, Any]]]:
        if not (bili_target and "bili_open" in avail):
            return "", []
        pf_ctx = _isolated_ctx()
        try:
            res = await tools.execute("bili_open", {"target": bili_target}, pf_ctx)
        except Exception:
            return "", []
        if not (isinstance(res, dict) and res.get("ok")):
            return "", []
        title = str(res.get("title") or "").strip()[:100]
        up = str(res.get("up") or "").strip()[:32]
        bvid = str(res.get("bvid") or bili_target).strip()
        desc = str(res.get("desc") or "").replace("\n", " ").strip()[:120]
        ai_sum = str(res.get("ai_summary") or "").replace("\n", " ").strip()[:220]
        cmts = res.get("top_comments") or []
        cmt_str = " | ".join(
            str(c.get("text") or "").replace("\n", " ")[:48]
            for c in cmts[:2]
            if isinstance(c, dict) and c.get("text")
        )
        parts = [f"B站视频 {bvid}：《{title}》(UP:{up})"]
        if ai_sum:
            parts.append(f"AI总结:{ai_sum}")
        elif desc:
            parts.append(f"简介:{desc}")
        if cmt_str:
            parts.append(f"热评:{cmt_str}")
        return "；".join(parts), list(pf_ctx.trace_calls)

    async def _fetch_fwd() -> tuple[str, list[dict[str, Any]]]:
        if not (fwd_id and "qq_read_forward" in avail):
            return "", []
        pf_ctx = _isolated_ctx()
        try:
            # Match model's natural signature (forward_id only) so Planner dedup matches cleanly
            res = await tools.execute("qq_read_forward", {"forward_id": fwd_id}, pf_ctx)
        except Exception:
            return "", []
        if not (isinstance(res, dict) and res.get("ok")):
            return "", []
        msgs = res.get("messages") or []
        if not msgs:
            return "", []
        lines = [
            f"- {str(m.get('from') or '群友')}: {str(m.get('text') or '')[:100]}"
            for m in msgs[:8]
            if isinstance(m, dict)
        ]
        more = f"（共 {res.get('total_count')} 条）" if res.get("has_more") else ""
        return f"合并转发 #{fwd_id}{more}：\n" + "\n".join(lines), list(pf_ctx.trace_calls)

    tasks: list[asyncio.Task[tuple[str, list[dict[str, Any]]]]] = []
    if bili_target and "bili_open" in avail:
        tasks.append(asyncio.create_task(_fetch_bili()))
    if fwd_id and "qq_read_forward" in avail:
        tasks.append(asyncio.create_task(_fetch_fwd()))
    if not tasks:
        return ""

    # R1: 用 asyncio.wait 按分支提交，兄弟分支超时时保留已完成分支的 note 且原子提交其 trace_calls
    done, pending = await asyncio.wait(tasks, timeout=timeout_sec)
    for pt in pending:
        pt.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    notes: list[str] = []
    for t in tasks:
        if t not in done or t.cancelled():
            continue
        try:
            note, pf_calls = t.result()
        except Exception:
            continue
        if isinstance(note, str) and note.strip():
            notes.append(note.strip())
            if pf_calls and hasattr(ctx, "trace_calls") and isinstance(ctx.trace_calls, list):
                ctx.trace_calls.extend(pf_calls)
    return "\n".join(notes)
