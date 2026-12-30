from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from fastapi import Body, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.adapters.web_chat import WebChatAdapter
from app.config import AppConfig, MCPServerConfig, ModelsConfig, _atomic_write_text, mask_account
from app.memory.vault import VaultSecurityError
from app.schemas import UnifiedMessageEvent
from app.server.auth import TOKEN_COOKIE, ConsoleAuth, install_access_log_redaction, origin_allowed

if TYPE_CHECKING:
    from app.runtime import SoulFlowRuntime

from app.server.deps import RouterContext, _mask_deep, _safe_json_list, _like_escape, _is_masked
from app.server.routes.query_helpers import _recent_thoughts, _qq_chat_tool_rate

class PointerPatchBody(BaseModel):
    fuzzy_label: str | None = None
    visibility_scope: str | None = None
    importance: float | None = None

class MemoryFileSaveBody(BaseModel):
    ref: str
    content: str

class HotEpisodePatchBody(BaseModel):
    summary: str | None = None
    emotion_tag: str | None = None
    importance: float | None = None

class MemoryUnitPatchBody(BaseModel):
    summary: str | None = None
    status: str | None = None
    importance: float | None = None
    visibility: str | None = None

def register_memory_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime
    auth = ctx.auth
    eff_host = ctx.eff_host
    eff_port = ctx.eff_port
    eff_cors = ctx.eff_cors

    @app.get("/api/memory/units")
    async def memory_units(
        q: str = "",
        visibility: str = "",
        category: str = "",
        status: str = "",
        stream: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        """V2 事件池：带筛选与分页。控制台的主视图走这里，overview 只留作兼容。"""
        where = ["legacy = 0"]
        params: list[Any] = []
        if q.strip():
            where.append("(summary LIKE ? OR keywords_aliases LIKE ? OR entities_json LIKE ?)")
            like = f"%{q.strip()}%"
            params.extend([like, like, like])
        if visibility == "private_confidential":
            where.append("(visibility LIKE 'private:%' OR visibility = 'owner_only')")
        elif visibility == "public_shared":
            where.append("(visibility = 'global' OR visibility LIKE 'stream:%')")
        elif visibility:
            where.append("visibility = ?")
            params.append(visibility)
        if category:
            where.append("category = ?")
            params.append(category)
        if status:
            where.append("status = ?")
            params.append(status)
        if stream:
            where.append("stream_id = ?")
            params.append(stream)
        clause = " AND ".join(where)
        total_row = await runtime.db.fetchone(
            f"SELECT COUNT(*) AS c FROM memories WHERE {clause}", tuple(params)
        )
        rows = await runtime.db.fetchall(
            "SELECT memory_id, summary, category, source_scope, visibility, stream_id, thread_id, "
            "parent_memory_id, status, superseded_by, importance, strength, recall_count, "
            "cited_count, last_cited_at, event_ts, source_msg_ids_json, raw_ref, "
            "entities_json, keywords_aliases, addressee_ids_json FROM memories "
            f"WHERE {clause} "
            "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'superseded' THEN 1 ELSE 2 END, "
            "event_ts DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(200, int(limit))), max(0, int(offset))),
        )
        items = [
            {
                "memory_id": r["memory_id"],
                "summary": r["summary"],
                "category": r["category"],
                "source_scope": r["source_scope"],
                "visibility": r["visibility"],
                "stream_id": r["stream_id"],
                "thread_id": r["thread_id"],
                "parent_memory_id": r.get("parent_memory_id"),
                "status": r["status"],
                "superseded_by": r.get("superseded_by"),
                "importance": r["importance"],
                "strength": r["strength"],
                "recall_count": int(r["recall_count"] or 0),
                "cited_count": int(r["cited_count"] or 0),
                "last_cited_at": int(r["last_cited_at"] or 0),
                "event_ts": r["event_ts"],
                "source_msg_ids": _safe_json_list(r.get("source_msg_ids_json")),
                "raw_ref": str(r.get("raw_ref") or ""),
                "entities": _safe_json_list(r.get("entities_json")),
                "addressees": _safe_json_list(r.get("addressee_ids_json")),
                "keywords_aliases": r.get("keywords_aliases") or "",
            }
            for r in rows
        ]
        streams = await runtime.db.fetchall(
            "SELECT stream_id, COUNT(*) AS c FROM memories WHERE legacy = 0 AND status = 'active' "
            "GROUP BY stream_id ORDER BY c DESC"
        )
        return {
            "total": int((total_row or {}).get("c") or 0),
            "limit": max(1, min(200, int(limit))),
            "offset": max(0, int(offset)),
            "items": items,
            "streams": [{"stream_id": s["stream_id"], "count": int(s["c"])} for s in streams],
        }

    @app.get("/api/memory/threads")
    async def memory_threads(state: str = "", q: str = "", limit: int = 60) -> dict[str, Any]:
        """V2 线程水位线：哪些话题还开着、各自还压着多少条没整编。

        筛选下推到 SQL：线程总数几百条，默认只取最近几十条，
        在客户端过滤会搜不到更早的线程，所以这里按状态 + 关键词过滤并回传 total。
        """
        where: list[str] = []
        params: list[Any] = []
        if state:
            where.append("w.state = ?")
            params.append(state)
        keyword = q.strip()
        if keyword:
            like = _like_escape(keyword)
            where.append(
                "(w.thread_id LIKE ? ESCAPE '\\' OR w.stream_id LIKE ? ESCAPE '\\' "
                "OR IFNULL(w.last_memory_id, '') LIKE ? ESCAPE '\\' "
                "OR IFNULL(m.summary, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like])
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        count_row = await runtime.db.fetchone(
            "SELECT COUNT(*) AS c FROM thread_watermarks w "
            "LEFT JOIN memories m ON m.memory_id = w.last_memory_id " + clause,
            tuple(params),
        )
        rows = await runtime.db.fetchall(
            "SELECT w.stream_id, w.thread_id, w.state, w.pending_count, w.pending_msg_ids_json, "
            "w.last_msg_ts, w.last_msg_id, w.last_memory_id, w.first_msg_ts, w.root_msg_id, "
            "m.summary AS last_summary, m.status AS last_status FROM thread_watermarks w "
            "LEFT JOIN memories m ON m.memory_id = w.last_memory_id "
            f"{clause} ORDER BY w.last_msg_ts DESC LIMIT ?",
            (*params, max(1, min(300, int(limit)))),
        )
        grouped = await runtime.db.fetchall(
            "SELECT state, COUNT(*) AS c, SUM(pending_count) AS p FROM thread_watermarks GROUP BY state"
        )
        return {
            "counts": {
                str(g["state"]): {"threads": int(g["c"] or 0), "pending": int(g["p"] or 0)}
                for g in grouped
            },
            "total": int((count_row or {}).get("c") or 0),
            "items": [
                {
                    "stream_id": r["stream_id"],
                    "thread_id": r["thread_id"],
                    "state": r["state"],
                    "pending_count": int(r["pending_count"] or 0),
                    "pending_msg_ids": _safe_json_list(r.get("pending_msg_ids_json")),
                    "last_msg_ts": int(r["last_msg_ts"] or 0),
                    "last_msg_id": r["last_msg_id"],
                    "last_memory_id": r["last_memory_id"] or "",
                    "last_summary": r.get("last_summary") or "",
                    "last_status": r.get("last_status") or "",
                    "root_msg_id": r["root_msg_id"],
                    "first_msg_ts": int(r["first_msg_ts"] or 0),
                }
                for r in rows
            ],
        }

    @app.get("/api/memory/overview")
    async def memory_overview(q: str = "", scope: str = "") -> dict[str, Any]:
        hot = await runtime.indexer.list_hot_episodes(limit=40)
        if q.strip():
            pointers = await runtime.indexer.search_pointers(q.strip(), limit=40)
            if scope:
                pointers = [p for p in pointers if p.visibility_scope == scope]
        else:
            pointers = await runtime.indexer.list_pointers(limit=60, scope=scope or None)
        files = runtime.vault.list_files()
        row_cnt = await runtime.db.fetchone("SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated = 0")
        unconsolidated_raw = int((row_cnt or {}).get("c") or 0)
        engine = str(getattr(runtime.config.app.memory, "engine", "v2") or "v2").lower()
        memories: list[dict[str, Any]] = []
        if engine == "v2":
            where = ["legacy = 0"]
            params: list[Any] = []
            if q.strip():
                where.append("(summary LIKE ? OR keywords_aliases LIKE ? OR entities_json LIKE ?)")
                like = f"%{q.strip()}%"
                params.extend([like, like, like])
            if scope:
                # 控制台沿用的是 V1 的 public_shared / private_confidential，这里映射到 V2 可见域
                if scope == "private_confidential":
                    where.append("(visibility LIKE 'private:%' OR visibility = 'owner_only')")
                elif scope == "public_shared":
                    where.append("(visibility = 'global' OR visibility LIKE 'stream:%')")
                else:
                    where.append("visibility = ?")
                    params.append(scope)
            rows = await runtime.db.fetchall(
                "SELECT * FROM memories WHERE " + " AND ".join(where)
                + " ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, event_ts DESC LIMIT 120",
                tuple(params),
            )
            memories = [
                {
                    "memory_id": r["memory_id"],
                    "summary": r["summary"],
                    "category": r["category"],
                    "source_scope": r["source_scope"],
                    "visibility": r["visibility"],
                    "stream_id": r["stream_id"],
                    "thread_id": r["thread_id"],
                    "parent_memory_id": r.get("parent_memory_id"),
                    "status": r["status"],
                    "superseded_by": r.get("superseded_by"),
                    "importance": r["importance"],
                    "event_ts": r["event_ts"],
                    "source_msg_ids": _safe_json_list(r.get("source_msg_ids_json")),
                    "raw_ref": str(r.get("raw_ref") or ""),
                    "entities": _safe_json_list(r.get("entities_json")),
                    "keywords_aliases": r.get("keywords_aliases") or "",
                }
                for r in rows
            ]
        wm_rows = await runtime.db.fetchall(
            "SELECT state, COUNT(*) AS c, SUM(pending_count) AS p FROM thread_watermarks GROUP BY state"
        )
        watermarks = {
            str(r["state"]): {"threads": int(r["c"] or 0), "pending": int(r["p"] or 0)} for r in wm_rows
        }
        return {
            "hot_episodes": [h.model_dump() for h in hot],
            "fuzzy_pointers": [p.model_dump() for p in pointers],
            "vault_files": files,
            "unconsolidated_raw": unconsolidated_raw,
            "engine": engine,
            "memories": memories,
            "thread_watermarks": watermarks,
            "stats": await _memory_stats(engine),
        }

    async def _memory_stats(engine: str) -> dict[str, Any]:
        """控制台顶部的 V2 计数：事件池按状态、槽位事实按状态、人物与线程。"""
        stats: dict[str, Any] = {"engine": engine}
        if engine != "v2":
            return stats
        try:
            mem_rows = await runtime.db.fetchall(
                "SELECT status, COUNT(*) AS c FROM memories WHERE legacy = 0 GROUP BY status"
            )
            stats["memories"] = {str(r["status"]): int(r["c"] or 0) for r in mem_rows}
            fact_rows = await runtime.db.fetchall(
                "SELECT status, COUNT(*) AS c FROM person_facts WHERE legacy = 0 GROUP BY status"
            )
            stats["facts"] = {str(r["status"]): int(r["c"] or 0) for r in fact_rows}
            cat_rows = await runtime.db.fetchall(
                "SELECT category, COUNT(*) AS c FROM memories WHERE legacy = 0 AND status = 'active' "
                "GROUP BY category ORDER BY c DESC"
            )
            stats["categories"] = {str(r["category"]): int(r["c"] or 0) for r in cat_rows}
            vis_rows = await runtime.db.fetchall(
                "SELECT visibility, COUNT(*) AS c FROM memories WHERE legacy = 0 AND status = 'active' "
                "GROUP BY visibility ORDER BY c DESC"
            )
            stats["visibilities"] = {str(r["visibility"]): int(r["c"] or 0) for r in vis_rows}
            persons_row = await runtime.db.fetchone(
                "SELECT COUNT(*) AS c FROM persons WHERE legacy = 0"
            )
            stats["persons"] = int((persons_row or {}).get("c") or 0)
            ident_row = await runtime.db.fetchone("SELECT COUNT(*) AS c FROM person_identities")
            stats["identities"] = int((ident_row or {}).get("c") or 0)
        except Exception as exc:  # 控制台不该因为统计失败整页崩掉
            stats["error"] = f"{type(exc).__name__}: {exc}"[:120]
        return stats

    @app.get("/api/memory/vector_status")
    async def memory_vector_status() -> dict[str, Any]:
        """Read-only vector index status for the console; never starts a model download."""
        mem_cfg = runtime.config.app.memory
        vi = getattr(runtime, "vector_index", None)
        try:
            if vi is not None and getattr(vi, "provider", None) is not None:
                await vi.refresh()
            snap = vi.status_snapshot() if vi is not None else {}
        except Exception as exc:
            snap = {"error": f"{type(exc).__name__}: {exc}"[:160]}
        return {
            "ok": True,
            **snap,
            "configured_provider": str(getattr(mem_cfg, "embedding_provider", "off") or "off"),
            "unified_memory_pool": bool(getattr(mem_cfg, "unified_memory_pool", True)),
            "strict_group_privacy": bool(getattr(mem_cfg, "strict_group_privacy", False)),
        }

    @app.patch("/api/memory/units/{memory_id}")
    async def patch_memory_unit(memory_id: str, body: MemoryUnitPatchBody) -> dict[str, Any]:
        unit = await runtime.indexer.get_memory(memory_id)
        if unit is None:
            raise HTTPException(status_code=404, detail="记忆事件不存在")
        status = (body.status or unit.status).strip()
        ok = await runtime.indexer.update_memory_status(
            memory_id,
            status,
            summary=body.summary,
        )
        if body.importance is not None:
            await runtime.db.execute(
                "UPDATE memories SET importance = ?, updated_at = ? WHERE memory_id = ?",
                (max(0.0, min(1.0, float(body.importance))), int(time.time() * 1000), memory_id),
            )
        if ok and getattr(runtime, "heartflow", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_if_contains_memory(
                [memory_id], reason="api_patch_memory_unit"
            )
        return {"ok": ok}

    @app.delete("/api/memory/units/{memory_id}")
    async def delete_memory_unit(memory_id: str) -> dict[str, Any]:
        ok = await runtime.indexer.update_memory_status(memory_id, "archived")
        if not ok:
            raise HTTPException(status_code=404, detail="记忆事件不存在")
        if getattr(runtime, "heartflow", None) is not None:
            runtime.heartflow.hot_sessions.invalidate_if_contains_memory(
                [memory_id], reason="api_delete_memory_unit"
            )
        return {"ok": True, "memory_id": memory_id, "status": "archived"}

    @app.get("/api/memory/compaction")
    async def get_memory_compaction() -> dict[str, Any]:
        return {"ok": True, **(await runtime.compaction.overview_status())}

    @app.post("/api/memory/compaction/run")
    async def run_memory_compaction(payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = payload or {}
        sid = str(body.get("stream_id") or "").strip()
        force = bool(body.get("force", True))
        if sid:
            res = await runtime.compaction.compact_stream_if_needed(sid, force=force)
            return {"ok": True, "result": res}
        results = await runtime.compaction.run_watermark_pass()
        return {"ok": True, "results": results}

    @app.get("/api/memory/file")
    async def read_memory_file(ref: str) -> dict[str, Any]:
        try:
            content = runtime.vault.read_raw_text(ref)
            return {"ok": True, "ref": ref, "content": content}
        except VaultSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="文件不存在")

    @app.put("/api/memory/file")
    async def write_memory_file(body: MemoryFileSaveBody) -> dict[str, Any]:
        try:
            runtime.vault.write_raw_text(body.ref, body.content)
            return {"ok": True, "ref": body.ref}
        except VaultSecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.patch("/api/memory/pointers/{pointer_id}")
    async def patch_pointer(pointer_id: str, body: PointerPatchBody) -> dict[str, Any]:
        ok = await runtime.indexer.update_pointer(
            pointer_id,
            fuzzy_label=body.fuzzy_label,
            visibility_scope=body.visibility_scope,  # type: ignore[arg-type]
            importance=body.importance,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="记忆指针不存在")
        return {"ok": True}

    # V1 存档层只读：hot_episodes / memory_pointers 在 V2 下已是 legacy 归档，
    # 不给 HTTP 删除口（误删会破坏回滚审计），需要清理走离线脚本 + 备份。
    @app.patch("/api/memory/hot_episodes/{episode_id}")
    async def patch_hot_episode(episode_id: str, body: HotEpisodePatchBody) -> dict[str, Any]:
        ok = await runtime.indexer.update_hot_episode(
            episode_id,
            summary=body.summary,
            emotion_tag=body.emotion_tag,
            importance=body.importance,
        )
        if not ok:
            raise HTTPException(status_code=404, detail="热记忆不存在")
        return {"ok": True}

    @app.delete("/api/memory/compaction/diaries/{diary_id}")
    async def delete_compaction_diary(diary_id: str) -> dict[str, Any]:
        ok = await runtime.compaction.delete_diary(diary_id)
        if not ok:
            raise HTTPException(status_code=404, detail="压缩日记不存在")
        return {"ok": True}
