"""Memory tool registrations - Phase 5 package split.

The public entrypoint is register_memory_tools(...) (same signature as before).
All closures are created per call via common.build_env; no module-global runtime.
"""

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

from .common import (
    _BAD_MEMORY_RE, _BVID_RE, _RAW_TRACE_CUE_RE, _autonomy_or_web, _bigrams,
    _extract_bvids, _norm_like, _not_group, build_env,
)
from .search import build_search_handlers
from .history import build_history_handlers
from .write_ops import build_write_ops_handlers
from .memory_mutations import build_memory_mutations_handlers
from .self_ops import build_self_ops_handlers


def register_memory_tools(
    registry: ToolRegistry,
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
) -> None:
    env = build_env(
        config=config, vault=vault, indexer=indexer, self_notes=self_notes,
        artifacts=artifacts, persons=persons, persona_store=persona_store,
        self_timeline=self_timeline, self_model=self_model,
        proposal_store=proposal_store, compaction=compaction,
        get_onebot=get_onebot, firewall=firewall, router=router,
        intentions=intentions, on_memory_mutated=on_memory_mutated,
    )

    handlers = {}
    handlers.update(build_search_handlers(env))
    handlers.update(build_history_handlers(env))
    handlers.update(build_write_ops_handlers(env))
    handlers.update(build_memory_mutations_handlers(env))
    handlers.update(build_self_ops_handlers(env))

    handle_memory_search = handlers["handle_memory_search"]
    handle_memory_open = handlers["handle_memory_open"]
    handle_chat_history_read = handlers["handle_chat_history_read"]
    handle_remember = handlers["handle_remember"]
    handle_self_note_add = handlers["handle_self_note_add"]
    handle_verified_fact_save = handlers["handle_verified_fact_save"]
    handle_memory_correct = handlers["handle_memory_correct"]
    handle_memory_archive_note = handlers["handle_memory_archive_note"]
    handle_memory_forget = handlers["handle_memory_forget"]
    handle_person_note_update = handlers["handle_person_note_update"]
    handle_persona_evolve = handlers["handle_persona_evolve"]
    handle_self_model_edit = handlers["handle_self_model_edit"]
    handle_context_compact = handlers["handle_context_compact"]

    registry.register(
        ToolSpec(
            name="memory_search",
            description="主动检索长期记忆事件库与自我心得。聊到过往经历、约定、某人旧事或不确定以前有没有聊过时调用；要核对逐字聊天记录请用 chat_history_read。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词或自然语言问题（如 '以撒 模组 BGM'、'上次聊的显卡'）",
                    },
                    "person": {
                        "type": "string",
                        "description": "可选，按人物过滤（直接填群昵称/称呼或 person_id 均可）",
                    },
                    "person_id": {"type": "string", "description": "可选，person 的兼容别名"},
                    "days_ago": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 365,
                        "description": "可选，只查最近 N 天内的记忆",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "返回条数，默认 5",
                    },
                    "include_quotes": {
                        "type": "boolean",
                        "description": "是否附带关联原话片段（默认 true）",
                    },
                },
                "required": ["query"],
            },
            handler=handle_memory_search,
            category="memory",
            read_only=True,
            timeout_sec=15.0,
        )
    )

    registry.register(
        ToolSpec(
            name="memory_open",
            description="按 ref 打开记忆档案或压缩日记正文（支持 offset 翻页）。",
            parameters={
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "max_chars": {"type": "integer", "minimum": 200, "maximum": 4000},
                },
                "required": ["ref"],
            },
            handler=handle_memory_open,
            category="memory",
            deferred=True,
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="chat_history_read",
            description="翻原始聊天记录：关键词/发言人/时间/msg_id 或跨窗口。",
            parameters={
                "type": "object",
                "properties": {
                    "stream_id": {"type": "string"},
                    "stream_hint": {"type": "string", "description": "群名或好友名模糊匹配"},
                    "msg_id": {"type": "string", "description": "读单条消息，支持当前窗口 #N 或真实 msg_id"},
                    "around_msg_id": {"type": "string", "description": "查某条消息前后上下文（支持 #N 或 msg_id）"},
                    "before_msg_id": {"type": "string", "description": "翻某条消息之前更早的记录"},
                    "minutes_ago": {"type": "integer", "description": "查最近 N 分钟的记录"},
                    "since_time": {"type": "string", "description": "起始时间如 '14:30' 或 '12-28 20:00'"},
                    "query": {"type": "string", "description": "关键词筛选"},
                    "sender": {"type": "string", "description": "按发言人昵称筛选"},
                    "limit": {"type": "integer", "description": "返回条数(默认12)"},
                },
            },
            handler=handle_chat_history_read,
            category="memory",
            autonomy_deferred=True,
            read_only=True,
        )
    )

    registry.register(
        ToolSpec(
            name="remember",
            description=(
                "仅将值得长期保留的重要信息分池存档（普通闲聊无需调用）："
                "knowledge=可核对外部事实(需 topic/source，仅主人/网页/独处可用，群聊请改用 episode)；"
                "episode=此处真实经历与约定；"
                "self_note=自身真实认知变化(需 trigger，禁带他人私聊隐私)；intention=未闭环约定/待办；skip=自检放弃。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pool": {"type": "string", "enum": ["knowledge", "episode", "self_note", "intention", "skip"]},
                    "content": {"type": "string"},
                    "reason": {"type": "string", "description": "选池理由<=60字"},
                    "topic": {"type": "string"},
                    "source": {"type": "string"},
                    "keywords": {"type": "string"},
                    "kind": {"type": "string", "enum": ["chat_followup", "explore", "evolution_idea", "reminder"]},
                    "due_minutes": {"type": "integer", "minimum": 0, "maximum": 43200},
                    "importance": {"type": "number", "minimum": 0.3, "maximum": 1.0},
                    "weight": {"type": "number", "minimum": 0.5, "maximum": 2.0},
                    "trigger": {"type": "string", "description": "self_note 必填起因"},
                    "evidence_msg_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["pool", "content", "reason"],
            },
            handler=handle_remember,
            category="memory",
            deferred=True,
            autonomy_core=True,
        )
    )

    if self_notes is not None:
        registry.register(
            ToolSpec(
                name="self_note_add",
                description="整理自我笔记（list/update/delete/milestone；新增认知用 remember(pool=self_note)）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["add", "list", "update", "delete", "milestone"]},
                        "note_id": {"type": "string"},
                        "narrative": {"type": "string"},
                        "weight": {"type": "number", "minimum": 0.5, "maximum": 2.0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 40},
                        "trigger": {"type": "string"},
                        "evidence_msg_ids": {"type": "array", "items": {"type": "string"}},
                    },
                },
                handler=handle_self_note_add,
                category="memory",
                context_filter=_not_group,
                deferred=True,
                autonomy_core=False,
            )
        )

    registry.register(
        ToolSpec(
            name="verified_fact_save",
            description="保存经核实的真实新闻、知识或梗出处（须有明确来源，禁存未核实传闻）。",
            parameters={
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "标题<=30字"},
                    "fact": {"type": "string", "description": "客观要点1~3句"},
                    "source": {"type": "string", "description": "明确来源/网址"},
                    "fact_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "category": {"type": "string", "enum": ["news", "tech", "meme", "knowledge"]},
                    "keywords": {"type": "string"},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["topic", "fact", "source"],
            },
            handler=handle_verified_fact_save,
            category="memory",
            # 已由统一入口 remember(pool="knowledge") 接管，不再重复暴露给 Planner（直接 execute 仍向后兼容）
            context_filter=lambda _c: False,
            deferred=True,
            autonomy_core=True,
        )
    )

    registry.register(
        ToolSpec(
            name="memory_correct",
            description="纠错/删除记错的记忆；群友指正时直接改，target_type=memory。",
            parameters={
                "type": "object",
                "properties": {
                    "target_type": {"type": "string", "description": "memory|hot_episode|pointer|self_note|expression"},
                    "action": {"type": "string", "description": "replace|delete"},
                    "target_id": {"type": "string"},
                    "match_query": {"type": "string"},
                    "corrected_text": {"type": "string"},
                },
                "required": ["target_type", "action"],
            },
            handler=handle_memory_correct,
            category="memory",
            deferred=True,
        )
    )

    registry.register(
        ToolSpec(
            name="memory_archive_note",
            description="把值得长期记住的事件写入原文档案并建索引。",
            parameters={
                "type": "object",
                "properties": {
                    "fuzzy_label": {"type": "string", "description": "简短标题<=30字"},
                    "detail": {"type": "string"},
                    "keywords": {"type": "string"},
                    "importance": {"type": "number", "minimum": 0.3, "maximum": 1.0},
                },
                "required": ["fuzzy_label", "detail"],
            },
            handler=handle_memory_archive_note,
            category="memory",
            # 已由统一入口 remember(pool="episode") 接管，不再重复暴露给 Planner（直接 execute 仍向后兼容）
            context_filter=lambda _c: False,
            deferred=True,
        )
    )

    registry.register(
        ToolSpec(
            name="memory_forget",
            description="清理过期或错误记忆（传对应 ID 或 ref）。",
            parameters={
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string"},
                    "pointer_id": {"type": "string"},
                    "episode_id": {"type": "string"},
                    "note_id": {"type": "string"},
                    "pattern_id": {"type": "string"},
                    "ref": {"type": "string"},
                },
            },
            handler=handle_memory_forget,
            category="memory",
            context_filter=_not_group,
            deferred=True,
        )
    )

    if persons is not None:
        registry.register(
            ToolSpec(
                name="person_note_update",
                description="修订某人的印象/性格标签或机器人标记（person_id 或昵称均可）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "person_id": {"type": "string"},
                        "person_name": {"type": "string"},
                        "is_bot": {"type": "boolean"},
                        "short_gist": {"type": "string"},
                        "action": {"type": "string", "enum": ["add", "replace", "delete", "reinforce"]},
                        "fact_id": {"type": "string"},
                        "fact_tag": {"type": "string", "enum": ["性格", "身份", "偏好", "禁忌", "规则", "称呼", "特征"]},
                        "old_fact_match": {"type": "string"},
                        "append_fact": {"type": "string"},
                    },
                },
                handler=handle_person_note_update,
                category="memory",
                deferred=True,
            )
        )

    if persona_store is not None:
        registry.register(
            ToolSpec(
                name="persona_evolve",
                description="自我认知与次级性格/语风演化（带宪法审校与回滚，禁写客服检讨/SOP）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "update", "remove", "propose", "approve_proposal", "reject_proposal", "list", "rollback"],
                        },
                        "category": {
                            "type": "string",
                            "enum": [
                                "self_understanding",
                                "speaking_habits",
                                "voice_demos",
                                "avoid_tics",
                                "interests",
                                "attitude_notes",
                                "self_boundaries",
                            ],
                        },
                        "trait": {"type": "string", "description": "精炼短句或 remove 关键词"},
                        "reason": {"type": "string"},
                        "proposal_id": {"type": "string"},
                        "version": {"type": "integer"},
                    },
                    "required": ["action"],
                },
                handler=handle_persona_evolve,
                category="memory",
                # SELF.md（self_model_edit）启用后不再把旧 7 抽屉 persona_evolve 重复暴露给 Planner
                context_filter=(lambda _c: False) if self_model is not None else _not_group,
                deferred=True,
            )
        )

    if self_model is not None:
        registry.register(
            ToolSpec(
                name="self_model_edit",
                description="查看或增量修改活体自我模型 SELF.md（view/add/revise/retire/reinforce/milestone/rollback）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["view", "add", "revise", "retire", "reinforce", "milestone", "rollback"]},
                        "section": {"type": "string", "enum": ["identity", "interests_and_life", "social_resonance", "voice_awareness"]},
                        "belief_id": {"type": "string"},
                        "statement": {"type": "string"},
                        "trigger": {"type": "string"},
                        "evidence_msg_ids": {"type": "array", "items": {"type": "string"}},
                        "version": {"type": "integer"},
                    },
                    "required": ["action"],
                },
                handler=handle_self_model_edit,
                category="memory",
                context_filter=_not_group,
                deferred=True,
                autonomy_core=False,
            )
        )

    if compaction is not None:
        registry.register(
            ToolSpec(
                name="context_compact",
                description="查看上下文水位或触发旧对话压缩成日记。",
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["status", "compact_now"]},
                        "stream_id": {"type": "string"},
                    },
                    "required": ["action"],
                },
                handler=handle_context_compact,
                category="memory",
                context_filter=_autonomy_or_web,
                deferred=True,
            )
        )
