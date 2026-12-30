"""Post-planner locked checks and final delivery stage for HeartFlowEngine."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable


class TurnCompletionMixin:
    """Post-planner locked and send-lock stages split from HeartFlowEngine."""

    async def _post_planner_locked(
        self, stream_id: str, *, stream: Any, trace_id: str, trigger_type: str,
        direct_person_id: str, direct_is_owner: bool, is_direct: bool, must_reply: bool,
        recent: list[dict[str, Any]], ctx: Any, decision: Any, planner_raw: str, sensor_summary: str,
        recall_bundle: Any, planner_mem_out: dict[str, Any], hot_meta_out: dict[str, Any],
        use_hot_session: bool, hot_sess: Any, planner_user_msg: dict[str, Any], hot_expected_turns: int,
        hot_turn_exchange: list[dict[str, Any]], commit_hot_turn: Callable[..., None],
        apply_mood_now: Callable[[], Awaitable[None]], invalidate_hot_on_abort: Callable[[str], None],
    ) -> dict[str, Any] | None:
        _commit_hot_turn = commit_hot_turn
        _apply_mood_now = apply_mood_now
        _invalidate_hot_on_abort = invalidate_hot_on_abort
        injected_note_ids = {str(n.get("note_id") or "") for n in recall_bundle.self_notes}
        used_note_ids = [x for x in decision.used_self_note_ids if x in injected_note_ids]
        if used_note_ids and self.recall.self_notes is not None:
            try:
                await self.recall.self_notes.record_use(used_note_ids)
            except Exception as exc:
                self._log("debug", f"self_note 使用回执失败：{type(exc).__name__}")
        # 回执分两列：recalled_refs 是"实际渲染给模型看了哪些"，used_refs 是"真用了哪些"。
        # V2 下若召回记忆全部因「已在近期对话窗口中」被跳过，不再误记成已注入，避免统计虚高。
        if "ids" in planner_mem_out:
            injected_ids = list(dict.fromkeys([str(x) for x in (planner_mem_out.get("ids") or []) if str(x).strip()]))
        elif use_hot_session and bool((hot_meta_out or {}).get("is_hot_delta")):
            # 热增量轮没有新注入任何记忆：不能再回退到旧 recall_bundle 的整批 recalled_refs，
            # 否则同一批老记忆会在每轮 thought_traces 里被重复记账。
            injected_ids = []
        else:
            injected_ids = list(dict.fromkeys(recall_bundle.recalled_refs))
        used_ids = list(
            dict.fromkeys(
                [*decision.used_memory_ids, *[f"self:{x}" for x in used_note_ids]]
            )
        )
        recalled_ids = injected_ids
        used_refs = used_ids

        async def _apply_mood_now() -> None:
            async with self._state_lock:
                await self.self_core.apply_delta(
                    decision.mood_delta,
                    focus_stream=stream_id,
                    monologue=decision.thought or decision.reason or self.self_core.state.inner_monologue,
                    source="chat",
                )
            await self._emit("self_state_updated", self.self_core.state.model_dump())

        if decision.action == "silent" or not decision.speech_plan:
            await _apply_mood_now()
            _commit_hot_turn()
            await self.streams.mark_checked(stream_id, sensor_summary or None)
            await self._record_trace(
                trace_id=trace_id,
                stream_id=stream_id,
                trigger_type=trigger_type,
                decision="silent",
                compressor_out=sensor_summary,
                recalled_refs=recalled_ids,
                used_refs=used_refs,
                tool_calls=ctx.trace_calls,
                planner_out=planner_raw,
                emit_payload={"reason": decision.reason},
            )
            return {"decision": "silent", "reason": decision.reason}

        is_guard_direct = is_direct or (trigger_type == "bili_done" and stream.chat_type in ("private", "web"))
        guard_res = self.guard.can_send(
            stream_id,
            platform=stream.platform,
            chat_type=stream.chat_type,
            is_direct_trigger=is_guard_direct,
            is_owner=direct_is_owner,
        )
        # 直接 @ / 私聊仅撞极短全局冷却（<= 5s）时，放行到发送锁内短等完再重检，避免连续被 @ 时白吞掉后一条
        _short_global_cd = False
        if (
            not guard_res.allowed
            and guard_res.reason == "global_cooldown"
            and is_guard_direct
            and hasattr(self.guard, "limiter")
            and hasattr(self.guard.limiter, "remaining_global_cooldown_sec")
        ):
            _rem_cd = self.guard.limiter.remaining_global_cooldown_sec(
                int(getattr(self.config.app.guard, "global_cooldown_sec", 0) or 0)
            )
            _short_global_cd = 0.0 < _rem_cd <= 5.0
        if not guard_res.allowed and not _short_global_cd:
            _invalidate_hot_on_abort(f"blocked_by_guard:{guard_res.reason}")
            await self._record_trace(
                trace_id=trace_id,
                stream_id=stream_id,
                trigger_type=trigger_type,
                decision="blocked_by_guard",
                compressor_out=sensor_summary,
                recalled_refs=recalled_ids,
                used_refs=used_refs,
                tool_calls=ctx.trace_calls,
                planner_out=planner_raw,
                expressor_out=guard_res.reason,
                emit_payload={"reason": guard_res.reason},
            )
            return {"decision": "blocked_by_guard", "reason": guard_res.reason}

        state_snapshot = self.self_core.state.model_copy()
        return None


    async def _deliver_turn_final(
        self, stream_id: str, *, stream: Any, trace_id: str, trigger_type: str,
        direct_person_id: str, direct_sender_uid: str, direct_is_owner: bool,
        focus_msg_id: str, focus_msg_ids: list[str] | None, sensor_summary: str,
        thread_context: dict[str, Any] | None, outbound_meta: dict[str, Any] | None,
        turn_t0: float, is_direct: bool, is_public_thread: bool, must_reply: bool,
        recent: list[dict[str, Any]], ctx: Any, decision: Any, planner_raw: str,
        recalled_ids: list[str], used_refs: list[str], use_hot_session: bool,
        planner_focus_ids: list[str] | None, quote_map: dict[str, dict[str, Any]],
        bot_person_ids: set[str], commit_hot_turn: Callable[..., None],
        apply_mood_now: Callable[[], Awaitable[None]], invalidate_hot_on_abort: Callable[[str], None],
        plans: list[Any], state_snapshot: Any,
        recalled_memories: list[Any] | None = None,
    ) -> dict[str, Any]:
        _commit_hot_turn = commit_hot_turn
        _apply_mood_now = apply_mood_now
        _invalidate_hot_on_abort = invalidate_hot_on_abort
        # The caller holds the per-stream turn lock through final delivery/commit, so a
        # second turn cannot plan from a hot-session snapshot that is about to be committed.
        # The separate send lock still serializes outbound delivery with autonomy/proactive sends.
        async with self._get_stream_lock(self._stream_send_locks, stream_id):
            # 撤回兜底（含强触发 @ / 私聊）：若主脑思考期间唯一触发消息已被对方撤回，放弃发出避免对着已撤回消息尴尬回复
            if stream.platform != "web":
                _check_mids = [
                    str(x)
                    for x in ([*(focus_msg_ids or []), focus_msg_id] if (focus_msg_ids or focus_msg_id) else [])
                    if str(x).strip() and not str(x).startswith(("poke_", "self_", "manual_", "recall_"))
                ]
                _check_mids = list(dict.fromkeys(_check_mids))
                if _check_mids and getattr(self.streams, "db", None) is not None:
                    try:
                        _q = ",".join("?" for _ in _check_mids)
                        _frows = await self.streams.db.fetchall(
                            f"SELECT msg_id, content_text FROM raw_messages WHERE stream_id = ? AND msg_id IN ({_q})",
                            (stream_id, *_check_mids),
                        )
                        if _frows and all(
                            str(r.get("content_text") or "").lstrip().startswith("[已撤回]")
                            for r in _frows
                        ):
                            _invalidate_hot_on_abort("focus_msg_recalled")
                            await self._record_trace(
                                trace_id=trace_id,
                                stream_id=stream_id,
                                trigger_type=trigger_type,
                                decision="silent",
                                compressor_out=sensor_summary,
                                recalled_refs=recalled_ids,
                                used_refs=used_refs,
                                tool_calls=ctx.trace_calls,
                                planner_out=planner_raw,
                                expressor_out="focus_msg_recalled",
                            )
                            self._schedule_background_compaction(stream_id)
                            return {"decision": "silent", "reason": "focus_msg_recalled"}
                    except Exception as exc:
                        self._log("debug", f"撤回消息查询失败：{type(exc).__name__}")

            # 非强触发（followup / heartflow_tick）在思考期间仅当确实有新回合排队接棒时，
            # 才放弃旧草稿；如果没有后续回合（例如补发消息撞上冷却），绝不白扔已算完的回复。
            if trigger_type in ("followup", "heartflow_tick") and not must_reply:
                stale_reason = ""
                _pend_meta = self._pending_direct_meta.get(stream_id)
                _has_newer_pending = bool(
                    _pend_meta
                    and str(_pend_meta.get("msg_id") or "")
                    and str(_pend_meta.get("msg_id") or "") != str(focus_msg_id or "")
                )
                _deb_task = self._debounce_tasks.get(stream_id)
                _has_successor = bool(
                    _has_newer_pending
                    or self._turn_again.get(stream_id)
                    or (_deb_task is not None and not _deb_task.done())
                )
                if _has_newer_pending:
                    stale_reason = "stale_newer_turn_queued"
                elif _has_successor and direct_person_id and recent:
                    try:
                        last_seen_ts = max(int(m.get("created_at") or 0) for m in recent)
                        fresh_tail = await self.streams.recent_messages(stream_id, limit=4)
                        for fm in reversed(fresh_tail):
                            if fm.get("is_self"):
                                continue
                            if (
                                str(fm.get("person_id") or "") == str(direct_person_id)
                                and int(fm.get("created_at") or 0) > last_seen_ts
                                and str(fm.get("msg_id") or "") != str(focus_msg_id or "")
                                and not str(fm.get("msg_id") or "").startswith("recall_")
                            ):
                                stale_reason = "stale_same_speaker_updated"
                                break
                    except Exception as exc:
                        self._log("debug", f"过时回合检查读取失败：{type(exc).__name__}")
                        stale_reason = ""
                if stale_reason:
                    _invalidate_hot_on_abort(stale_reason)
                    await self._record_trace(
                        trace_id=trace_id,
                        stream_id=stream_id,
                        trigger_type=trigger_type,
                        decision="silent",
                        compressor_out=sensor_summary,
                        recalled_refs=recalled_ids,
                        used_refs=used_refs,
                        tool_calls=ctx.trace_calls,
                        planner_out=planner_raw,
                        expressor_out=stale_reason,
                    )
                    self._schedule_background_compaction(stream_id)
                    return {"decision": "silent", "reason": stale_reason}

            is_guard_direct = is_direct or (trigger_type == "bili_done" and stream.chat_type in ("private", "web"))
            guard_res2 = self.guard.can_send(
                stream_id,
                platform=stream.platform,
                chat_type=stream.chat_type,
                is_direct_trigger=is_guard_direct,
                is_owner=direct_is_owner,
            )
            if (
                not guard_res2.allowed
                and guard_res2.reason == "global_cooldown"
                and is_guard_direct
                and hasattr(self.guard, "limiter")
                and hasattr(self.guard.limiter, "remaining_global_cooldown_sec")
            ):
                rem_cd = self.guard.limiter.remaining_global_cooldown_sec(
                    int(getattr(self.config.app.guard, "global_cooldown_sec", 0) or 0)
                )
                if 0.0 < rem_cd <= 5.0:
                    await asyncio.sleep(min(rem_cd + 0.12, 5.0))
                    guard_res2 = self.guard.can_send(
                        stream_id,
                        platform=stream.platform,
                        chat_type=stream.chat_type,
                        is_direct_trigger=is_guard_direct,
                        is_owner=direct_is_owner,
                    )
            if not guard_res2.allowed:
                _invalidate_hot_on_abort(f"blocked_by_guard2:{guard_res2.reason}")
                await self._record_trace(
                    trace_id=trace_id,
                    stream_id=stream_id,
                    trigger_type=trigger_type,
                    decision="blocked_by_guard",
                    compressor_out=sensor_summary,
                    recalled_refs=recalled_ids,
                    used_refs=used_refs,
                    tool_calls=ctx.trace_calls,
                    planner_out=planner_raw,
                    expressor_out=guard_res2.reason,
                    emit_payload={"reason": guard_res2.reason},
                )
                self._schedule_background_compaction(stream_id)
                return {"decision": "blocked_by_guard", "reason": guard_res2.reason}

            delivered_msg_ids: list[str] = []
            delivered_texts, err_reason = await self._deliver_plans(
                stream_id=stream_id,
                stream=stream,
                plans=plans,
                recent=recent,
                trace_id=trace_id,
                trigger_type=trigger_type,
                sensor_summary=sensor_summary,
                recalled_refs=recalled_ids,
                tool_calls=ctx.trace_calls,
                planner_raw=planner_raw,
                is_owner=direct_is_owner,
                self_state=state_snapshot,
                thought=decision.thought,
                quote_map=quote_map,
                bot_person_ids=bot_person_ids,
                turn_started_at=turn_t0,
                focus_msg_id=focus_msg_id,
                focus_person_id=direct_person_id,
                planner_focus_ids=planner_focus_ids,
                delivered_msg_ids_out=delivered_msg_ids,
                direct_sender_uid=direct_sender_uid,
                outbound_meta=outbound_meta,
                thread_context=thread_context,
            )
            if err_reason == "queued_for_review":
                await self.streams.mark_checked(stream_id, sensor_summary or None)
                await self._record_trace(
                    trace_id=trace_id,
                    stream_id=stream_id,
                    trigger_type=trigger_type,
                    decision="drafted",
                    compressor_out=sensor_summary,
                    recalled_refs=recalled_ids,
                    used_refs=used_refs,
                    tool_calls=ctx.trace_calls,
                    planner_out=planner_raw,
                    expressor_out=json.dumps(delivered_texts, ensure_ascii=False),
                    emit_payload={"drafts": delivered_texts},
                )
                return {"decision": "drafted", "bubbles": delivered_texts, "trace_id": trace_id}
            if err_reason and not delivered_texts:
                _invalidate_hot_on_abort(f"deliver_error:{err_reason}")
                if not is_public_thread:
                    self._schedule_background_compaction(stream_id)
                return {"decision": "error", "reason": err_reason}
            if not delivered_texts:
                _invalidate_hot_on_abort("no_bubble_or_meme_delivered")
                await self.streams.mark_checked(stream_id, sensor_summary or None)
                await self._record_trace(
                    trace_id=trace_id,
                    stream_id=stream_id,
                    trigger_type=trigger_type,
                    decision="silent",
                    compressor_out=sensor_summary,
                    recalled_refs=recalled_ids,
                    used_refs=used_refs,
                    tool_calls=ctx.trace_calls,
                    planner_out=planner_raw,
                )
                if not is_public_thread:
                    self._schedule_background_compaction(stream_id)
                return {"decision": "silent", "reason": "no_bubble_or_meme_delivered"}

            if trigger_type == "followup":
                self._last_followup_spoke_at[stream_id] = int(time.time() * 1000)

            explicit_mems = list(dict.fromkeys(getattr(decision, "used_memory_ids", None) or ()))
            if explicit_mems:
                try:
                    await self.recall.indexer.bump_cited(explicit_mems)
                except Exception as exc:
                    self._log("debug", f"记忆 cited 统计失败：{type(exc).__name__}")
            else:
                from .citation_infer import infer_used_memory_ids

                inferred_mems = infer_used_memory_ids(
                    searched_ids=getattr(ctx, "searched_memory_ids", ()),
                    injected_ids=recalled_ids,
                    spoken_texts=delivered_texts,
                    memories=recalled_memories or (),
                )
                if inferred_mems:
                    used_refs = list(dict.fromkeys([*used_refs, *inferred_mems]))
                    try:
                        await self.recall.indexer.bump_cited(inferred_mems)
                    except Exception as exc:
                        self._log("debug", f"记忆 cited 推断回执失败：{type(exc).__name__}")

            # 确认真实发出后才落盘心境/独白，避免被撤回/过时丢弃的未发草稿提前污染下轮心境（如自以为已认错）
            await _apply_mood_now()
            if err_reason:
                _invalidate_hot_on_abort(f"partial_deliver_error:{err_reason}")
            elif use_hot_session:
                _commit_hot_turn(extra_seen_ids=delivered_msg_ids)
            await self.streams.mark_checked(stream_id, sensor_summary or None)
            await self._record_trace(
                trace_id=trace_id,
                stream_id=stream_id,
                trigger_type=trigger_type,
                decision="partial_spoke" if err_reason else "spoke",
                compressor_out=sensor_summary,
                recalled_refs=recalled_ids,
                used_refs=used_refs,
                tool_calls=ctx.trace_calls,
                planner_out=planner_raw,
                expressor_out=json.dumps(delivered_texts, ensure_ascii=False),
                emit_payload={"bubbles": delivered_texts, **({"partial_error": err_reason} if err_reason else {})},
            )
            if not is_public_thread:
                self._schedule_background_compaction(stream_id)
            if err_reason:
                return {"decision": "partial_error", "reason": err_reason, "bubbles": delivered_texts, "trace_id": trace_id}
            return {"decision": "spoke", "bubbles": delivered_texts, "trace_id": trace_id}
