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

def build_write_ops_handlers(env):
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

    async def handle_remember(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        pool = str(args.get("pool") or "").strip().lower()
        content = re.sub(r"\s+", " ", str(args.get("content") or "")).strip()
        reason = str(args.get("reason") or "").strip()[:160]
        if not content:
            return {"ok": False, "error": "content 不能为空"}
        if not reason:
            return {"ok": False, "error": "reason 不能为空：用一句话说明为什么选这个池子"}
        route_result: dict[str, Any] | None = None
        async def _log_route(result: dict[str, Any]) -> dict[str, Any]:
            try:
                target = str(result.get("memory_id") or result.get("note_id") or result.get("path") or result.get("ref") or "")
                evidence = [str(x) for x in (args.get("evidence_msg_ids") or []) if str(x).strip()][:8]
                await indexer.db.execute(
                    "INSERT INTO memory_routes(trace_id,pool,reason,content,source_stream,target_ref,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (str(getattr(ctx, "trace_id", "") or ""), pool, reason, clip_memory_summary(content, 800), ctx.stream_id, target,
                     json.dumps(evidence, ensure_ascii=False), int(time.time() * 1000)),
                )
            except Exception:
                pass
            return result

        if pool not in ("knowledge", "episode", "self_note", "intention", "skip"):
            return {
                "ok": False,
                "error": "pool 只能是 knowledge / episode / self_note / intention / skip",
                "pools": {
                    "knowledge": "外部可核对的事实（新闻/论文/技术进展/公开资料）",
                    "episode": "这里真实发生的事、约定、结果",
                    "self_note": "我因为这件事变了什么（判断/习惯/对某人的感觉）",
                    "intention": "尚未闭环的约定、要查的事、以后该跟进的结果",
                    "skip": "看过就够、暂时用不上，什么都不写",
                },
            }
        if pool == "skip":
            return await _log_route({
                "ok": True,
                "pool": "skip",
                "wrote": False,
                "reason": reason or "模型判定无需长期保存",
                "hint": "没写进任何池子是正确的选择：只是看过、听人说过或眼下用不上的东西不该占记忆。",
            })

        # 自检发现的越权面：verified_fact_save 本来对群聊隐藏，而 remember 在群聊可见——
        # 若不设闸，群友就能借 pool=knowledge 往全局知识库投毒（跨群生效）。这里只做权限判定，
        # 不判断内容：知识池 = 主人 / 网页端 / 自主反思，其余窗口一律改投 episode 或 skip。
        trusted_writer = bool(ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:"))
        if pool == "knowledge" and not trusted_writer:
            return {
                "ok": False,
                "pool": "knowledge",
                "error": "知识池只对主人/网页端/自主反思开放（防跨群投毒）。当前窗口请用 pool=episode 记这里发生的事，或用 pool=skip 不写。",
            }

        if pool == "intention":
            if intentions is None:
                return {"ok": False, "pool": "intention", "error": "未完成念头存储未初始化"}
            try:
                due_min = max(0, min(43200, int(args.get("due_minutes") or 0)))
            except (TypeError, ValueError):
                due_min = 0
            item = intentions.add(
                content=content[:220],
                kind=str(args.get("kind") or "chat_followup"),
                target_stream_id=ctx.stream_id,
                due_minutes=due_min,
            )
            return await _log_route({"ok": True, "pool": "intention", "note_id": item.get("intention_id"), "item": item, "routed_reason": reason})

        if pool == "knowledge":
            topic = str(args.get("topic") or "").strip()[:64] or content[:24]
            fact_res = await handle_verified_fact_save(
                {
                    "topic": topic,
                    "fact": content,
                    "source": str(args.get("source") or "").strip() or "自主检索",
                    "keywords": str(args.get("keywords") or "").strip(),
                },
                ctx,
            )
            fact_res["pool"] = "knowledge"
            fact_res["routed_reason"] = reason
            return await _log_route(fact_res)

        if pool == "episode":
            from app.memory.scopes import stream_visibility

            if ctx.chat_type == "web" or ctx.platform == "web":
                # 严格群隐私模式下把 Web 主窗口记为 owner_only（绝不外溢到群聊）；
                # 关闭严格群隐私时写 stream:web:*：群聊与主人私聊可互通记忆，B站公开评论区(public_square)仍物理隔离。
                _mem_cfg = getattr(getattr(config, "app", None), "memory", None)
                strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
                vis = "owner_only" if strict_priv else stream_visibility(ctx.stream_id or "web:main")
                scope_name = "chat"
            elif ctx.chat_type == "private":
                vis = f"private:{ctx.person_id}" if ctx.person_id else "owner_only"
                scope_name = "private"
            elif str(ctx.stream_id).startswith("autonomy:"):
                vis = "owner_only"
                scope_name = "autonomy"
            else:
                vis = stream_visibility(ctx.stream_id) if ctx.stream_id else "owner_only"
                scope_name = "chat"
            ep_summary = clip_memory_summary(content, MAX_MEMORY_SUMMARY_CHARS)
            # 10 分钟同窗口同摘要去重，避免模型连续多次调 remember(pool=episode) 写重复条
            try:
                now_ep_ms = int(time.time() * 1000)
                recent_eps = await indexer.db.fetchall(
                    "SELECT memory_id, summary FROM memories WHERE category = 'episode' AND status = 'active' "
                    "AND stream_id = ? AND event_ts >= ? ORDER BY event_ts DESC LIMIT 20",
                    (ctx.stream_id, now_ep_ms - 600_000),
                )
                new_bg = _bigrams(ep_summary)
                for r in recent_eps or []:
                    old_sum = str(r.get("summary") or "").strip()
                    if not old_sum:
                        continue
                    old_bg = _bigrams(old_sum)
                    sim = (len(new_bg & old_bg) / len(new_bg | old_bg)) if (new_bg and old_bg) else 0.0
                    if old_sum == ep_summary or sim >= 0.70:
                        return await _log_route({
                            "ok": True,
                            "pool": "episode",
                            "deduped": True,
                            "memory_id": str(r["memory_id"]),
                            "visibility": vis,
                            "routed_reason": reason,
                            "hint": "10分钟内同窗口已记过相同事件，已自动去重复用原记录。",
                        })
            except Exception:
                pass
            mid = await indexer.write_memory(
                summary=ep_summary,
                category="episode",
                source_scope=scope_name,
                visibility=vis,
                stream_id=ctx.stream_id,
                participants=[ctx.person_id] if ctx.person_id else [],
                importance=max(0.3, min(1.0, float(args.get("importance") or 0.55))),
            )
            return await _log_route({
                "ok": True,
                "pool": "episode",
                "memory_id": mid,
                "visibility": vis,
                "routed_reason": reason,
                "hint": "这条只当'这里发生过的事'用；要当我自己的转变，另记 self_note。",
            })

        # 独处逛网/主动探索（proactive）不允许直接写全局自我笔记 self_note（P2-09），
        # 避免把外部热点或一时脑洞直接刻进人格层；仅证据复盘（self_evolve）或直聊/主人窗口允许写入。
        if str(ctx.stream_id or "") == "autonomy:self" and str(ctx.trigger_type or "") != "self_evolve":
            return {
                "ok": False,
                "pool": "self_note",
                "error": "独处浏览阶段不直接写自我笔记(self_note)：外部新知请改投 pool='knowledge'，后续想跟进改投 pool='intention'；自我结论由每日复盘统一整理。",
            }

        # 自我层是所有窗口共用的全局前缀：私域/非主人窗口往里写之前必须过隐私档位，
        # 否则群友或陌生人私聊的一句话会出现在每个群的系统提示里（人格投毒 + 私域外泄）。
        _gate = await _private_self_write_check(
            content,
            trusted=bool(ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")),
            private_window=str(ctx.chat_type or "") == "private",
        )
        if _gate is not None:
            return {**_gate, "pool": "self_note"}

        if self_notes is None:
            return {"ok": False, "pool": "self_note", "error": "自我笔记存储未初始化"}
        try:
            res = await self_notes.add_note(
                content,
                weight=float(args.get("weight") or 1.0),
                source_stream=ctx.stream_id,
                max_active=config.app.memory.max_active_self_notes,
                merge_similar=bool(ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:")),
                trigger=str(args.get("trigger") or "").strip(),
                evidence=[str(x) for x in (args.get("evidence_msg_ids") or [])][:8],
                origin_scope=ctx.stream_id,
            )
        except ValueError as exc:
            return {"ok": False, "pool": "self_note", "error": str(exc)}
        return await _log_route({
            "ok": True,
            "pool": "self_note",
            **res,
            "routed_reason": reason,
            "hint": "记的是'我变了什么'；如果这其实是外部资讯，下次请改投 knowledge 或 skip。",
        })

    async def handle_verified_fact_save(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        topic = re.sub(r"\s+", " ", str(args.get("topic") or "")).strip()[:64]
        fact = re.sub(r"\s+", " ", str(args.get("fact") or "")).strip()[:800]
        source = re.sub(r"\s+", " ", str(args.get("source") or "")).strip()[:160]
        keywords = re.sub(r"\s+", " ", str(args.get("keywords") or topic)).strip()[:120]
        fact_date = str(args.get("fact_date") or "").strip()[:24]
        overwrite = bool(args.get("overwrite", False))
        category = str(args.get("category") or "news").strip().lower()
        if category not in {"news", "tech", "meme", "knowledge"}:
            category = "news"
        if len(topic) < 3 or len(fact) < 14:
            return {"ok": False, "error": "topic 或 fact 内容过短，请填写明确完整的一两条事实结论"}
        if not source or source in {"网上", "百度", "搜的", "猜测", "听说", "未知"}:
            return {"ok": False, "error": "必须填写具体的核实来源（如 权威媒体名/官网公告/百科词条/原视频标题），没核实清楚不要存入"}
        if _BAD_MEMORY_RE.search(topic + " " + fact):
            return {"ok": False, "error": "拒绝保存无效占位或内部调试文本"}

        now = int(time.time() * 1000)
        dt = datetime.fromtimestamp(now / 1000)
        date_tag = fact_date or dt.strftime("%Y-%m-%d")
        label = f"[已核实] {topic}"[:72]
        t_bg = _bigrams(topic)
        new_bvids = _extract_bvids(f"{topic} {fact} {source} {keywords}")
        bv_suffix = f" {' '.join(sorted(new_bvids))}" if new_bvids else ""
        merged_keywords = f"{keywords} 已核实 {category} {source[:80]}{bv_suffix}".strip()[:320]
        # Same-source (same BV id) re-titled content used to slip past the label-only similarity check
        # and pile up 3~4 duplicate strength=1.0 pointers that crowded out chat memories.
        v2_on = await _v2_memory_enabled()
        # V2 单写：不再新建 V1 指针，同源合并索引改由 archive/kb/*.md 自身承担；历史指针仍作只读候选。
        candidates: list[tuple[str, str, str, str]] = []
        for p in await indexer.list_pointers(limit=400):
            # 已核实事实永远是 public_shared；不要合并进私聊机密指针（会把别人档案的正文
            # 覆写掉、并把 frontmatter 的 scope 降级成公开）。
            if p.visibility_scope != "public_shared":
                continue
            candidates.append(
                (str(p.fuzzy_label or ""), str(p.keywords or ""), str(p.file_ref or ""), str(p.pointer_id or ""))
            )
        if v2_on:
            for kb_ref in vault.list_files("archive/kb")[:400]:
                try:
                    kb_meta, _kb_unused = vault.read_markdown(kb_ref, max_chars=0)
                except Exception:
                    continue
                if str(kb_meta.get("visibility_scope") or "public_shared") != "public_shared":
                    continue
                candidates.append(
                    (str(kb_meta.get("label") or ""), str(kb_meta.get("keywords") or ""), kb_ref, "")
                )
        for p_label, p_keywords, p_ref, p_pid in candidates:
            if not p_ref:
                continue
            p_topic = p_label.replace("[已核实]", "").strip()
            p_bg = _bigrams(p_topic)
            bg_sim = len(t_bg & p_bg) / (len(t_bg | p_bg) or 1) if (t_bg or p_bg) else 0.0
            contain_sim = len(t_bg & p_bg) / (min(len(t_bg), len(p_bg)) or 1) if (t_bg and p_bg) else 0.0
            hay = f"{p_label} {p_keywords} {p_ref}"
            same_source = bool(new_bvids and (new_bvids & _extract_bvids(hay)))
            if not (
                same_source
                or (p_label and p_label == label)
                or (p_label and topic in p_label)
                or (p_topic and p_topic in topic)
                or bg_sim >= 0.45
                or contain_sim >= 0.75
            ):
                continue
            old_meta: dict[str, Any] = {}
            old_body = ""
            if overwrite:
                detail_md = (
                    f"# {label}\n\n"
                    f"- 分类: {category}\n"
                    f"- 事实日期: {date_tag}\n"
                    f"- 核实来源: {source}\n\n"
                    f"## 核实要点（已更正更新）\n\n{fact}\n"
                )
            else:
                # 合并更新：同一来源只保留一条指针，新要点并入同一份档案，避免重复堆砌。
                try:
                    old_meta, old_body = vault.read_markdown(p_ref, max_chars=0)
                except Exception:
                    old_meta, old_body = {}, ""
                if fact and fact not in old_body:
                    old_body = (old_body.rstrip() + f"\n\n## 同源补充（{date_tag}）\n\n{fact}\n").strip()
                detail_md = old_body or f"# {p_label}\n\n## 核实要点\n\n{fact}\n"
                p_bvids = _extract_bvids(hay)
                merged_keywords = f"{p_keywords} {keywords} {category}{bv_suffix or (' ' + ' '.join(sorted(p_bvids)) if p_bvids else '')}".strip()[:320]
            vault.write_markdown(
                p_ref,
                {
                    "event_date": date_tag if overwrite else (old_meta.get("event_date") or date_tag),
                    "source_stream": ctx.stream_id or "verified_knowledge",
                    "visibility_scope": "public_shared" if overwrite else (old_meta.get("visibility_scope") or "public_shared"),
                    "keywords": merged_keywords,
                    "category": category,
                    "verified_source": source,
                    "label": label if overwrite else (old_meta.get("label") or p_label),
                },
                detail_md,
            )
            mem_id, mem_err = await _try_write_knowledge_memory(
                topic=topic,
                fact=fact,
                keywords=merged_keywords,
                source_scope="autonomy",
                visibility="global",
                importance=0.85,
                overwrite=overwrite,
                stream_id=ctx.stream_id,
                raw_ref=p_ref,
            )
            if p_pid and not v2_on:
                await indexer.update_pointer(
                    p_pid,
                    fuzzy_label=label if overwrite else p_label,
                    keywords=merged_keywords,
                    importance=0.85,
                )
            return {
                "ok": True,
                "deduped": True,
                "merged": not overwrite,
                "same_source": same_source,
                "updated": overwrite,
                "pointer_id": p_pid or None,
                "ref": p_ref,
                "label": label if overwrite else p_label,
                "memory_id": mem_id,
                **({"memory_error": mem_err} if mem_err else {}),
            }
        if v2_on:
            # V2 单写：事实档案落稳定路径 archive/kb/，同源合并靠目录扫描而不是 V1 指针
            slug_src = " ".join(sorted(new_bvids)) if new_bvids else topic
            slug = "".join(ch for ch in slug_src if ch.isalnum())[:32] or "fact"
            rel_ref = f"archive/kb/{slug}.md"
            try:
                vault.read_markdown(rel_ref, max_chars=0)
                rel_ref = f"archive/kb/{slug}-{uuid.uuid4().hex[:6]}.md"
            except FileNotFoundError:
                pass
            except Exception:
                rel_ref = f"archive/kb/{slug}-{uuid.uuid4().hex[:6]}.md"
        else:
            rel_ref = f"archive/{dt.strftime('%Y-%m')}/{dt.strftime('%Y-%m-%d')}_fact_{uuid.uuid4().hex[:8]}.md"
        detail_md = (
            f"# {label}\n\n"
            f"- 分类: {category}\n"
            f"- 事实日期: {date_tag}\n"
            f"- 核实来源: {source}\n\n"
            f"## 核实要点\n\n{fact}\n"
        )
        vault.write_markdown(
            rel_ref,
            {
                "event_date": date_tag,
                "source_stream": ctx.stream_id or "verified_knowledge",
                "visibility_scope": "public_shared",
                "keywords": merged_keywords,
                "category": category,
                "verified_source": source,
                "label": label,
            },
            detail_md,
        )
        mem_id, mem_err = await _try_write_knowledge_memory(
            topic=topic,
            fact=fact,
            keywords=merged_keywords,
            source_scope="autonomy",
            visibility="global",
            importance=0.85,
            overwrite=overwrite,
            stream_id=ctx.stream_id,
            raw_ref=rel_ref,
        )
        ptr_id: str | None = None
        return {
            "ok": True,
            "pointer_id": ptr_id,
            "ref": rel_ref,
            "label": label,
            "memory_id": mem_id,
            **({"memory_error": mem_err} if mem_err else {}),
        }

    return {"handle_remember": handle_remember, "handle_verified_fact_save": handle_verified_fact_save}
