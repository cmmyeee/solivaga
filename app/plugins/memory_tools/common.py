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
from app.memory.vault import MemoryVault
from app.policy import (
    memory_unit_visible,
    policy_for,
    resolve_privacy_mode,
    resolve_surface,
)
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
    return resolve_surface(c) == "autonomy_solo" or policy_for(c).can_use_owner_tools


def is_privileged_memory_writer(ctx: ToolContext) -> bool:
    """Owner/global writer capability without trusting a group owner as private."""
    policy = policy_for(ctx)
    return bool(
        policy.can_use_owner_tools
        or policy.surface == "autonomy_solo"
    )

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
    artifacts: Any = None,
    persons: Any = None,
    self_timeline: Any = None,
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
        mode = resolve_privacy_mode(
            unified_memory_pool=bool(unified), strict_group_privacy=bool(strict_group)
        )
        return memory_unit_visible(unit, ctx, privacy_mode=mode)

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
        artifacts=artifacts,
        persons=persons,
        self_timeline=self_timeline,
        compaction=compaction,
        get_onebot=get_onebot,
        firewall=firewall,
        router=router,
        intentions=intentions,
        on_memory_mutated=on_memory_mutated,
        _notify_memory_mutated=_notify_memory_mutated,
        _v2_memory_enabled=_v2_memory_enabled,
        _write_knowledge_memory=_write_knowledge_memory,
        _memory_visible_here=_memory_visible_here,
        _try_write_knowledge_memory=_try_write_knowledge_memory,
        is_privileged_memory_writer=is_privileged_memory_writer,
    )
