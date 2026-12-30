"""V3 cleanup_memory_hygiene regression tests (sync sqlite, no network/model)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest

from app.db.sqlite import to_search_tokens
from app.memory.embeddings import pack_vec_f16
from scripts.cleanup_memory_hygiene import cleanup_db

SCHEMA = Path(__file__).resolve().parent.parent / "app" / "db" / "schema.sql"


def _fake_embed(texts: list[str]) -> np.ndarray:
    # Near-duplicate memories contain "重复"; independent/sensitive use orthogonal axes.
    return np.asarray([[1.0, 0.0] if "重复" in t else [0.0, 1.0] for t in texts], dtype=np.float32)


def _insert_fts(conn: sqlite3.Connection, mid: str, summary: str, entities: list[str], kw: str) -> None:
    conn.execute(
        "INSERT INTO memories_fts (memory_id, search_tokens, entity_tokens, alias_tokens) VALUES (?, ?, ?, ?)",
        (mid, to_search_tokens(summary), to_search_tokens(" ".join(entities)), to_search_tokens(kw)),
    )
    conn.execute(
        "INSERT INTO memories_trigram_fts (memory_id, summary, keywords_aliases) VALUES (?, ?, ?)",
        (mid, summary, kw),
    )


def _insert_memory(
    conn: sqlite3.Connection,
    mid: str,
    summary: str,
    *,
    visibility: str = "global",
    importance: float = 0.5,
    cited_count: int = 0,
    event_ts: int,
    entities: list[str] | None = None,
    keywords: str = "",
    vector: list[float] | None = None,
    model_id: str = "fake-v1",
) -> None:
    ents = list(entities or [])
    conn.execute(
        """INSERT INTO memories (
            memory_id, summary, entities_json, keywords_aliases, category, source_scope,
            visibility, stream_id, thread_id, participants_json, addressee_ids_json,
            source_msg_ids_json, raw_ref, importance, strength, recall_count, cited_count,
            status, legacy, event_ts, created_at, updated_at, last_recalled_at, last_decayed_at
        ) VALUES (?, ?, ?, ?, 'episode', 'chat', ?, '', '', '[]', '[]', '[]', '', ?, 1.0, 0, ?, 
                  'active', 0, ?, ?, ?, 0, ?)""",
        (mid, summary, json.dumps(ents, ensure_ascii=False), keywords, visibility, importance,
         cited_count, event_ts, event_ts, event_ts, event_ts),
    )
    _insert_fts(conn, mid, summary, ents, keywords)
    if vector is not None:
        v = np.asarray(vector, dtype=np.float32)
        v = v / np.linalg.norm(v)
        conn.execute(
            "INSERT INTO memory_embeddings (memory_id, model_id, dim, vec, updated_at) VALUES (?, ?, ?, ?, ?)",
            (mid, model_id, int(v.shape[0]), pack_vec_f16(v), event_ts),
        )


def _make_db(tmp_path: Path) -> Path:
    db = tmp_path / "brain.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    conn.execute("PRAGMA journal_mode=DELETE")
    now = int(time.time() * 1000)
    # persons: one safe ghost, one referenced ghost, one normal dummy person
    conn.execute(
        "INSERT INTO persons (person_id, platform, platform_uid, display_name, profile_ref, last_seen_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("p_ghost_free", "qq", "0", "空号", "", now, now),
    )
    conn.execute(
        "INSERT INTO persons (person_id, platform, platform_uid, display_name, profile_ref, last_seen_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("p_ghost_ref", "qq", "   ", "引用的空号", "", now, now),
    )
    conn.execute(
        "INSERT INTO persons (person_id, platform, platform_uid, display_name, profile_ref, last_seen_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("p_normal", "qq", "10001", "正常群友", "", now, now),
    )
    conn.execute(
        "INSERT INTO person_identities (identity_id, platform, platform_uid, person_id, latest_nickname, last_seen_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("id_ghost_ref", "qq", "   ", "p_ghost_ref", "引用的空号", now, now),
    )
    # 3 near-duplicates; the cited row must win as keeper despite summary length.
    _insert_memory(conn, "mem_dup_keeper", "重复事件 keeper：周六打游戏带手柄", event_ts=now - 3000, importance=0.2,
                   cited_count=2, vector=[1, 0])
    _insert_memory(conn, "mem_dup_b", "重复事件 B：周六晚约好一起打游戏并且都要带手柄", event_ts=now - 2000, importance=0.99,
                   vector=[1, 0])
    _insert_memory(conn, "mem_dup_c", "重复事件 C：周六游戏局需要手柄", event_ts=now - 1000, importance=0.8,
                   vector=[1, 0])
    _insert_memory(conn, "mem_independent", "独立事件：数据库备份已经完成", event_ts=now, importance=0.7,
                   vector=[0, 1])
    # Sensitive rows are never auto-archived even if their vectors are identical.
    _insert_memory(conn, "mem_owner_dup_1", "私密重复 owner 一", event_ts=now - 500, visibility="owner_only", vector=[1, 0])
    _insert_memory(conn, "mem_owner_dup_2", "私密重复 owner 二", event_ts=now - 400, visibility="owner_only", vector=[1, 0])
    # An orphan FTS row proves rebuild actually cleans stale indexes.
    _insert_fts(conn, "mem_ghost_fts", "孤儿索引行", [], "")
    conn.commit()
    conn.close()
    # A closed normal SQLite DB must not retain WAL/SHM sidecars.
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    return db


def _db_counts(db: Path) -> dict[str, int]:
    conn = sqlite3.connect(db)
    try:
        return {
            "memories": int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]),
            "active": int(conn.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0]),
            "fts": int(conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]),
            "embed": int(conn.execute("SELECT COUNT(*) FROM memory_embeddings").fetchone()[0]),
            "persons": int(conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0]),
        }
    finally:
        conn.close()


def test_cleanup_dedup_dry_run_is_strictly_read_only_and_redacts_report(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    before_bytes = hashlib.sha256(db.read_bytes()).hexdigest()
    before_counts = _db_counts(db)

    # 默认全池去重（含 owner_only / private:*，因为实际库里重复大头就在 owner_only）
    res = cleanup_db(
        db, apply=False, dedup_vectors=True, dedup_threshold=0.85,
        clean_ghost_persons=True, rebuild_fts=True, embed_fn=_fake_embed,
    )

    assert res["apply"] is False
    assert res["backup_path"] == ""
    assert res["duplicate_clusters_count"] == 1
    assert res["duplicate_rows_archived"] == 4
    assert res["dedup_excluded_sensitive"] == 0
    assert res["ghost_persons_deleted"] == 1
    assert res["ghost_persons_blocked"] == 1
    assert res["fts_rebuild_needed"] is True
    assert res["fts_rebuild_performed"] is False
    assert res["changes_applied"] == 0
    assert res["duplicate_samples"][0]["keeper"] == "mem_dup_keeper"
    assert len(res["duplicate_samples"][0]["redundant_ids"]) == 4
    report = json.dumps(res, ensure_ascii=False)
    assert "重复事件" not in report and "私密重复" not in report
    assert "10001" not in report
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_bytes
    assert _db_counts(db) == before_counts

    # 显式 include_all_visibilities=False (--exclude-sensitive) 仍跳过敏感域
    res_excl = cleanup_db(
        db, apply=False, dedup_vectors=True, dedup_threshold=0.85,
        include_all_visibilities=False, embed_fn=_fake_embed,
    )
    assert res_excl["dedup_excluded_sensitive"] == 2
    assert res_excl["duplicate_rows_archived"] == 2


def test_cleanup_dedup_without_vectors_reports_unavailable_not_zero_duplicates(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE memory_embeddings SET model_id='incomplete-other-model' WHERE memory_id='mem_independent'")
    conn.commit()
    conn.close()
    res = cleanup_db(db, apply=False, dedup_vectors=True, embed_fn=None)
    assert res["dedup_skipped_reason"] == "vectors_unavailable"
    assert res["duplicate_rows_archived"] == 0
    assert res["duplicate_clusters_count"] == 0
    assert res["dedup_unavailable_vectors"] == 6
    assert res["changes_applied"] == 0


def test_cleanup_dedup_apply_backup_soft_archive_fts_and_idempotent(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    now = int(time.time() * 1000)
    backup_dir = tmp_path / "backups"
    res = cleanup_db(
        db, apply=True, dedup_vectors=True, dedup_threshold=0.85,
        clean_ghost_persons=True, rebuild_fts=True, embed_fn=_fake_embed,
        backup_dir=backup_dir, now_ms=now,
    )
    backup = Path(res["backup_path"])
    assert backup.is_file() and backup.parent == backup_dir
    assert res["duplicate_clusters_count"] == 1
    assert res["duplicate_rows_archived"] == 4
    assert res["ghost_persons_deleted"] == 1
    assert res["ghost_persons_blocked"] == 1
    assert res["fts_rebuild_performed"] is True
    assert res["fts_rows_rebuilt"] == 2  # keeper + independent
    assert res["changes_applied"] > 0

    conn = sqlite3.connect(backup)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert int(conn.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0]) == 6
    conn.close()

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = {str(r["memory_id"]): dict(r) for r in conn.execute("SELECT * FROM memories")}
        assert len(rows) == 6, "soft archive must never DELETE FROM memories"
        assert rows["mem_dup_keeper"]["status"] == "active"
        for mid in ("mem_dup_b", "mem_dup_c", "mem_owner_dup_1", "mem_owner_dup_2"):
            assert rows[mid]["status"] == "archived"
            assert rows[mid]["superseded_by"] == "mem_dup_keeper"
        assert rows["mem_independent"]["status"] == "active"
        fts_ids = {str(r[0]) for r in conn.execute("SELECT memory_id FROM memories_fts")}
        assert "mem_dup_b" not in fts_ids and "mem_dup_c" not in fts_ids
        assert "mem_ghost_fts" not in fts_ids
        assert {"mem_dup_keeper", "mem_independent"} == fts_ids
        tri_ids = {str(r[0]) for r in conn.execute("SELECT memory_id FROM memories_trigram_fts")}
        assert tri_ids == fts_ids
        vec_ids = {str(r[0]) for r in conn.execute("SELECT memory_id FROM memory_embeddings")}
        assert "mem_dup_b" not in vec_ids and "mem_dup_c" not in vec_ids
        assert "mem_dup_keeper" in vec_ids
        assert conn.execute("SELECT 1 FROM persons WHERE person_id='p_ghost_free'").fetchone() is None
        assert conn.execute("SELECT 1 FROM persons WHERE person_id='p_ghost_ref'").fetchone() is not None
        assert conn.execute("SELECT 1 FROM persons WHERE person_id='p_normal'").fetchone() is not None
        orphans = conn.execute(
            "SELECT COUNT(*) FROM person_identities i LEFT JOIN persons p ON p.person_id=i.person_id "
            "WHERE p.person_id IS NULL"
        ).fetchone()[0]
        assert int(orphans) == 0
    finally:
        conn.close()

    # Second --apply (with --all semantics) must be idempotent and report zero changes.
    res2 = cleanup_db(
        db, apply=True, dedup_vectors=True, dedup_threshold=0.85,
        clean_ghost_persons=True, rebuild_fts=True, embed_fn=_fake_embed,
        backup_dir=backup_dir, now_ms=now + 1000,
    )
    assert res2["duplicate_clusters_count"] == 0
    assert res2["duplicate_rows_archived"] == 0
    assert res2["ghost_persons_deleted"] == 0
    assert res2["fts_rebuild_performed"] is False
    assert res2["fts_rows_rebuilt"] == 0
    assert res2["changes_applied"] == 0
    assert res2["backup_path"] != res["backup_path"] and Path(res2["backup_path"]).is_file()


def test_cleanup_apply_refuses_live_database_sidecar(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    wal = Path(str(db) + "-wal")
    wal.write_bytes(b"live-lock-marker")
    with pytest.raises(RuntimeError, match="拒绝 --apply"):
        cleanup_db(db, apply=True, dedup_vectors=True, embed_fn=_fake_embed, clean_ghost_persons=True)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert not (tmp_path / "backups").exists()
