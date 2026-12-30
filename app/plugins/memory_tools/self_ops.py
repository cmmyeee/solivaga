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
from .common import build_env, _BAD_MEMORY_RE

def build_self_ops_handlers(env):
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

    async def handle_self_note_add(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        act = str(args.get("action") or "add").strip().lower()
        trusted_writer = bool(
            ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")
        )
        if act == "list":
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可查看全部自我笔记"}
            lim = max(1, min(40, int(args.get("limit") or 15)))
            rows = await self_notes.list_active(limit=lim, exclude_sources=("dsh_evolution",))
            items = [
                {
                    "note_id": str(r.get("note_id") or ""),
                    "narrative": str(r.get("narrative") or ""),
                    "weight": round(float(r.get("weight") or 1.0), 2),
                    "source_stream": str(r.get("source_stream") or ""),
                }
                for r in rows
            ]
            return {"ok": True, "count": len(items), "items": items}
        if act == "update":
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可修改/删除自我笔记"}
            nid = str(args.get("note_id") or "").strip()
            if not nid:
                return {"ok": False, "error": "需要提供 note_id（可先用 action='list' 查看）"}
            existing = await self_notes.db.fetchone(
                "SELECT note_id, source_stream FROM self_notes WHERE note_id = ?", (nid,)
            )
            if not existing:
                return {"ok": False, "error": f"未找到自我笔记 {nid}"}
            if str(existing.get("source_stream") or "") == "dsh_evolution":
                return {"ok": False, "error": "系统内部记录不可通过自我笔记工具改删"}
            txt = str(args.get("narrative") or "").strip()
            if not txt:
                return {"ok": False, "error": "update 需要提供新的 narrative 内容"}
            _gate = await _private_self_write_check(
                txt, trusted=trusted_writer, private_window=str(ctx.chat_type or "") == "private"
            )
            if _gate is not None:
                return _gate
            w = float(args["weight"]) if args.get("weight") is not None else None
            try:
                ok = await self_notes.update_note(nid, txt, weight=w)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": ok, "action": "update", "note_id": nid, "narrative": txt[:200]}
        if act == "delete":
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可修改/删除自我笔记"}
            nid = str(args.get("note_id") or "").strip()
            if not nid:
                return {"ok": False, "error": "需要提供 note_id（可先用 action='list' 查看）"}
            existing = await self_notes.db.fetchone(
                "SELECT note_id, source_stream FROM self_notes WHERE note_id = ?", (nid,)
            )
            if not existing:
                return {"ok": False, "error": f"未找到自我笔记 {nid}"}
            if str(existing.get("source_stream") or "") == "dsh_evolution":
                return {"ok": False, "error": "系统内部记录不可通过自我笔记工具改删"}
            ok = await self_notes.delete_note(nid)
            return {"ok": ok, "action": "delete", "note_id": nid}
        if act == "milestone":
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可记录成长时间线节点"}
            if self_timeline is None or not hasattr(self_timeline, "append_self_milestone"):
                return {"ok": False, "error": "成长时间线未初始化"}
            txt = str(args.get("narrative") or "").strip()
            _gate = await _private_self_write_check(
                txt, trusted=trusted_writer, private_window=str(ctx.chat_type or "") == "private"
            )
            if _gate is not None:
                return _gate
            return self_timeline.append_self_milestone(txt, max_per_7_days=2)

        txt = str(args.get("narrative") or "").strip()
        if not txt:
            return {"ok": False, "error": "需要提供 narrative 内容"}
        # 这条 add 分支以前完全没有门禁（也不写 origin_scope），是绕过隐私档位的整条旁路
        _gate = await _private_self_write_check(
            txt, trusted=trusted_writer, private_window=str(ctx.chat_type or "") == "private"
        )
        if _gate is not None:
            return _gate
        try:
            res = await self_notes.add_note(
                txt,
                weight=float(args.get("weight") or 1.0),
                source_stream=ctx.stream_id,
                max_active=config.app.memory.max_active_self_notes,
                merge_similar=trusted_writer,
                trigger=str(args.get("trigger") or "").strip(),
                evidence=[str(x) for x in (args.get("evidence_msg_ids") or [])][:8],
                origin_scope=ctx.stream_id,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **res}

    async def handle_memory_archive_note(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        fuzzy_label = str(args.get("fuzzy_label") or "").strip()[:36]
        detail = str(args.get("detail") or "").strip()[:1600]
        keywords = str(args.get("keywords") or "记忆 笔记").strip()[:120]
        if len(fuzzy_label) < 3 or len(detail) < 6:
            return {"ok": False, "error": "线索标签与正文太短，无需写入长期记忆"}
        if _BAD_MEMORY_RE.search(fuzzy_label) or _BAD_MEMORY_RE.search(detail):
            return {"ok": False, "error": "拒绝写入系统报错、代码变更或无效占位文本"}
        now = int(time.time() * 1000)
        dt = datetime.fromtimestamp(now / 1000)
        rel_ref = f"archive/{dt.strftime('%Y-%m')}/{dt.strftime('%Y-%m-%d')}_note_{uuid.uuid4().hex[:8]}.md"
        # R5: 先算 V2 可见域，再反推 front-matter scope，保证事件池与档案文件单一事实来源
        from app.memory.scopes import stream_visibility

        if ctx.chat_type == "web" or ctx.platform == "web":
            _mem_cfg = getattr(getattr(config, "app", None), "memory", None)
            strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
            note_vis = "owner_only" if strict_priv else stream_visibility(ctx.stream_id or "web:main")
        elif ctx.chat_type == "private":
            note_vis = f"private:{ctx.person_id}" if ctx.person_id else "owner_only"
        else:
            note_vis = stream_visibility(ctx.stream_id) if ctx.stream_id else "owner_only"
        if note_vis == "owner_only":
            scope: VisibilityScope = "owner_secret"
        elif note_vis.startswith("private:"):
            scope = "private_confidential"
        else:
            scope = "public_shared"
        vault.write_markdown(
            rel_ref,
            {
                "event_date": dt.strftime("%Y-%m-%d"),
                "source_stream": ctx.stream_id,
                "visibility_scope": scope,
                "keywords": keywords,
            },
            f"# {fuzzy_label}\n\n{detail}",
        )
        ptr_id: str | None = None
        # V2：只写入统一事件池，不再往 V1 memory_pointers 双写
        mem_id, mem_err = await _try_write_knowledge_memory(
            topic=fuzzy_label,
            fact=detail,
            keywords=keywords,
            source_scope="autonomy" if str(ctx.stream_id).startswith(("autonomy:", "web:")) else "chat",
            visibility=note_vis,
            importance=max(0.3, min(1.0, float(args.get("importance") or 0.7))),
            stream_id=ctx.stream_id,
            raw_ref=rel_ref,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "pointer_id": ptr_id,
            "ref": rel_ref,
            "scope": scope,
            "memory_id": mem_id,
        }
        if mem_err:
            payload["memory_error"] = mem_err
        return payload

    async def handle_persona_evolve(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        """Backward-compatible alias routed into the single self_model / growth PR path.

        Legacy persona_traits.json is read-only for listing; writes never create a
        parallel persona_store branch.
        """
        act = str(args.get("action") or "add").strip().lower()
        if self_model is None:
            return {"ok": False, "error": "自我模型未初始化，persona_evolve 已收拢到 self_model_edit"}
        if act == "list":
            st = self_model.state_dict()
            return {"ok": True, "version": st.get("version"), "markdown": st.get("markdown"), "beliefs": st.get("beliefs") or []}
        trusted_writer = bool(ctx.is_owner or ctx.chat_type == "web" or str(ctx.stream_id).startswith("autonomy:"))
        if act == "rollback":
            if not trusted_writer:
                return {"ok": False, "error": "权限不足：仅主人或自主反思可回滚自我模型版本"}
            if proposal_store is not None and bool(getattr(getattr(config.app, "growth", None), "proposal_review_required", True)):
                return {"ok": False, "error": "PR 提案审阅制已开启，请在 WebUI 回滚快照或提交提案"}
            try:
                ver = int(args.get("version") or 0)
            except Exception:
                return {"ok": False, "error": "请提供有效的整数 version"}
            try:
                st = self_model.rollback(ver, source="owner_webui")
            except KeyError as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, **st}
        if act in ("approve_proposal", "reject_proposal"):
            return {"ok": False, "error": "人格提案已统一走 growth_proposals，请在「成长提案」中审阅"}

        target_cat = str(args.get("category") or "identity").strip()
        trait_txt = str(args.get("trait") or "").strip()
        _cat_to_sec = {
            "self_understanding": "identity",
            "attitude_notes": "identity",
            "interests": "interests_and_life",
            "self_boundaries": "social_resonance",
            "speaking_habits": "voice_awareness",
            "voice_demos": "voice_awareness",
            "avoid_tics": "voice_awareness",
        }
        mapped_sec = _cat_to_sec.get(target_cat, "identity")
        _gate = await _private_self_write_check(
            trait_txt, trusted=trusted_writer, private_window=str(ctx.chat_type or "") == "private"
        )
        if _gate is not None:
            return _gate

        if act in ("add", "update", "propose"):
            if not trait_txt:
                return {"ok": False, "error": "缺少 trait"}
            pr_req = bool(getattr(getattr(config.app, "growth", None), "proposal_review_required", True))
            if pr_req:
                if proposal_store is None:
                    return {"ok": False, "error": "PR 提案审阅制已开启，但提案存储未初始化"}
                sub = await proposal_store.submit_proposal(
                    kind="self_belief",
                    title=f"自我演化提案：{trait_txt[:40]}",
                    summary=str(args.get("reason") or target_cat)[:200],
                    payload={"deltas": [{"op": "add", "section": mapped_sec, "statement": trait_txt, "trigger": str(args.get("reason") or "")}]},
                    evidence_msg_ids=[],
                    source="planner_tool_persona_evolve",
                    source_scope=str(ctx.stream_id or ""),
                    current_self_md=self_model.render_markdown(),
                )
                return {"ok": bool(sub.get("ok", True)), "staged": True, "proposal": sub, "routed_to": "growth_proposals"}
            res = self_model.apply_deltas(
                [{"op": "add", "section": mapped_sec, "statement": trait_txt, "trigger": str(args.get("reason") or "")}],
                summary=f"persona_evolve 兼容同步 ({target_cat})",
                source="self_model_edit",
                source_scope=str(ctx.stream_id or ""),
                private_self_policy=await _private_self_policy(),
                known_names=await _known_person_names(),
                self_name=_bot_self_name(),
                trusted_private=bool(ctx.is_owner),
            )
            return {"ok": bool(res.get("ok", True)), **res}
        if act in ("remove", "retire"):
            for b in list(self_model.state_dict().get("beliefs") or []):
                if trait_txt and trait_txt in str(b.get("statement") or ""):
                    res = self_model.apply_deltas(
                        [{"op": "retire", "belief_id": b["belief_id"], "section": b.get("section") or mapped_sec}],
                        summary=f"persona_evolve 兼容移除 ({target_cat})",
                        source="self_model_edit",
                        source_scope=str(ctx.stream_id or ""),
                    )
                    return {"ok": bool(res.get("ok", True)), **res}
            return {"ok": False, "error": "未找到匹配的 SELF.md 信念"}
        return {"ok": False, "error": f"不支持的 action: {act}"}

    async def handle_self_model_edit(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        act = str(args.get("action") or "view").strip().lower()
        trusted_writer = bool(ctx.is_owner or ctx.chat_type == "web" or str(ctx.stream_id).startswith("autonomy:"))
        if act == "view":
            st = self_model.state_dict()
            return {
                "ok": True,
                "version": st.get("version"),
                "char_count": st.get("char_count"),
                "char_budget": st.get("char_budget"),
                "locked_sections": st.get("locked_sections"),
                "markdown": st.get("markdown"),
                "beliefs": [
                    {
                        "belief_id": b.get("belief_id"),
                        "section": b.get("section"),
                        "statement": b.get("statement"),
                        "confirmed_count": b.get("confirmed_count", 1),
                    }
                    for b in (st.get("beliefs") or [])
                ],
            }
        if not trusted_writer:
            return {"ok": False, "error": "权限限制：群聊非主人场景不可直接修改活体自我模型 SELF.md，请先用 remember(pool=self_note) 记入短期草稿。"}
        if act == "milestone":
            if self_timeline is None:
                return {"ok": False, "error": "成长时间线未初始化"}
            txt = str(args.get("statement") or args.get("narrative") or "").strip()
            if not txt:
                return {"ok": False, "error": "milestone 需提供 statement"}
            # 成长时间线是注入所有窗口的静态前缀，私域原文写进去同样是外泄
            _gate = await _private_self_write_check(
                txt, trusted=trusted_writer, private_window=str(ctx.chat_type or "") == "private"
            )
            if _gate is not None:
                return _gate
            res = self_timeline.append_self_milestone(txt)
            if not res.get("ok"):
                return {"ok": False, "error": str(res.get("error") or "无法记录里程碑")}
            return {"ok": True, "action": "milestone", **res}
        if act == "rollback":
            if bool(getattr(getattr(config.app, "growth", None), "proposal_review_required", True)):
                return {"ok": False, "error": "已开启 PR 提案审阅制，模型无权直接回滚 SELF.md，请由主人在控制台操作。"}
            ver = int(args.get("version") or 0)
            if ver <= 0:
                return {"ok": False, "error": "请提供有效的整数 version"}
            try:
                st = self_model.rollback(ver, source="planner_tool")
                return {"ok": True, "action": "rollback", "version": st.get("version")}
            except (KeyError, PermissionError) as exc:
                return {"ok": False, "error": str(exc)}
        if act in ("add", "revise", "retire", "reinforce"):
            sec = str(args.get("section") or "identity").strip()
            bid = str(args.get("belief_id") or "").strip()
            stmt = str(args.get("statement") or "").strip()
            trig = str(args.get("trigger") or "").strip()
            evid = [str(x).strip() for x in (args.get("evidence_msg_ids") or []) if str(x).strip()][:8]
            if act in ("revise", "retire", "reinforce") and not bid and stmt:
                for b in self_model.state_dict().get("beliefs") or []:
                    if stmt[:12] in str(b.get("statement") or ""):
                        bid = str(b.get("belief_id") or "")
                        sec = str(b.get("section") or sec)
                        break
            if act in ("revise", "retire", "reinforce") and not bid:
                return {"ok": False, "error": f"{act} 需要提供 belief_id（可先调 action='view' 查看）"}
            delta_item = {
                "op": act,
                "belief_id": bid,
                "section": sec,
                "statement": stmt,
                "trigger": trig,
                "evidence_msg_ids": evid,
            }
            if bool(getattr(getattr(config.app, "growth", None), "proposal_review_required", True)):
                if proposal_store is None:
                    return {"ok": False, "error": "已开启 PR 提案审阅制但提案箱未挂载，拒绝直接覆写 SELF.md。"}
                pr_res = await proposal_store.submit_proposal(
                    kind="self_belief",
                    title=f"自编辑提案 ({act}:{sec})：{(stmt or bid)[:40]}",
                    summary=trig or f"主脑工具 self_model_edit 提交 ({act})",
                    payload={"deltas": [delta_item]},
                    evidence_msg_ids=evid,
                    source="planner_tool",
                    source_scope=str(ctx.stream_id or ""),
                    current_self_md=self_model.render_markdown(),
                )
                if not pr_res.get("ok"):
                    return {"ok": False, "error": str(pr_res.get("reason") or "未通过安全/隐私门禁")}
                return {
                    "ok": True,
                    "action": act,
                    "decision": pr_res.get("decision"),
                    "reason": pr_res.get("reason", ""),
                    "proposal_id": (pr_res.get("proposal") or {}).get("proposal_id", ""),
                    "note": "PR 提案审阅制生效中：已提交至成长提案箱（不会直接覆写 SELF.md），待证据门禁、Critic 与主人确认后生效。",
                }
            res = self_model.apply_deltas(
                [delta_item],
                summary=f"模型自编辑 ({act}:{sec})",
                source="planner_tool",
                # 来源窗口决定这次自我改动要不要过隐私门（私域素材不许把具名细节写进全局前缀）
                source_scope=str(ctx.stream_id or ""),
                private_self_policy=await _private_self_policy(),
                known_names=await _known_person_names(),
                self_name=_bot_self_name(),
                trusted_private=bool(ctx.is_owner),
            )
            if not res.get("changed"):
                return {"ok": False, "error": f"未生效（可能被安全护栏拦截、章节已锁定或内容重复）: {res.get('skipped')}"}
            return {"ok": True, "action": act, "version": res.get("version"), "applied": res.get("applied")}
        return {"ok": False, "error": f"不支持的 action: {act}（可选 view/add/revise/retire/reinforce/milestone/rollback）"}

    return {"handle_self_note_add": handle_self_note_add, "handle_memory_archive_note": handle_memory_archive_note, "handle_persona_evolve": handle_persona_evolve, "handle_self_model_edit": handle_self_model_edit}
