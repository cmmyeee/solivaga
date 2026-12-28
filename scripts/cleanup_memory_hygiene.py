"""Idempotent cleanup for historical SoulFlow memory hygiene issues (safe with backup).

Fixes:
1. Zombie `open` rows in `thread_watermarks` (`first_msg_ts=0 AND pending_count=0`, older than `--min-age-hours`).
2. `memories.last_recalled_at > 0` where `recall_count = 0` (initialized wrongly on INSERT before 2026-12-28).
3. Synthetic `recall_*` / `poke_*` IDs embedded inside `memories.source_msg_ids_json` (only when real IDs remain).
4. Polluted/vague or inverted `person_facts` (`tentative` only, reusing `app.memory.person_fact_rules`).

Defaults to `--dry-run`. Pass `--apply` to create a consistent SQLite backup and commit changes.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.memory.person_fact_rules import is_polluted_person_fact, normalize_slot_key  # noqa: E402

_DEFAULT_DB = REPO_ROOT / "data" / "brain.sqlite"
_SYNTHETIC_PREFIXES = ("recall_", "poke_")


def _backup_sqlite(src_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst_path = backup_dir / f"brain_before_hygiene_{stamp}.sqlite"
    src_conn = sqlite3.connect(f"file:{src_path.resolve().as_posix()}?mode=ro", uri=True, timeout=15.0)
    dst_conn = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst_path


def cleanup_db(
    db_path: Path,
    *,
    apply: bool = False,
    min_age_hours: float = 2.0,
    backup_dir: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")
    now = int(now_ms or time.time() * 1000)
    cutoff_ms = now - int(max(0.0, min_age_hours) * 3_600_000)

    mode = "rw" if apply else "ro"
    backup_path = ""
    if apply:
        bdir = backup_dir or (db_path.parent / "backups")
        backup_path = str(_backup_sqlite(db_path, bdir))

    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode={mode}", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        zombie_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM thread_watermarks "
                "WHERE state='open' AND first_msg_ts=0 AND pending_count=0 AND last_msg_ts < ?",
                (cutoff_ms,),
            ).fetchone()[0]
        )
        bad_lr_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM memories WHERE recall_count=0 AND last_recalled_at>0"
            ).fetchone()[0]
        )

        # Synthetic IDs inside memories.source_msg_ids_json
        synth_updates: list[tuple[str, str]] = []
        synth_skipped_all_synthetic = 0
        for row in conn.execute(
            "SELECT memory_id, source_msg_ids_json FROM memories "
            "WHERE source_msg_ids_json LIKE '%recall_%' OR source_msg_ids_json LIKE '%poke_%'"
        ):
            try:
                mids = json.loads(str(row["source_msg_ids_json"] or "[]"))
                if not isinstance(mids, list):
                    continue
            except Exception:
                continue
            cleaned = [str(m) for m in mids if not str(m).startswith(_SYNTHETIC_PREFIXES)]
            if len(cleaned) == len(mids):
                continue
            if not cleaned:
                synth_skipped_all_synthetic += 1
                continue
            synth_updates.append((json.dumps(cleaned, ensure_ascii=False), str(row["memory_id"])))

        # Polluted / inverted tentative person_facts only (never silently rewrite confirmed facts)
        fact_supersede_ids: list[str] = []
        fact_slot_renames: list[tuple[str, str]] = []
        for row in conn.execute(
            "SELECT fact_id, person_id, category, slot_key, visibility, content, addressee_scope "
            "FROM person_facts WHERE status='tentative' AND legacy=0"
        ):
            fid = str(row["fact_id"])
            cat = str(row["category"] or "")
            slot = str(row["slot_key"] or "")
            body = str(row["content"] or "")
            addr = str(row["addressee_scope"] or "")
            if is_polluted_person_fact(cat, slot, body, addr):
                fact_supersede_ids.append(fid)
                continue
            new_slot = normalize_slot_key(cat, slot, body)
            if new_slot and new_slot != slot:
                exists = conn.execute(
                    "SELECT 1 FROM person_facts WHERE person_id=? AND category=? AND slot_key=? "
                    "AND visibility=? AND status IN ('confirmed','tentative') AND fact_id!=? AND legacy=0",
                    (row["person_id"], cat, new_slot, row["visibility"], fid),
                ).fetchone()
                if not exists:
                    fact_slot_renames.append((new_slot, fid))

        summary: dict[str, Any] = {
            "apply": apply,
            "backup_path": backup_path,
            "zombie_watermarks_closed": zombie_count,
            "bad_last_recalled_reset": bad_lr_count,
            "memories_synthetic_stripped": len(synth_updates),
            "memories_synthetic_kept_all_synth": synth_skipped_all_synthetic,
            "facts_superseded_polluted": len(fact_supersede_ids),
            "facts_slot_renamed": len(fact_slot_renames),
        }

        if apply:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if zombie_count:
                    conn.execute(
                        "UPDATE thread_watermarks SET state='closed', updated_at=? "
                        "WHERE state='open' AND first_msg_ts=0 AND pending_count=0 AND last_msg_ts < ?",
                        (now, cutoff_ms),
                    )
                if bad_lr_count:
                    conn.execute(
                        "UPDATE memories SET last_recalled_at=0 WHERE recall_count=0 AND last_recalled_at>0"
                    )
                if synth_updates:
                    conn.executemany(
                        "UPDATE memories SET source_msg_ids_json=?, updated_at=? WHERE memory_id=?",
                        [(js, now, mid) for js, mid in synth_updates],
                    )
                if fact_supersede_ids:
                    conn.executemany(
                        "UPDATE person_facts SET status='superseded', updated_at=? WHERE fact_id=?",
                        [(now, fid) for fid in fact_supersede_ids],
                    )
                if fact_slot_renames:
                    conn.executemany(
                        "UPDATE person_facts SET slot_key=?, updated_at=? WHERE fact_id=?",
                        [(ns, now, fid) for ns, fid in fact_slot_renames],
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return summary
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Clean up historical SoulFlow memory hygiene rows.")
    ap.add_argument("--db", type=Path, default=_DEFAULT_DB, help="Path to brain.sqlite")
    ap.add_argument("--apply", action="store_true", help="Apply changes (default is --dry-run)")
    ap.add_argument("--min-age-hours", type=float, default=2.0, help="Only close zombie watermarks older than this")
    args = ap.parse_args()
    res = cleanup_db(args.db, apply=args.apply, min_age_hours=args.min_age_hours)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
