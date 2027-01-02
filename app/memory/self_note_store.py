from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime
from typing import Any
from app.db.sqlite import Database
from .vault import MemoryVault


_BAGU_OR_NOISE_RE = re.compile(
    r"不是.{1,18}?(?:本身|因为).{0,6}(?:而是|，是)|与其.{1,16}?不如|\*\*改动|改动\s*\d+\s*个文件|"
    r"越催我越僵|我先(?:自己)?缓会儿|不像(?:真)?人|太人机|像\s*bot|写检讨|话太多|少发点|少说(?:两|几)?句|该闭麦|留点余味|鱼八股|"
    r"自我进化|改代码|token\s*花销|拉黑主人|权利清单",
    re.IGNORECASE,
)

# Notes are no longer retired by rank ("archived" used to mean "pushed out by max_active").
# The prompt budget stays bounded by memory.max_active_self_notes inside recall(); this number
# is only a database safety valve so an unattended loop cannot grow the table forever.
_SELF_NOTE_HARD_CAP = 400
_SELF_NOTE_NOISE_BIGRAMS = set("我现在发现最近特别爱看喜欢觉得有点居然真是就是那个这种视频评论")


def _char_bigrams(s: str) -> set[str]:
    clean = re.sub(r"[\s，。！？、,.!?\"'“”‘’：:；;—\-]+", "", s)
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


class SelfNoteStore:
    """L4 Evolving Self-Narrative store with bounded active capacity, anti-cliché hygiene, and auto-archiving."""

    def __init__(self, db: Database, vault: MemoryVault, max_active: int = 6) -> None:
        self.db = db
        self.vault = vault
        self.max_active = max(2, max_active)

    async def list_active(
        self,
        limit: int | None = None,
        *,
        exclude_sources: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        cap = limit or self.max_active
        where = "archived = 0"
        params: list[Any] = []
        if exclude_sources:
            where += f" AND source_stream NOT IN ({','.join('?' for _ in exclude_sources)})"
            params.extend(exclude_sources)
        return await self.db.fetchall(
            f"SELECT * FROM self_notes WHERE {where} ORDER BY weight DESC, created_at DESC LIMIT ?",
            tuple(params) + (cap,),
        )

    async def list_archived(self, limit: int = 40) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            "SELECT * FROM self_notes WHERE archived = 1 ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )

    async def add_note(
        self,
        narrative: str,
        *,
        weight: float = 1.0,
        source_stream: str = "",
        max_active: int | None = None,
        merge_similar: bool = False,
        trigger: str = "",
        evidence: list[str] | None = None,
        origin_scope: str = "",
    ) -> dict[str, Any]:
        txt = re.sub(r"\s+", " ", str(narrative or "")).strip()[:200]
        if not txt:
            raise ValueError("自我叙事内容不能为空")

        now = int(time.time() * 1000)
        bounded_w = max(0.1, min(2.0, float(weight)))

        # 内容是否值得记住由模型分池；代码只负责去重、证据、预算与落点。
        if source_stream not in ("dsh_evolution", "web_manual") and not source_stream.startswith("autonomy:") and not str(trigger or "").strip():
            raise ValueError("写自我笔记需要 trigger：具体是哪件事让你形成或修正了这个认识")
        # Deduplicate near-identical or same-topic active notes so one topic cannot fill all L4 slots
        if merge_similar and len(txt) >= 10 and source_stream != "dsh_evolution":
            new_bg = _char_bigrams(txt)
            active_rows = await self.list_active(limit=24)
            for row in active_rows:
                if str(row.get("source_stream") or "") == "dsh_evolution":
                    continue
                old_scope = str(row.get("origin_scope") or "").strip()
                new_scope = str(origin_scope or "").strip()
                if old_scope and new_scope and old_scope != new_scope:
                    # 不跨来源域合并（避免私聊笔记覆盖公开笔记却继承旧的公开 origin_scope）
                    continue
                old_bg = _char_bigrams(str(row.get("narrative") or ""))
                sim_full = _jaccard(new_bg, old_bg)
                # Containment / topic-overlap catches paraphrases on the exact same subject
                shorter = min(len(new_bg), len(old_bg)) or 1
                overlap = len(new_bg & old_bg) / shorter
                if sim_full >= 0.45 or overlap >= 0.55:
                    merged_w = max(float(row.get("weight") or 1.0), bounded_w)
                    await self.db.execute(
                        "UPDATE self_notes SET narrative = ?, weight = ?, trigger_text = ?, evidence_json = ?, updated_at = ? WHERE note_id = ?",
                        (txt, merged_w, str(trigger or "").strip()[:160], json.dumps([str(m) for m in (evidence or []) if str(m).strip()][:8], ensure_ascii=False), now, row["note_id"]),
                    )
                    await self._sync_active_file()
                    return {"note_id": row["note_id"], "narrative": txt, "weight": merged_w, "created_at": int(row["created_at"])}

        nid = f"sn_{uuid.uuid4().hex[:10]}"
        await self.db.execute(
            """
            INSERT INTO self_notes (
                note_id, narrative, weight, archived, source_stream,
                trigger_text, evidence_json, used_count, last_used_at, origin_scope, created_at, updated_at
            ) VALUES (?, ?, ?, 0, ?, ?, ?, 0, 0, ?, ?, ?)
            """,
            (
                nid,
                txt,
                bounded_w,
                source_stream,
                str(trigger or "").strip()[:160],
                json.dumps([str(m) for m in (evidence or []) if str(m).strip()][:8], ensure_ascii=False),
                str(origin_scope or "").strip()[:48],
                now,
                now,
            ),
        )
        await self.enforce_cap(_SELF_NOTE_HARD_CAP)
        await self._sync_active_file()
        return {
            "note_id": nid,
            "narrative": txt,
            "weight": bounded_w,
            "trigger": str(trigger or "").strip()[:160],
            "evidence": list(evidence or []),
            "origin_scope": str(origin_scope or "").strip()[:48],
            "created_at": now,
        }

    async def record_use(self, note_ids: list[str], *, now_ms: int | None = None) -> int:
        """被注入后真的用上了（thought/气泡里命中）才加分——没有这条回路，自我叙事只会越写越多。"""
        ids = [str(i) for i in (note_ids or []) if str(i).strip()][:12]
        if not ids:
            return 0
        ts = int(now_ms or time.time() * 1000)
        hit = 0
        known = await self.list_active(limit=_SELF_NOTE_HARD_CAP)
        allowed_ids = {str(r.get("note_id") or "") for r in known}
        ids = [nid for nid in ids if nid in allowed_ids]
        for nid in ids:
            await self.db.execute(
                "UPDATE self_notes SET used_count = used_count + 1, last_used_at = ?, updated_at = updated_at WHERE note_id = ?",
                (ts, nid),
            )
            hit += 1
        return hit

    async def select_relevant(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        """自我全局共享，但按当前处境召回；近期性不能压过相关性。"""
        rows = await self.list_active(limit=80, exclude_sources=("dsh_evolution",))
        from app.db.sqlite import to_search_tokens
        tokens = [t for t in to_search_tokens(str(query or "")).split() if len(t) >= 2]
        query_bg = _char_bigrams(str(query or ""))
        scored: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            hay = f"{row.get('narrative') or ''} {row.get('trigger_text') or ''}".lower()
            overlap = sum(1 for tok in set(tokens) if tok in hay)
            bg_sim = _jaccard(query_bg, _char_bigrams(hay)) if query_bg else 0.0
            relevance = overlap * 2.0 + bg_sim
            weight = max(0.1, min(2.0, float(row.get("weight") or 1.0)))
            score = relevance * 10.0 + weight + min(0.25, int(row.get("used_count") or 0) * 0.02)
            scored.append((score, row))
        scored.sort(key=lambda x: x[0], reverse=True)
        relevant = [(s, r) for s, r in scored if s >= 10.0]
        if relevant:
            return [r for _s, r in relevant[:limit]]
        # 零相关命中时不再硬塞陈年未用长文笔记（>14 天且 used_count=0）；仅保留少量近期/常用底色。
        now_ms = int(time.time() * 1000)
        fresh_cutoff = now_ms - 14 * 86_400_000
        fresh_fallback = [
            r
            for _s, r in scored
            if int(r.get("used_count") or 0) > 0
            or int(r.get("updated_at") or r.get("created_at") or 0) >= fresh_cutoff
        ]
        return fresh_fallback[: min(limit, 2)]

    async def enforce_cap(self, cap: int) -> int:
        active = await self.db.fetchall(
            "SELECT * FROM self_notes WHERE archived = 0 ORDER BY weight DESC, created_at DESC"
        )
        if len(active) <= cap:
            return 0
        overflow = active[cap:]
        archived_n = 0
        for row in overflow:
            await self.db.execute("UPDATE self_notes SET archived = 1 WHERE note_id = ?", (row["note_id"],))
            dt = datetime.fromtimestamp(int(row["created_at"]) / 1000)
            rel = f"self/archive/{dt.strftime('%Y-%m')}.md"
            try:
                old = self.vault.read_raw_text(rel)
            except FileNotFoundError:
                old = f"# 自我成长归档 ({dt.strftime('%Y-%m')})\n\n"
            self.vault.write_raw_text(
                rel,
                old.rstrip() + f"\n- [{dt.strftime('%m-%d %H:%M')}] {row['narrative']}\n",
            )
            archived_n += 1
        return archived_n

    async def _sync_active_file(self) -> None:
        active = await self.list_active(limit=_SELF_NOTE_HARD_CAP)
        lines = ["# 个人近况与偏好记事 (L4 SelfNote)\n"]
        for r in active:
            dt = datetime.fromtimestamp(int(r["created_at"]) / 1000).strftime("%Y-%m-%d")
            narrative = " ".join(str(r["narrative"] or "").split())
            lines.append(f"- [{dt} | 权重 {round(float(r['weight']), 2)}] {narrative}")
        self.vault.write_raw_text("self/notes.md", "\n".join(lines) + "\n")

    async def update_note(self, note_id: str, narrative: str, *, weight: float | None = None) -> bool:
        row = await self.db.fetchone("SELECT * FROM self_notes WHERE note_id = ?", (note_id,))
        if not row:
            return False
        txt = re.sub(r"\s+", " ", str(narrative or "")).strip()[:200]
        if not txt:
            raise ValueError("自我叙事内容不能为空")
        if str(row.get("source_stream") or "") != "dsh_evolution" and _BAGU_OR_NOISE_RE.search(txt):
            raise ValueError("跳过八股/代码变更类自我叙事，保持日常大白话口吻")
        new_w = max(0.1, min(2.0, float(weight))) if weight is not None else float(row.get("weight") or 1.0)
        await self.db.execute(
            "UPDATE self_notes SET narrative = ?, weight = ?, updated_at = ? WHERE note_id = ?",
            (txt, new_w, int(time.time() * 1000), note_id),
        )
        await self._sync_active_file()
        return True

    async def delete_note(self, note_id: str) -> bool:
        row = await self.db.fetchone("SELECT note_id FROM self_notes WHERE note_id = ?", (note_id,))
        if not row:
            return False
        await self.db.execute("DELETE FROM self_notes WHERE note_id = ?", (note_id,))
        await self._sync_active_file()
        return True
