"""Idempotent cleanup for historical SoulFlow memory hygiene issues (safe with backup).

Fixes:
1. Zombie `open` rows in `thread_watermarks` (`first_msg_ts=0 AND pending_count=0`, older than `--min-age-hours`).
2. `memories.last_recalled_at > 0` where `recall_count = 0` (initialized wrongly on INSERT before 2026-12-28).
3. Synthetic `recall_*` / `poke_*` IDs embedded inside `memories.source_msg_ids_json` (only when real IDs remain).
4. Polluted/vague or inverted `person_facts` (`tentative` only, reusing `app.memory.person_fact_rules`).
5. Optional V3 maintenance: vector-similar duplicate soft-archive, empty-UID ghost person cleanup, FTS rebuild.

Defaults to `--dry-run`. Pass `--apply` only while the bot is stopped / on an offline copy.
`--apply` refuses obvious live-database signs (`-wal` / `-shm` / `-journal` siblings), creates a
millisecond+UUID SQLite backup, verifies its integrity, and performs candidate calculation and
updates inside one exclusive transaction. Memory rows are never physically deleted.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db.sqlite import to_search_tokens  # noqa: E402
from app.memory.embeddings import build_embedding_doc_text, unpack_vec_f16  # noqa: E402
from app.memory.person_fact_rules import is_polluted_person_fact, normalize_slot_key  # noqa: E402

_DEFAULT_DB = REPO_ROOT / "data" / "brain.sqlite"
_SYNTHETIC_PREFIXES = ("recall_", "poke_")
_SENSITIVE_VIS_SQL = "(visibility = 'owner_only' OR visibility LIKE 'private:%')"

EmbedFn = Callable[[list[str]], Any]


def _offline_guard(db_path: Path) -> None:
    """Refuse apply when SQLite sidecars show an open/active database."""
    signs = [
        p for p in (
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
            Path(str(db_path) + "-journal"),
        ) if p.exists()
    ]
    if signs:
        names = ", ".join(p.name for p in signs)
        raise RuntimeError(
            f"拒绝 --apply：检测到在线/未关闭数据库迹象 ({names})。请先停止 SoulFlow 服务并使用离线副本；"
            "或在 bot 停止后重新执行。"
        )


def _backup_sqlite(src_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst_path = backup_dir / f"brain_before_hygiene_{stamp}_{uuid.uuid4().hex[:8]}.sqlite"
    src_conn = sqlite3.connect(f"file:{src_path.resolve().as_posix()}?mode=ro", uri=True, timeout=15.0)
    dst_conn = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst_conn)
        check = [str(r[0]) for r in dst_conn.execute("PRAGMA integrity_check").fetchall()]
        if check != ["ok"]:
            raise RuntimeError(f"备份完整性校验失败: {check[:3]}")
    except Exception:
        dst_conn.close()
        src_conn.close()
        try:
            dst_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            dst_conn.close()
        except Exception:
            pass
        try:
            src_conn.close()
        except Exception:
            pass
    return dst_path


def _data_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA data_version").fetchone()[0])


def _connect_apply(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=rw", uri=True, timeout=0.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=0")
    return conn


def _parse_entities(raw: Any) -> list[str]:
    try:
        vals = json.loads(str(raw or "[]"))
        if isinstance(vals, list):
            return [str(x).strip() for x in vals if str(x).strip()]
    except Exception:
        pass
    return []


def _normalize_matrix(values: Any, expected_rows: int) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[0] != expected_rows or arr.shape[1] <= 0:
        raise ValueError(f"embed_fn 返回矩阵形状不合法: {arr.shape}, 期望 {expected_rows} 行")
    if not np.isfinite(arr).all():
        raise ValueError("embed_fn 返回了 NaN/Inf")
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    np.divide(arr, norms, out=arr, where=norms > 1e-12)
    return arr


def _load_vectors_for_rows(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    embed_fn: EmbedFn | None,
    embedding_model: str,
) -> tuple[np.ndarray | None, str, int]:
    """Return (matrix, chosen model, missing count). Only reads storage; never computes/downloads."""
    if not rows:
        return np.zeros((0, 0), dtype=np.float32), embedding_model or "none", 0
    if embed_fn is not None:
        docs = [build_embedding_doc_text(str(r.get("summary") or ""), _parse_entities(r.get("entities_json")), str(r.get("keywords_aliases") or "")) for r in rows]
        return _normalize_matrix(embed_fn(docs), len(rows)), (embedding_model or "cleanup-injected"), 0

    wanted = {str(r["memory_id"]) for r in rows}
    has_embeddings_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_embeddings'"
    ).fetchone()
    if not has_embeddings_table:
        return None, embedding_model, len(rows)
    by_model: dict[str, dict[str, np.ndarray]] = {}
    for r in conn.execute("SELECT memory_id, model_id, dim, vec FROM memory_embeddings"):
        mid = str(r["memory_id"])
        if mid not in wanted:
            continue
        try:
            vec = unpack_vec_f16(r["vec"] or b"", int(r["dim"] or 0))
        except Exception:
            continue
        by_model.setdefault(str(r["model_id"] or ""), {})[mid] = vec

    candidates = [embedding_model] if embedding_model else list(by_model.keys())
    complete: list[tuple[str, np.ndarray]] = []
    for model in candidates:
        vecs = by_model.get(model, {})
        if len(vecs) != len(wanted):
            continue
        try:
            mat = _normalize_matrix(np.stack([vecs[str(r["memory_id"])] for r in rows]), len(rows))
        except Exception:
            continue
        complete.append((model, mat))
    if len(complete) == 1:
        model, mat = complete[0]
        return mat, model, 0
    if embedding_model:
        missing = len(wanted) - len(by_model.get(embedding_model, {}))
        return None, embedding_model, max(0, missing)
    return None, "", len(rows)


def _duplicate_plan(
    rows: list[dict[str, Any]],
    matrix: np.ndarray,
    threshold: float,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """Build deterministic connected components and keeper choices; no DB writes."""
    n = len(rows)
    if n < 2:
        return [], []
    sim = matrix @ matrix.T
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        for j in range(i + 1, n):
            if float(sim[i, j]) >= float(threshold):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    def keeper_key(i: int) -> tuple[Any, ...]:
        r = rows[i]
        return (
            1 if int(r.get("cited_count") or 0) > 0 else 0,
            round(float(r.get("importance") or 0.0), 2),
            len(str(r.get("summary") or "")),
            int(r.get("event_ts") or 0),
            str(r.get("memory_id") or ""),
        )

    clusters: list[dict[str, Any]] = []
    archives: list[tuple[str, str]] = []
    for members in sorted(groups.values(), key=lambda ms: min(str(rows[i]["memory_id"]) for i in ms)):
        if len(members) < 2:
            continue
        ordered = sorted(members, key=keeper_key, reverse=True)
        keeper_id = str(rows[ordered[0]]["memory_id"])
        redundant = [str(rows[i]["memory_id"]) for i in ordered[1:]]
        clusters.append({"keeper": keeper_id, "redundant_ids": redundant, "size": len(members)})
        archives.extend((mid, keeper_id) for mid in redundant)
    return clusters, archives


def _expected_fts_rows(conn: sqlite3.Connection, active_ids: set[str] | None = None) -> dict[str, tuple[str, str, str, str, str]]:
    """Build exactly what MemoryIndexer._index_fts writes, using its shared tokenizer."""
    expected: dict[str, tuple[str, str, str, str, str]] = {}
    rows = conn.execute(
        "SELECT memory_id, summary, entities_json, keywords_aliases FROM memories "
        "WHERE status='active' AND legacy=0"
    ).fetchall()
    for r in rows:
        mid = str(r["memory_id"])
        if active_ids is not None and mid not in active_ids:
            continue
        summary = str(r["summary"] or "")
        ents = _parse_entities(r["entities_json"])
        kw = str(r["keywords_aliases"] or "")
        expected[mid] = (
            to_search_tokens(summary),
            to_search_tokens(" ".join(ents)),
            to_search_tokens(kw),
            summary,
            kw,
        )
    return expected


def _fts_consistent(conn: sqlite3.Connection, expected: dict[str, tuple[str, str, str, str, str]]) -> bool:
    has_fts = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'").fetchone()
    has_tri = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_trigram_fts'").fetchone()
    if not has_fts or not has_tri:
        return False
    fts_rows = conn.execute("SELECT memory_id, search_tokens, entity_tokens, alias_tokens FROM memories_fts").fetchall()
    if len(fts_rows) != len(expected):
        return False
    for r in fts_rows:
        exp = expected.get(str(r["memory_id"]))
        if exp is None:
            return False
        if (str(r["search_tokens"] or ""), str(r["entity_tokens"] or ""), str(r["alias_tokens"] or "")) != exp[:3]:
            return False
    tri_rows = conn.execute("SELECT memory_id, summary, keywords_aliases FROM memories_trigram_fts").fetchall()
    if len(tri_rows) != len(expected):
        return False
    for r in tri_rows:
        exp = expected.get(str(r["memory_id"]))
        if exp is None:
            return False
        if (str(r["summary"] or ""), str(r["keywords_aliases"] or "")) != (exp[3], exp[4]):
            return False
    return True


def _rebuild_fts(conn: sqlite3.Connection, expected: dict[str, tuple[str, str, str, str, str]]) -> int:
    conn.execute("DELETE FROM memories_fts")
    conn.execute("DELETE FROM memories_trigram_fts")
    fts_rows = [(mid, vals[0], vals[1], vals[2]) for mid, vals in expected.items()]
    tri_rows = [(mid, vals[3], vals[4]) for mid, vals in expected.items()]
    if fts_rows:
        conn.executemany(
            "INSERT INTO memories_fts (memory_id, search_tokens, entity_tokens, alias_tokens) VALUES (?, ?, ?, ?)",
            fts_rows,
        )
        conn.executemany(
            "INSERT INTO memories_trigram_fts (memory_id, summary, keywords_aliases) VALUES (?, ?, ?)",
            tri_rows,
        )
    return len(fts_rows)


def _ghost_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT person_id, platform, platform_uid, display_name FROM persons "
        "WHERE LOWER(TRIM(COALESCE(platform, ''))) = 'qq' "
        "AND TRIM(COALESCE(platform_uid, '')) IN ('', '0')"
    ).fetchall()
    tables: list[str] = [
        str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    ref_cols: list[tuple[str, str]] = []
    for table in tables:
        if table == "persons":
            continue
        qt = table.replace('"', '""')
        cols = [str(c[1]) for c in conn.execute(f'PRAGMA table_info("{qt}")').fetchall()]
        for col in cols:
            if col == "person_id" or col.endswith("_person_id"):
                ref_cols.append((table, col))
    out: list[dict[str, Any]] = []
    has_memories = "memories" in tables
    for r in rows:
        pid = str(r["person_id"])
        refs: list[str] = []
        for table, col in ref_cols:
            qt = table.replace('"', '""')
            qc = col.replace('"', '""')
            hit = conn.execute(f'SELECT 1 FROM "{qt}" WHERE "{qc}" = ? LIMIT 1', (pid,)).fetchone()
            if hit:
                refs.append(f"{table}.{col}")
        if has_memories:
            # JSON arrays are not relational columns; keep any trace of this person
            # rather than risk dangling participations after deleting the profile.
            needle = f'%"{pid}"%'
            for col in ("participants_json", "addressee_ids_json"):
                hit = conn.execute(
                    f"SELECT 1 FROM memories WHERE {col} LIKE ? LIMIT 1", (needle,)
                ).fetchone()
                if hit:
                    refs.append(f"memories.{col}")
        out.append({"person_id": pid, "refs": refs})
    return out


def cleanup_db(
    db_path: Path,
    *,
    apply: bool = False,
    dedup_vectors: bool = False,
    dedup_threshold: float = 0.85,
    include_all_visibilities: bool = True,
    clean_ghost_persons: bool = False,
    rebuild_fts: bool = False,
    embed_fn: EmbedFn | None = None,
    embedding_model: str = "",
    min_age_hours: float = 2.0,
    backup_dir: Path | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run hygiene cleanup. Dry-run is strictly read-only; apply requires an offline database."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")
    if not (0.0 <= float(dedup_threshold) <= 1.0):
        raise ValueError("dedup_threshold 必须在 0..1")
    now = int(now_ms or time.time() * 1000)
    cutoff_ms = now - int(max(0.0, min_age_hours) * 3_600_000)
    backup_path = ""

    if apply:
        _offline_guard(db_path)
        bdir = Path(backup_dir) if backup_dir else (db_path.parent / "backups")
        conn: sqlite3.Connection | None = None
        for _attempt in range(3):
            conn = _connect_apply(db_path)
            try:
                dv_before = _data_version(conn)
                backup_path = str(_backup_sqlite(db_path, bdir))
                conn.execute("PRAGMA foreign_keys=ON")
                try:
                    conn.execute("BEGIN EXCLUSIVE")
                except sqlite3.OperationalError as exc:
                    Path(backup_path).unlink(missing_ok=True)
                    raise RuntimeError("数据库正被占用，拒绝 --apply；请停服后重试") from exc
                if _data_version(conn) != dv_before:
                    conn.rollback()
                    Path(backup_path).unlink(missing_ok=True)
                    conn.close()
                    conn = None
                    continue
                break
            except Exception:
                if conn is not None:
                    conn.close()
                raise
        if conn is None:
            raise RuntimeError("备份期间数据库发生变化，已放弃 --apply；请停服后重试")
    else:
        conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")

    try:
        mem_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        memory_v3_schema = {
            "status", "legacy", "summary", "entities_json", "keywords_aliases", "visibility"
        } <= mem_cols
        fts_schema_available = bool(
            memory_v3_schema
            and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'").fetchone()
            and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_trigram_fts'").fetchone()
        )
        zombie_count = int(conn.execute(
            "SELECT COUNT(*) FROM thread_watermarks "
            "WHERE state='open' AND first_msg_ts=0 AND pending_count=0 AND last_msg_ts < ?",
            (cutoff_ms,),
        ).fetchone()[0])
        bad_lr_count = int(conn.execute(
            "SELECT COUNT(*) FROM memories WHERE recall_count=0 AND last_recalled_at>0"
        ).fetchone()[0])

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

        # ---- V3 vector dedup (read-only dry-run; in-memory with injected embed_fn) ----
        duplicate_clusters_count = 0
        duplicate_rows_archived = 0
        duplicate_samples: list[dict[str, Any]] = []
        dedup_skipped_reason = ""
        dedup_unavailable_vectors = 0
        dedup_excluded_sensitive = 0
        if memory_v3_schema and not include_all_visibilities:
            dedup_excluded_sensitive = int(conn.execute(
                "SELECT COUNT(*) FROM memories WHERE status='active' AND legacy=0 AND " + _SENSITIVE_VIS_SQL
            ).fetchone()[0])
        dedup_archives: list[tuple[str, str]] = []
        if dedup_vectors:
            vis_filter_sql = "" if include_all_visibilities else f" AND NOT {_SENSITIVE_VIS_SQL}"
            active_rows = [dict(r) for r in conn.execute(
                "SELECT memory_id, summary, entities_json, keywords_aliases, visibility, cited_count, "
                f"importance, event_ts FROM memories WHERE status='active' AND legacy=0{vis_filter_sql} "
                "ORDER BY event_ts DESC, memory_id ASC"
            ).fetchall()]
            if len(active_rows) >= 2:
                matrix, chosen_model, missing = _load_vectors_for_rows(conn, active_rows, embed_fn, embedding_model)
                if matrix is None:
                    dedup_skipped_reason = "vectors_unavailable"
                    dedup_unavailable_vectors = max(1, int(missing))
                else:
                    clusters, dedup_archives = _duplicate_plan(active_rows, matrix, dedup_threshold)
                    duplicate_clusters_count = len(clusters)
                    duplicate_rows_archived = len(dedup_archives)
                    duplicate_samples = [
                        {"keeper": c["keeper"], "redundant_ids": c["redundant_ids"], "size": c["size"]}
                        for c in clusters[:10]
                    ]
                    if chosen_model and not embedding_model:
                        embedding_model = chosen_model

        # ---- Ghost persons: candidate only if no table references the person_id ----
        ghost_candidates = _ghost_candidates(conn) if clean_ghost_persons else []
        ghost_safe = [g["person_id"] for g in ghost_candidates if not g["refs"]]
        ghost_blocked = [g for g in ghost_candidates if g["refs"]]
        ghost_blocked_refs: dict[str, int] = {}
        for g in ghost_blocked:
            for ref in g["refs"]:
                ghost_blocked_refs[ref] = ghost_blocked_refs.get(ref, 0) + 1

        # ---- Apply primary hygiene + dedup + ghost deletes in the same transaction ----
        fts_rebuild_performed = False
        fts_rows_rebuilt = 0
        fts_rebuild_needed = False
        fts_rows_expected = 0
        fts_skipped_reason = "" if fts_schema_available else "legacy_schema_missing_v3_columns_or_fts_tables"
        if apply:
            if zombie_count:
                conn.execute(
                    "UPDATE thread_watermarks SET state='closed', updated_at=? "
                    "WHERE state='open' AND first_msg_ts=0 AND pending_count=0 AND last_msg_ts < ?",
                    (now, cutoff_ms),
                )
            if bad_lr_count:
                conn.execute("UPDATE memories SET last_recalled_at=0 WHERE recall_count=0 AND last_recalled_at>0")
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
            if dedup_archives:
                for mid, keeper_id in dedup_archives:
                    conn.execute(
                        "UPDATE memories SET status='archived', superseded_by=?, updated_at=? "
                        "WHERE memory_id=? AND status='active' AND legacy=0",
                        (keeper_id, now, mid),
                    )
                    conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (mid,))
                    conn.execute("DELETE FROM memories_trigram_fts WHERE memory_id=?", (mid,))
                    conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (mid,))
            if ghost_safe:
                conn.executemany("DELETE FROM persons WHERE person_id=?", [(pid,) for pid in ghost_safe])

            if fts_schema_available:
                expected = _expected_fts_rows(conn)
                fts_rows_expected = len(expected)
                fts_rebuild_needed = not _fts_consistent(conn, expected)
                if rebuild_fts and fts_rebuild_needed:
                    fts_rows_rebuilt = _rebuild_fts(conn, expected)
                    fts_rebuild_performed = True
            conn.commit()
        else:
            # Dry-run: compare what a rebuild would produce after the planned dedup.
            expected_ids = None
            if dedup_archives:
                removed = {mid for mid, _ in dedup_archives}
                expected_ids = {
                    str(r[0]) for r in conn.execute(
                        "SELECT memory_id FROM memories WHERE status='active' AND legacy=0"
                    ).fetchall() if str(r[0]) not in removed
                }
            if fts_schema_available:
                expected = _expected_fts_rows(conn, expected_ids)
                fts_rows_expected = len(expected)
                fts_rebuild_needed = not _fts_consistent(conn, expected)

        changes_applied = 0
        if apply:
            changes_applied = (
                zombie_count + bad_lr_count + len(synth_updates) + len(fact_supersede_ids)
                + len(fact_slot_renames) + len(dedup_archives) + len(ghost_safe)
                + (fts_rows_rebuilt if fts_rebuild_performed else 0)
            )

        summary: dict[str, Any] = {
            "apply": apply,
            "backup_path": backup_path,
            "zombie_watermarks_closed": zombie_count,
            "bad_last_recalled_reset": bad_lr_count,
            "memories_synthetic_stripped": len(synth_updates),
            "memories_synthetic_kept_all_synth": synth_skipped_all_synthetic,
            "facts_superseded_polluted": len(fact_supersede_ids),
            "facts_slot_renamed": len(fact_slot_renames),
            "dedup_vectors_requested": bool(dedup_vectors),
            "dedup_threshold": float(dedup_threshold),
            "dedup_model": embedding_model,
            "dedup_excluded_sensitive": dedup_excluded_sensitive,
            "dedup_skipped_reason": dedup_skipped_reason,
            "dedup_unavailable_vectors": dedup_unavailable_vectors,
            "duplicate_clusters_count": duplicate_clusters_count,
            "duplicate_rows_archived": duplicate_rows_archived,
            "duplicate_samples": duplicate_samples,
            "ghost_persons_candidates": len(ghost_candidates),
            "ghost_persons_deleted": len(ghost_safe),
            "ghost_persons_blocked": len(ghost_blocked),
            "ghost_blocked_reasons": ghost_blocked_refs,
            "fts_active_expected": fts_rows_expected,
            "fts_rebuild_needed": fts_rebuild_needed,
            "fts_rebuild_performed": fts_rebuild_performed,
            "fts_rows_rebuilt": fts_rows_rebuilt,
            "fts_skipped_reason": fts_skipped_reason,
            "changes_applied": changes_applied,
        }
        return summary
    except Exception:
        if apply:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Clean up historical SoulFlow memory hygiene rows.")
    ap.add_argument("--db", type=Path, default=_DEFAULT_DB, help="Path to brain.sqlite")
    ap.add_argument("--apply", action="store_true", help="Apply changes (default is --dry-run); requires offline DB")
    ap.add_argument("--min-age-hours", type=float, default=2.0, help="Only close zombie watermarks older than this")
    ap.add_argument("--dedup-vectors", action="store_true", help="Soft-archive near-duplicate memories (cosine connected components)")
    ap.add_argument("--dedup-threshold", type=float, default=0.85, help="Cosine threshold for dedup (default 0.85)")
    ap.add_argument("--exclude-sensitive", action="store_true", help="Exclude owner_only/private:* memories from vector dedup")
    ap.add_argument("--embedding-model", default="", help="Use vectors for this model_id; default auto-picks one covering every candidate")
    ap.add_argument("--clean-ghost-persons", action="store_true", help="Delete unreferenced QQ persons with empty/zero UID")
    ap.add_argument("--rebuild-fts", action="store_true", help="Rebuild both memory FTS5 tables if inconsistent")
    ap.add_argument("--all", action="store_true", help="Enable all V3 cleanup options (still dry-run unless --apply)")
    args = ap.parse_args()
    try:
        res = cleanup_db(
            args.db,
            apply=args.apply,
            dedup_vectors=bool(args.dedup_vectors or args.all),
            dedup_threshold=args.dedup_threshold,
            include_all_visibilities=not bool(args.exclude_sensitive),
            clean_ghost_persons=bool(args.clean_ghost_persons or args.all),
            rebuild_fts=bool(args.rebuild_fts or args.all),
            embedding_model=args.embedding_model,
            min_age_hours=args.min_age_hours,
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
