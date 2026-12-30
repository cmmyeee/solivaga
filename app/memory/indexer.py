from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
import uuid
from typing import Any
from app.db.sqlite import (
    Database,
    build_fts_queries,
    escape_fts_token,
    to_fts_query,
    to_search_tokens,
)
from app.schemas import HotEpisode, MemoryPointer, MemoryUnit, VisibilityScope
from .embeddings import MemoryVectorIndex, build_embedding_doc_text
from .scopes import normalize_visibility, visibility_clause

logger = logging.getLogger(__name__)

# A 方案合并：自我叙事只留在 L4 self_notes，事件池不再有 self_reflection（该枚举从未有写入者）。
_MEMORY_CATEGORIES = ("episode", "stream_lore", "knowledge")
_MEMORY_SCOPES = ("chat", "private", "autonomy", "stream_lore", "screen")

# V2 统一事件摘要上限：过去 220 字硬切会把大量知识池与 B 站摘要拦腰截断在半句话/半个英文词处；
# 放宽至 800 字并按句界/词界安全截断，保证事件详情完整可读，同时保留主脑注入层的按需收口。
MAX_MEMORY_SUMMARY_CHARS = 800


def clip_memory_summary(text: Any, max_chars: int = MAX_MEMORY_SUMMARY_CHARS) -> str:
    """规范化空白并在超限时优先按句界/词界安全截断，避免拦腰截断半个英文词或半句话。"""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    limit = max(16, int(max_chars or MAX_MEMORY_SUMMARY_CHARS))
    if len(clean) <= limit:
        return clean
    budget = limit - 1
    head = clean[:budget]
    # 1. 优先在后半段找最近的句末标点，保留完整句子
    min_cut = max(12, budget // 2)
    for i in range(len(head) - 1, min_cut - 1, -1):
        ch = head[i]
        if ch in "。！？；":
            return head[: i + 1].rstrip()
        if ch in ".!?" and (i + 1 == len(head) or head[i + 1] == " "):
            return head[: i + 1].rstrip()
    # 2. 若刚好切在 ASCII 单词/数字中间，回退到该词之前
    if head and clean[budget].isascii() and clean[budget].isalnum() and head[-1].isascii() and head[-1].isalnum():
        j = len(head) - 1
        while j > min_cut and head[j].isascii() and head[j].isalnum():
            j -= 1
        if j > min_cut:
            head = head[:j].rstrip(" ,，、；;:：-")
    return head.rstrip() + "…"
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_NOISE_TAG_RE = re.compile(
    r"\[(?:图片|动画表情|表情|表情包|QQ表情|超级表情|群动态|语音|视频|转发|已撤回|@)(?:\[[^\]]*\]|[^\]])*\]|\[引用:(?:\[[^\]]*\]|[^\]])*\]",
    re.IGNORECASE,
)
_TRIVIAL_QUERY_RE = re.compile(
    r"^(?:在吗|在呢?|哈哈+|呵呵+|哦+|嗯+|好的?|行|猪|晚安|早安|先别叫|还没修好|你俩|怎么了|"
    r"不是|对|没事|算了|马上|马上说|又来了|没骗你|行吧|可以|知道了|好的呢)$",
    re.IGNORECASE,
)

def strip_chat_noise_tags(text: str) -> str:
    """Strip QQ media/mention/quote brackets so sticker turns never match '动画/表情' in FTS5."""
    cleaned = _NOISE_TAG_RE.sub(" ", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


class MemoryIndexer:
    """V2 event pool + optional V3 vector/FTS5 hybrid retrieval."""

    def __init__(self, db: Database, vector_index: MemoryVectorIndex | None = None) -> None:
        self.db = db
        self.vector_index = vector_index

    async def _sync_vector_upsert(
        self, memory_id: str, summary: str, entities: list[str] | None, keywords_aliases: str,
    ) -> None:
        """Best-effort vector sync after SQLite commit; failure must never roll back the memory."""
        if self.vector_index is None:
            return
        if self.db.in_transaction:
            # Never await a model/API call while holding a SQLite write transaction.
            # The callback is discarded on rollback and executed after COMMIT.
            self.db.queue_after_commit(
                self._sync_vector_upsert, memory_id, summary, entities, keywords_aliases
            )
            return
        try:
            doc = build_embedding_doc_text(summary, entities, keywords_aliases)
            if doc:
                await self.vector_index.upsert(memory_id, doc)
        except Exception:
            logger.debug("memory vector upsert failed for %s", memory_id, exc_info=True)

    async def _sync_vector_remove(self, *memory_ids: str) -> None:
        if self.vector_index is None:
            return
        if self.db.in_transaction:
            self.db.queue_after_commit(self._sync_vector_remove, *memory_ids)
            return
        for mid in memory_ids:
            try:
                await self.vector_index.remove(mid)
            except Exception:
                logger.debug("memory vector remove failed for %s", mid, exc_info=True)

    async def add_hot_episode(
        self,
        *,
        summary: str,
        source_stream: str,
        visibility_scope: VisibilityScope = "public_shared",
        participants: list[str] | None = None,
        emotion_tag: str = "neutral",
        importance: float = 0.5,
        created_at: int | None = None,
    ) -> HotEpisode:
        eid = f"ep_{uuid.uuid4().hex[:12]}"
        ts = created_at or int(time.time() * 1000)
        parts = list(dict.fromkeys(participants or []))
        await self.db.execute(
            """
            INSERT INTO hot_episodes (
                episode_id, summary, source_stream, visibility_scope,
                participants, emotion_tag, importance, archived, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                eid,
                summary.strip()[:500],
                source_stream,
                visibility_scope,
                json.dumps(parts, ensure_ascii=False),
                emotion_tag,
                max(0.0, min(1.0, float(importance))),
                ts,
            ),
        )
        return HotEpisode(
            episode_id=eid,
            summary=summary.strip()[:500],
            source_stream=source_stream,
            visibility_scope=visibility_scope,
            participants=parts,
            emotion_tag=emotion_tag,
            importance=importance,
            archived=False,
            created_at=ts,
        )

    async def list_hot_episodes(self, limit: int = 30, include_archived: bool = False) -> list[HotEpisode]:
        where = "" if include_archived else "WHERE archived = 0"
        rows = await self.db.fetchall(
            f"SELECT * FROM hot_episodes {where} ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        out: list[HotEpisode] = []
        for r in rows:
            out.append(
                HotEpisode(
                    episode_id=r["episode_id"],
                    summary=r["summary"],
                    source_stream=r["source_stream"],
                    visibility_scope=r["visibility_scope"],
                    participants=json.loads(r["participants"] or "[]"),
                    emotion_tag=r["emotion_tag"],
                    importance=float(r["importance"]),
                    archived=bool(r["archived"]),
                    created_at=int(r["created_at"]),
                )
            )
        return out

    async def add_pointer(
        self,
        *,
        fuzzy_label: str,
        keywords: str,
        file_ref: str,
        source_stream: str,
        visibility_scope: VisibilityScope = "public_shared",
        participants: list[str] | None = None,
        importance: float = 0.5,
        event_date: str,
        created_at: int | None = None,
    ) -> MemoryPointer:
        pid = f"ptr_{uuid.uuid4().hex[:12]}"
        ts = created_at or int(time.time() * 1000)
        parts = list(dict.fromkeys(participants or []))
        label = fuzzy_label.strip()[:60]
        kw = keywords.strip()[:240]
        await self.db.execute(
            """
            INSERT INTO memory_pointers (
                pointer_id, fuzzy_label, keywords, file_ref, source_stream,
                visibility_scope, participants, importance, strength, open_count,
                event_date, created_at, last_opened_at, last_decayed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.0, 0, ?, ?, ?, ?)
            """,
            (
                pid,
                label,
                kw,
                file_ref,
                source_stream,
                visibility_scope,
                json.dumps(parts, ensure_ascii=False),
                max(0.0, min(1.0, float(importance))),
                event_date,
                ts,
                ts,
                ts,
            ),
        )
        tokens = to_search_tokens(f"{label} {kw}")
        await self.db.execute(
            "INSERT INTO memory_pointers_fts (pointer_id, fuzzy_label, keywords, search_tokens) VALUES (?, ?, ?, ?)",
            (pid, label, kw, tokens),
        )
        edge_rows: list[tuple[str, str, float, int]] = []
        for person_id in parts:
            edge_rows.append((f"person:{person_id}", pid, 1.0, ts))
        for tok in kw.replace(",", " ").split():
            t = tok.strip().lower()
            if len(t) >= 2:
                edge_rows.append((f"topic:{t}", pid, 0.8, ts))
        if edge_rows:
            await self.db.executemany(
                """
                INSERT INTO memory_edges (src_key, dst_pointer_id, weight, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(src_key, dst_pointer_id) DO UPDATE SET
                    weight = MIN(2.0, memory_edges.weight + 0.2),
                    updated_at = excluded.updated_at
                """,
                edge_rows,
            )
        return MemoryPointer(
            pointer_id=pid,
            fuzzy_label=label,
            keywords=kw,
            file_ref=file_ref,
            source_stream=source_stream,
            visibility_scope=visibility_scope,
            participants=parts,
            importance=importance,
            strength=1.0,
            open_count=0,
            event_date=event_date,
            created_at=ts,
            last_opened_at=ts,
        )

    def _row_to_pointer(self, r: dict[str, Any], score: float = 0.0) -> MemoryPointer:
        return MemoryPointer(
            pointer_id=r["pointer_id"],
            fuzzy_label=r["fuzzy_label"],
            keywords=r["keywords"],
            file_ref=r["file_ref"],
            source_stream=r["source_stream"],
            visibility_scope=r["visibility_scope"],
            participants=json.loads(r.get("participants") or "[]"),
            importance=float(r.get("importance") or 0.5),
            strength=float(r.get("strength") or 1.0),
            open_count=int(r.get("open_count") or 0),
            event_date=r["event_date"],
            created_at=int(r["created_at"]),
            last_opened_at=int(r["last_opened_at"]),
            score=score,
        )

    async def _balanced_candidate_pool(self, limit: int = 160) -> list[dict[str, Any]]:
        """Diverse recall pool so one over-productive source can't crowd out everything else.

        `autonomy:self` web-scraped encyclopedia entries keep strength at 1.0 forever; the old
        `ORDER BY strength DESC LIMIT 120` therefore filled the whole window with them and pushed
        real chat memories out of view. Reserve the majority of slots for conversational streams.
        """
        cap = max(20, int(limit))
        convo_cap = max(24, int(cap * 0.6))
        solo_cap = max(12, cap - convo_cap)
        convo = await self.db.fetchall(
            "SELECT * FROM memory_pointers WHERE source_stream NOT LIKE 'autonomy:%' "
            "ORDER BY strength DESC, created_at DESC LIMIT ?",
            (convo_cap,),
        )
        solo = await self.db.fetchall(
            "SELECT * FROM memory_pointers WHERE source_stream LIKE 'autonomy:%' "
            "ORDER BY strength DESC, created_at DESC LIMIT ?",
            (solo_cap,),
        )
        return [*convo, *solo]

    async def recent_pointers_for_person(
        self,
        person_id: str,
        limit: int = 3,
        *,
        prefer_stream: str | None = None,
    ) -> list[MemoryPointer]:
        """Fallback recall for pronoun follow-ups: the person's own latest pointers (no keywords needed)."""
        pid = str(person_id or "").strip()
        if not pid:
            return []
        rows = await self.db.fetchall(
            "SELECT * FROM memory_pointers WHERE participants LIKE ? ORDER BY created_at DESC LIMIT ?",
            (f'%"{pid}"%', max(4, int(limit) * 4)),
        )
        if prefer_stream:
            same = [r for r in rows if str(r.get("source_stream") or "") == prefer_stream]
            other = [r for r in rows if str(r.get("source_stream") or "") != prefer_stream]
            rows = [*same, *other]
        now = int(time.time() * 1000)
        out: list[MemoryPointer] = []
        for r in rows[: max(1, int(limit))]:
            age_days = max(0.0, (now - int(r["created_at"])) / 86_400_000.0)
            recency = math.exp(-age_days / 30.0)
            score = round(
                0.40 * float(r.get("strength") or 1.0)
                + 0.25 * float(r.get("importance") or 0.5)
                + 0.35 * recency,
                4,
            )
            out.append(self._row_to_pointer(r, score=score))
        return out

    async def search_pointers(
        self,
        query: str = "",
        *,
        person_ids: list[str] | None = None,
        limit: int = 8,
    ) -> list[MemoryPointer]:
        candidates: dict[str, tuple[dict[str, Any], float]] = {}
        fts_q = to_fts_query(query)
        if fts_q:
            try:
                rows = await self.db.fetchall(
                    """
                    SELECT p.*, bm25(memory_pointers_fts) AS rank
                    FROM memory_pointers_fts f
                    JOIN memory_pointers p ON p.pointer_id = f.pointer_id
                    WHERE memory_pointers_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_q, max(12, limit * 2)),
                )
                for idx, r in enumerate(rows):
                    rel = max(0.2, 1.0 - idx * 0.07)
                    candidates[r["pointer_id"]] = (r, rel)
            except Exception:
                pass

        # 1-hop Hippocampus edge spreading from active persons & topic keywords
        seed_keys = [f"person:{pid}" for pid in (person_ids or []) if pid]
        for tok in to_search_tokens(query).split()[:6]:
            seed_keys.append(f"topic:{tok}")
        if seed_keys:
            placeholders = ",".join("?" for _ in seed_keys)
            edge_rows = await self.db.fetchall(
                f"""
                SELECT p.*, MAX(e.weight) AS edge_w
                FROM memory_edges e
                JOIN memory_pointers p ON p.pointer_id = e.dst_pointer_id
                WHERE e.src_key IN ({placeholders})
                GROUP BY p.pointer_id
                ORDER BY edge_w DESC
                LIMIT ?
                """,
                tuple(seed_keys) + (max(10, limit * 2),),
            )
            for r in edge_rows:
                pid = r["pointer_id"]
                spread_rel = min(1.0, 0.55 * float(r.get("edge_w") or 1.0))
                prev_rel = candidates[pid][1] if pid in candidates else 0.0
                candidates[pid] = (r, max(prev_rel, spread_rel))

        # Lightweight char-bigram semantic fallback across active pointers with IDF weighting
        # so common conversational filler bigrams ("什么/怎么/这个/就是") don't crowd out real hits.
        _STOP_BG = {"什么", "怎么", "这个", "那个", "不是", "就是", "没有", "可以", "一下", "觉得", "现在", "今天", "刚才", "时候"}
        q_clean = "".join(ch for ch in (query or "") if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
        q_bg = {
            bg
            for bg in (q_clean[i : i + 2].lower() for i in range(max(1, len(q_clean) - 1)))
            if bg not in _STOP_BG
        } if len(q_clean) >= 2 else set()
        if q_bg:
            pool = await self._balanced_candidate_pool(160)
            pool_bgs: list[tuple[dict[str, Any], set[str]]] = []
            df: dict[str, int] = {}
            for r in pool:
                hay = f"{r.get('fuzzy_label', '')} {r.get('keywords', '')}"
                h_clean = "".join(ch for ch in hay if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
                if len(h_clean) < 2:
                    continue
                h_bg = {
                    bg
                    for bg in (h_clean[i : i + 2].lower() for i in range(len(h_clean) - 1))
                    if bg not in _STOP_BG
                }
                if not h_bg:
                    continue
                pool_bgs.append((r, h_bg))
                for bg in h_bg:
                    df[bg] = df.get(bg, 0) + 1
            total_docs = max(1, len(pool_bgs))
            for r, h_bg in pool_bgs:
                inter_bgs = q_bg & h_bg
                if len(inter_bgs) < 2:
                    continue
                inter_w = sum(math.log((total_docs + 1.0) / (df.get(bg, 1) + 0.5)) + 0.5 for bg in inter_bgs)
                h_w = sum(math.log((total_docs + 1.0) / (df.get(bg, 1) + 0.5)) + 0.5 for bg in h_bg) or 1.0
                q_w = sum(math.log((total_docs + 1.0) / (df.get(bg, 1) + 0.5)) + 0.5 for bg in q_bg) or 1.0
                sim = 0.65 * (inter_w / h_w) + 0.35 * (inter_w / max(1e-6, q_w + h_w - inter_w))
                if sim >= 0.16:
                    pid = r["pointer_id"]
                    prev_rel = candidates[pid][1] if pid in candidates else 0.0
                    candidates[pid] = (r, max(prev_rel, min(0.95, sim * 1.3)))

        # Fallback recent pointers if query + seeds yielded nothing: interleave conversational and
        # solo/autonomy pointers so one source can never swallow the whole fallback list.
        if not candidates:
            pool = await self._balanced_candidate_pool(max(60, limit * 6))
            convo = [r for r in pool if not str(r.get("source_stream") or "").startswith("autonomy:")]
            solo = [r for r in pool if str(r.get("source_stream") or "").startswith("autonomy:")]
            merged: list[dict[str, Any]] = []
            for i in range(max(len(convo), len(solo))):
                if i < len(convo):
                    merged.append(convo[i])
                if i < len(solo):
                    merged.append(solo[i])
            return [self._row_to_pointer(r, score=float(r["strength"])) for r in merged[: max(1, limit)]]

        now = int(time.time() * 1000)
        scored: list[MemoryPointer] = []
        for r, rel in candidates.values():
            age_days = max(0.0, (now - int(r["created_at"])) / 86_400_000.0)
            recency = math.exp(-age_days / 30.0)
            recall_boost = min(0.15, 0.03 * int(r.get("open_count") or 0))
            total = (
                0.45 * rel
                + 0.25 * float(r["strength"])
                + 0.15 * float(r["importance"])
                + 0.15 * recency
                + recall_boost
            )
            scored.append(self._row_to_pointer(r, score=round(total, 4)))
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:limit]

    async def mark_opened(self, file_ref: str) -> MemoryPointer | None:
        now = int(time.time() * 1000)
        row = await self.db.fetchone("SELECT * FROM memory_pointers WHERE file_ref = ?", (file_ref,))
        if not row:
            return None
        new_strength = min(1.0, float(row["strength"]) + 0.15)
        await self.db.execute(
            """
            UPDATE memory_pointers
            SET strength = ?, open_count = open_count + 1, last_opened_at = ?, last_decayed_at = ?
            WHERE pointer_id = ?
            """,
            (new_strength, now, now, row["pointer_id"]),
        )
        row["strength"] = new_strength
        row["open_count"] = int(row["open_count"]) + 1
        row["last_opened_at"] = now
        return self._row_to_pointer(row)

    async def list_pointers(self, limit: int = 100, scope: str | None = None) -> list[MemoryPointer]:
        if scope:
            rows = await self.db.fetchall(
                "SELECT * FROM memory_pointers WHERE visibility_scope = ? ORDER BY created_at DESC LIMIT ?",
                (scope, limit),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM memory_pointers ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        return [self._row_to_pointer(r) for r in rows]

    async def update_hot_episode(
        self,
        episode_id: str,
        *,
        summary: str | None = None,
        emotion_tag: str | None = None,
        importance: float | None = None,
    ) -> bool:
        row = await self.db.fetchone("SELECT * FROM hot_episodes WHERE episode_id = ?", (episode_id,))
        if not row:
            return False
        new_sum = summary.strip()[:500] if summary is not None and summary.strip() else str(row["summary"])
        new_emo = emotion_tag.strip()[:24] if emotion_tag is not None and emotion_tag.strip() else str(row["emotion_tag"])
        new_imp = max(0.0, min(1.0, float(importance))) if importance is not None else float(row["importance"])
        await self.db.execute(
            "UPDATE hot_episodes SET summary = ?, emotion_tag = ?, importance = ? WHERE episode_id = ?",
            (new_sum, new_emo, new_imp, episode_id),
        )
        return True

    async def delete_hot_episode(self, episode_id: str) -> bool:
        row = await self.db.fetchone("SELECT episode_id FROM hot_episodes WHERE episode_id = ?", (episode_id,))
        if not row:
            return False
        await self.db.execute("DELETE FROM hot_episodes WHERE episode_id = ?", (episode_id,))
        return True

    async def update_pointer(
        self,
        pointer_id: str,
        *,
        fuzzy_label: str | None = None,
        keywords: str | None = None,
        visibility_scope: VisibilityScope | None = None,
        importance: float | None = None,
    ) -> bool:
        row = await self.db.fetchone("SELECT * FROM memory_pointers WHERE pointer_id = ?", (pointer_id,))
        if not row:
            return False
        new_label = fuzzy_label.strip()[:60] if fuzzy_label is not None else row["fuzzy_label"]
        new_kw = keywords.strip()[:240] if keywords is not None else row["keywords"]
        new_scope = visibility_scope if visibility_scope is not None else row["visibility_scope"]
        new_imp = max(0.0, min(1.0, float(importance))) if importance is not None else float(row["importance"])
        await self.db.execute(
            "UPDATE memory_pointers SET fuzzy_label = ?, keywords = ?, visibility_scope = ?, importance = ? WHERE pointer_id = ?",
            (new_label, new_kw, new_scope, new_imp, pointer_id),
        )
        await self.db.execute(
            "UPDATE memory_pointers_fts SET fuzzy_label = ?, keywords = ?, search_tokens = ? WHERE pointer_id = ?",
            (new_label, new_kw, to_search_tokens(f"{new_label} {new_kw}"), pointer_id),
        )
        return True

    async def find_pointer_ids_by_ref(self, file_ref: str) -> list[str]:
        ref = file_ref.strip().replace("\\", "/")
        if ref.startswith("./"):
            ref = ref[2:]
        if not ref:
            return []
        rows = await self.db.fetchall(
            "SELECT pointer_id FROM memory_pointers WHERE file_ref = ? ORDER BY created_at DESC",
            (ref,),
        )
        return [str(r["pointer_id"]) for r in rows]

    async def delete_pointer(self, pointer_id: str) -> str | None:
        row = await self.db.fetchone("SELECT file_ref FROM memory_pointers WHERE pointer_id = ?", (pointer_id,))
        if not row:
            return None
        await self.db.execute("DELETE FROM memory_pointers WHERE pointer_id = ?", (pointer_id,))
        await self.db.execute("DELETE FROM memory_pointers_fts WHERE pointer_id = ?", (pointer_id,))
        await self.db.execute("DELETE FROM memory_edges WHERE dst_pointer_id = ?", (pointer_id,))
        return str(row["file_ref"])

    async def apply_forgetting_decay(
        self,
        half_life_hours: float = 168.0,
        min_strength: float = 0.12,
        grace_hours: float = 24.0,
        decay_pointers: bool = True,
    ) -> dict[str, int]:
        """Incremental forgetting decay (idempotent per elapsed interval).

        The previous implementation multiplied the *already decayed* strength by
        `0.5 ** (now - last_opened_at) / half_life` on every pass. `run_cycle()` fires every
        15 minutes, so the same elapsed span was compounded over and over and pointers hit the
        0.05 floor within a few hours. Now each pass only decays by the time elapsed since the
        previous pass (`last_decayed_at`), so repeated calls converge instead of collapsing.
        """
        now = int(time.time() * 1000)
        half_life_h = max(1.0, float(half_life_hours))
        grace_ms = int(max(0.0, float(grace_hours)) * 3_600_000)
        updates: list[tuple[float, int, str, int]] = []
        low_strength_count = 0
        if decay_pointers:
            rows = await self.db.fetchall(
                "SELECT pointer_id, strength, importance, last_opened_at, "
                "COALESCE(last_decayed_at, 0) AS last_decayed_at FROM memory_pointers"
            )
            for r in rows:
                last_opened = int(r["last_opened_at"] or 0)
                last_decayed = int(r["last_decayed_at"] or 0)
                # Grace window starts at the last open; a decay baseline must never precede it.
                baseline = max(last_decayed, last_opened + grace_ms)
                delta_hours = (now - baseline) / 3_600_000.0
                if delta_hours <= 0:
                    continue
                factor = 0.5 ** (delta_hours / half_life_h)
                new_s = max(0.05, float(r["strength"]) * factor)
                updates.append((new_s, now, str(r["pointer_id"]), last_decayed))
                if new_s < min_strength and float(r["importance"]) < 0.7:
                    low_strength_count += 1
            if updates:
                # 乐观锁：只在基准没被别人改过（mark_opened 会刷新 last_decayed_at）时才写回，
                # 否则会把刚刚 +0.15 的强化覆盖掉。
                await self.db.executemany(
                    "UPDATE memory_pointers SET strength = ?, last_decayed_at = ? "
                    "WHERE pointer_id = ? AND COALESCE(last_decayed_at, 0) = ?",
                    updates,
                )

        # V2 记忆同样要掉强度：以前只有指针会衰减，memories 永远是 1.0，
        # 于是「三个月前的一句闲聊」和「昨天的承诺」同权竞争。
        # 反馈强化（仅正向）：
        # - 被引用过的事件衰减更慢（cited_count 延长半衰期，有用的记得更久）；
        # - 未被显式引用不再加速衰减（漏写引用标记属于正常噪声）。
        mem_updates: list[tuple[float, int, str]] = []
        archive_ids: list[str] = []
        try:
            mem_rows = await self.db.fetchall(
                "SELECT memory_id, strength, importance, event_ts, category, source_scope, "
                "COALESCE(cited_count, 0) AS cited, COALESCE(recall_count, 0) AS recalls, "
                "visibility, COALESCE(last_decayed_at, 0) AS last_decayed_at "
                "FROM memories WHERE status = 'active'"
            )
        except Exception:
            mem_rows = []
        for r in mem_rows:
            last_decayed = int(r["last_decayed_at"] or 0)
            event_ts = int(r["event_ts"] or 0)
            base_ts = max(last_decayed, event_ts + grace_ms)
            delta_hours = (now - base_ts) / 3_600_000.0
            cited = max(0, min(6, int(r.get("cited") or 0)))
            recalls = max(0, int(r.get("recalls") or 0))
            cat = str(r.get("category") or "episode")
            vis = str(r.get("visibility") or "")
            imp = float(r.get("importance") or 0.5)
            age_days = (now - event_ts) / 86_400_000.0 if event_ts else 0.0
            old_s = float(r["strength"] or 1.0)
            new_s = old_s
            if delta_hours > 0:
                # 只保留正向激励：被明确引用 → 半衰期更长；没写 mem 不再加速衰减。
                eff_half_life = half_life_h * (1.0 + 0.5 * cited)
                factor = 0.5 ** (delta_hours / eff_half_life)
                new_s = max(0.05, old_s * factor)
                if abs(new_s - old_s) >= 1e-4:
                    mem_updates.append((new_s, now, str(r["memory_id"])))
            # 淘汰：仅归档、不物理删除（可回捞），只按超期低强度淘汰。
            stale_low = (
                new_s < float(min_strength)
                and imp < 0.5
                and age_days >= 30.0
                and cited == 0
                and vis != "owner_only"
            )
            # 不再按「被召回却从未被写进 mem」的零引用次数加速归档：漏写 mem 是正常噪声。
            if stale_low:
                archive_ids.append(str(r["memory_id"]))
        if mem_updates:
            await self.db.executemany(
                "UPDATE memories SET strength = ?, last_decayed_at = ? WHERE memory_id = ?",
                mem_updates,
            )
        archived_low = 0
        for mid in archive_ids[:200]:
            try:
                if await self.update_memory_status(mid, "archived"):
                    archived_low += 1
            except Exception:
                continue
        return {
            "decayed": len(updates) + len(mem_updates),
            "pointer_decayed": len(updates),
            "memory_decayed": len(mem_updates),
            "archived_low_strength": archived_low,
            "low_strength_count": low_strength_count,
        }

    # ==================================================================
    # V2：统一原子事件池（memories + 双 FTS5 同步 + 软失效链）
    # ==================================================================
    @staticmethod
    def _row_to_memory(r: dict[str, Any], score: float = 0.0) -> MemoryUnit:
        def _jlist(key: str) -> list[str]:
            try:
                val = json.loads(r.get(key) or "[]")
                return [str(x) for x in val] if isinstance(val, list) else []
            except Exception:
                return []

        return MemoryUnit(
            memory_id=str(r["memory_id"]),
            summary=str(r.get("summary") or ""),
            entities=_jlist("entities_json"),
            keywords_aliases=str(r.get("keywords_aliases") or ""),
            category=str(r.get("category") or "episode"),
            source_scope=str(r.get("source_scope") or "chat"),
            visibility=str(r.get("visibility") or "global"),
            stream_id=str(r.get("stream_id") or ""),
            thread_id=str(r.get("thread_id") or ""),
            parent_memory_id=r.get("parent_memory_id"),
            participants=_jlist("participants_json"),
            addressee_ids=_jlist("addressee_ids_json"),
            source_msg_ids=_jlist("source_msg_ids_json"),
            raw_ref=str(r.get("raw_ref") or ""),
            importance=float(r.get("importance") or 0.5),
            strength=float(r.get("strength") or 1.0),
            recall_count=int(r.get("recall_count") or 0),
            status=str(r.get("status") or "active"),
            superseded_by=r.get("superseded_by"),
            legacy=int(r.get("legacy") or 0),
            event_ts=int(r.get("event_ts") or 0),
            created_at=int(r.get("created_at") or 0),
            updated_at=int(r.get("updated_at") or 0),
            score=score,
        )

    @staticmethod
    async def _purge_fts(conn: Any, memory_id: str) -> None:
        """软失效/归档必须同步清两张 FTS5，否则失效记录仍会抢 Top-K 名额。"""
        await conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
        await conn.execute("DELETE FROM memories_trigram_fts WHERE memory_id = ?", (memory_id,))

    @staticmethod
    async def _index_fts(conn: Any, memory_id: str, summary: str, entities: list[str], keywords_aliases: str) -> None:
        await conn.execute(
            "INSERT INTO memories_fts (memory_id, search_tokens, entity_tokens, alias_tokens) "
            "VALUES (?, ?, ?, ?)",
            (
                memory_id,
                to_search_tokens(summary),
                to_search_tokens(" ".join(entities)),
                to_search_tokens(keywords_aliases),
            ),
        )
        await conn.execute(
            "INSERT INTO memories_trigram_fts (memory_id, summary, keywords_aliases) VALUES (?, ?, ?)",
            (memory_id, summary, keywords_aliases),
        )

    async def write_memory(
        self,
        *,
        summary: str,
        entities: list[str] | None = None,
        keywords_aliases: str = "",
        category: str = "episode",
        source_scope: str = "chat",
        visibility: str = "global",
        stream_id: str = "",
        thread_id: str = "",
        participants: list[str] | None = None,
        addressee_ids: list[str] | None = None,
        source_msg_ids: list[str] | None = None,
        raw_ref: str = "",
        importance: float = 0.5,
        parent_memory_id: str | None = None,
        supersedes: list[str] | None = None,
        allow_cross_stream_supersede: bool = False,
        event_ts: int | None = None,
        now_ms: int | None = None,
    ) -> str:
        """写一条原子事件：memories + 两张 FTS5 + 旧记录软失效，全部同一事务。"""
        now = int(now_ms or time.time() * 1000)
        ev_ts = int(event_ts or now)
        cat = str(category or "episode").strip()
        if cat not in _MEMORY_CATEGORIES:
            cat = "episode"
        scope = str(source_scope or "chat").strip()
        if scope not in _MEMORY_SCOPES:
            scope = "chat"
        mid = f"mem_{uuid.uuid4().hex[:12]}"
        clean_sum = clip_memory_summary(summary, MAX_MEMORY_SUMMARY_CHARS)
        clean_ents = [str(e).strip()[:64] for e in (entities or []) if str(e).strip()][:24]
        kw_alias = re.sub(r"\s+", " ", str(keywords_aliases or "")).strip()[:320]
        clean_raw_ref = str(raw_ref or "").strip()[:260]
        vis = normalize_visibility(visibility)
        parts = list(dict.fromkeys(str(p) for p in (participants or []) if str(p).strip()))[:24]
        addrs = list(dict.fromkeys(str(p) for p in (addressee_ids or []) if str(p).strip()))[:24]
        msg_ids = [str(m) for m in (source_msg_ids or []) if str(m).strip()][:80]
        imp = max(0.0, min(1.0, float(importance)))
        # 初始强度跟着重要性走：以前一律 1.0，等于所有记忆天生顶配、永不掉队
        init_strength = 0.35 + 0.65 * imp

        # 写入外部 knowledge 前做高精度去重：绝不用宽松句法阈值作废不同型号/价格/规格/主体的独立事实
        # （例如 iPhone 17 Pro 8999 vs Pro Max 9999，或 32GB/450W vs 24GB/350W 必须并存）。
        # 仅当同源 ID（同 URL / BV / arXiv / raw_ref）或近乎逐字重复（Jaccard >= 0.82 且英文/型号/数值词集合完全一致）才软失效旧条。
        auto_supersedes: list[str] = list(supersedes or [])
        if cat == "knowledge":
            _SRC_TOKEN_RE = re.compile(
                r"(?:https?://\S+|BV[0-9A-Za-z]{10}|arXiv[:\s]?\d{4}\.\d{4,5})",
                re.IGNORECASE,
            )
            _SPEC_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)?", re.IGNORECASE)
            norm_new = "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", clean_sum)).lower()
            new_src_ids = {t.lower().rstrip(".,;:)") for t in _SRC_TOKEN_RE.findall(clean_sum)}
            new_specs = set(_SPEC_TOKEN_RE.findall(clean_sum.lower()))
            if len(norm_new) >= 16:
                new_bg = {norm_new[i : i + 2] for i in range(len(norm_new) - 1)}
                cutoff_ms = now - 14 * 86_400_000
                try:
                    recent_k = await self.db.fetchall(
                        "SELECT memory_id, summary, raw_ref FROM memories "
                        "WHERE status = 'active' AND legacy = 0 AND category = 'knowledge' "
                        "AND visibility = ? AND event_ts >= ? ORDER BY event_ts DESC LIMIT 80",
                        (vis, cutoff_ms),
                    )
                    for rk in recent_k or []:
                        rk_id = str(rk.get("memory_id") or "")
                        if not rk_id or rk_id in auto_supersedes:
                            continue
                        old_sum = str(rk.get("summary") or "")
                        old_ref = str(rk.get("raw_ref") or "").strip()
                        if clean_raw_ref and old_ref and clean_raw_ref == old_ref:
                            auto_supersedes.append(rk_id)
                            continue
                        old_src_ids = {t.lower().rstrip(".,;:)") for t in _SRC_TOKEN_RE.findall(old_sum)}
                        if new_src_ids and old_src_ids and (new_src_ids & old_src_ids):
                            auto_supersedes.append(rk_id)
                            continue
                        norm_old = "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", old_sum)).lower()
                        if len(norm_old) < 16:
                            continue
                        if norm_old == norm_new:
                            auto_supersedes.append(rk_id)
                            continue
                        old_specs = set(_SPEC_TOKEN_RE.findall(old_sum.lower()))
                        # 型号、价格、规格数字等英文/数字标识不同 → 独立事实，绝不自动作废
                        if new_specs != old_specs:
                            continue
                        old_bg = {norm_old[i : i + 2] for i in range(len(norm_old) - 1)}
                        union_sz = len(new_bg | old_bg)
                        if union_sz and (len(new_bg & old_bg) / union_sz) >= 0.72:
                            auto_supersedes.append(rk_id)
                except Exception:
                    pass

        superseded_ids: list[str] = []
        async with self.db.transaction():
            await self.db.execute(
                """
                INSERT INTO memories (
                    memory_id, summary, entities_json, keywords_aliases, category, source_scope,
                    visibility, stream_id, thread_id, parent_memory_id, participants_json,
                    addressee_ids_json, source_msg_ids_json, raw_ref, importance, strength,
                    recall_count, status, superseded_by, legacy, event_ts, created_at,
                    updated_at, last_recalled_at, last_decayed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'active', NULL, 0,
                          ?, ?, ?, ?, ?)
                """,
                (
                    mid, clean_sum, json.dumps(clean_ents, ensure_ascii=False), kw_alias,
                    cat, scope, vis, str(stream_id or ""), str(thread_id or ""),
                    (str(parent_memory_id) if parent_memory_id else None),
                    json.dumps(parts, ensure_ascii=False), json.dumps(addrs, ensure_ascii=False),
                    json.dumps(msg_ids, ensure_ascii=False), clean_raw_ref, imp, init_strength,
                    ev_ts, now, now, 0, now,
                ),
            )
            await self._index_fts(self.db.conn, mid, clean_sum, clean_ents, kw_alias)
            for old_id in auto_supersedes:
                # 模型常把 memory_id 连同摘要一起写进来（"mem_xxx (群友讨论…)"），只取 ID 本体
                raw_id = str(old_id or "").strip()
                m_id = re.search(r"mem_[0-9a-zA-Z]{6,}", raw_id)
                oid = m_id.group(0) if m_id else raw_id
                if not oid or oid == mid:
                    continue
                target = await self.db.fetchone(
                    "SELECT stream_id, visibility, status FROM memories WHERE memory_id = ?", (oid,)
                )
                if not target or str(target.get("status") or "") != "active":
                    continue
                # 默认仅允许软失效同流事件或公开事件；若调用方已完成仲裁授权（如统一单脑池跨流 UPDATE），
                # 通过 allow_cross_stream_supersede=True 显式放行，避免新旧两条并存制造重复。
                if (
                    not allow_cross_stream_supersede
                    and str(target.get("stream_id") or "") != str(stream_id or "")
                    and str(target.get("visibility") or "") != "global"
                ):
                    continue
                cur = await self.db.conn.execute(
                    "UPDATE memories SET status = 'superseded', superseded_by = ?, updated_at = ? "
                    "WHERE memory_id = ? AND status = 'active'",
                    (mid, now, oid),
                )
                if int(cur.rowcount or 0) > 0:
                    await self._purge_fts(self.db.conn, oid)
                    superseded_ids.append(oid)
        await self._sync_vector_upsert(mid, clean_sum, clean_ents, kw_alias)
        await self._sync_vector_remove(*superseded_ids)
        return mid

    async def merge_autonomy_memory(
        self,
        *,
        memory_id: str,
        importance: float,
        event_ts: int,
        source_msg_ids: list[str],
        now_ms: int | None = None,
    ) -> bool:
        """同题材知识条目原地合并：抬重要性、刷新时间、追加溯源消息号，不新写一条。

        只用于 source_scope='autonomy' 的知识池（自主上网见闻）：同一新闻/同一话题反复出现时，
        新写一条会让它们互相稀释，并在注入时占满预算。
        """
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        now = int(now_ms or time.time() * 1000)
        row = await self.db.fetchone("SELECT * FROM memories WHERE memory_id = ? AND status = 'active'", (mid,))
        if not row:
            return False
        try:
            old_ids = [str(x) for x in json.loads(row.get("source_msg_ids_json") or "[]")]
        except Exception:
            old_ids = []
        merged_ids = list(dict.fromkeys([*old_ids, *[str(x) for x in (source_msg_ids or [])]]))[-12:]
        new_imp = max(float(row.get("importance") or 0.5), float(importance or 0.5))
        try:
            await self.db.execute(
                "UPDATE memories SET importance = ?, event_ts = ?, source_msg_ids_json = ?, updated_at = ? "
                "WHERE memory_id = ? AND status = 'active'",
                (
                    round(min(1.0, new_imp), 3),
                    int(event_ts or now),
                    json.dumps(merged_ids, ensure_ascii=False),
                    now,
                    mid,
                ),
            )
            return True
        except Exception:
            return False

    async def update_memory_status(
        self,
        memory_id: str,
        status: str,
        *,
        summary: str | None = None,
        raw_ref: str | None = None,
        superseded_by: str | None = None,
    ) -> bool:
        """人工/自动把事件置为 archived / superseded，并同步维护 FTS5。"""
        mid = str(memory_id or "").strip()
        st = str(status or "").strip()
        if not mid or st not in ("active", "superseded", "archived"):
            return False
        row = await self.db.fetchone("SELECT * FROM memories WHERE memory_id = ?", (mid,))
        if not row:
            return False
        now = int(time.time() * 1000)
        new_sum = clip_memory_summary(summary, MAX_MEMORY_SUMMARY_CHARS) if summary else str(row.get("summary") or "")
        new_raw_ref = str(raw_ref).strip()[:260] if raw_ref is not None else str(row.get("raw_ref") or "")
        entities = self._row_to_memory(row).entities
        async with self.db.transaction():
            if st == "active":
                # 复活一条事件时必须同时清掉失效链，否则会留下"active 但 superseded_by 指向别人"的矛盾行
                await self.db.execute(
                    "UPDATE memories SET status = ?, summary = ?, raw_ref = ?, superseded_by = NULL, updated_at = ? "
                    "WHERE memory_id = ?",
                    (st, new_sum, new_raw_ref, now, mid),
                )
            else:
                await self.db.execute(
                    "UPDATE memories SET status = ?, summary = ?, raw_ref = ?, "
                    "superseded_by = COALESCE(?, superseded_by), updated_at = ? WHERE memory_id = ?",
                    (st, new_sum, new_raw_ref, superseded_by, now, mid),
                )
            await self._purge_fts(self.db.conn, mid)
            if st == "active":
                await self._index_fts(
                    self.db.conn,
                    mid,
                    new_sum,
                    entities,
                    str(row.get("keywords_aliases") or ""),
                )
        if st == "active":
            await self._sync_vector_upsert(mid, new_sum, entities, str(row.get("keywords_aliases") or ""))
        else:
            await self._sync_vector_remove(mid)
        return True

    async def get_memory(self, memory_id: str) -> MemoryUnit | None:
        row = await self.db.fetchone("SELECT * FROM memories WHERE memory_id = ?", (memory_id,))
        return self._row_to_memory(row) if row else None

    async def list_memories_by_msg_ids(self, msg_ids: list[str]) -> list[MemoryUnit]:
        ids = [str(m) for m in (msg_ids or []) if str(m).strip()][:40]
        if not ids:
            return []
        out: list[MemoryUnit] = []
        for mid in ids:
            rows = await self.db.fetchall(
                "SELECT * FROM memories WHERE source_msg_ids_json LIKE ? AND legacy = 0 "
                "ORDER BY event_ts DESC LIMIT 3",
                (f'%"{mid}"%',),
            )
            out.extend(self._row_to_memory(r) for r in rows)
        return out

    async def has_active_memories(self) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 AS ok FROM memories WHERE status = 'active' AND legacy = 0 LIMIT 1"
        )
        return row is not None

    async def list_recent_memories(
        self,
        *,
        stream_id: str,
        chat_type: str,
        peer_pid: str = "",
        is_owner: bool = False,
        strict_group: bool = False,
        unified: bool = True,
        limit: int = 2,
        max_age_hours: float | None = 6.0,
        now_ms: int | None = None,
    ) -> list[MemoryUnit]:
        """本流最近数小时内活跃事件；超过时效窗的旧事禁止无条件注入，必须靠关键词检索命中。"""
        sid = str(stream_id or "")
        if not sid:
            return []
        vis_sql, vis_params = visibility_clause(
            chat_type=chat_type, stream_id=sid, peer_pid=peer_pid,
            is_owner=is_owner, strict_group=strict_group, unified=unified,
        )
        age_sql = ""
        age_params: tuple[Any, ...] = ()
        if max_age_hours is not None and float(max_age_hours) > 0:
            now_val = int(now_ms or time.time() * 1000)
            cutoff = now_val - int(float(max_age_hours) * 3_600_000)
            age_sql = " AND event_ts >= ?"
            age_params = (cutoff,)
        rows = await self.db.fetchall(
            f"""
            SELECT * FROM memories
            WHERE stream_id = ? AND status = 'active' AND legacy = 0{age_sql} AND {vis_sql}
            ORDER BY event_ts DESC
            LIMIT ?
            """,
            (sid, *age_params, *vis_params, max(1, int(limit))),
        )
        return [self._row_to_memory(r) for r in rows]

    @staticmethod
    def _trigram_terms(query: str) -> list[str]:
        return [run for run in _CJK_RUN_RE.findall(str(query or "")) if len(run) >= 3][:4]

    async def _rows_by_ids(
        self, memory_ids: list[str], *, vis_sql: str = "1=1", vis_params: tuple[Any, ...] | list[Any] = (),
        since_ts: int | None = None,
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(m) for m in memory_ids if str(m).strip()))
        if not ids:
            return []
        ph = ",".join("?" for _ in ids)
        since_sql = ""
        q_params: list[Any] = [*ids, *vis_params]
        if since_ts is not None and int(since_ts) > 0:
            since_sql = " AND event_ts >= ?"
            q_params.append(int(since_ts))
        rows = await self.db.fetchall(
            f"SELECT * FROM memories WHERE memory_id IN ({ph}) AND status = 'active' AND legacy = 0 AND {vis_sql}{since_sql}",
            tuple(q_params),
        )
        by_id = {str(r["memory_id"]): r for r in (rows or [])}
        return [by_id[mid] for mid in ids if mid in by_id]

    async def find_similar_memories(
        self,
        doc_text: str,
        *,
        top_k: int = 5,
        min_cos: float = 0.70,
        exclude_ids: set[str] | None = None,
    ) -> list[tuple[MemoryUnit, float]]:
        """Find full-library candidates for write-time arbitration.

        V3 uses document-to-document vectors. Only when vectors are truly unavailable
        (provider missing, model load failed, or no vectors built yet) falls back to FTS5.
        A working vector index returning no score above ``min_cos`` must return no
        candidates rather than letting weak lexical overlap turn into a false duplicate.
        """
        text = strip_chat_noise_tags(doc_text)
        if not text:
            return []
        excluded = {str(x) for x in (exclude_ids or set())}
        k = max(1, int(top_k))
        if self.vector_index is not None:
            try:
                scores, available = await self.vector_index.document_scores(text)
            except Exception:
                scores, available = {}, False
            if available:
                ranked = [
                    (mid, float(score)) for mid, score in scores.items()
                    if mid not in excluded and float(score) >= float(min_cos)
                ]
                ranked.sort(key=lambda x: x[1], reverse=True)
                rows = await self._rows_by_ids([mid for mid, _ in ranked[:k]])
                by_id = {str(r["memory_id"]): r for r in rows}
                return [
                    (self._row_to_memory(by_id[mid]), score)
                    for mid, score in ranked[:k] if mid in by_id
                ]
        # Pure FTS5 degradation: deterministic lexical candidates, no vector claim.
        _, or_q = build_fts_queries(text[:600])
        if not or_q:
            return []
        try:
            rows = await self.db.fetchall(
                """
                SELECT m.*, (-bm25(memories_fts, 1.0, 1.0, 2.2, 1.8)) AS fts_score
                FROM memories_fts f JOIN memories m ON m.memory_id = f.memory_id
                WHERE memories_fts MATCH ? AND m.status = 'active' AND m.legacy = 0
                ORDER BY fts_score DESC LIMIT ?
                """,
                (or_q, k + len(excluded)),
            )
        except sqlite3.OperationalError:
            return []
        out: list[tuple[MemoryUnit, float]] = []
        for r in rows or []:
            mid = str(r.get("memory_id") or "")
            if not mid or mid in excluded:
                continue
            out.append((self._row_to_memory(r), float(r.get("fts_score") or 0.0)))
            if len(out) >= k:
                break
        return out

    async def search_memories(
        self,
        query: str = "",
        *,
        chat_type: str = "group",
        stream_id: str = "",
        peer_pid: str = "",
        is_owner: bool = False,
        strict_group: bool = False,
        unified: bool = True,
        focus_pids: list[str] | None = None,
        limit: int = 6,
        min_rrf_score: float = 0.0,
        allow_single_char: bool = True,
        strip_tags: bool = True,
        now_ms: int | None = None,
        w_relevance: float = 0.50,
        w_importance: float = 0.25,
        w_strength: float = 0.15,
        w_recency: float = 0.10,
        topic_cap: int = 2,
        cos_floor: float = 0.54,
        cross_stream_requires_and: bool = False,
        peak_only: bool = False,
        min_peak_gap: float = 0.08,
        min_peak_z: float = 4.2,
        since_ts: int | None = None,
    ) -> list[MemoryUnit]:
        """Visibility-filtered hybrid retrieval = vector + Chinese FTS5, fused with RRF(k=60).

        Arm 1 vector contributes 1.3/(60+rank); AND 1.2/(60+rank); gated OR/trigram
        0.7/(60+rank). When vectors are unavailable the FTS arms remain fully usable.
        ``w_*`` arguments are retained for old callers but V3 uses the validated RRF
        signal plus bounded recency/focus/same-stream multipliers instead.
        """
        eff_q = strip_chat_noise_tags(query) if strip_tags else str(query or "").strip()
        if not eff_q:
            return []
        if not allow_single_char:
            core_chars = "".join(re.findall(r"[a-zA-Z0-9\u4e00-\u9fff]", eff_q))
            if len(core_chars) < 2 or _TRIVIAL_QUERY_RE.match(eff_q):
                return []

        vis_sql, vis_params = visibility_clause(
            chat_type=chat_type, stream_id=stream_id, peer_pid=peer_pid,
            is_owner=is_owner, strict_group=strict_group, unified=unified,
        )
        since_val: int | None = None
        try:
            if since_ts is not None and int(since_ts) > 0:
                since_val = int(since_ts)
        except (TypeError, ValueError):
            since_val = None
        rrf: dict[str, float] = {}
        rows_by_id: dict[str, dict[str, Any]] = {}
        and_ids: set[str] = set()
        vector_ids: set[str] = set()
        cos_scores: dict[str, float] = {}
        semantic_available = False

        # Arm 1: semantic vectors. Query embedding is the only network/model call.
        if self.vector_index is not None:
            try:
                cos_scores, semantic_available = await self.vector_index.score_query(eff_q)
            except Exception:
                cos_scores, semantic_available = {}, False
        if semantic_available:
            peak_top5 = 0.0
            peak_mean = 0.0
            peak_std = 0.0
            peak_stats_ready = False
            if peak_only:
                # Visible active score distribution: only an isolated peak may flash below cos_floor.
                vis_scores: list[float] = []
                try:
                    stats_sql = (
                        f"SELECT m.memory_id FROM memories m WHERE m.status = 'active' AND m.legacy = 0 AND {vis_sql}"
                    )
                    stats_params: list[Any] = list(vis_params)
                    if since_val is not None:
                        stats_sql += " AND m.event_ts >= ?"
                        stats_params.append(since_val)
                    stats_rows = await self.db.fetchall(stats_sql, tuple(stats_params))
                    vis_ids = {str(r["memory_id"]) for r in stats_rows}
                    vis_scores = sorted(
                        (float(cos_scores[mid]) for mid in vis_ids if mid in cos_scores), reverse=True
                    )
                except Exception:
                    vis_scores = []
                if len(vis_scores) >= 5:
                    peak_stats_ready = True
                    peak_top5 = vis_scores[min(4, len(vis_scores) - 1)]
                    peak_mean = sum(vis_scores) / len(vis_scores)
                    peak_std = (sum((x - peak_mean) ** 2 for x in vis_scores) / len(vis_scores)) ** 0.5

            def _is_peak(sc: float) -> bool:
                if sc >= float(cos_floor):
                    return True
                if peak_only and peak_stats_ready:
                    z = (sc - peak_mean) / (peak_std + 1e-6)
                    return (
                        sc >= 0.58
                        and (sc - peak_top5) >= float(min_peak_gap)
                        and z >= float(min_peak_z)
                    )
                return False

            eligible = sorted(
                ((mid, float(sc)) for mid, sc in cos_scores.items() if _is_peak(float(sc))),
                key=lambda x: x[1], reverse=True,
            )
            try:
                vrows = await self._rows_by_ids(
                    [mid for mid, _ in eligible], vis_sql=vis_sql, vis_params=vis_params, since_ts=since_val,
                )
            except Exception:
                vrows = []
            visible = {str(r["memory_id"]): r for r in vrows}
            _vrank = 0
            for mid, _sc in eligible:
                if mid not in visible:
                    continue
                if _vrank >= 20:
                    break
                rows_by_id[mid] = visible[mid]
                vector_ids.add(mid)
                rrf[mid] = rrf.get(mid, 0.0) + 1.3 / (60.0 + _vrank)
                _vrank += 1

        and_q, or_q = build_fts_queries(eff_q)

        async def _fts_rows(match_sql: str, *, limit_rows: int, trigram: bool = False) -> list[dict[str, Any]]:
            if not match_sql:
                return []
            since_sql = " AND m.event_ts >= ?" if since_val is not None else ""
            since_params: tuple[Any, ...] = (since_val,) if since_val is not None else ()
            try:
                if trigram:
                    return await self.db.fetchall(
                        f"""
                        SELECT m.*, (-bm25(memories_trigram_fts)) AS bscore
                        FROM memories_trigram_fts f
                        JOIN memories m ON m.memory_id = f.memory_id
                        WHERE memories_trigram_fts MATCH ? AND m.status = 'active' AND m.legacy = 0
                          AND {vis_sql}{since_sql}
                        ORDER BY bscore DESC LIMIT ?
                        """,
                        (match_sql, *vis_params, *since_params, int(limit_rows)),
                    )
                return await self.db.fetchall(
                    f"""
                    SELECT m.*, (-bm25(memories_fts, 1.0, 1.0, 2.2, 1.8)) AS bscore
                    FROM memories_fts f
                    JOIN memories m ON m.memory_id = f.memory_id
                    WHERE memories_fts MATCH ? AND m.status = 'active' AND m.legacy = 0 AND {vis_sql}{since_sql}
                    ORDER BY bscore DESC LIMIT ?
                    """,
                    (match_sql, *vis_params, *since_params, int(limit_rows)),
                )
            except sqlite3.OperationalError:
                return []

        # Arm 2a: FTS precision (all >=2-char terms) — exact names/acronyms.
        for rank, r in enumerate(await _fts_rows(and_q, limit_rows=20)):
            mid = str(r["memory_id"])
            if peak_only and semantic_available and float(cos_scores.get(mid, 0.0)) < 0.56:
                # Peak mode: even exact AND matches must stay above the cosine floor (no plateau lift).
                continue
            and_ids.add(mid)
            rows_by_id[mid] = r
            rrf[mid] = rrf.get(mid, 0.0) + 1.2 / (60.0 + rank)

        def _gated(mid: str) -> bool:
            if not semantic_available:
                return True
            gate_floor = max(0.55, float(cos_floor) - 0.03)
            return mid in vector_ids or mid in and_ids or cos_scores.get(mid, -1.0) >= gate_floor

        # Arm 2b: FTS recall (OR) — semantic gate stops chatter with one overlap word.
        if not peak_only:
            for rank, r in enumerate(await _fts_rows(or_q, limit_rows=20)):
                mid = str(r["memory_id"])
                if not _gated(mid):
                    continue
                rows_by_id[mid] = r
                rrf[mid] = rrf.get(mid, 0.0) + 0.7 / (60.0 + rank)

            # Arm 2c: trigram substring recall, same semantic gate.
            tri_terms = self._trigram_terms(eff_q)
            if tri_terms:
                tri_match = " OR ".join(escape_fts_token(t) for t in tri_terms if escape_fts_token(t))
                for rank, r in enumerate(await _fts_rows(tri_match, limit_rows=12, trigram=True)):
                    mid = str(r["memory_id"])
                    if not _gated(mid):
                        continue
                    rows_by_id[mid] = r
                    rrf[mid] = rrf.get(mid, 0.0) + 0.7 / (60.0 + rank)

        candidates = [(float(score), r) for mid, score in rrf.items() if (r := rows_by_id.get(mid)) is not None]
        if peak_only:
            if semantic_available:
                candidates = [
                    (score, r) for score, r in candidates
                    if str(r["memory_id"]) in vector_ids
                    or (
                        str(r["memory_id"]) in and_ids
                        and float(cos_scores.get(str(r["memory_id"]), 0.0)) >= 0.56
                    )
                ]
            else:
                # Offline vector fallback: peak mode accepts exact multi-term AND hits only.
                candidates = [(score, r) for score, r in candidates if str(r["memory_id"]) in and_ids]
        if not candidates:
            return []
        now = int(now_ms or time.time() * 1000)
        focus_set = {str(p) for p in (focus_pids or []) if str(p).strip()}
        cur_stream = str(stream_id or "")
        ranked: list[tuple[float, dict[str, Any]]] = []
        for base, r in candidates:
            if min_rrf_score > 0 and base < float(min_rrf_score):
                continue
            row_stream = str(r.get("stream_id") or "")
            if (
                cross_stream_requires_and
                and not semantic_available
                and chat_type in ("group", "private", "web")
                and cur_stream
                and row_stream
                and row_stream != cur_stream
                and str(r.get("memory_id") or "") not in and_ids
            ):
                # 离线 FTS 降级时，热聊只接受跨流精确 AND 命中；有向量时由余弦门槛负责。
                continue
            try:
                parts = set(json.loads(r.get("participants_json") or "[]"))
            except Exception:
                parts = set()
            same_stream = bool(chat_type in ("group", "private", "web") and cur_stream and row_stream == cur_stream)
            focus_hit = bool(focus_set and (focus_set & parts))
            age_days = max(0.0, (now - int(r.get("event_ts") or now)) / 86_400_000.0)
            recency = 0.5 ** (age_days / 90.0)
            final_s = float(base) * (1.0 + 0.2 * (recency - 0.5))
            if focus_hit:
                final_s *= 1.06
            if same_stream:
                final_s *= 1.04
            ranked.append((round(final_s, 6), r))
        ranked.sort(key=lambda x: x[0], reverse=True)

        out: list[MemoryUnit] = []
        auto_cnt = 0
        auto_cap = max(1, int(limit) // 3)
        topic_cap = max(1, int(topic_cap))
        topic_used: dict[str, int] = {}
        for sc, r in ranked:
            if str(r.get("source_scope") or "") == "autonomy":
                if auto_cnt >= auto_cap:
                    continue
                auto_cnt += 1
            try:
                ents = sorted({str(x) for x in json.loads(r.get("entities_json") or "[]") if str(x).strip()})
            except Exception:
                ents = []
            topic_key = "|".join(ents[:3]) or str(r.get("memory_id") or "")
            if topic_used.get(topic_key, 0) >= topic_cap:
                continue
            topic_used[topic_key] = topic_used.get(topic_key, 0) + 1
            out.append(self._row_to_memory(r, score=sc))
            if len(out) >= max(1, int(limit)):
                break

        if out:
            await self.mark_memories_recalled([m.memory_id for m in out])
        return out

    async def mark_memories_recalled(self, memory_ids: list[str]) -> None:
        ids = [str(m) for m in (memory_ids or []) if str(m).strip()][:20]
        if not ids:
            return
        now = int(time.time() * 1000)
        await self.db.executemany(
            "UPDATE memories SET recall_count = recall_count + 1, last_recalled_at = ? WHERE memory_id = ?",
            [(now, mid) for mid in ids],
        )

    async def bump_cited(self, memory_ids: list[str], *, now_ms: int | None = None) -> int:
        """记录「这条记忆真的被回复用上了」（反馈强化信号）。

        与 recall_count 分开：recall_count 是「给了」，cited_count 是「真用了」。
        后者会放缓衰减，并豁免低强度归档。
        """
        ids = [str(m).strip() for m in (memory_ids or []) if str(m).strip()][:20]
        if not ids:
            return 0
        now = int(now_ms or time.time() * 1000)
        placeholders = ",".join("?" for _ in ids)
        try:
            # 必须走 Database.execute（写锁 + 事务归属）：直接 conn.execute+commit 会在
            # 别的 task 持有 BEGIN IMMEDIATE 时把对方事务提前提交，造成半截写入。
            cur = await self.db.execute(
                f"UPDATE memories SET cited_count = cited_count + 1, last_cited_at = ? "
                f"WHERE memory_id IN ({placeholders}) AND status = 'active'",
                (now, *ids),
            )
            return int(cur.rowcount or 0)
        except Exception as exc:  # noqa: BLE001
            # 不能静默：引用回执率是"记忆有没有被真用上"的唯一信号，失败必须能看见
            logging.getLogger("soulflow").warning("bump_cited 失败（%d 条）：%s", len(ids), exc)
            return 0

    # ------------------------------------------------------------------
    # 线程水位线 / 整编检查点
    # ------------------------------------------------------------------
    async def upsert_thread_watermark(
        self,
        *,
        stream_id: str,
        thread_id: str,
        root_msg_id: str,
        last_msg_id: str,
        last_memory_id: str | None = None,
        first_msg_ts: int = 0,
        last_msg_ts: int = 0,
        pending_count: int = 0,
        pending_msg_ids: list[str] | None = None,
        state: str = "open",
        now_ms: int | None = None,
        conn: Any = None,
    ) -> None:
        st = state if state in ("open", "closed") else "open"
        now = int(now_ms or time.time() * 1000)
        sql = """
            INSERT INTO thread_watermarks (
                stream_id, thread_id, root_msg_id, last_msg_id, last_memory_id,
                first_msg_ts, last_msg_ts, pending_count, pending_msg_ids_json, state, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stream_id, thread_id) DO UPDATE SET
                root_msg_id = excluded.root_msg_id,
                last_msg_id = excluded.last_msg_id,
                last_memory_id = COALESCE(excluded.last_memory_id, thread_watermarks.last_memory_id),
                -- 补拉历史/乱序到达时 last_msg_ts 可能倒退，取 MAX 保住水位
                last_msg_ts = MAX(thread_watermarks.last_msg_ts, excluded.last_msg_ts),
                -- 0 是"被硬上限复位"的标记，必须能覆盖旧值；其余情况取更早的作为跨度起点
                first_msg_ts = CASE
                    WHEN excluded.first_msg_ts = 0 THEN 0
                    WHEN thread_watermarks.first_msg_ts = 0 THEN excluded.first_msg_ts
                    ELSE MIN(thread_watermarks.first_msg_ts, excluded.first_msg_ts)
                END,
                pending_count = excluded.pending_count,
                pending_msg_ids_json = excluded.pending_msg_ids_json,
                state = excluded.state,
                updated_at = excluded.updated_at
        """
        params = (
            str(stream_id), str(thread_id), str(root_msg_id or ""), str(last_msg_id or ""),
            (str(last_memory_id) if last_memory_id else None),
            int(first_msg_ts or 0), int(last_msg_ts or 0), max(0, int(pending_count)),
            json.dumps([str(x) for x in (pending_msg_ids or [])], ensure_ascii=False), st, now,
        )
        if conn is not None:
            await conn.execute(sql, params)
        else:
            await self.db.execute(sql, params)

    async def list_open_watermarks(self, stream_id: str | None = None) -> list[dict[str, Any]]:
        if stream_id:
            return await self.db.fetchall(
                "SELECT * FROM thread_watermarks WHERE state = 'open' AND stream_id = ? "
                "ORDER BY last_msg_ts ASC",
                (stream_id,),
            )
        return await self.db.fetchall(
            "SELECT * FROM thread_watermarks WHERE state = 'open' ORDER BY last_msg_ts ASC"
        )

    async def get_thread_watermark(self, stream_id: str, thread_id: str) -> dict[str, Any] | None:
        return await self.db.fetchone(
            "SELECT * FROM thread_watermarks WHERE stream_id = ? AND thread_id = ?",
            (stream_id, thread_id),
        )

    async def upsert_consolidation_checkpoint(
        self,
        stream_id: str,
        *,
        last_ts: int,
        last_id: str = "",
        conn: Any = None,
    ) -> None:
        now = int(time.time() * 1000)
        sql = """
            INSERT INTO consolidation_checkpoints (stream_id, last_consolidated_ts, last_consolidated_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(stream_id) DO UPDATE SET
                last_consolidated_ts = MAX(consolidation_checkpoints.last_consolidated_ts, excluded.last_consolidated_ts),
                last_consolidated_id = excluded.last_consolidated_id,
                updated_at = excluded.updated_at
        """
        params = (str(stream_id), int(last_ts or 0), str(last_id or ""), now)
        if conn is not None:
            await conn.execute(sql, params)
        else:
            await self.db.execute(sql, params)
