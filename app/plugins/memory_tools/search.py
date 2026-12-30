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
from .common import build_env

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
        person_id = str(args.get("person") or args.get("person_id") or "").strip()
        if person_id:
            # 统一人物解析：person_id / 当前窗口昵称 / 昵称#a1 / 历史别名
            try:
                from app.brain.person_ref import resolve_person_ref_async

                _hit = await resolve_person_ref_async(person_id, ctx, persons)
                if _hit:
                    person_id = _hit
            except Exception:
                pass
        limit = max(1, min(10, int(args.get("limit") or 5)))
        since_ts: int | None = None
        try:
            days_ago = int(args.get("days_ago") or 0)
        except (TypeError, ValueError):
            days_ago = 0
        if days_ago > 0:
            since_ts = int(time.time() * 1000) - min(days_ago, 365) * 86_400_000
        include_quotes = bool(args.get("include_quotes", True))
        # 严格隐私模式 = 配置开关（不是"且 chat_type==group"）：私聊能否回忆公开群也由它决定
        strict_group = bool(config.app.memory.strict_group_privacy)
        unified = bool(getattr(config.app.memory, "unified_memory_pool", True))

        v2_memories: list[dict[str, Any]] = []
        engine_name = str(getattr(config.app.memory, "engine", "v2") or "v2").strip().lower()
        if engine_name == "v2" and indexer is not None and hasattr(indexer, "search_memories"):
            # V2：主检索走统一事件池，返回可读摘要 + 可读时间 + Raw-First 原话；
            # 可见域绑定"我在跟谁说话"，不是"我在搜谁"。
            focus_pids = [person_id] if person_id else None
            try:
                units = await indexer.search_memories(
                    query,
                    chat_type=ctx.chat_type,
                    stream_id=ctx.stream_id,
                    peer_pid=str(ctx.person_id or ""),
                    is_owner=bool(ctx.is_owner),
                    strict_group=strict_group,
                    unified=unified,
                    focus_pids=focus_pids,
                    limit=limit,
                    # Explicit tool search may widen recall beyond passive chat.
                    cos_floor=0.46,
                    since_ts=since_ts,
                )
            except Exception as exc:
                return {"ok": False, "error": f"记忆检索失败: {type(exc).__name__}: {exc}"}

            # Raw-First 原话：批量取一次 raw_messages；每条记忆取最贴合 query 的连续 3 句，
            # 单句 <=100 字，整个结果总原话字符 <=2000。
            quotes_by_mid: dict[str, list[dict[str, str]]] = {}
            if include_quotes and units and getattr(indexer, "db", None) is not None:
                try:
                    from app.memory.indexer import strip_chat_noise_tags as _strip_noise

                    wanted: list[str] = []
                    for m in units:
                        for smid in (m.source_msg_ids or [])[:12]:
                            s = str(smid or "").strip()
                            if s and s not in wanted:
                                wanted.append(s)
                    raw_by_mid: dict[str, dict[str, Any]] = {}
                    if wanted:
                        ph = ",".join("?" for _ in wanted)
                        raw_rows = await indexer.db.fetchall(
                            f"SELECT msg_id, sender_name, person_id, is_self, content_text, created_at "
                            f"FROM raw_messages WHERE msg_id IN ({ph})",
                            tuple(wanted),
                        )
                        raw_by_mid = {str(r["msg_id"]): r for r in (raw_rows or []) if r.get("msg_id")}
                    q_toks = {t for t in to_search_tokens(query).split() if t}
                    budget = 2000
                    for m in units:
                        if budget <= 0:
                            break
                        ordered: list[tuple[int, int, int, int, dict[str, str]]] = []
                        for smid in (m.source_msg_ids or [])[:12]:
                            rr = raw_by_mid.get(str(smid or ""))
                            if not rr:
                                continue
                            raw_txt = re.sub(r"\s+", " ", str(rr.get("content_text") or "")).strip()
                            if not raw_txt or raw_txt.startswith("[已撤回]"):
                                continue
                            clean_txt = _strip_noise(raw_txt)
                            if not clean_txt:
                                continue
                            who = "我" if rr.get("is_self") else str(rr.get("sender_name") or rr.get("person_id") or "群友")
                            overlap = 0
                            if q_toks:
                                overlap = len(q_toks & set(to_search_tokens(clean_txt).split()))
                            ordered.append((
                                len(ordered),
                                overlap,
                                0 if rr.get("is_self") else 1,
                                min(len(clean_txt), 40),
                                {"who": who[:20], "text": clean_txt[:100]},
                            ))
                        if not ordered:
                            continue
                        win = 3
                        if len(ordered) <= win:
                            chosen = ordered
                        elif any(c[1] > 0 for c in ordered):
                            pivot = max(ordered, key=lambda c: (c[1], c[2], c[3], -c[0]))[0]
                            start = max(0, pivot - 1)
                            end = min(len(ordered), start + win)
                            start = max(0, end - win)
                            chosen = ordered[start:end]
                        else:
                            chosen = ordered[-win:]
                        qlist: list[dict[str, str]] = []
                        for c in chosen:
                            if budget <= 0:
                                break
                            item = dict(c[4])
                            txt = item["text"]
                            if len(txt) > budget:
                                txt = txt[:budget]
                            if not txt:
                                continue
                            item["text"] = txt
                            budget -= len(txt)
                            qlist.append(item)
                        if qlist:
                            quotes_by_mid[str(m.memory_id)] = qlist
                except Exception:
                    quotes_by_mid = {}

            mem_out: list[dict[str, Any]] = []
            for m in units:
                try:
                    time_text = (
                        datetime.fromtimestamp(m.event_ts / 1000).strftime("%Y-%m-%d %H:%M")
                        if m.event_ts
                        else ""
                    )
                except (TypeError, ValueError, OSError, OverflowError):
                    time_text = ""
                mem_out.append(
                    {
                        "memory_id": m.memory_id,
                        "time": time_text,
                        "summary": m.summary,
                        "category": m.category,
                        "source_scope": m.source_scope,
                        "event_ts": m.event_ts,
                        "entities": m.entities[:6],
                        "source_msg_ids": m.source_msg_ids[:6],
                        "quotes": quotes_by_mid.get(str(m.memory_id), []),
                        "score": m.score,
                    }
                )
            v2_memories = mem_out
            for m in units[:6]:
                mid = str(getattr(m, "memory_id", "") or "").strip()
                if mid and mid not in ctx.searched_memory_ids:
                    ctx.searched_memory_ids.append(mid)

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
            "以上为长期记忆（quotes 为原始聊天原话）；需翻更完整前后文请用 chat_history_read，"
            "发现记错可用 memory_correct 修正。"
        )
        payload: dict[str, Any] = {
            "ok": True,
            "count": len(v2_memories),
            "memories": v2_memories,
            "self_memories": self_hits,
            "hint": hint,
        }
        if engine_name == "v2":
            payload["engine"] = "v2"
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
