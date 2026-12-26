from __future__ import annotations

import json
import re
from typing import Any

from app.server.deps import _QQ_DIGITS_RE

async def _recent_thoughts(runtime: Any, limit: int = 8) -> list[dict[str, Any]]:
    try:
        rows = await runtime.db.fetchall(
            "SELECT trace_id, stream_id, trigger_type, trigger_msg_id, trigger_reason, decision, "
            "planner_out, expressor_out, "
            "tool_calls_json, recalled_refs, used_refs, created_at FROM thought_traces "
            "ORDER BY created_at DESC LIMIT ?",
            (max(1, min(20, limit)),),
        )
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        raw_po = str(r.get("planner_out") or "").strip()
        pj: dict[str, Any] = {}
        if raw_po:
            try:
                loaded = json.loads(raw_po)
                if isinstance(loaded, dict):
                    pj = loaded
            except Exception:
                # 历史脏数据兜底：旧版本曾对 JSON 硬截断 [:500]，用宽松提取捞出 thought / reply
                if raw_po.startswith("{"):
                    try:
                        from app.llm.gateway import extract_json_object

                        extracted = extract_json_object(raw_po)
                        if isinstance(extracted, dict):
                            pj = extracted
                    except Exception:
                        pj = {}
                    if not pj.get("thought"):
                        m_th = re.search(r'"thought"\s*:\s*"((?:[^"\\]|\\.)*)', raw_po)
                        if m_th:
                            pj["thought"] = m_th.group(1).replace('\\"', '"').replace("\\n", " ")[:400]
                    if not pj.get("reply") and not pj.get("replies") and not pj.get("speech_plan"):
                        m_rep = re.search(r'"reply"\s*:\s*\[\s*"((?:[^"\\]|\\.)*)', raw_po)
                        if m_rep:
                            pj["reply"] = [m_rep.group(1).replace('\\"', '"').replace("\\n", " ")[:200]]
        sp = pj.get("speech_plan") if isinstance(pj.get("speech_plan"), dict) else {}
        # 新版扁平协议：{"reply":[...]} / {"silent":true} / "mood"；旧版 speech_plan 继续兼容。
        flat_bubbles: list[str] = []
        _rep = pj.get("reply")
        if isinstance(_rep, str) and _rep.strip():
            flat_bubbles = [_rep.strip()]
        elif isinstance(_rep, list):
            flat_bubbles = [str(x).strip() for x in _rep if str(x).strip()]
        if not flat_bubbles and isinstance(pj.get("replies"), list):
            for _it in pj["replies"]:
                if not isinstance(_it, dict):
                    continue
                _rv = _it.get("reply")
                if isinstance(_rv, list):
                    flat_bubbles.extend(str(x).strip() for x in _rv if str(x).strip())
                elif isinstance(_rv, str) and _rv.strip():
                    flat_bubbles.append(_rv.strip())
        if not flat_bubbles and not sp and not pj:
            _raw_po = str(r.get("planner_out") or "").strip()
            if _raw_po and not _raw_po.startswith("{"):
                flat_bubbles = [ln.strip() for ln in _raw_po.splitlines() if ln.strip()][:3]
        _mood_src = pj.get("mood_delta") if isinstance(pj.get("mood_delta"), dict) else {}
        _mood_label = str(pj.get("mood") or _mood_src.get("label") or "")[:40]
        try:
            calls = json.loads(r.get("tool_calls_json") or "[]")
        except Exception:
            calls = []
        try:
            refs = json.loads(r.get("recalled_refs") or "[]")
        except Exception:
            refs = []
        try:
            used_refs = json.loads(r.get("used_refs") or "[]")
        except Exception:
            used_refs = []
        out.append({
            "trace_id": r.get("trace_id"),
            "created_at": r.get("created_at"),
            "stream_id": _QQ_DIGITS_RE.sub("***", str(r.get("stream_id") or "")),
            "trigger_type": r.get("trigger_type"),
            "trigger_reason": str(r.get("trigger_reason") or ""),
            "trigger_msg_id": str(r.get("trigger_msg_id") or ""),
            "decision": r.get("decision"),
            "thought": str(pj.get("thought") or pj.get("reason") or "")[:800],
            "reason": str(pj.get("reason") or pj.get("action") or "")[:200],
            "intent": str((sp or {}).get("intent") or (flat_bubbles[0] if flat_bubbles else ""))[:400],
            "bubbles": [str(b)[:200] for b in ((sp or {}).get("bubbles") or flat_bubbles or [])][:3],
            "mood": _mood_label,
            "silent": bool(pj.get("silent") is True or pj.get("action") == "silent"),
            "tools": [str((c or {}).get("tool")) for c in (calls or [])][:6],
            "recalled_count": len(refs or []),
            "recalled_refs": [_QQ_DIGITS_RE.sub("***", str(x))[:40] for x in (refs or [])][:8],
            "used_count": len(used_refs or []),
            "used_refs": [_QQ_DIGITS_RE.sub("***", str(x))[:40] for x in (used_refs or [])][:8],
            "expressor": str(r.get("expressor_out") or "")[:200],
        })
    return out


async def _qq_chat_tool_rate(runtime: Any, limit: int = 50) -> dict[str, Any]:
    """调试总览轻量指标：近 N 轮 QQ 聊天里带工具调用的比例（直读 thought_traces，零新表）。"""
    try:
        rows = await runtime.db.fetchall(
            "SELECT tool_calls_json FROM thought_traces "
            "WHERE stream_id LIKE 'qq:%' AND COALESCE(trigger_type, '') != 'proactive' "
            "ORDER BY created_at DESC LIMIT ?",
            (max(1, min(200, int(limit))),),
        )
    except Exception:
        return {"sampled": 0, "with_tools": 0, "rate_pct": 0.0, "limit": limit}
    sampled = len(rows or [])
    with_tools = 0
    for r in rows or []:
        try:
            calls = json.loads(r.get("tool_calls_json") or "[]")
        except Exception:
            calls = []
        if isinstance(calls, list) and len(calls) > 0:
            with_tools += 1
    return {
        "sampled": sampled,
        "with_tools": with_tools,
        "rate_pct": round(100.0 * with_tools / sampled, 1) if sampled else 0.0,
        "limit": limit,
    }
