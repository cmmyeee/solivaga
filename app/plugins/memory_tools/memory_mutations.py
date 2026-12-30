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
from .common import _bigrams, _extract_bvids, _BAD_MEMORY_RE, build_env

def build_memory_mutations_handlers(env):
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

    async def handle_memory_forget(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        pid = str(args.get("pointer_id") or "").strip()
        ref = str(args.get("ref") or "").strip()
        ep_id = str(args.get("episode_id") or "").strip()
        note_id = str(args.get("note_id") or "").strip()
        pat_id = str(args.get("pattern_id") or "").strip()
        mem_id = str(args.get("memory_id") or "").strip()

        if pid and ("/" in pid or pid.endswith(".md")) and not ref:
            ref = pid
            pid = ""
        if pid.startswith("mem_") and not mem_id:
            mem_id = pid
            pid = ""
        if pid.startswith("ep_") and not ep_id:
            ep_id = pid
            pid = ""
        if pid.startswith("sn_") and not note_id:
            note_id = pid
            pid = ""
        if pid.startswith("exp_") and not pat_id:
            pat_id = pid
            pid = ""

        if mem_id:
            unit = await indexer.get_memory(mem_id)
            if not unit:
                return {"ok": False, "error": f"未找到记忆事件 {mem_id}"}
            if not _memory_visible_here(
                unit,
                ctx,
                strict_group=bool(config.app.memory.strict_group_privacy),
                unified=bool(getattr(config.app.memory, "unified_memory_pool", True)),
            ):
                return {"ok": False, "error": "隐私保护：该记忆事件不在当前窗口的可见范围内，无法清理。"}
            ok = await indexer.update_memory_status(mem_id, "archived")
            if ok:
                _notify_memory_mutated([mem_id], stream_id=ctx.stream_id, reason="memory_forget:memory")
            return (
                {"ok": True, "memory_id": mem_id, "status": "archived"}
                if ok
                else {"ok": False, "error": f"未找到记忆事件 {mem_id}"}
            )
        if ep_id:
            row = await indexer.db.fetchone(
                "SELECT episode_id, visibility_scope, source_stream FROM hot_episodes WHERE episode_id = ?",
                (ep_id,),
            )
            if not row:
                return {"ok": False, "error": f"未找到热记忆 {ep_id}"}
            if not _legacy_visible_here(str(row.get("visibility_scope") or ""), str(row.get("source_stream") or ""), ctx):
                return {"ok": False, "error": "隐私保护：该 24h 热记忆不在当前窗口的可见范围内，无法清理。"}
            ok = await indexer.delete_hot_episode(ep_id)
            if ok:
                _notify_memory_mutated([ep_id], stream_id=ctx.stream_id, reason="memory_forget:episode")
            return {"ok": ok, "episode_id": ep_id} if ok else {"ok": False, "error": f"未找到热记忆 {ep_id}"}
        trusted_writer = bool(
            ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")
        )
        if note_id and self_notes is not None:
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可删除近况备忘"}
            existing_sn = await self_notes.db.fetchone(
                "SELECT note_id, source_stream FROM self_notes WHERE note_id = ?", (note_id,)
            )
            if not existing_sn:
                return {"ok": False, "error": f"未找到近况备忘 {note_id}"}
            if str(existing_sn.get("source_stream") or "") == "dsh_evolution":
                return {"ok": False, "error": "系统内部记录不可通过记忆清理工具删除"}
            ok = await self_notes.delete_note(note_id)
            if ok:
                _notify_memory_mutated([note_id], stream_id=ctx.stream_id, reason="memory_forget:self_note")
            return {"ok": ok, "note_id": note_id} if ok else {"ok": False, "error": f"未找到近况备忘 {note_id}"}
        if pat_id:
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可删除全局群梗/语感"}
            row = await indexer.db.fetchone("SELECT pattern_id FROM expression_patterns WHERE pattern_id = ?", (pat_id,))
            if not row:
                return {"ok": False, "error": f"未找到群梗/语感 {pat_id}"}
            await indexer.db.execute("DELETE FROM expression_patterns WHERE pattern_id = ?", (pat_id,))
            _notify_memory_mutated([pat_id], stream_id=ctx.stream_id, reason="memory_forget:expression")
            return {"ok": True, "pattern_id": pat_id}

        if not pid and ref:
            # 兼容旧习惯：直接拿 memory_search 的 ref 来遗忘时按档案地址反查
            matched = await indexer.find_pointer_ids_by_ref(ref)
            if len(matched) == 1:
                pid = matched[0]
            elif len(matched) > 1:
                return {
                    "ok": False,
                    "error": f"该 ref 对应 {len(matched)} 条记忆线索，请改用 pointer_id 指定：{', '.join(matched[:5])}",
                }
        if not pid:
            return {
                "ok": False,
                "error": "缺少目标 ID：请传 memory_id（整理后事件）、pointer_id（长期记忆）、episode_id（24h热记忆）、note_id（近况）或 pattern_id（群梗语感）；不确定可先调 memory_search。",
            }
        ptr_row = await indexer.db.fetchone(
            "SELECT pointer_id, visibility_scope, source_stream FROM memory_pointers WHERE pointer_id = ?",
            (pid,),
        )
        if ptr_row and not _legacy_visible_here(
            str(ptr_row.get("visibility_scope") or ""), str(ptr_row.get("source_stream") or ""), ctx
        ):
            return {"ok": False, "error": "隐私保护：该记忆线索不在当前窗口的可见范围内，无法清理。"}
        deleted_ref = await indexer.delete_pointer(pid)
        if not deleted_ref:
            return {
                "ok": False,
                "pointer_id": pid,
                "error": f"未找到 pointer_id={pid} 对应的记忆线索（可能已被遗忘），请用 memory_search 重新确认。",
            }
        _notify_memory_mutated([pid, str(deleted_ref)], stream_id=ctx.stream_id, reason="memory_forget:pointer")
        return {"ok": True, "pointer_id": pid, "deleted_ref": deleted_ref}

    async def handle_memory_correct(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target_id = str(args.get("target_id") or "").strip()
        raw_type = str(args.get("target_type") or "").strip().lower()
        if not raw_type:
            if target_id.startswith("mem_"):
                raw_type = "memory"
            elif target_id.startswith("ep_"):
                raw_type = "hot_episode"
            elif target_id.startswith("ptr_"):
                raw_type = "pointer"
            elif target_id.startswith("sn_"):
                raw_type = "self_note"
            elif target_id.startswith("exp_"):
                raw_type = "expression"
            else:
                # V1 runtime engine is retired; untyped IDs default to the V2 unified memory pool.
                raw_type = "memory"
        elif target_id.startswith("mem_") and raw_type == "hot_episode":
            # 容错：V2 引擎下模型误把 mem_xxx 传成 hot_episode 时自动对齐到 memories 表
            raw_type = "memory"
        target_type = raw_type
        action = str(args.get("action") or "replace").strip().lower()
        match_query = str(args.get("match_query") or "").strip()
        corrected_text = re.sub(r"\s+", " ", str(args.get("corrected_text") or "")).strip()[:400]

        if action == "replace" and len(corrected_text) < 4:
            return {"ok": False, "error": "action=replace 时请填写明确的 corrected_text"}

        if target_type in ("memory", "memory_unit"):
            mid = target_id
            if not mid and match_query and hasattr(indexer, "search_memories"):
                hits = await indexer.search_memories(
                    match_query,
                    chat_type=ctx.chat_type,
                    stream_id=ctx.stream_id,
                    peer_pid=str(ctx.person_id or ""),
                    is_owner=bool(ctx.is_owner),
                    strict_group=bool(config.app.memory.strict_group_privacy),
                    unified=bool(getattr(config.app.memory, "unified_memory_pool", True)),
                    limit=3,
                )
                if hits:
                    mid = hits[0].memory_id
            if not mid:
                return {"ok": False, "error": "未找到匹配的整理后记忆事件"}
            unit = await indexer.get_memory(mid)
            if unit is None:
                return {"ok": False, "error": f"记忆事件不存在: {mid}"}
            if not _memory_visible_here(
                unit,
                ctx,
                strict_group=bool(config.app.memory.strict_group_privacy),
                unified=bool(getattr(config.app.memory, "unified_memory_pool", True)),
            ):
                return {"ok": False, "error": "隐私保护：该记忆事件不在当前窗口的可见范围内，无法改写。"}
            if action == "delete":
                ok = await indexer.update_memory_status(mid, "archived")
                if ok:
                    _notify_memory_mutated([mid], stream_id=ctx.stream_id, reason="memory_correct:delete")
                return {"ok": ok, "target_type": "memory", "action": "delete", "memory_id": mid}
            clipped_text = clip_memory_summary(corrected_text, MAX_MEMORY_SUMMARY_CHARS)
            ok = await indexer.update_memory_status(mid, "active", summary=clipped_text)
            if ok:
                _notify_memory_mutated([mid], stream_id=ctx.stream_id, reason="memory_correct:replace")
            return {
                "ok": ok,
                "target_type": "memory",
                "action": "replace",
                "memory_id": mid,
                "summary": clipped_text,
            }

        if target_type == "hot_episode":
            ep_id = target_id
            if not ep_id and match_query:
                q_toks = [t for t in to_search_tokens(match_query).split() if len(t) >= 2]
                for ep in await indexer.list_hot_episodes(limit=60):
                    if not _legacy_visible_here(ep.visibility_scope, ep.source_stream, ctx):
                        continue
                    low = ep.summary.lower()
                    if (q_toks and any(t in low for t in q_toks)) or match_query.lower() in low:
                        ep_id = ep.episode_id
                        break
            if not ep_id:
                return {"ok": False, "error": "未找到匹配的 24h 热记忆"}
            ep_row = await indexer.db.fetchone(
                "SELECT episode_id, visibility_scope, source_stream FROM hot_episodes WHERE episode_id = ?",
                (ep_id,),
            )
            if not ep_row:
                return {"ok": False, "error": f"热记忆不存在: {ep_id}"}
            if not _legacy_visible_here(
                str(ep_row.get("visibility_scope") or ""), str(ep_row.get("source_stream") or ""), ctx
            ):
                return {"ok": False, "error": "隐私保护：该 24h 热记忆不在当前窗口的可见范围内，无法改写。"}
            if action == "delete":
                ok = await indexer.delete_hot_episode(ep_id)
                if ok:
                    _notify_memory_mutated([ep_id], stream_id=ctx.stream_id, reason="memory_correct:hot_episode_delete")
                return {"ok": ok, "target_type": "hot_episode", "action": "delete", "episode_id": ep_id}
            ok = await indexer.update_hot_episode(ep_id, summary=corrected_text)
            if ok:
                _notify_memory_mutated([ep_id], stream_id=ctx.stream_id, reason="memory_correct:hot_episode_replace")
            return {"ok": ok, "target_type": "hot_episode", "action": "replace", "episode_id": ep_id, "summary": corrected_text}

        if target_type == "pointer":
            ptr_id = target_id
            if not ptr_id and match_query:
                hits = await indexer.search_pointers(match_query, limit=6)
                for h in hits:
                    if _legacy_visible_here(h.visibility_scope, h.source_stream, ctx):
                        ptr_id = h.pointer_id
                        break
            if not ptr_id:
                return {"ok": False, "error": "未找到匹配的长期记忆线索"}
            row = await indexer.db.fetchone("SELECT * FROM memory_pointers WHERE pointer_id = ?", (ptr_id,))
            if not row:
                return {"ok": False, "error": f"记忆线索不存在: {ptr_id}"}
            # 与 memory / hot_episode 分支一致的隐私闸门：禁止跨窗口改写他人私聊机密线索
            if not _legacy_visible_here(
                str(row.get("visibility_scope") or ""), str(row.get("source_stream") or ""), ctx
            ):
                return {"ok": False, "error": "隐私保护：该记忆线索不在当前窗口的可见范围内，无法改写。"}
            if action == "delete":
                dref = await indexer.delete_pointer(ptr_id)
                if dref:
                    _notify_memory_mutated([ptr_id, str(dref)], stream_id=ctx.stream_id, reason="memory_correct:pointer_delete")
                return {"ok": bool(dref), "target_type": "pointer", "action": "delete", "pointer_id": ptr_id, "deleted_ref": dref}
            try:
                meta, old_body = vault.read_markdown(row["file_ref"], max_chars=0)
            except Exception:
                meta, old_body = (
                    {"event_date": row["event_date"], "source_stream": row["source_stream"], "visibility_scope": row["visibility_scope"]},
                    "",
                )
            new_label = corrected_text[:36]
            old_section = f"\n\n## 更正前记录\n\n{old_body.strip()[:1200]}\n" if str(old_body or "").strip() else ""
            vault.write_markdown(row["file_ref"], meta, f"# {new_label}\n\n## 更正后记录\n\n{corrected_text}\n{old_section}")
            ok = await indexer.update_pointer(ptr_id, fuzzy_label=new_label, keywords=corrected_text[:120])
            if ok:
                _notify_memory_mutated([ptr_id, str(row.get("file_ref") or "")], stream_id=ctx.stream_id, reason="memory_correct:pointer_replace")
            return {"ok": ok, "target_type": "pointer", "action": "replace", "pointer_id": ptr_id, "fuzzy_label": new_label}

        if target_type == "expression":
            if not (ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")):
                return {"ok": False, "error": "权限不足：自我备忘与语感库仅主人或自主反思可改写"}
            pat_id = target_id
            if not pat_id and match_query:
                rows = await indexer.db.fetchall("SELECT pattern_id, situation, style_sample FROM expression_patterns ORDER BY created_at DESC LIMIT 80")
                for r in rows:
                    txt = f"{r.get('situation', '')} {r.get('style_sample', '')}".lower()
                    if match_query.lower() in txt or any(t in txt for t in to_search_tokens(match_query).split() if len(t) >= 2):
                        pat_id = r["pattern_id"]
                        break
            if not pat_id:
                return {"ok": False, "error": "未找到匹配的群梗或语感条目"}
            if action == "delete":
                await indexer.db.execute("DELETE FROM expression_patterns WHERE pattern_id = ?", (pat_id,))
                _notify_memory_mutated([pat_id], stream_id=ctx.stream_id, reason="memory_correct:expression_delete")
                return {"ok": True, "target_type": "expression", "action": "delete", "pattern_id": pat_id}
            await indexer.db.execute("UPDATE expression_patterns SET style_sample = ? WHERE pattern_id = ?", (corrected_text[:60], pat_id))
            _notify_memory_mutated([pat_id], stream_id=ctx.stream_id, reason="memory_correct:expression_replace")
            return {"ok": True, "target_type": "expression", "action": "replace", "pattern_id": pat_id, "style_sample": corrected_text[:60]}

        if target_type == "self_note" and self_notes is not None:
            if not (ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")):
                return {"ok": False, "error": "权限不足：自我备忘与语感库仅主人或自主反思可改写"}
            nid = target_id
            if not nid and match_query:
                for n in await self_notes.list_active(limit=30):
                    if match_query.lower() in str(n.get("narrative") or "").lower():
                        nid = n["note_id"]
                        break
            if not nid:
                return {"ok": False, "error": "未找到匹配的近况备忘"}
            if action == "delete":
                ok = await self_notes.delete_note(nid)
                if ok:
                    _notify_memory_mutated([nid], stream_id=ctx.stream_id, reason="memory_correct:self_note_delete")
                return {"ok": ok, "target_type": "self_note", "action": "delete", "note_id": nid}
            ok = await self_notes.update_note(nid, corrected_text)
            if ok:
                _notify_memory_mutated([nid], stream_id=ctx.stream_id, reason="memory_correct:self_note_replace")
            return {"ok": ok, "target_type": "self_note", "action": "replace", "note_id": nid}

        return {"ok": False, "error": f"不支持的 target_type: {target_type}"}

    async def handle_person_note_update(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        raw_pid = str(args.get("person_id") or "").strip()
        raw_name = str(args.get("person_name") or args.get("name") or "").strip()
        target_pid = raw_pid
        rec = await persons.get(target_pid) if target_pid else None
        if not rec:
            lookup_q = raw_name or raw_pid
            _hit = ""
            if lookup_q:
                # 统一人物解析先行：本窗口昵称（含同重名 #a1 后缀）/ 历史别名 → pid
                try:
                    from app.brain.person_ref import resolve_person_ref_async

                    _hit = await resolve_person_ref_async(lookup_q, ctx, persons)
                    if _hit:
                        target_pid = _hit
                except Exception:
                    _hit = ""
            if lookup_q and not _hit:
                candidates = await persons.list_all(limit=150)
                q_low = lookup_q.lower()
                exact = [
                    p
                    for p in candidates
                    if p.display_name.lower() == q_low
                    or any(a.lower() == q_low or a.lower().endswith(":" + q_low) for a in p.aliases)
                ]
                if len(exact) == 1:
                    target_pid = exact[0].person_id
                elif len(exact) > 1:
                    return {
                        "ok": False,
                        "error": f"有多个叫「{lookup_q}」的人，请传精确 person_id：" + ", ".join(p.person_id for p in exact[:4]),
                    }
                else:
                    partial = [p for p in candidates if q_low in p.display_name.lower()]
                    if len(partial) == 1:
                        target_pid = partial[0].person_id
        if not target_pid:
            return {"ok": False, "error": "缺少目标人物，请传 person_id（或明确的对方昵称 person_name）"}
        rec = await persons.get(target_pid)
        if not rec:
            return {"ok": False, "error": f"未找到人物 {target_pid}"}

        is_bot_arg = args.get("is_bot")
        has_is_bot = isinstance(is_bot_arg, bool)
        is_privileged = bool(ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:"))
        cur_rel = str(rec.relationship or "").strip().lower()

        if has_is_bot and is_bot_arg and cur_rel == "owner":
            return {"ok": False, "error": "不能把主人标记为机器人。"}
        if has_is_bot and is_bot_arg and cur_rel in ("friend", "close_friend") and not is_privileged:
            return {"ok": False, "error": "该成员已被标为熟人/好友，非主人场景不能直接改标为机器人。"}

        # G4: 非主人/非网页/非自主反思默认只能更新本轮发言者档案（防群聊跨人投毒）；
        # 例外：若目标在当前群近消息里确实出现过明显机器人模板特征，且当前仍是 stranger/acquaintance，
        # 允许主脑当场将其标记为 is_bot=true（如群友刚引荐「玩一下 @梅菲斯特」）。
        if not is_privileged and (not ctx.person_id or target_pid != ctx.person_id):
            allow_third_party_bot_tag = False
            if has_is_bot and is_bot_arg and cur_rel in ("", "stranger", "acquaintance") and ctx.stream_id:
                try:
                    from app.brain.social_outcome import looks_like_bot_template_message

                    recent_target = await indexer.db.fetchall(
                        "SELECT content_text FROM raw_messages WHERE stream_id = ? AND person_id = ? ORDER BY created_at DESC LIMIT 6",
                        (ctx.stream_id, target_pid),
                    )
                    allow_third_party_bot_tag = any(
                        looks_like_bot_template_message(str(r.get("content_text") or ""))
                        for r in (recent_target or [])
                    )
                except Exception:
                    allow_third_party_bot_tag = False
            if not allow_third_party_bot_tag:
                return {
                    "ok": False,
                    "error": "权限限制：群聊里非主人只能更新当前发言对象档案，或对已出现机器人模板特征的陌生账号标 is_bot=true。",
                }
            # 这是唯一放行的第三方例外：只落 is_bot=true 这一件事，绝不顺带放开
            # short_gist / fact_ops 等其他字段（否则会变成非主人可改写陌生人全部档案）。
            rec = await persons.update_impression(target_pid, relationship="bot")
            if not rec:
                return {"ok": False, "error": f"未找到人物 {target_pid}"}
            _notify_memory_mutated([target_pid], stream_id=ctx.stream_id, reason="person_note_update:bot_tag")
            return {
                "ok": True,
                "person_id": rec.person_id,
                "display_name": rec.display_name,
                "relationship": rec.relationship,
                "short_gist": rec.short_gist,
                "action": "tag_bot",
                "v2_revised": 0,
                "restricted": "third_party_bot_tag_only",
            }

        action = str(args.get("action") or "add").strip().lower()
        fact_tag = str(args.get("fact_tag") or "").strip()
        fact_id_arg = str(args.get("fact_id") or "").strip()
        old_match = str(args.get("old_fact_match") or "").strip()
        append_txt = str(args.get("append_fact") or "").strip()[:120]
        new_gist = str(args["short_gist"])[:80] if args.get("short_gist") else None
        new_rel: str | None = None
        if has_is_bot:
            if is_bot_arg:
                new_rel = "bot"
            elif cur_rel == "bot":
                new_rel = "stranger"
        if new_gist:
            from app.memory.person_store import is_polluted_short_gist

            if is_polluted_short_gist(new_gist):
                return {
                    "ok": False,
                    "error": "short_gist 只能写客观身份、性格或兴趣，不能写对机器人记事/回复/调试的抱怨。",
                }
        if new_gist or new_rel or (action == "add" and not fact_tag and append_txt):
            rec = await persons.update_impression(
                target_pid,
                relationship=new_rel,
                short_gist=new_gist,
                append_fact=append_txt if (action == "add" and not fact_tag and append_txt) else None,
            )
        v2_fact_res: dict[str, Any] = {}
        if hasattr(persons, "revise_v2_fact") and (append_txt or (action == "delete" and (old_match or fact_id_arg))):
            if str(ctx.stream_id or "").startswith("autonomy:"):
                fact_vis = "global"
            elif ctx.chat_type == "private":
                # Speaker facts stay in this private chat; owner-edited facts about a third
                # party go to the shared profile so other windows see the same correction.
                if target_pid == ctx.person_id:
                    fact_vis = f"private:{ctx.person_id}" if ctx.person_id else "owner_only"
                else:
                    fact_vis = "global"
            elif ctx.chat_type == "web":
                fact_vis = "owner_only" if target_pid == ctx.person_id else "global"
            elif ctx.stream_id:
                fact_vis = f"stream:{ctx.stream_id}"
            else:
                fact_vis = "global"
            try:
                v2_fact_res = await persons.revise_v2_fact(
                    target_pid,
                    action=action,
                    fact_tag=fact_tag,
                    old_match=old_match,
                    new_text=append_txt,
                    visibility=fact_vis,
                    source_stream=str(ctx.stream_id or ""),
                    fact_id=fact_id_arg,
                )
            except Exception:
                v2_fact_res = {}
            if v2_fact_res.get("ambiguous"):
                return {
                    "ok": False,
                    "error": str(v2_fact_res.get("error") or "匹配到多条不同槽位事实，请指定 fact_id"),
                    "candidates": v2_fact_res.get("candidates") or [],
                }
        if hasattr(persons, "apply_fact_operations"):
            if action in {"replace", "delete", "reinforce"} or (action == "add" and fact_tag and append_txt):
                op_payload: dict[str, Any] = {"op": action, "tag": fact_tag, "fact": append_txt, "match": old_match}
                rec = await persons.apply_fact_operations(target_pid, [op_payload])
        elif append_txt and not rec:
            rec = await persons.update_impression(target_pid, append_fact=append_txt)
        if not rec:
            rec = await persons.get(target_pid)
        if not rec:
            return {"ok": False, "error": f"未找到人物 {target_pid}"}
        # 人物短评/事实进入过 prompt；更新成功后立即作废含旧文案的热窗，
        # 避免模型继续拿着上一版档案说话。
        _notify_memory_mutated([target_pid], stream_id=ctx.stream_id, reason="person_note_update")
        return {
            "ok": True,
            "person_id": rec.person_id,
            "display_name": rec.display_name,
            "relationship": rec.relationship,
            "short_gist": rec.short_gist,
            "action": action,
            "v2_revised": int(v2_fact_res.get("changed") or 0),
        }

    async def handle_context_compact(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        act = str(args.get("action") or "status").strip().lower()
        target_sid = str(args.get("stream_id") or ctx.stream_id).strip()
        if act == "compact_now":
            res = await compaction.compact_stream_if_needed(target_sid, force=True)
            return {"ok": True, **res}
        pack = await compaction.assemble_stream_context(target_sid)
        return {"ok": True, "stream_id": target_sid, "meter": pack["meter"], "diary_count": len(pack["diaries"])}

    return {"handle_memory_forget": handle_memory_forget, "handle_memory_correct": handle_memory_correct, "handle_person_note_update": handle_person_note_update, "handle_context_compact": handle_context_compact}
