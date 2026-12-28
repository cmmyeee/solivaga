"""Read-only SQLite health report for SoulFlow / Solivaga memory consolidation & citations.

Usage:
    python scripts/memory_health_report.py [--db path/to/brain.sqlite] [--days 3] [--json]
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "brain.sqlite"
_NEG_PREF_RE = re.compile(r"不感兴趣|没兴趣|无兴趣|不喜欢|不爱玩|不爱吃|不爱喝|讨厌|反感|无感")
_VAGUE_FACT_RE = re.compile(r"未说明具体|未说明是哪|本轮未说明|未知游戏")
_REDACT_ID_RE = re.compile(r"\b\d{6,}\b")


def _redact(text: Any) -> str:
    return _REDACT_ID_RE.sub(lambda m: m.group(0)[:2] + "***" + m.group(0)[-2:], str(text or ""))


def _ts_str(ms: int | None) -> str:
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _safe_load_list(raw: Any) -> list[str]:
    try:
        arr = json.loads(str(raw or "[]"))
        return [str(x) for x in arr if x] if isinstance(arr, list) else []
    except Exception:
        return []


def collect_report(db_path: Path, *, days: int = 3, now_ms: int | None = None) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")
    now = int(now_ms or time.time() * 1000)
    since_days = now - max(1, int(days)) * 86_400_000
    since_7d = now - 7 * 86_400_000

    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        report: dict[str, Any] = {
            "db_path": _redact(str(db_path)),
            "window_days": max(1, int(days)),
            "generated_at": _ts_str(now),
        }

        bot_pids: set[str] = set()
        if _table_exists(conn, "persons"):
            bot_pids = {
                str(r[0]) for r in conn.execute("SELECT person_id FROM persons WHERE relationship='bot'")
            }

        in_mem: set[str] = set()
        if _table_exists(conn, "memories"):
            for r in conn.execute("SELECT source_msg_ids_json FROM memories WHERE legacy=0"):
                in_mem.update(_safe_load_list(r[0]))
            mem_stats = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status='archived' THEN 1 ELSE 0 END) AS archived,
                    SUM(CASE WHEN status='superseded' THEN 1 ELSE 0 END) AS superseded,
                    SUM(CASE WHEN cited_count>0 THEN 1 ELSE 0 END) AS cited_positive,
                    SUM(CASE WHEN last_recalled_at>0 AND recall_count=0 THEN 1 ELSE 0 END) AS bad_last_recalled_at,
                    SUM(CASE WHEN source_msg_ids_json LIKE '%recall_%' OR source_msg_ids_json LIKE '%poke_%' THEN 1 ELSE 0 END) AS synthetic_ids_in_mem
                FROM memories WHERE legacy=0
                """
            ).fetchone()
            max_cited = conn.execute("SELECT MAX(last_cited_at) FROM memories WHERE cited_count>0").fetchone()[0]
            lags = [
                (int(r[0]) - int(r[1])) / 60_000.0
                for r in conn.execute(
                    "SELECT created_at, event_ts FROM memories WHERE legacy=0 AND source_scope='chat' AND created_at>=? AND event_ts>0",
                    (since_7d,),
                )
            ]
            lags.sort()
            report["memories"] = {
                "total": int(mem_stats["total"] or 0),
                "active": int(mem_stats["active"] or 0),
                "archived": int(mem_stats["archived"] or 0),
                "superseded": int(mem_stats["superseded"] or 0),
                "cited_positive": int(mem_stats["cited_positive"] or 0),
                "last_cited_at": _ts_str(max_cited),
                "bad_last_recalled_at": int(mem_stats["bad_last_recalled_at"] or 0),
                "synthetic_ids_in_mem": int(mem_stats["synthetic_ids_in_mem"] or 0),
                "chat_lag_7d_median_min": round(lags[len(lags) // 2], 1) if lags else 0.0,
                "chat_lag_7d_max_min": round(lags[-1], 1) if lags else 0.0,
            }

        in_diary: set[str] = set()
        if _table_exists(conn, "context_diaries"):
            for r in conn.execute("SELECT source_msg_ids_json FROM context_diaries"):
                in_diary.update(_safe_load_list(r[0]))
            report["context_diaries"] = int(conn.execute("SELECT COUNT(*) FROM context_diaries").fetchone()[0])

        if _table_exists(conn, "raw_messages"):
            by_day: dict[str, dict[str, int]] = {}
            rows = conn.execute(
                """
                SELECT msg_id, person_id, is_self, content_text, created_at
                FROM raw_messages
                WHERE created_at>=? AND consolidated=1 AND stream_id LIKE 'qq:group:%'
                """,
                (since_days,),
            )
            for r in rows:
                mid = str(r["msg_id"] or "")
                if mid.startswith(("poke_", "recall_")) or r["is_self"] or str(r["person_id"] or "") in bot_pids:
                    continue
                d_key = datetime.fromtimestamp(int(r["created_at"]) / 1000).strftime("%Y-%m-%d")
                b = by_day.setdefault(
                    d_key,
                    {"human_total": 0, "in_memories": 0, "in_diaries": 0, "missing_both": 0},
                )
                b["human_total"] += 1
                m_ok = mid in in_mem
                d_ok = mid in in_diary
                if m_ok:
                    b["in_memories"] += 1
                if d_ok:
                    b["in_diaries"] += 1
                if not m_ok and not d_ok:
                    b["missing_both"] += 1
            unpruned_30d = conn.execute(
                "SELECT COUNT(*) FROM raw_messages WHERE consolidated>=1 AND created_at<?",
                (now - 30 * 86_400_000,),
            ).fetchone()[0]
            report["qq_group_human_coverage"] = dict(sorted(by_day.items()))
            report["raw_unpruned_gt_30d"] = int(unpruned_30d)

        if _table_exists(conn, "thread_watermarks"):
            wm = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN state='open' THEN 1 ELSE 0 END) AS open_total,
                    SUM(CASE WHEN state='open' AND first_msg_ts=0 AND pending_count=0 THEN 1 ELSE 0 END) AS zombie_open
                FROM thread_watermarks
                """
            ).fetchone()
            report["thread_watermarks"] = {
                "total": int(wm["total"] or 0),
                "open_total": int(wm["open_total"] or 0),
                "zombie_open": int(wm["zombie_open"] or 0),
            }

        if _table_exists(conn, "thought_traces"):
            tr = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN recalled_refs IS NOT NULL AND recalled_refs NOT IN ('','[]') THEN 1 ELSE 0 END) AS recalled_nonempty,
                    SUM(CASE WHEN used_refs IS NOT NULL AND used_refs NOT IN ('','[]') THEN 1 ELSE 0 END) AS used_nonempty
                FROM thought_traces WHERE created_at>=?
                """,
                (since_7d,),
            ).fetchone()
            report["citations_7d"] = {
                "traces": int(tr["total"] or 0),
                "recalled_nonempty": int(tr["recalled_nonempty"] or 0),
                "used_nonempty": int(tr["used_nonempty"] or 0),
            }

        if _table_exists(conn, "person_facts"):
            pf_rows = conn.execute("SELECT slot_key, category, status, evidence_count, content FROM person_facts").fetchall()
            suspect = 0
            ev2 = 0
            for pr in pf_rows:
                if int(pr["evidence_count"] or 0) >= 2:
                    ev2 += 1
                if str(pr["status"] or "") == "superseded":
                    continue
                slot = str(pr["slot_key"] or "")
                body = str(pr["content"] or "")
                if (
                    slot.startswith(("game_fav", "food_fav", "drink_fav", "music_fav", "topic_fav"))
                    and (_NEG_PREF_RE.search(body) or _VAGUE_FACT_RE.search(body))
                ):
                    suspect += 1
            report["person_facts"] = {
                "total": len(pf_rows),
                "evidence_ge_2": ev2,
                "suspect_slots": suspect,
            }

        if _table_exists(conn, "llm_usage"):
            lu = conn.execute(
                """
                SELECT COUNT(*) AS calls, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) AS fails,
                       ROUND(AVG(latency_ms)) AS avg_latency_ms
                FROM llm_usage WHERE role='consolidator' AND created_at>=?
                """,
                (since_7d,),
            ).fetchone()
            report["consolidator_llm_7d"] = {
                "calls": int(lu["calls"] or 0),
                "fails": int(lu["fails"] or 0),
                "avg_latency_ms": int(lu["avg_latency_ms"] or 0),
            }

        return report
    finally:
        conn.close()


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        f"Memory Health Report ({report['generated_at']}, window={report['window_days']}d)",
        f"  DB: {report['db_path']}",
    ]
    if "memories" in report:
        m = report["memories"]
        lines.append(
            f"  Memories: total={m['total']} active={m['active']} archived={m['archived']} "
            f"superseded={m['superseded']} cited>0={m['cited_positive']} (last={m['last_cited_at']})"
        )
        lines.append(
            f"    bad_last_recalled_at={m['bad_last_recalled_at']} synthetic_ids={m['synthetic_ids_in_mem']} "
            f"lag_7d=med {m['chat_lag_7d_median_min']}m / max {m['chat_lag_7d_max_min']}m"
        )
    if "citations_7d" in report:
        c = report["citations_7d"]
        lines.append(
            f"  Citations (7d): traces={c['traces']} recalled={c['recalled_nonempty']} used={c['used_nonempty']}"
        )
    if "thread_watermarks" in report:
        w = report["thread_watermarks"]
        lines.append(
            f"  Watermarks: total={w['total']} open={w['open_total']} zombie_open={w['zombie_open']}"
        )
    if "person_facts" in report:
        p = report["person_facts"]
        lines.append(
            f"  Person facts: total={p['total']} evidence>=2={p['evidence_ge_2']} suspect_slots={p['suspect_slots']}"
        )
    if "consolidator_llm_7d" in report:
        l7 = report["consolidator_llm_7d"]
        lines.append(
            f"  Consolidator LLM (7d): calls={l7['calls']} fails={l7['fails']} avg_lat={l7['avg_latency_ms']}ms"
        )
    if "qq_group_human_coverage" in report:
        lines.append("  QQ group human coverage:")
        for day, b in report["qq_group_human_coverage"].items():
            lines.append(
                f"    {day}: total={b['human_total']} in_mem={b['in_memories']} "
                f"in_diary={b['in_diaries']} missing_both={b['missing_both']}"
            )
    if "raw_unpruned_gt_30d" in report:
        lines.append(f"  Raw messages >30d (consolidated>=1): {report['raw_unpruned_gt_30d']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Read-only SoulFlow memory consolidation health report.")
    ap.add_argument("--db", type=Path, default=_DEFAULT_DB, help="Path to brain.sqlite")
    ap.add_argument("--days", type=int, default=3, help="Days for daily coverage table")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    args = ap.parse_args()
    rep = collect_report(args.db, days=args.days)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(_format_text(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
