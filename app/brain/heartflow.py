
import asyncio
import json
import random
import re
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable
import logging

logger = logging.getLogger(__name__)

from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.guard.delivery_guard import DeliveryGuard
from app.memory.consolidator import MemoryConsolidator
from app.memory.person_store import PersonStore
from app.memory.recall import MemoryRecall
from app.plugins.registry import ToolContext
from app.schemas import (
    DeliveryReceipt,
    PlannerDecision,
    SelfState,
    SpeechPlan,
    TriggerType,
    UnifiedMessageEvent,
    format_msg_time,
)
from app.sensory.stream_manager import StreamManager
from .delivery import (
    DeliveryContext,
    _strip_ai_corner_brackets,
    deliver_meme_direct as _deliver_meme_direct_impl,
    deliver_plans,
    typing_sleep_remaining,
)
from .global_glance import build_global_recent_notes
from .quote_resolver import _fallback_resolve_quotes, extend_quote_map_with_nested
from .hot_session import HotSessionManager
from .autonomy_runner import AutonomyRunnerMixin
from .autonomy_runner import autonomy_backoff_factor, autonomy_zero_token_reason, is_sleep_consolidate_due  # noqa: F401
from .turn_ingress import TurnIngressMixin
from .turn_context import TurnContextMixin, planner_effective_vision
from .turn_completion import TurnCompletionMixin
from .turn_ingress import merge_pending_focus, repeat_candidate, repeater_hit  # noqa: F401
from .planner import CognitivePlanner
from .prompt_builder import PromptBuilder
from .prompt_types import TurnPromptInput
from .self_core import SelfCore
from .reflection import SelfReflectionEngine
from .thread_graph import extract_quote_ids
from app.llm.router import llm_flow_scope

SendHandler = Callable[..., Awaitable[DeliveryReceipt]]
MemeSendHandler = Callable[..., Awaitable[DeliveryReceipt]]
BroadcastFn = Callable[[str, dict[str, Any]], Awaitable[None]]


def should_force_must_reply(trigger_type: str, focus_is_bot: bool) -> bool:
    """Only the web console direct chat is best-effort forced to answer.

    Private QQ/channel DMs keep the model's normal silence right; no sticker counting override.
    """
    return str(trigger_type or "") == "web_chat" and not bool(focus_is_bot)

# 复读机只对无点名、无媒体/链接的短句生效。


# ---------------------------------------------------------------- 0-Token 复读机


# 正文里的 @ 名：OneBot 渲染成 [@某人]，入站净化会把伪造的方括号降级成〔@某人〕，两种都要认；
# 用来判断「这条到底在跟谁说话」。
_AT_NAME_RE = re.compile(r"[\[〔]@([^\]〕\s]{1,24})[\]〕]")


class HeartFlowEngine(AutonomyRunnerMixin, TurnIngressMixin, TurnContextMixin, TurnCompletionMixin):
    """Unified single-ego asynchronous consciousness loop."""

    def __init__(
        self,
        *,
        config: ConfigManager,
        self_core: SelfCore,
        streams: StreamManager,
        persons: PersonStore,
        recall: MemoryRecall,
        prompt_builder: PromptBuilder,
        planner: CognitivePlanner,
        consolidator: MemoryConsolidator,
        firewall: ContentFirewall,
        guard: DeliveryGuard,
        send_handlers: dict[str, SendHandler],
        meme_handlers: dict[str, MemeSendHandler] | None = None,
        react_handlers: dict[str, Any] | None = None,
        meme_vault: Any = None,
        memewiki: Any = None,
        intentions: Any = None,
        compaction: Any = None,
        broadcast: BroadcastFn | None = None,
        recent_mentions: dict[str, float] | None = None,
        image_cache: Any = None,
        self_model: Any = None,
        self_notes: Any = None,
        persona_store: Any = None,
        channel_manager: Any = None,
        proposal_store: Any = None,
        skill_store: Any = None,
        on_log: Callable[[str, str, str], None] | None = None,
        on_memories_written: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.self_core = self_core
        self.streams = streams
        self.persons = persons
        self.recall = recall
        self.prompt_builder = prompt_builder
        self.planner = planner
        self.consolidator = consolidator
        self.firewall = firewall
        self.guard = guard
        self.send_handlers = send_handlers
        self.meme_handlers = meme_handlers or {}
        self.react_handlers = react_handlers or {}
        self.channel_manager = channel_manager
        self.proposal_store = proposal_store
        self.skill_store = skill_store
        self.meme_vault = meme_vault
        self.memewiki = memewiki
        self.intentions = intentions
        self.compaction = compaction
        planner_router = getattr(planner, "router", None)
        self.broadcast = broadcast
        self.recent_mentions = recent_mentions if recent_mentions is not None else {}
        self.image_cache = image_cache
        self.self_model = self_model
        self.on_log = on_log
        self.on_memories_written = on_memories_written
        self.reflection = SelfReflectionEngine(
            streams=streams,
            db=getattr(streams, "db", None),
            router=planner_router,
            planner=planner,
            tools=getattr(planner, "tools", None),
            self_model=self_model,
            self_notes_store=self_notes,
            persona_store=persona_store,
            proposal_store=proposal_store,
            config=config,
            on_log=on_log,
        )

        self._state_lock = asyncio.Lock()
        self._autonomy_lock = asyncio.Lock()
        # 睡眠整合专用锁：定时循环与 WebUI 手动触发共用，避免两路并发写 SELF.md。
        self._sleep_lock = asyncio.Lock()
        self._stream_turn_locks: dict[str, asyncio.Lock] = {}
        self._stream_send_locks: dict[str, asyncio.Lock] = {}
        self._stream_compaction_locks: dict[str, asyncio.Lock] = {}
        # 只装「还在 sleep 的防抖任务」：新消息到达时可以安全取消它（还没开始想）。
        self._debounce_tasks: dict[str, asyncio.Task[None]] = {}
        # 已经开始跑的心流回合（每窗口至多一个在跑）：只受关闭流程取消，绝不被新消息打断，
        # 否则会杀掉正在思考/正在投递的那一轮（表现为「消息不回」或半截回复）。
        self._turn_tasks: dict[str, asyncio.Task[None]] = {}
        # 回合进行中又来了新消息：登记一次「收尾后再补一轮」，避免连发 N 条排队 N 次完整 LLM。
        self._turn_again: dict[str, bool] = {}
        # A022：回合收尾后的后台压缩任务（同一窗口只挂一个）
        self._compaction_tasks: dict[str, asyncio.Task[None]] = {}
        # A022：连续 silent 的自主回合计数，用于间隔退避
        self._autonomy_silent_streak: int = 0
        self._pending_direct_meta: dict[str, dict[str, Any]] = {}
        # trace_id -> {msg_id, reason}：本轮触发来源，写 thought_traces 时回填。
        self._trace_origin: dict[str, dict[str, str]] = {}
        self._consolidate_task: asyncio.Task[None] | None = None
        self._autonomy_task: asyncio.Task[None] | None = None
        self._active_autonomy_exec: asyncio.Task[Any] | None = None
        self._urgent_Waiters: int = 0
        self._active_chat_turns: int = 0
        self._unreplied_proactive: dict[str, int] = {}
        self._last_followup_spoke_at: dict[str, int] = {}
        self._repeat_count = 0
        self.hot_sessions = HotSessionManager(config)
        self._repeat_window: dict[str, list[dict[str, Any]]] = {}
        self._repeat_cooldown: dict[str, int] = {}
        self._repeat_rng = random.Random()
        self._delivery_ctx = DeliveryContext(
            config=self.config,
            guard=self.guard,
            streams=self.streams,
            persons=self.persons,
            self_core=self.self_core,
            channel_manager=self.channel_manager,
            send_handlers=self.send_handlers,
            meme_handlers=self.meme_handlers,
            react_handlers=self.react_handlers,
            meme_vault=self.meme_vault,
            _stream_send_locks=self._stream_send_locks,
            _record_trace=self._record_trace,
            _emit=self._emit,
            _log=self._log,
        )
        self._running = False

    def stats(self) -> dict[str, int]:
        """给控制台看的运行计数。"""
        return {
            "repeater_count": int(self._repeat_count),
            "repeat_cooldown_streams": len(self._repeat_cooldown),
        }

    @staticmethod
    def _get_stream_lock(pool: dict[str, asyncio.Lock], stream_id: str) -> asyncio.Lock:
        lock = pool.get(stream_id)
        if lock is None:
            lock = asyncio.Lock()
            pool[stream_id] = lock
        return lock

    async def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.broadcast is not None:
            try:
                await self.broadcast(event_type, payload)
            except Exception as exc:
                self._log("debug", f"广播回调失败：{type(exc).__name__}")

    def _log(self, level: str, message: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(level, "heartflow", message)
            except Exception as exc:
                logger.debug("on_log 回调失败：%s", type(exc).__name__)

    def _notify_memories_written(self, res: Any) -> None:
        """只在整编真的新增了长期记忆时唤醒向量维护；日记/热窗不触发补算。"""
        if not isinstance(res, dict):
            return
        try:
            written = int(res.get("memories") or res.get("hot_added") or 0)
        except (TypeError, ValueError):
            written = 0
        if written <= 0:
            return
        callback = getattr(self, "on_memories_written", None)
        if callback is None:
            return
        try:
            callback()
        except Exception as exc:
            self._log("debug", f"向量维护唤醒回调失败：{type(exc).__name__}: {exc}")

    def _qq_adapter_ref(self) -> Any:
        for pool in (getattr(self, "react_handlers", None) or {}, getattr(self, "send_handlers", None) or {}):
            fn = pool.get("qq")
            adapter = getattr(fn, "__self__", None) if fn is not None else None
            if adapter is not None:
                return adapter
        return None

    def _trigger_online_status_sync(self) -> None:
        """Layer 0-C: non-blocking low-frequency QQ online-status sync from current mood/quiet state."""
        adapter = self._qq_adapter_ref()
        fn = getattr(adapter, "sync_mood_online_status", None)
        if not callable(fn):
            return
        state = getattr(self.self_core, "state", None)
        mood_label = str(getattr(state, "mood_label", "") or "")
        quiet = False
        try:
            from app.guard.quiet_hours import is_quiet_hour

            g = self.config.app.guard
            quiet = bool(g.quiet_hours_enabled and is_quiet_hour(g.quiet_start_hour, g.quiet_end_hour))
        except Exception:
            quiet = False
        try:
            task = asyncio.create_task(fn(mood_label, quiet_sleeping=quiet))
            bg = getattr(self, "_bg_tasks", None)
            if isinstance(bg, set):
                bg.add(task)
                task.add_done_callback(bg.discard)
        except Exception as exc:
            self._log("debug", f"在线状态同步触发失败：{type(exc).__name__}")

    def _count_bot_exchange_turns(
        self,
        recent_messages: list[dict[str, Any]],
        person_id: str,
        *,
        now_ms: int | None = None,
    ) -> int:
        """统计近期与同一群内机器人连续你来我往的拍数（仅作上下文提醒，不做硬编码上限拦截）。"""
        if not person_id or not recent_messages:
            return 0
        hf_cfg = self.config.app.heartflow
        cooldown_ms = max(60, int(hf_cfg.pingpong_cooldown_sec or 600)) * 1000
        now_ts = int(now_ms if now_ms is not None else int(time.time() * 1000))
        self_turns = 0
        prev_was_self = False
        for m in reversed(recent_messages[-18:]):
            mts = int(m.get("created_at") or 0)
            if mts and now_ts - mts > cooldown_ms:
                break
            pid = str(m.get("person_id") or "")
            is_self = bool(m.get("is_self")) or pid == "SELF"
            if is_self:
                if not prev_was_self:
                    self_turns += 1
                prev_was_self = True
            elif pid == person_id:
                prev_was_self = False
            else:
                break
        return self_turns

    async def _record_self_message(
        self,
        stream: Any,
        text: str,
        *,
        msg_id: str = "",
        emit_text: str = "",
        raw_meta: dict[str, Any] | None = None,
        extra_emit: dict[str, Any] | None = None,
    ) -> UnifiedMessageEvent:
        return await self._delivery_ctx._record_self_message(
            stream,
            text,
            msg_id=msg_id,
            emit_text=emit_text,
            raw_meta=raw_meta,
            extra_emit=extra_emit,
        )

    async def _record_trace(
        self,
        *,
        trace_id: str,
        stream_id: str,
        trigger_type: TriggerType,
        decision: str,
        compressor_out: str = "",
        recalled_refs: list[str] | None = None,
        used_refs: list[str] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        planner_out: str = "",
        expressor_out: str = "",
        emit_payload: dict[str, Any] | None = None,
    ) -> None:
        origin = self._trace_origin.get(trace_id) or {}
        await self.streams.record_thought_trace(
            trace_id=trace_id,
            stream_id=stream_id,
            trigger_type=trigger_type,
            trigger_msg_id=str(origin.get("msg_id") or ""),
            trigger_reason=str(origin.get("reason") or ""),
            compressor_out=compressor_out,
            recalled_refs=recalled_refs or [],
            used_refs=used_refs or [],
            tool_calls=tool_calls or [],
            planner_out=planner_out,
            expressor_out=expressor_out,
            decision=decision,
        )
        if emit_payload is not None:
            await self._emit("thought_trace", {"trace_id": trace_id, "stream_id": stream_id, "decision": decision, **emit_payload})

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self.self_core.load()
        self._consolidate_task = asyncio.create_task(self._consolidate_loop())
        self._autonomy_task = asyncio.create_task(self._autonomy_loop())
        self._sleep_task = asyncio.create_task(self._sleep_consolidate_loop())

    async def stop(self) -> None:
        self._running = False
        pending = list(self._debounce_tasks.values())
        for t in pending:
            t.cancel()
        # 已经开始跑的回合不再挂在 _debounce_tasks 里，单独收口（关闭是唯一会取消它们的地方）。
        pending += [t for t in self._turn_tasks.values() if not t.done()]
        self._turn_again.clear()
        if pending:
            # 先把在飞的回合收尾再让上层 db.close()，否则它们恢复时会撞上已关闭的连接。
            await asyncio.gather(*pending, return_exceptions=True)
        self._debounce_tasks.clear()
        self._turn_tasks.clear()
        compaction_pending = list(self._compaction_tasks.values())
        for t in compaction_pending:
            t.cancel()
        if compaction_pending:
            await asyncio.gather(*compaction_pending, return_exceptions=True)
        self._compaction_tasks.clear()
        for t in (self._consolidate_task, self._autonomy_task, getattr(self, "_sleep_task", None)):
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception) as exc:
                    self._log("debug", f"停止时等待任务失败：{type(exc).__name__}")

    async def process_stream_turn(
        self,
        stream_id: str,
        *,
        trigger_type: TriggerType,
        direct_sender_uid: str = "",
        direct_person_id: str = "",
        direct_is_owner: bool = False,
        direct_is_bot: bool = False,
        direct_is_explicit_at: bool | None = None,
        direct_addressee: str = "",
        direct_trigger_reason: str = "",
        focus_msg_id: str = "",
        focus_msg_ids: list[str] | None = None,
        sensor_summary: str = "",
        sensor_hint: str = "",
        thread_context: dict[str, Any] | None = None,
        outbound_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        stream = await self.streams.get_stream(stream_id)
        if not stream or not stream.enabled:
            return {"decision": "skipped", "reason": "stream_disabled"}

        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        from app.llm.router import llm_flow_scope

        with llm_flow_scope(
            trace_id,
            stream_id=stream_id,
            stream_name=str(stream.chat_name or stream_id),
            trigger_type=str(trigger_type),
        ):
            return await self._process_stream_turn_scoped(
                stream_id,
                stream=stream,
                trace_id=trace_id,
                trigger_type=trigger_type,
                direct_sender_uid=direct_sender_uid,
                direct_person_id=direct_person_id,
                direct_is_owner=direct_is_owner,
                direct_is_bot=direct_is_bot,
                direct_is_explicit_at=direct_is_explicit_at,
                direct_addressee=direct_addressee,
                direct_trigger_reason=direct_trigger_reason,
                focus_msg_id=focus_msg_id,
                focus_msg_ids=focus_msg_ids,
                sensor_summary=sensor_summary,
                sensor_hint=sensor_hint,
                thread_context=thread_context,
                outbound_meta=outbound_meta,
            )

    async def _process_stream_turn_scoped(
        self,
        stream_id: str,
        *,
        stream: Any,
        trace_id: str,
        trigger_type: TriggerType,
        direct_sender_uid: str = "",
        direct_person_id: str = "",
        direct_is_owner: bool = False,
        direct_is_bot: bool = False,
        direct_is_explicit_at: bool | None = None,
        direct_addressee: str = "",
        direct_trigger_reason: str = "",
        focus_msg_id: str = "",
        focus_msg_ids: list[str] | None = None,
        sensor_summary: str = "",
        sensor_hint: str = "",
        thread_context: dict[str, Any] | None = None,
        outbound_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # A022：回合前不再同步生成经历日记（一次 8~44s 的 LLM 会直接顶在用户脸上）。
        # 只有「极端超预算」（>1.5 倍 budget）才当场压，其余等回复收尾后后台补。
        if self.compaction is not None:
            try:
                meter_now = await self.compaction.pressure(stream_id)
            except Exception:
                meter_now = {}
            pressure = float((meter_now or {}).get("pressure_percent") or 0.0) / 100.0
            if pressure >= 1.5:
                self._log("warn", f"极端超预算（窗口 {pressure:.2f}x）当场压缩：{stream_id}")
                async with self._get_stream_lock(self._stream_compaction_locks, stream_id):
                    await self.compaction.compact_stream_if_needed(stream_id, force=False)

        turn_t0 = time.monotonic()
        # 触发来源随回合带走：trace 落库时才能回答「哪条消息、凭什么算触发」。
        _fallback_reason = {
            "private_dm": "private_dm",
            "web_chat": "web_chat",
            "heartflow_tick": "periodic_check",
            "followup": "recent_followup",
            "poke": "poke",
            "bili_done": "bili_done",
            "proactive": "proactive",
        }.get(str(trigger_type or ""), str(trigger_type or ""))
        self._trace_origin[trace_id] = {
            "msg_id": str(focus_msg_id or ""),
            "reason": str(direct_trigger_reason or _fallback_reason),
        }
        if len(self._trace_origin) > 400:
            for _stale in list(self._trace_origin.keys())[:200]:
                self._trace_origin.pop(_stale, None)
        is_direct = trigger_type in (
            "at_mention",
            "name_mention",
            "private_dm",
            "channel_dm",
            "web_chat",
            "followup",
            "comment_mention",
            "comment_reply",
        )
        if is_direct and self._active_autonomy_exec is not None and not self._active_autonomy_exec.done():
            self._log("info", f"聊天消息抢占：中断正在进行的后台冲浪以立即响应 {stream_id}")
            self._active_autonomy_exec.cancel()
        if is_direct:
            self._urgent_Waiters += 1
        self._active_chat_turns += 1
        ctx: ToolContext | None = None
        try:
            async with self._get_stream_lock(self._stream_turn_locks, stream_id):
                stream = await self.streams.get_stream(stream_id)
                if not stream or not stream.enabled:
                    return {"decision": "skipped", "reason": "stream_disabled"}

                is_public_thread = stream.chat_type == "public_thread"
                # 进主脑 LLM 前先判硬护栏（暂停 / 熔断 / 夜间静默 / 小时上限 / 无法短等的冷却），
                # 避免高 effort 完整跑完一轮再被 guard 拦下白烧 token 并误清热窗。
                pre_guard_direct = is_direct or (trigger_type == "bili_done" and stream.chat_type in ("private", "web"))
                pre_guard = self.guard.can_send(
                    stream_id,
                    platform=stream.platform,
                    chat_type=stream.chat_type,
                    is_direct_trigger=pre_guard_direct,
                    is_owner=direct_is_owner,
                )
                _pre_short_cd = False
                if (
                    not pre_guard.allowed
                    and pre_guard.reason == "global_cooldown"
                    and pre_guard_direct
                    and hasattr(self.guard, "limiter")
                    and hasattr(self.guard.limiter, "remaining_global_cooldown_sec")
                ):
                    _pre_rem = self.guard.limiter.remaining_global_cooldown_sec(
                        int(getattr(self.config.app.guard, "global_cooldown_sec", 0) or 0)
                    )
                    _pre_short_cd = 0.0 < _pre_rem <= 5.0
                if not pre_guard.allowed and not _pre_short_cd:
                    await self._record_trace(
                        trace_id=trace_id,
                        stream_id=stream_id,
                        trigger_type=trigger_type,
                        decision="blocked_by_guard",
                        expressor_out=pre_guard.reason,
                        emit_payload={"reason": pre_guard.reason, "pre_llm": True},
                    )
                    return {"decision": "blocked_by_guard", "reason": pre_guard.reason}
                _prep = await self._prepare_turn_context(
                    stream_id, stream=stream, trace_id=trace_id, trigger_type=trigger_type,
                    direct_sender_uid=direct_sender_uid, direct_person_id=direct_person_id,
                    direct_is_owner=direct_is_owner, direct_is_bot=direct_is_bot,
                    direct_addressee=direct_addressee, focus_msg_id=focus_msg_id, focus_msg_ids=focus_msg_ids,
                    sensor_summary=sensor_summary, sensor_hint=sensor_hint,
                    thread_context=thread_context,
                )
                if isinstance(_prep, dict):
                    return _prep
                stream = _prep.stream
                is_public_thread = _prep.is_public_thread
                compacted_diaries = _prep.compacted_diaries
                recent = _prep.recent
                other_streams = _prep.other_streams
                ctx = _prep.ctx
                quote_map = _prep.quote_map
                bot_person_ids = _prep.bot_person_ids
                recall_bundle = _prep.recall_bundle
                focus_is_bot = _prep.focus_is_bot
                local_prefetch_note = _prep.local_prefetch_note
                planner_focus_out = _prep.planner_focus_out
                planner_mem_out = _prep.planner_mem_out
                hot_meta_out = _prep.hot_meta_out
                use_hot_session = _prep.use_hot_session
                hot_sess = _prep.hot_sess
                planner_msgs = _prep.planner_msgs
                planner_input_msgs = _prep.planner_input_msgs
                planner_user_msg = planner_msgs[-1]
                hot_expected_turns = hot_sess.turn_count if hot_sess is not None else 0
                planner_focus_ids = _prep.planner_focus_ids
                must_reply = _prep.must_reply
                hot_turn_exchange: list[dict[str, Any]] = []
                try:
                    decision, planner_raw = await self._invoke_turn_planner(ctx, planner_input_msgs, must_reply, hot_turn_exchange)
                except Exception:
                    self._invalidate_hot_after_planner_error(stream_id, ctx, hot_turn_exchange)
                    raise
                def _has_side_effect_tools() -> bool:
                    tools_reg = getattr(self.planner, "tools", None)
                    for t in (ctx.trace_calls or ()):
                        if not isinstance(t, dict):
                            continue
                        tname = str(t.get("tool") or "").strip()
                        if tname and (tools_reg is None or not hasattr(tools_reg, "is_read_only") or not tools_reg.is_read_only(tname)):
                            return True
                    return False

                def _has_memory_mutation_tools() -> bool:
                    return any(
                        isinstance(t, dict)
                        and str(t.get("tool") or "").strip()
                        in ("memory_correct", "memory_forget", "person_note_update")
                        and t.get("ok") is not False
                        for t in (ctx.trace_calls or ())
                    )

                def _invalidate_hot_on_abort(reason: str) -> None:
                    if not hot_turn_exchange or _has_side_effect_tools():
                        self.hot_sessions.invalidate(stream_id, reason=reason)

                def _commit_hot_turn(extra_seen_ids: list[str] | None = None) -> None:
                    if _has_memory_mutation_tools():
                        # 冷启动回合若同时注入并改写/遗忘了记忆，不提交含旧文案的本轮热窗，下轮重读真库
                        self.hot_sessions.invalidate(stream_id, reason="turn_memory_mutated")
                        return
                    if not hot_turn_exchange or not hot_meta_out.get("system_hash"):
                        # 溢出降级或不可提交终态：绝不保留游标停在上一轮的旧热窗（P2-05）
                        if self.hot_sessions.is_enabled():
                            self.hot_sessions.invalidate(stream_id, reason="non_committable_hot_turn")
                        return
                    seen_all = list(hot_meta_out.get("seen_msg_ids") or [])
                    if extra_seen_ids:
                        seen_all.extend(extra_seen_ids)
                    tool_names = [
                        str(t.get("tool") or "")
                        for t in (ctx.trace_calls or [])
                        if isinstance(t, dict) and t.get("tool")
                    ]
                    t_brief = (decision.thought or decision.reason or "").strip()[:90]
                    if tool_names:
                        t_brief = f"[{decision.action} · 工具:{','.join(tool_names[:3])}] {t_brief}"
                    elif t_brief:
                        t_brief = f"[{decision.action}] {t_brief}"
                    self.hot_sessions.commit_turn(
                        stream_id,
                        chat_type=stream.chat_type,
                        system_msg=hot_meta_out.get("system_msg"),
                        system_hash=str(hot_meta_out.get("system_hash") or ""),
                        user_msg=planner_user_msg,
                        turn_exchange=hot_turn_exchange,
                        last_msg_id=str(hot_meta_out.get("last_msg_id") or ""),
                        seen_msg_ids=seen_all,
                        injected_mem_map=planner_mem_out.get("map") or {},
                        msg_index_map=hot_meta_out.get("msg_index_map") or {},
                        thought_summary=t_brief,
                        visual_cheatsheet_sent=bool(hot_meta_out.get("visual_cheatsheet_sent", False)),
                        seen_image_ids=hot_meta_out.get("seen_image_ids") or (),
                        global_notes_sig=str(hot_meta_out.get("global_notes_sig") or ""),
                        mood_sig=str(hot_meta_out.get("mood_sig") or ""),
                        expected_turn_count=hot_expected_turns,
                        expected_session_id=str(hot_sess.session_id) if hot_sess is not None else "",
                        attached_image_ids=hot_meta_out.get("attached_image_ids") or (),
                        retain_images_allowed=planner_effective_vision(self),
                        retainable_image_ids=(
                            hot_meta_out.get("retainable_image_ids")
                            if "retainable_image_ids" in hot_meta_out
                            else None
                        ),
                        image_summary_lookup=(
                            self.image_cache.summary_for
                            if getattr(self, "image_cache", None) is not None and hasattr(self.image_cache, "summary_for")
                            else None
                        ),
                        delta_recalled_count=(
                            len(planner_mem_out.get("ids") or [])
                            if hot_meta_out.get("is_hot_delta")
                            else 0
                        ),
                        memewiki_title=str(hot_meta_out.get("memewiki_title") or ""),
                    )

                async def _apply_mood_now() -> None:
                    async with self._state_lock:
                        await self.self_core.apply_delta(
                            decision.mood_delta,
                            focus_stream=stream_id,
                            monologue=decision.thought or decision.reason or self.self_core.state.inner_monologue,
                            source="chat",
                        )
                    await self._emit("self_state_updated", self.self_core.state.model_dump())
                    self._trigger_online_status_sync()

                locked_res = await self._post_planner_locked(
                    stream_id, stream=stream, trace_id=trace_id, trigger_type=trigger_type,
                    direct_person_id=direct_person_id, direct_is_owner=direct_is_owner,
                    is_direct=is_direct, must_reply=must_reply, recent=recent, ctx=ctx,
                    decision=decision, planner_raw=planner_raw, sensor_summary=sensor_summary,
                    recall_bundle=recall_bundle, planner_mem_out=planner_mem_out, hot_meta_out=hot_meta_out,
                    use_hot_session=use_hot_session, hot_sess=hot_sess, planner_user_msg=planner_user_msg,
                    hot_expected_turns=hot_expected_turns, hot_turn_exchange=hot_turn_exchange,
                    commit_hot_turn=_commit_hot_turn, apply_mood_now=_apply_mood_now,
                    invalidate_hot_on_abort=_invalidate_hot_on_abort,
                )
                if locked_res is not None:
                    return locked_res
                state_snapshot = self.self_core.state.model_copy()
                plans = [p for p in [decision.speech_plan, *decision.extra_plans] if p is not None]

                # Keep the per-stream turn lock through final delivery/commit.  Releasing it
                # after planning allowed two turns to plan from the same hot-session version;
                # both could send, then the second commit failed and invalidated the window.
                return await self._deliver_turn_final(
                    stream_id,
                    stream=stream, trace_id=trace_id, trigger_type=trigger_type,
                    direct_person_id=direct_person_id, direct_sender_uid=direct_sender_uid,
                    direct_is_owner=direct_is_owner, focus_msg_id=focus_msg_id, focus_msg_ids=focus_msg_ids,
                    sensor_summary=sensor_summary, thread_context=thread_context, outbound_meta=outbound_meta,
                    turn_t0=turn_t0, is_direct=is_direct, is_public_thread=is_public_thread, must_reply=must_reply,
                    recent=recent, ctx=ctx, decision=decision, planner_raw=planner_raw,
                    recalled_ids=ctx.injected_memory_ids, used_refs=list(
                        dict.fromkeys([
                            *decision.used_memory_ids,
                            *[
                                f"self:{x}"
                                for x in (decision.used_self_note_ids or ())
                                if x in (ctx.injected_self_note_ids or ())
                            ],
                        ])
                    ),
                    use_hot_session=use_hot_session, planner_focus_ids=planner_focus_ids, quote_map=quote_map,
                    bot_person_ids=bot_person_ids, commit_hot_turn=_commit_hot_turn,
                    apply_mood_now=_apply_mood_now, invalidate_hot_on_abort=_invalidate_hot_on_abort,
                    plans=plans, state_snapshot=state_snapshot,
                    recalled_memories=list(getattr(recall_bundle, "memories", None) or ()),
                )
        finally:
            if ctx is not None and ctx.media_sent_in_turn > 0:
                try:
                    self.guard.mark_cooldown(ctx.stream_id, ctx.platform)
                except Exception as exc:
                    self._log("debug", f"回合媒体冷却补记失败：{type(exc).__name__}")
            self._active_chat_turns = max(0, self._active_chat_turns - 1)
            if is_direct:
                self._urgent_Waiters = max(0, self._urgent_Waiters - 1)

    def _invalidate_hot_after_planner_error(self, stream_id: str, ctx: ToolContext, hot_turn_exchange: list[dict[str, Any]]) -> None:
        tools_reg = getattr(self.planner, "tools", None)
        has_side_effect = False
        for t in (ctx.trace_calls or ()):
            if not isinstance(t, dict):
                continue
            tname = str(t.get("tool") or "").strip()
            if tname and (tools_reg is None or not hasattr(tools_reg, "is_read_only") or not tools_reg.is_read_only(tname)):
                has_side_effect = True
                break
        if not hot_turn_exchange or has_side_effect:
            self.hot_sessions.invalidate(stream_id, reason="planner_exception_after_side_effect")

    async def _deliver_plans(
        self,
        *,
        stream_id: str,
        stream: Any,
        plans: list[SpeechPlan],
        recent: list[dict[str, Any]],
        trace_id: str,
        trigger_type: TriggerType,
        sensor_summary: str,
        recalled_refs: list[str],
        tool_calls: list[dict[str, Any]],
        planner_raw: str,
        is_owner: bool = False,
        self_state: SelfState | None = None,
        thought: str = "",
        quote_map: dict[str, dict[str, Any]] | None = None,
        bot_person_ids: set[str] | None = None,
        turn_started_at: float | None = None,
        focus_msg_id: str = "",
        focus_person_id: str = "",
        planner_focus_ids: list[str] | None = None,
        delivered_msg_ids_out: list[str] | None = None,
        direct_sender_uid: str = "",
        outbound_meta: dict[str, Any] | None = None,
        thread_context: dict[str, Any] | None = None,
    ) -> tuple[list[str], str]:
        return await deliver_plans(
            self._delivery_ctx,
            stream_id=stream_id,
            stream=stream,
            plans=plans,
            recent=recent,
            trace_id=trace_id,
            trigger_type=trigger_type,
            sensor_summary=sensor_summary,
            recalled_refs=recalled_refs,
            tool_calls=tool_calls,
            planner_raw=planner_raw,
            is_owner=is_owner,
            self_state=self_state,
            thought=thought,
            quote_map=quote_map,
            bot_person_ids=bot_person_ids,
            turn_started_at=turn_started_at,
            focus_msg_id=focus_msg_id,
            focus_person_id=focus_person_id,
            planner_focus_ids=planner_focus_ids,
            delivered_msg_ids_out=delivered_msg_ids_out,
            direct_sender_uid=direct_sender_uid,
            outbound_meta=outbound_meta,
            thread_context=thread_context,
        )

    async def deliver_meme_direct(self, stream_id: str, meme_id: str) -> dict[str, Any]:
        return await _deliver_meme_direct_impl(self._delivery_ctx, stream_id, meme_id)
