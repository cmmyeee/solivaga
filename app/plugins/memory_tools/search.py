from __future__ import annotations

import json
import posixpath
import re
import time
import uuid
from datetime import datetime
from typing import Any
from app.config import ConfigManager
from app.db.sqlite import to_search_tokens
from app.memory.indexer import MAX_MEMORY_SUMMARY_CHARS, MemoryIndexer, clip_memory_summary
from app.brain.self_model import sanitize_private_self_text
from app.memory.vault import MemoryVault, VaultSecurityError
from app.schemas import VisibilityScope
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from .common import _RAW_TRACE_CUE_RE, build_env

def build_search_handlers(env):
    config = env.config
    vault = env.vault
    indexer = env.indexer
    self_notes = env.self_notes
    artifacts = env.artifacts
    persons = env.persons
    persona_store = env.persona_store
    self_timeline = env.self_timeline
    self_model = env.self_model
    proposal_store = env.proposal_store
    compaction = env.compaction
    get_onebot = env.get_onebot
    firewall = env.firewall
    router = env.router
    intentions = env.intentions
    on_memory_mutated = env.on_memory_mutated
    _notify_memory_mutated = env._notify_memory_mutated
    _v2_memory_enabled = env._v2_memory_enabled
    _private_self_policy = env._private_self_policy
    _known_person_names = env._known_person_names
    _bot_self_name = env._bot_self_name
    _private_self_write_check = env._private_self_write_check
    _write_knowledge_memory = env._write_knowledge_memory
    _memory_visible_here = env._memory_visible_here
    _legacy_visible_here = env._legacy_visible_here
    _try_write_knowledge_memory = env._try_write_knowledge_memory

    async def handle_memory_search(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        person_id = str(args.get("person_id") or "").strip()
        if person_id:
            # 统一人物解析：person_id / 当前窗口昵称 / 昵称#a1 / 历史别名
            try:
                from app.brain.person_ref import resolve_person_ref_async

                _hit = await resolve_person_ref_async(person_id, ctx, persons)
                if _hit:
                    person_id = _hit
            except Exception:
                pass
        limit = max(1, min(10, int(args.get("limit") or 6)))
        # 严格隐私模式 = 配置开关（不是"且 chat_type==group"）：私聊能否回忆公开群也由它决定
        strict_group = bool(config.app.memory.strict_group_privacy)
        unified = bool(getattr(config.app.memory, "unified_memory_pool", True))
        # V1 层的隐私闸门含义不同："群里不许露私聊"，私聊自己看自己不受影响
        hide_private_in_group = strict_group and ctx.chat_type == "group"

        v2_memories: list[dict[str, Any]] = []
        v2_raw_quotes: list[dict[str, Any]] = []
        if str(getattr(config.app.memory, "engine", "v2") or "v2").strip().lower() == "v2" and hasattr(indexer, "search_memories"):
            # V2：主检索走统一事件池，返回可读摘要 + 溯源消息号；下面同时保留旧档案索引供 memory_open 取原文
            focus_pids = [person_id] if person_id else None
            try:
                units = await indexer.search_memories(
                    query,
                    chat_type=ctx.chat_type,
                    stream_id=ctx.stream_id,
                    # 可见域绑定"我在跟谁说话"，而不是"我在搜谁"：
                    # 用搜索目标当 peer_pid 会让非主人私聊读到被搜者的 private:* 事实。
                    peer_pid=str(ctx.person_id or ""),
                    is_owner=bool(ctx.is_owner),
                    strict_group=strict_group,
                    unified=unified,
                    focus_pids=focus_pids,
                    limit=limit,
                    # Explicit tool search may widen recall beyond passive chat.
                    cos_floor=0.46,
                )
            except Exception as exc:
                return {"ok": False, "error": f"记忆检索失败: {type(exc).__name__}: {exc}"}
            mem_out = [
                {
                    "memory_id": m.memory_id,
                    "summary": m.summary,
                    "category": m.category,
                    "source_scope": m.source_scope,
                    "visibility": m.visibility,
                    "stream_id": m.stream_id,
                    "thread_id": m.thread_id,
                    "event_ts": m.event_ts,
                    "source_msg_ids": m.source_msg_ids[:8],
                    "entities": m.entities[:8],
                    "score": m.score,
                }
                for m in units
            ]
            raw_quotes: list[dict[str, Any]] = []
            if _RAW_TRACE_CUE_RE.search(query) and units:
                pick = next((m for m in units if m.source_msg_ids), units[0])
                ids = list(pick.source_msg_ids)[:12]
                if ids:
                    ph = ",".join("?" for _ in ids)
                    raw_quotes = await indexer.db.fetchall(
                        f"SELECT msg_id, sender_name, content_text, created_at FROM raw_messages "
                        f"WHERE msg_id IN ({ph}) ORDER BY created_at ASC",
                        tuple(ids),
                    )
            v2_memories = mem_out
            v2_raw_quotes = raw_quotes
            for m in units[:6]:
                mid = str(getattr(m, "memory_id", "") or "").strip()
                if mid and mid not in ctx.searched_memory_ids:
                    ctx.searched_memory_ids.append(mid)

        hot_matches: list[dict[str, Any]] = []
        items: list[dict[str, Any]] = []
        fell_back_to_person = False

        # A 方案：自我层合并后，也要能被检索到——否则"我当时的想法"永远搜不出来。
        # 严格隔离：仅主人私聊/Web 控制台/自主复盘允许检索 self_notes，防止群聊或陌生私聊泄露内部独白。
        self_hits: list[dict[str, Any]] = []
        is_pub_square = ctx.chat_type == "public_thread"
        allow_self_notes = bool(
            (not is_pub_square and unified and not strict_group)
            or ctx.platform == "web"
            or (ctx.chat_type == "private" and bool(ctx.is_owner))
            or str(ctx.stream_id or "").startswith("autonomy:")
        )
        if allow_self_notes and self_notes is not None and query.strip():
            try:
                _escaped_q = (
                    query.strip()
                    .replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                _pat = f"%{_escaped_q}%"
                _rows = await self_notes.db.fetchall(
                    "SELECT note_id, narrative, trigger_text, used_count FROM self_notes "
                    "WHERE archived = 0 AND (narrative LIKE ? ESCAPE '\\' OR trigger_text LIKE ? ESCAPE '\\') "
                    "ORDER BY weight DESC, last_used_at DESC LIMIT 5",
                    (_pat, _pat),
                )
                self_hits = [
                    {
                        "note_id": str(r["note_id"]),
                        "narrative": str(r["narrative"]),
                        "trigger": str(r.get("trigger_text") or ""),
                        "used_count": int(r.get("used_count") or 0),
                    }
                    for r in _rows
                ]
            except Exception:
                self_hits = []

        hint = (
            "V1 热记忆/老指针已退场；优先使用 memories 与 chat_history_read。"
            "发现记错了可调 memory_correct 或 memory_forget 更正/清理。"
        )
        if fell_back_to_person:
            hint = (
                "关键词没直接命中该人，以下已按 person_id 顶出此人最近的长期线索，可用 memory_open(ref) 看原文细节；"
                "换方向可再用更贴近的关键词检索。" + hint
            )

        payload: dict[str, Any] = {
            "ok": True,
            "count": len(items) + len(hot_matches),
            "hot_episodes": hot_matches,
            "pointers": items,
            "self_memories": self_hits,
            "hint": hint,
        }
        if v2_memories or v2_raw_quotes:
            payload["engine"] = "v2"
            payload["memories"] = v2_memories
            payload["raw_quotes"] = v2_raw_quotes
            payload["count"] = len(v2_memories) + len(items) + len(hot_matches)
            payload["hint"] = (
                "memories 是整理好的完整事件（memory_id=mem_xxx，source_msg_ids 是它的原话消息号），优先按它回答；"
                "要核对逐字原话用 chat_history_read 查消息号或时间段，别拿摘要当原话；"
                "旧 V1 指针/热记忆仅作历史归档，不再参与检索。"
                "发现记错了可调 memory_correct 或 memory_forget 更正/清理（target_type=memory）。"
            )
        return payload

    async def handle_memory_open(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        ref = str(args.get("ref") or "").strip()
        max_chars = max(200, min(4000, int(args.get("max_chars") or 1600)))
        offset = max(0, int(args.get("offset") or 0))
        if not ref:
            return {"ok": False, "error": "缺少 ref 文件相对路径"}
        # 先规范化再判前缀：Windows NTFS 大小写不敏感，统一 lower() 防 `OWNER_ARTIFACTS/` 或 `./owner_artifacts/` 绕过。
        ref_norm = posixpath.normpath(ref.replace("\\", "/").strip()).lstrip("/")
        ref_low = ref_norm.lower()
        is_owner_or_web = bool(ctx.is_owner or ctx.platform == "web")
        if (ref_low == "owner_artifacts" or ref_low.startswith("owner_artifacts/")) and (
            ctx.chat_type == "group" or not is_owner_or_web
        ):
            return {"ok": False, "error": "安全隔离：主人专属产物仅允许在主人私聊或网页端打开。"}
        if (ref_low == "self" or ref_low.startswith("self/") or ref_low == "persons" or ref_low.startswith("persons/")) and (
            ctx.chat_type == "group" or not is_owner_or_web
        ):
            return {"ok": False, "error": "安全隔离：自我档案与人物原档仅允许在主人私聊或网页端打开。"}
        try:
            meta, full_body = vault.read_markdown(ref_norm, max_chars=0, offset=0)
        except VaultSecurityError as exc:
            return {"ok": False, "error": str(exc)}
        except FileNotFoundError:
            return {"ok": False, "error": f"记忆档案不存在: {ref}"}

        raw_scope = str(meta.get("visibility_scope") or "").strip()
        src_stream = str(meta.get("source_stream") or meta.get("stream_id") or "").strip()
        if ref_low.startswith("diaries/"):
            # 日记文件通常只写 stream_id 而未写 visibility_scope：按流严格隔离，缺 stream_id 则 fail-closed
            if not is_owner_or_web:
                if ctx.chat_type == "group" and (not src_stream or src_stream != ctx.stream_id):
                    return {"ok": False, "error": "隐私保护：该日记不属于当前群聊，无权调阅。"}
                if ctx.chat_type != "group" and (not src_stream or src_stream != ctx.stream_id):
                    return {"ok": False, "error": "隐私保护：该日记属于其他窗口，当前窗口无权调阅。"}
        if not raw_scope:
            # Fail-closed：缺少 visibility_scope 的档案默认视为仅当前流或主人可见
            if not is_owner_or_web and (not src_stream or src_stream != ctx.stream_id):
                return {"ok": False, "error": "隐私保护：该档案未标注可见域，当前窗口无权调阅。"}
            scope = "private_confidential" if ctx.chat_type != "group" else "stream_local"
        else:
            scope = raw_scope
        if scope in ("private_confidential", "owner_secret"):
            if ctx.chat_type == "group":
                return {
                    "ok": False,
                    "error": "隐私保护：私域档案只能在主人私聊或网页端打开，请回私聊。",
                }
            if not is_owner_or_web:
                if src_stream != ctx.stream_id or scope == "owner_secret":
                    return {
                        "ok": False,
                        "error": "隐私保护：该档案属于其它私聊窗口或主人专属，当前窗口无权调阅。",
                    }

        total_chars = len(full_body)
        chunk = full_body[offset : offset + max_chars]
        has_more = (offset + len(chunk)) < total_chars
        if has_more:
            chunk += "\n...(档案内容已截断，可传 next_offset 继续往下读)"

        await indexer.mark_opened(ref_norm)
        privacy_note = "【瞬时阅读：请用自己的话自然概括，不要逐字复述档案原文】"
        return {
            "ok": True,
            "ref": ref,
            "visibility_scope": scope,
            "event_date": meta.get("event_date", ""),
            "offset": offset,
            "total_chars": total_chars,
            "has_more": has_more,
            "next_offset": (offset + max_chars) if has_more else None,
            "note": privacy_note,
            "content": chunk,
        }

    return {"handle_memory_search": handle_memory_search, "handle_memory_open": handle_memory_open}
