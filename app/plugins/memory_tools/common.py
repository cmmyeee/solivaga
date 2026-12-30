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
from types import SimpleNamespace

_BVID_RE = re.compile(r"BV[0-9A-Za-z]{10}")
# “他原话怎么说的/逐字念一遍”这类要求必须回原始消息，不能拿摘要糊弄
_RAW_TRACE_CUE_RE = re.compile(r"原话|逐字|怎么骂|怎么说的|怎么讲的|第几条|当时怎么")


def _extract_bvids(text: Any) -> set[str]:
    """Pull Bilibili BV ids so re-titled copies of the same video collapse into one pointer."""
    return {m.group(0) for m in _BVID_RE.finditer(str(text or ""))}


def _norm_like(text: Any) -> str:
    return "".join(ch for ch in str(text or "") if ch.isalnum() or "\u4e00" <= ch <= "\u9fff").lower()


def _bigrams(text: Any) -> set[str]:
    clean = _norm_like(text)
    return {clean[i : i + 2] for i in range(len(clean) - 1)} if len(clean) >= 2 else set()

def _not_group(c: ToolContext) -> bool:
    return c.chat_type != "group"

def _autonomy_or_web(c: ToolContext) -> bool:
    return c.stream_id == "autonomy:self" or c.platform == "web"

_BAD_MEMORY_RE = re.compile(
    r"(?:未提供记忆|无法压缩|^\.\.\.$|^……$|刚才让本地\s*DSH|自我进化|"
    r"(?:^|[，。\s])(?:我是)?助手(?:[，。\s]|$)|\.py\b|\.mjs\b|[A-Za-z]:\\)",
    re.IGNORECASE,
)

def build_env(
    *,
    config: ConfigManager,
    vault: MemoryVault,
    indexer: MemoryIndexer,
    self_notes: Any = None,
    artifacts: Any = None,
    persons: Any = None,
    persona_store: Any = None,
    self_timeline: Any = None,
    self_model: Any = None,
    proposal_store: Any = None,
    compaction: Any = None,
    get_onebot: Any = None,
    firewall: Any = None,
    router: Any = None,
    intentions: Any = None,
    on_memory_mutated: Any = None,
) -> SimpleNamespace:
    """Build the per-registration closure dependency object (no module-global state)."""
    def _notify_memory_mutated(
        ids: list[str] | set[str],
        *,
        stream_id: str = "",
        reason: str = "memory_mutated",
    ) -> None:
        if on_memory_mutated is None:
            return
        clean = [str(x).strip() for x in (ids or ()) if str(x or "").strip()]
        if not clean and not stream_id:
            return
        try:
            on_memory_mutated(clean, stream_id=str(stream_id or ""), reason=reason)
        except TypeError:
            try:
                on_memory_mutated(clean)
            except Exception:
                pass
        except Exception:
            pass
    async def _v2_memory_enabled() -> bool:
        # V1 runtime engine is retired: memory tools always take the V2 single-write path.
        return hasattr(indexer, "write_memory")

    async def _private_self_policy() -> str:
        """隐私档位：私域素材能否沉淀进全局自我层（isolated / abstracted / open）。"""
        p = str(getattr(config.app.memory, "private_self_policy", "abstracted") or "abstracted").strip().lower()
        return p if p in ("isolated", "abstracted", "open") else "abstracted"

    async def _known_person_names() -> set[str]:
        """已知人名集合：私域素材沉淀成自我叙事时，点了名的一律拦下。"""
        if persons is None:
            return set()
        try:
            rows = await persons.list_all(limit=120)
        except Exception:
            return set()
        out: set[str] = set()
        for r in rows:
            for nm in (getattr(r, "display_name", "") or "", getattr(r, "canonical_name", "") or ""):
                s = str(nm).strip()
                if len(s) >= 2:
                    out.add(s)
            for al in (getattr(r, "aliases", None) or []):
                s = str(al).split(":")[-1].strip()
                if len(s) >= 2:
                    out.add(s)
            for card in (getattr(r, "group_cards", None) or {}).values():
                s = str(card or "").strip()
                if len(s) >= 2:
                    out.add(s)
        return out

    def _bot_self_name() -> str:
        return str(getattr(getattr(config.app, "persona", None), "name", "") or "")

    async def _private_self_write_check(text: str, *, trusted: bool, private_window: bool) -> dict[str, Any] | None:
        """私域/非主人窗口要把内容写进全局自我层时的统一门禁。

        通过返回 None；被拦返回可直接回给模型的错误 dict。
        三条写入路径（remember self_note / self_note_add / self_model_edit milestone）必须共用它，
        否则任何一条漏网都能把私聊内容灌进所有群聊的系统前缀。
        """
        _psp = await _private_self_policy()
        _trusted = bool(trusted)
        _private_window = bool(private_window)
        if _psp == "open":
            return None
        if not _trusted or _private_window:
            if _psp == "isolated":
                return {
                    "ok": False,
                    "policy": _psp,
                    "error": "当前隐私档位＝完全隔离：私域/非主人窗口不写全局自我层（会注入所有聊天）。"
                             "这一轮请改投 pool=episode 记这里发生的事，或 pool=skip 不写。",
                }
            _ok_txt, _why = sanitize_private_self_text(
                text, self_name=_bot_self_name(), known_names=await _known_person_names()
            )
            if not _ok_txt:
                return {
                    "ok": False,
                    "policy": _psp,
                    "error": f"私域素材写不进全局自我层（{_why}）：改成第一人称、别带原话/人名、别带只有这个窗口知道的时间地点，"
                             "只写「我因此学到或改了什么」。具体事请用 pool=episode。",
                }
        return None

    async def _write_knowledge_memory(
        *,
        topic: str,
        fact: str,
        keywords: str,
        source_scope: str,
        visibility: str,
        importance: float = 0.85,
        overwrite: bool = False,
        stream_id: str = "",
        raw_ref: str = "",
    ) -> str | None:
        """把已核实知识/主动笔记同时写进 V2 统一事件池，并软失效已有的同主题错条。"""
        if not await _v2_memory_enabled():
            return None
        summary = clip_memory_summary(f"{topic}：{fact}", MAX_MEMORY_SUMMARY_CHARS)
        t_bg = _bigrams(topic)
        _mem_cfg = getattr(getattr(config, "app", None), "memory", None)
        unified_open = bool(
            getattr(_mem_cfg, "unified_memory_pool", True)
            and not getattr(_mem_cfg, "strict_group_privacy", False)
        ) if _mem_cfg is not None else True
        supersedes: list[str] = []
        # V3 语义近重优先：直接向向量索引查高相似同类知识条（未就绪时自动回落下方 bigram 检查）
        vec_idx = getattr(indexer, "vector_index", None)
        if vec_idx is not None and hasattr(vec_idx, "document_scores"):
            try:
                cos_map, vec_available = await vec_idx.document_scores(summary)
                if vec_available and cos_map:
                    cos_min = 0.80 if overwrite else 0.85
                    ranked = sorted(
                        ((mid_k, float(sc)) for mid_k, sc in cos_map.items() if float(sc) >= cos_min),
                        key=lambda x: x[1],
                        reverse=True,
                    )[:5]
                    for cid, _sc in ranked:
                        cand_unit = await indexer.get_memory(cid)
                        if cand_unit is None or str(getattr(cand_unit, "status", "") or "") != "active":
                            continue
                        if str(getattr(cand_unit, "category", "") or "") != "knowledge":
                            continue
                        if not unified_open and str(getattr(cand_unit, "visibility", "") or "") != str(visibility or ""):
                            continue
                        if cid not in supersedes:
                            supersedes.append(cid)
                            if len(supersedes) >= 2:
                                break
            except Exception:
                pass
        if len(supersedes) < 2:
            try:
                rows = await indexer.db.fetchall(
                    "SELECT memory_id, summary, visibility FROM memories WHERE category = 'knowledge' "
                    "AND status = 'active' AND legacy = 0 ORDER BY event_ts DESC LIMIT 200"
                )
            except Exception:
                rows = []
            # `overwrite` 只允许**放宽同主题判定的阈值**，绝不能变成"无条件作废最近两条"：
            # 否则一条 `overwrite=true` 的核实会把毫不相干的其它知识、甚至别人的私密知识一起软失效。
            need = 0.35 if overwrite else 0.45
            for r in rows:
                mid_cand = str(r.get("memory_id") or "")
                if not mid_cand or mid_cand in supersedes:
                    continue
                # 严格隔离模式下只动可见域完全相同的条目；统一单脑池下允许跨窗覆盖同主题旧知识
                if not unified_open and str(r.get("visibility") or "") != str(visibility or ""):
                    continue
                s_bg = _bigrams(r.get("summary") or "")
                sim = len(t_bg & s_bg) / (len(t_bg | s_bg) or 1) if (t_bg or s_bg) else 0.0
                bv_hit = bool(_extract_bvids(topic + " " + fact) & _extract_bvids(r.get("summary") or ""))
                same_topic = bv_hit or sim >= need or (bool(t_bg) and t_bg <= s_bg)
                if not same_topic:
                    continue
                supersedes.append(mid_cand)
                if len(supersedes) >= 2:
                    break
        try:
            return await indexer.write_memory(
                summary=summary,
                entities=[topic],
                keywords_aliases=keywords.strip(),
                category="knowledge",
                source_scope=source_scope,
                visibility=visibility,
                stream_id=stream_id,
                thread_id="",
                participants=[],
                addressee_ids=[],
                source_msg_ids=[],
                raw_ref=raw_ref,
                importance=importance,
                supersedes=supersedes,
                allow_cross_stream_supersede=unified_open,
            )
        except Exception as exc:
            # 不静默：调用方会在返回值里带上 memory_error，至少能在工具回执里看到
            raise RuntimeError(f"V2 事件池写入失败: {type(exc).__name__}: {exc}") from exc

    def _memory_visible_here(
        unit: Any,
        ctx: ToolContext,
        *,
        strict_group: bool = False,
        unified: bool = True,
    ) -> bool:
        """与 visibility_clause 口径完全对齐的记忆读写闸门：
        - 公开评论区（public_thread）只认 global；
        - 统一单脑池（unified=True 且 strict_group=False）下全通道互通；
        - 显式严格隔离时退回按窗口与私域校验。
        """
        if unit is None:
            return False
        from app.memory.scopes import scope_is_group, scope_is_public_thread, scope_is_web

        vis = str(getattr(unit, "visibility", "") or "")
        if ctx.chat_type == "public_thread" or scope_is_public_thread(ctx.stream_id):
            return vis == "global"
        if unified and not strict_group:
            return True
        if ctx.is_owner or ctx.chat_type == "web":
            return True
        if vis == "owner_only":
            return False
        if vis.startswith("private:"):
            return ctx.chat_type == "private" and vis == f"private:{ctx.person_id}"
        if vis.startswith("stream:"):
            if vis == f"stream:{ctx.stream_id}":
                return True
            return bool(
                not strict_group
                and ctx.chat_type == "group"
                and (scope_is_group(vis[7:]) or scope_is_web(vis[7:]))
            )
        return True

    def _legacy_visible_here(
        visibility_scope: str,
        source_stream: str,
        ctx: ToolContext,
        *,
        strict_group: bool = False,
    ) -> bool:
        """V1 热记忆 / 线索的可见与改写闸门（与 _memory_visible_here 口径一致）。"""
        scope = str(visibility_scope or "").strip()
        if ctx.is_owner or ctx.chat_type == "web":
            return True
        if scope == "owner_only":
            return False
        if scope == "private_confidential":
            return ctx.chat_type == "private" and bool(ctx.stream_id) and str(source_stream or "") == ctx.stream_id
        if strict_group and ctx.chat_type == "group" and source_stream and str(source_stream) != ctx.stream_id:
            return False
        return True

    async def _try_write_knowledge_memory(**kwargs: Any) -> tuple[str | None, str]:
        """V2 事件池写失败不能拖垮整个工具调用，但也不能静默吞掉——把原因带回给模型。"""
        try:
            return await _write_knowledge_memory(**kwargs), ""
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"[:160]

    return SimpleNamespace(
        config=config,
        vault=vault,
        indexer=indexer,
        self_notes=self_notes,
        artifacts=artifacts,
        persons=persons,
        persona_store=persona_store,
        self_timeline=self_timeline,
        self_model=self_model,
        proposal_store=proposal_store,
        compaction=compaction,
        get_onebot=get_onebot,
        firewall=firewall,
        router=router,
        intentions=intentions,
        on_memory_mutated=on_memory_mutated,
        _notify_memory_mutated=_notify_memory_mutated,
        _v2_memory_enabled=_v2_memory_enabled,
        _private_self_policy=_private_self_policy,
        _known_person_names=_known_person_names,
        _bot_self_name=_bot_self_name,
        _private_self_write_check=_private_self_write_check,
        _write_knowledge_memory=_write_knowledge_memory,
        _memory_visible_here=_memory_visible_here,
        _legacy_visible_here=_legacy_visible_here,
        _try_write_knowledge_memory=_try_write_knowledge_memory,
    )
