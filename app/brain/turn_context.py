"""Context gathering and planner invocation stages for HeartFlowEngine."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.plugins.registry import ToolContext
from .prompt_types import TurnPromptInput
from .global_glance import build_global_recent_notes
from .quote_resolver import _fallback_resolve_quotes, extend_quote_map_with_nested
from .thread_graph import extract_quote_ids
from app.memory.bot_aliases import looks_like_bot_template_message


def planner_effective_vision(owner: Any) -> bool:
    """Whether the planner can accept image parts (unknown/missing router stays permissive)."""
    planner = getattr(owner, "planner", None)
    router = getattr(planner, "router", None)
    if router is None:
        router = getattr(owner, "router", None)
    resolve = getattr(router, "resolve_provider", None)
    if not callable(resolve):
        supports = getattr(router, "supports_vision", None)
        if callable(supports):
            try:
                return bool(supports("planner"))
            except Exception:
                return True
        return True
    try:
        provider = resolve("planner")
        check = getattr(provider, "effective_supports_vision", None)
        return bool(check()) if callable(check) else True
    except Exception:
        return True


def compose_channel_style_hint(
    platform: str,
    ch_caps: Any,
    base_hint: str,
    *,
    supports_react: bool,
) -> str:
    """Append capability-derived bans to the channel's own style hint.

    Platform/plugin text is capability-gated, so a text-only external channel never
    inherits QQ-only markers or a stock sticker list. A fully capable QQ window with no
    custom hint yields an empty string (no prompt bloat / no prefix drift).
    """
    plat = str(platform or "").strip().lower()
    banned: list[str] = []
    if ch_caps is not None and not ch_caps.supports_meme:
        banned.append("[meme:...]")
    if plat != "qq":
        banned.append("[QQ表情:...]")
    if not supports_react:
        banned.append("[react:...]")
    parts: list[str] = []
    base = str(base_hint or "").strip().rstrip("。；;")
    if base:
        parts.append(base)
    if ch_caps is not None and not ch_caps.supports_meme and not ch_caps.supports_image_out and banned:
        parts.append(f"当前通道仅支持纯文本回复，严禁输出 {'、'.join(banned)}")
    elif banned and (plat != "qq" or (ch_caps is not None and not ch_caps.supports_meme)):
        parts.append(f"当前通道不支持 {'、'.join(banned)}，禁止输出")
    if ch_caps is not None and not ch_caps.supports_multi_bubble:
        parts.append("只输出单条合并文本，不要拆多行气泡")
    return "；".join(parts) + ("。" if parts else "")


@dataclass(slots=True)
class TurnPrep:
    stream: Any
    is_public_thread: bool
    ch_caps: Any
    ch_profile: Any
    compacted_diaries: list[dict[str, Any]]
    recent: list[dict[str, Any]]
    other_streams: list[Any]
    ctx: ToolContext
    memewiki_hint: str
    sticker_hint: str
    quote_map: dict[str, dict[str, Any]]
    bot_person_ids: set[str]
    recall_bundle: Any
    focus_is_bot: bool
    bot_exchange_turns: int
    global_recent_notes: list[str]
    local_prefetch_note: str
    planner_focus_out: dict[str, Any]
    planner_mem_out: dict[str, Any]
    hot_meta_out: dict[str, Any]
    use_hot_session: bool
    hot_sess: Any
    planner_msgs: list[dict[str, Any]]
    planner_input_msgs: list[dict[str, Any]]
    planner_focus_ids: list[str] | None
    must_reply: bool


class TurnContextMixin:
    """Stage helpers called by HeartFlowEngine._process_stream_turn_scoped."""

    async def _gather_turn_recall(
        self, stream_id: str, *, stream: Any, trace_id: str, trigger_type: str,
        direct_sender_uid: str, direct_person_id: str, direct_is_owner: bool,
        focus_msg_id: str, sensor_summary: str,
        recall_meta_out: dict[str, Any] | None = None,
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any], ToolContext, Any, str]:
        is_public_thread = stream.chat_type == "public_thread"
        compacted_diaries: list[dict[str, Any]] = []
        if is_public_thread:
            # 公开评论线索走轻量无状态拉取，不建长期日记也不污染压缩队列
            recent = await self.streams.recent_messages(stream_id, limit=12)
        elif self.compaction is not None:
            ctx_pack = await self.compaction.assemble_stream_context(stream_id)
            compacted_diaries = ctx_pack["diaries"]
            recent = ctx_pack["verbatim_messages"]
        else:
            recent = await self.streams.recent_messages(
                stream_id,
                limit=max(50, int(self.config.app.memory.short_term_min_messages or 100)),
            )

        # 同一个我在好几个窗口说话：把"我另外还在聊的窗口"告诉它，它才知道去哪儿翻别处的前情。
        # 公开广场严禁泄露其他群聊/私聊窗口列表！
        other_streams: list[Any] = []
        if not is_public_thread:
            strict = bool(self.config.app.memory.strict_group_privacy)
            owner_context = bool(stream.platform == "web" or stream.chat_type == "web" or direct_is_owner)
            # 严格群隐私下，非主人的私聊没有资格看到“其他窗口”目录（否则会泄露
            # 主人私聊/网页窗口的 ID、群名、未读数）。主人私聊与 Web 不受此限制。
            if not (strict and stream.chat_type == "private" and not owner_context):
                try:
                    hide_private = stream.chat_type == "group"
                    other_streams = [
                        s
                        for s in await self.streams.list_streams()
                        if s.enabled
                        and s.stream_id != stream.stream_id
                        and s.chat_type != "public_thread"
                        and not (hide_private and s.chat_type == "private")
                    ]
                except Exception as exc:
                    self._log("debug", f"窗口列表读取失败：{type(exc).__name__}")
                    other_streams = []

        # Prioritize the most recent active speakers first so MemoryRecall keeps active portraits
        participant_ids = [
            m["person_id"]
            for m in reversed(recent)
            if m["person_id"] and m["person_id"] not in ("SELF", "UNKNOWN")
        ]
        if direct_person_id and direct_person_id not in participant_ids:
            participant_ids.insert(0, direct_person_id)

        query_text = sensor_summary or " ".join(str(m["content_text"]) for m in recent[-10:])
        # V2：把"这条触发消息"本身当检索焦点，并带上同线程发言人，
        # 这样“他刚才说那家店…”这种代词回指才能被补全成具体实体。
        focus_text = ""
        if focus_msg_id:
            for m in reversed(recent):
                if str(m.get("msg_id") or "") == str(focus_msg_id):
                    focus_text = str(m.get("content_text") or "")
                    break
        if not focus_text:
            for m in reversed(recent):
                if not m.get("is_self"):
                    focus_text = str(m.get("content_text") or "")
                    break
        focus_pids: list[str] = []
        for m in reversed(recent):
            m_pid = str(m.get("person_id") or "").strip()
            if (
                not m.get("is_self")
                and m_pid
                and m_pid not in ("SELF", "UNKNOWN")
                and m_pid not in focus_pids
            ):
                focus_pids.append(m_pid)
            if len(focus_pids) >= 4:
                break
        # 私聊的可见域必须绑定"对面是谁"：周期巡检等场景 direct_person_id 可能为空，
        # 用窗口里最后一个非本人发言人兜底，绝不能让 peer_pid 空着去拼 private:*
        effective_peer = direct_person_id
        if not effective_peer and stream.chat_type == "private" and focus_pids:
            effective_peer = focus_pids[0]
        # 提前探查当前是否处于活跃热窗口增量轮：连聊中途不自动跨群灌新记忆，防止热窗滚雪球
        recent_mids_for_peek = [str(m.get("msg_id") or "") for m in recent if m.get("msg_id")]
        is_hot_delta_recall = bool(
            not is_public_thread
            and getattr(self, "hot_sessions", None) is not None
            and hasattr(self.hot_sessions, "will_continue_hot")
            and self.hot_sessions.will_continue_hot(
                stream_id,
                chat_type=stream.chat_type,
                recent_msg_ids=recent_mids_for_peek,
            )
        )
        hot_delta_exhausted = False
        if is_hot_delta_recall:
            try:
                from .hot_session import MAX_HOT_DELTA_PASSIVE_RECALLS

                _hs_peek = self.hot_sessions.get(stream_id)
                hot_delta_exhausted = bool(
                    _hs_peek is not None
                    and int(getattr(_hs_peek, "hot_delta_recall_count", 0) or 0) >= MAX_HOT_DELTA_PASSIVE_RECALLS
                )
            except Exception:
                hot_delta_exhausted = False
        recall_kwargs: dict[str, Any] = {
            "chat_type": stream.chat_type,
            "participant_ids": participant_ids,
            "query_text": query_text,
            "is_owner_context": direct_is_owner or (stream.platform == "web"),
            "focus_text": focus_text,
            "focus_pids": focus_pids,
            "recent_window_msgs": recent[-8:],
            "stream_id": stream.stream_id,
            "peer_pid": effective_peer,
        }
        if is_hot_delta_recall:
            recall_kwargs["is_hot_delta"] = True
            recall_kwargs["hot_delta_budget_exhausted"] = hot_delta_exhausted
        if recall_meta_out is not None:
            recall_meta_out["is_hot_delta_recall"] = is_hot_delta_recall
            recall_meta_out["hot_delta_budget_exhausted"] = hot_delta_exhausted
            recall_meta_out["full_recall_kwargs"] = {
                k: v for k, v in recall_kwargs.items() if k not in ("is_hot_delta", "hot_delta_budget_exhausted")
            }
        recall_bundle = await self.recall.gather(**recall_kwargs)
        focus_is_adjacent = False
        if focus_msg_id and recent:
            _f_idx = next(
                (
                    i
                    for i in range(len(recent) - 1, -1, -1)
                    if str(recent[i].get("msg_id") or "") == str(focus_msg_id)
                ),
                None,
            )
            if _f_idx is not None:
                _f_pid = str(recent[_f_idx].get("person_id") or "").strip()
                _f_name = str(recent[_f_idx].get("sender_name") or "").strip()
                _after_msgs = recent[_f_idx + 1 :]
                _has_interloper = any(
                    m.get("is_self")
                    or (
                        (str(m.get("person_id") or "").strip() != _f_pid)
                        if (_f_pid and _f_pid != "UNKNOWN")
                        else (str(m.get("sender_name") or "").strip() != _f_name)
                    )
                    for m in _after_msgs
                )
                if not _has_interloper and len(_after_msgs) <= 2:
                    focus_is_adjacent = True
        from app.memory.scopes import resolve_trust_tier

        turn_tier = resolve_trust_tier(
            platform=stream.platform,
            chat_type=stream.chat_type,
            is_owner=direct_is_owner,
            stream_id=stream.stream_id,
        )
        ctx = ToolContext(
            stream_id=stream.stream_id,
            platform=stream.platform,
            chat_type=stream.chat_type,
            sender_uid=direct_sender_uid,
            person_id=direct_person_id,
            is_owner=direct_is_owner,
            trust_tier=turn_tier,
            trigger_type=trigger_type,
            focus_msg_id=focus_msg_id,
            focus_is_adjacent=focus_is_adjacent,
            trace_id=trace_id,
            injected_memory_ids=list(recall_bundle.recalled_refs),
            injected_self_note_ids=[str(n.get("note_id") or "") for n in recall_bundle.self_notes],
        )
        return compacted_diaries, recent, other_streams, ctx, recall_bundle, query_text


    async def _gather_turn_hints(
        self, stream_id: str, *, stream: Any, trigger_type: str, focus_msg_id: str,
        direct_person_id: str, direct_is_bot: bool, is_public_thread: bool, ch_caps: Any,
        query_text: str, ctx: ToolContext, recall_bundle: Any, other_streams: list[Any],
        recent: list[dict[str, Any]],
        memewiki_skip_titles: set[str] | None = None,
        memewiki_title_out: list[str] | None = None,
        ) -> tuple[str, str, dict[str, dict[str, Any]], set[str], bool, int, list[str], str]:
        memewiki_hint = ""
        if self.memewiki is not None:
            try:
                memewiki_hint = str(
                    self.memewiki.prefetch_for_messages(
                        recent, skip_titles=memewiki_skip_titles, matched_title_out=memewiki_title_out
                    )
                    or ""
                )
            except Exception as exc:
                self._log("debug", f"memewiki 提示预取失败：{type(exc).__name__}")
                memewiki_hint = ""
        sticker_hint = ""
        channel_allows_meme = True if ch_caps is None else bool(ch_caps.supports_meme)
        if (
            not is_public_thread
            and channel_allows_meme
            and self.meme_vault is not None
            and self.config.app.plugins.memes.enabled
        ):
            try:
                _mood = str(getattr(self.self_core.state, "mood_label", "") or "")
                # 去重：system 前缀的 KV-locked 常驻清单里已有的表情，不再重复塞进 <context>。
                # 只在确实拿到非空常驻清单时收紧为「最多 4 个贴合当前话题的新表情」；
                # 拿不到（测试桩只 mock 了 list_sticker_hints）则保持既有行为。
                _palette_ids: set[str] = set()
                _palette_fn = getattr(self.meme_vault, "palette_meme_ids", None)
                if callable(_palette_fn):
                    try:
                        _palette_ids = set(_palette_fn(limit=12) or ())
                    except Exception:
                        _palette_ids = set()
                if _palette_ids:
                    sticker_hint = str(
                        self.meme_vault.list_sticker_hints(
                            limit=4,
                            with_ids=True,
                            query_text=query_text,
                            mood_label=_mood,
                            exclude_ids=_palette_ids,
                        )
                        or ""
                    )
                else:
                    sticker_hint = str(
                        self.meme_vault.list_sticker_hints(
                            limit=12,
                            with_ids=True,
                            query_text=query_text,
                            mood_label=_mood,
                        )
                        or ""
                    )
            except Exception as exc:
                self._log("debug", f"_gather_turn_hints 降级：{type(exc).__name__}")
                sticker_hint = ""
        quote_map: dict[str, dict[str, Any]] = {}
        q_db = getattr(self.streams, "db", None)
        if q_db is not None:
            try:
                present_ids = {str(m.get("msg_id") or "") for m in recent if m.get("msg_id")}
                missing_qids = [
                    qid
                    for qid in extract_quote_ids(str(m.get("content_text") or "") for m in recent)
                    if qid not in present_ids
                ][:24]
                if missing_qids:
                    placeholders = ",".join("?" for _ in missing_qids)
                    q_rows = await q_db.fetchall(
                        f"SELECT msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, "
                        f"content_text, raw_meta_json, created_at FROM raw_messages "
                        f"WHERE stream_id = ? AND msg_id IN ({placeholders})",
                        (stream_id, *missing_qids),
                    )
                    for qr in q_rows:
                        quote_map[str(qr["msg_id"])] = qr

                    # Fallback: NTQQ replyElement.sourceMsgIdInRecords can be a synthetic ID (outer+1);
                    # resolve unresolved quotes via seq, text snippet, or named-sender recent image.
                    still_missing = [qid for qid in missing_qids if qid not in quote_map]
                    if still_missing:
                        await _fallback_resolve_quotes(
                            still_missing, recent, quote_map, q_db, stream_id
                        )

                # A020：二级引用——C 引 B、B 又引 A 时，A 的原话也要能追到（上限 6 条）
                await extend_quote_map_with_nested(quote_map, q_db, stream_id=stream_id)
            except Exception as exc:
                self._log("debug", f"_gather_turn_hints 降级：{type(exc).__name__}")
                quote_map = {}

        bot_person_ids = {
            p.person_id
            for p in recall_bundle.persons
            if getattr(p, "relationship", "") == "bot"
            or (
                str(getattr(p, "platform", "") or "").lower() == "qq"
                and str(getattr(p, "platform_uid", "") or "") in set(self.config.app.onebot.bot_ids)
            )
        }
        if stream.chat_type == "group" and recent:
            for _m in recent[-24:]:
                if _m.get("is_self"):
                    continue
                _mpid = str(_m.get("person_id") or "")
                if _mpid and looks_like_bot_template_message(str(_m.get("content_text") or "")):
                    bot_person_ids.add(_mpid)
        focus_is_bot = bool(
            stream.chat_type == "group"
            and (direct_is_bot or (direct_person_id and direct_person_id in bot_person_ids))
        )
        bot_exchange_turns = (
            self._count_bot_exchange_turns(recent, direct_person_id)
            if focus_is_bot and direct_person_id
            else 0
        )

        global_recent_notes: list[str] = []
        try:
            global_recent_notes = await build_global_recent_notes(
                streams=self.streams,
                current_stream=stream,
                other_streams=other_streams,
                strict_group_privacy=bool(self.config.app.memory.strict_group_privacy),
                is_owner_context=bool(ctx.is_owner or stream.chat_type == "web"),
                image_cache=self.image_cache,
            )
        except Exception as exc:
            self._log("warn", f"跨群余光摘要跳过（{stream_id}）：{type(exc).__name__}")
            global_recent_notes = []

        local_prefetch_note = ""
        if str(trigger_type) in ("at_mention", "name_mention", "private_dm", "web_chat") and recent:
            from app.brain.focus_images import pick_target_idx
            from app.brain.local_offload import prefetch_turn_references

            pf_idx = pick_target_idx(recent, focus_msg_id, direct_person_id)
            pf_txt = str(recent[pf_idx].get("content_text") or "") if pf_idx is not None else ""
            if pf_txt:
                try:
                    local_prefetch_note = await prefetch_turn_references(
                        pf_txt,
                        tools=getattr(self.planner, "tools", None),
                        ctx=ctx,
                        timeout_sec=3.0,
                    )
                except Exception as exc:
                    self._log("debug", f"本地预取跳过（{stream_id}）：{type(exc).__name__}")
                    local_prefetch_note = ""

        return memewiki_hint, sticker_hint, quote_map, bot_person_ids, focus_is_bot, bot_exchange_turns, global_recent_notes, local_prefetch_note


    async def _prepare_turn_context(
        self,
        stream_id: str,
        *,
        stream: Any,
        trace_id: str,
        trigger_type: str,
        direct_sender_uid: str,
        direct_person_id: str,
        direct_is_owner: bool,
        direct_is_bot: bool,
        direct_addressee: str,
        focus_msg_id: str,
        focus_msg_ids: list[str] | None,
        sensor_summary: str,
        sensor_hint: str,
        thread_context: dict[str, Any] | None = None,
    ) -> TurnPrep | dict[str, Any]:
        is_public_thread = stream.chat_type == "public_thread"
        ch_caps = (
            self.channel_manager.capabilities_for(stream.platform)
            if self.channel_manager is not None
            else None
        )
        ch_profile = (
            self.channel_manager.mode_profile_for(
                stream.platform,
                chat_type=stream.chat_type,
                stream_id=stream.stream_id,
            )
            if self.channel_manager is not None
            else None
        )

        recall_meta: dict[str, Any] = {}
        compacted_diaries, recent, other_streams, ctx, recall_bundle, query_text = await self._gather_turn_recall(
            stream_id, stream=stream, trace_id=trace_id, trigger_type=trigger_type,
            direct_sender_uid=direct_sender_uid, direct_person_id=direct_person_id,
            direct_is_owner=direct_is_owner, focus_msg_id=focus_msg_id, sensor_summary=sensor_summary,
            recall_meta_out=recall_meta,
        )
        from app.memory.scopes import resolve_trust_tier

        turn_tier = resolve_trust_tier(
            platform=stream.platform,
            chat_type=stream.chat_type,
            is_owner=direct_is_owner,
            stream_id=stream.stream_id,
        )
        # This method is the sole entry into a normal HeartFlow chat turn. Mark the
        # context so plugin media can use pre-authorized follow-up accounting instead
        # of consuming cooldown and blocking the turn's own text reply.
        ctx.in_chat_turn = True
        memewiki_skip_titles: set[str] | None = None
        if recall_meta.get("is_hot_delta_recall") and getattr(self, "hot_sessions", None) is not None:
            try:
                _hs_peek = self.hot_sessions.get(stream_id)
                if _hs_peek is not None:
                    memewiki_skip_titles = _hs_peek.seen_memewiki_titles
            except Exception:
                memewiki_skip_titles = None
        memewiki_titles_new: list[str] = []
        (
            memewiki_hint, sticker_hint, quote_map, bot_person_ids, focus_is_bot,
            bot_exchange_turns, global_recent_notes, local_prefetch_note,
        ) = await self._gather_turn_hints(
            stream_id, stream=stream, trigger_type=trigger_type, focus_msg_id=focus_msg_id,
            direct_person_id=direct_person_id, direct_is_bot=direct_is_bot,
            is_public_thread=is_public_thread, ch_caps=ch_caps, query_text=query_text,
            ctx=ctx, recall_bundle=recall_bundle, other_streams=other_streams, recent=recent,
            memewiki_skip_titles=memewiki_skip_titles,
            memewiki_title_out=memewiki_titles_new,
        )
        if memewiki_titles_new:
            recall_meta["memewiki_title"] = memewiki_titles_new[0]
        planner_focus_out: dict[str, Any] = {}
        planner_mem_out: dict[str, Any] = {}
        hot_meta_out: dict[str, Any] = {}
        recent_mids = [str(m.get("msg_id") or "") for m in recent if m.get("msg_id")]
        use_hot_session = (not is_public_thread) and (True if ch_caps is None else bool(ch_caps.default_hot_session))
        if use_hot_session:
            hot_sess, hot_handover = self.hot_sessions.prepare_turn(
                stream_id,
                chat_type=stream.chat_type,
                system_hash="",
                recent_msg_ids=recent_mids,
            )
        else:
            hot_sess, hot_handover = None, ""

        async def _ensure_full_recall_for_cold_start() -> None:
            nonlocal recall_bundle
            if recall_meta.get("is_hot_delta_recall") and recall_meta.get("full_recall_kwargs"):
                recall_bundle = await self.recall.gather(**recall_meta["full_recall_kwargs"])
                recall_meta["is_hot_delta_recall"] = False
                ctx.injected_memory_ids = list(recall_bundle.recalled_refs)
                ctx.injected_self_note_ids = [str(n.get("note_id") or "") for n in recall_bundle.self_notes]

        def _refresh_memewiki_hint(skip: set[str] | None) -> None:
            nonlocal memewiki_hint
            if self.memewiki is None:
                return
            _mt: list[str] = []
            try:
                _hint = str(
                    self.memewiki.prefetch_for_messages(recent, skip_titles=skip, matched_title_out=_mt) or ""
                )
            except Exception as exc:
                self._log("debug", f"memewiki 提示刷新失败：{type(exc).__name__}")
                return
            memewiki_hint = _hint
            recall_meta["memewiki_title"] = _mt[0] if _mt else ""

        if hot_sess is None and recall_meta.get("is_hot_delta_recall"):
            await _ensure_full_recall_for_cold_start()
            _refresh_memewiki_hint(None)

        planner_mm_vision = planner_effective_vision(self)

        def _build_msgs(active_sess: Any, handover_txt: str) -> list[dict[str, Any]]:
            planner_focus_out.clear()
            planner_mem_out.clear()
            hot_meta_out.clear()
            skill_index = ""
            if self.skill_store is not None:
                try:
                    max_sk = int(getattr(getattr(self.config.app, "growth", None), "skill_max_index_items", 20) or 20)
                    skill_index = self.skill_store.render_index_block(
                        trust_tier=turn_tier,
                        max_items=max_sk,
                    )
                except Exception as exc:
                    self._log("debug", f"技能索引生成跳过：{type(exc).__name__}: {exc}")
            prompt_input = TurnPromptInput.from_kwargs(
                self_state=self.self_core.effective_state(),
                stream=stream,
                recall=recall_bundle,
                recent_messages=recent,
                trigger_type=trigger_type,
                sensor_summary=sensor_summary,
                sensor_hint=sensor_hint,
                compacted_diaries=compacted_diaries,
                memewiki_hint=memewiki_hint,
                sticker_hint=sticker_hint,
                intentions_snapshot=(self.intentions.render_snapshot(limit=3, stream_id=stream_id) if self.intentions is not None else ""),
                quote_map=quote_map,
                bot_person_ids=bot_person_ids,
                mem_index_out=planner_mem_out,
                image_cache=self.image_cache,
                focus_person_id=direct_person_id,
                focus_addressee=direct_addressee,
                focus_msg_id=focus_msg_id,
                focus_msg_ids=focus_msg_ids,
                other_streams=other_streams,
                global_recent_notes=global_recent_notes,
                local_prefetch_note=local_prefetch_note,
                focus_out=planner_focus_out,
                skip_memory_ids=active_sess.injected_memory_ids if active_sess is not None else None,
                mem_index_start=active_sess.next_mem_index_start() if active_sess is not None else 1,
                hot_since_msg_id=active_sess.last_msg_id if active_sess is not None else "",
                skip_delta_msg_ids=active_sess.seen_msg_ids if active_sess is not None else None,
                hot_handover_note=handover_txt,
                hot_meta_out=hot_meta_out,
                hot_visual_cheatsheet_sent=bool(active_sess.visual_cheatsheet_sent) if active_sess is not None else False,
                hot_seen_image_ids=active_sess.seen_image_ids if active_sess is not None else None,
                hot_last_global_notes_sig=str(active_sess.last_global_notes_sig or "") if active_sess is not None else "",
                hot_last_mood_sig=str(active_sess.last_mood_sig or "") if active_sess is not None else "",
                focus_is_bot=focus_is_bot,
                bot_exchange_turns=bot_exchange_turns,
                hot_msg_index_map=(dict(active_sess.msg_index_map) if active_sess is not None else None),
                hot_retained_image_ids=(
                    active_sess.retained_image_ids if (active_sess is not None and planner_mm_vision) else None
                ),
                planner_supports_vision=planner_mm_vision,
                is_owner_context=bool(direct_is_owner or stream.chat_type == "web" or stream.platform == "web"),
                channel_style_hint=compose_channel_style_hint(
                    stream.platform,
                    ch_caps,
                    str(getattr(ch_profile, "style_hint", "") or ""),
                    supports_react=(stream.platform in (getattr(self, "react_handlers", None) or {})),
                ),
                channel_label=(
                    self.channel_manager.label_for(stream.platform) if self.channel_manager is not None else ""
                ),
                include_meme_palette=(True if ch_caps is None else bool(ch_caps.supports_meme)),
                thread_context=thread_context or None,
                skill_index=skill_index,
            )
            return self.prompt_builder.build_planner_messages_from_input(prompt_input)

        planner_msgs = _build_msgs(hot_sess, hot_handover)
        # 若系统提示词（人设 / SELF.md / 提示词覆盖）已变动，立即作废旧热窗并按冷启动重拼
        if hot_sess is not None and (
            hot_meta_out.get("system_hash") != hot_sess.system_hash
            or not hot_meta_out.get("is_hot_delta")
        ):
            self.hot_sessions.invalidate(stream_id, reason="system_or_cursor_changed")
            hot_sess = None
            await _ensure_full_recall_for_cold_start()
            _refresh_memewiki_hint(None)
            planner_msgs = _build_msgs(None, "")

        planner_user_msg = planner_msgs[-1]
        hot_expected_turns = hot_sess.turn_count if hot_sess is not None else 0
        if hot_sess is not None and hot_meta_out.get("is_hot_delta"):
            planner_input_msgs = [*hot_sess.messages, planner_user_msg]
        else:
            planner_input_msgs = planner_msgs
        planner_focus_ids: list[str] | None = (
            list(planner_focus_out.get("ids") or [])
            if "ids" in planner_focus_out
            else None
        )
        cur_attached = list(planner_focus_out.get("attached_ids") or [])
        if planner_mm_vision and hot_sess is not None and hot_sess.retained_image_ids:
            for rid in sorted(hot_sess.retained_image_ids):
                if rid not in cur_attached:
                    cur_attached.append(rid)
        ctx.attached_image_ids = cur_attached

        # 集体/群聊、名字触发与私聊都尊重模型的沉默权；仅 Web 控制台直聊做一次 best-effort 强制。 
        from .heartflow import should_force_must_reply
        must_reply = should_force_must_reply(trigger_type, focus_is_bot)
        try:
            merged_mem_map: dict[int, str] = {}
            if hot_sess is not None and hot_sess.mem_index_map:
                merged_mem_map.update({int(k): str(v) for k, v in hot_sess.mem_index_map.items()})
            merged_mem_map.update({int(k): str(v) for k, v in (planner_mem_out.get("map") or {}).items()})
            ctx.injected_memory_index = merged_mem_map
            # 只把"真的渲染进提示词"的那几条（含本热会话前几轮已注入）算作可回执记忆
            _rendered_ids = list(
                dict.fromkeys(
                    [
                        *(list(hot_sess.injected_memory_ids) if hot_sess is not None else []),
                        *[str(x) for x in (planner_mem_out.get("ids") or []) if str(x).strip()],
                    ]
                )
            )
            if _rendered_ids:
                ctx.injected_memory_ids = _rendered_ids
            # #N → 真实 msg_id：模型用 "to": 12 指定引用时由 planner 还原
            ctx.msg_index_map = {int(k): str(v) for k, v in (hot_meta_out.get("msg_index_map") or {}).items()}
            # 昵称 / 昵称#a1 / 历史别名 → person_id（mention、memory_search、person_note_update 共用）
            try:
                from app.brain.person_ref import build_person_refs

                ctx.person_refs = build_person_refs(
                    recent, getattr(recall_bundle, "persons", None) or [], stream_id=stream.stream_id
                )
            except Exception as exc:
                self._log("debug", f"_build_msgs 降级：{type(exc).__name__}")
                ctx.person_refs = {}
        except Exception as exc:
            self._log("debug", f"_build_msgs 降级：{type(exc).__name__}")
            ctx.injected_memory_index = {}
        if recall_meta.get("memewiki_title"):
            hot_meta_out["memewiki_title"] = str(recall_meta["memewiki_title"])
        else:
            hot_meta_out["memewiki_title"] = ""
        return TurnPrep(
            stream=stream, is_public_thread=is_public_thread, ch_caps=ch_caps, ch_profile=ch_profile,
            compacted_diaries=compacted_diaries, recent=recent, other_streams=other_streams, ctx=ctx,
            memewiki_hint=memewiki_hint, sticker_hint=sticker_hint, quote_map=quote_map,
            bot_person_ids=bot_person_ids, recall_bundle=recall_bundle, focus_is_bot=focus_is_bot, bot_exchange_turns=bot_exchange_turns,
            global_recent_notes=global_recent_notes, local_prefetch_note=local_prefetch_note,
            planner_focus_out=planner_focus_out, planner_mem_out=planner_mem_out, hot_meta_out=hot_meta_out,
            use_hot_session=use_hot_session, hot_sess=hot_sess, planner_msgs=planner_msgs,
            planner_input_msgs=planner_input_msgs, planner_focus_ids=planner_focus_ids, must_reply=must_reply,
        )

    async def _invoke_turn_planner(
        self, ctx: ToolContext, planner_input_msgs: list[dict[str, Any]], must_reply: bool,
        hot_turn_exchange: list[dict[str, Any]]
    ) -> tuple[Any, str]:
        stream_id = ctx.stream_id
        self._trigger_private_typing(ctx)
        def _has_side_effect_tools() -> bool:
            tools_reg = getattr(self.planner, "tools", None)
            for t in (ctx.trace_calls or ()):
                if not isinstance(t, dict):
                    continue
                tname = str(t.get("tool") or "").strip()
                if not tname:
                    continue
                if tools_reg is None or not hasattr(tools_reg, "is_read_only"):
                    return True
                if not tools_reg.is_read_only(tname):
                    return True
            return False

        def _has_memory_mutation_tools() -> bool:
            for t in (ctx.trace_calls or ()):
                if not isinstance(t, dict):
                    continue
                tname = str(t.get("tool") or "").strip()
                if tname in ("memory_correct", "memory_forget") and t.get("ok") is not False:
                    return True
            return False

        def _invalidate_hot_on_abort(reason: str) -> None:
            # 仅当本轮未导出可提交 exchange 或已执行过副作用工具时作废旧热窗，
            # 避免下一轮回放上一轮/重放副作用工具（P2-05）。
            if not hot_turn_exchange or _has_side_effect_tools():
                self.hot_sessions.invalidate(stream_id, reason=reason)

        try:
            decision, planner_raw = await self.planner.decide(
                planner_input_msgs,
                ctx,
                force_must_reply=must_reply,
                trace_msgs_out=hot_turn_exchange,
            )
        except Exception:
            if _has_side_effect_tools():
                self.hot_sessions.invalidate(stream_id, reason="planner_exception_after_side_effect")
            raise

        return decision, planner_raw

    def _trigger_private_typing(self, ctx: ToolContext) -> None:
        """Layer 0-B: fire-and-forget QQ private typing indicator right before planning."""
        if str(getattr(ctx, "platform", "")) != "qq" or str(getattr(ctx, "chat_type", "")) != "private":
            return
        uid = str(getattr(ctx, "stream_id", "") or "").split(":")[-1]
        if not uid:
            return
        adapter = None
        getter = getattr(self, "_qq_adapter_ref", None)
        if callable(getter):
            try:
                adapter = getter()
            except Exception:
                adapter = None
        if adapter is None:
            for pool in (getattr(self, "react_handlers", None) or {}, getattr(self, "send_handlers", None) or {}):
                fn = pool.get("qq")
                adapter = getattr(fn, "__self__", None) if fn is not None else None
                if adapter is not None:
                    break
        notify = getattr(adapter, "notify_private_typing", None)
        if not callable(notify):
            return
        try:
            task = asyncio.create_task(notify(uid))
            bg = getattr(self, "_bg_tasks", None)
            if isinstance(bg, set):
                bg.add(task)
                task.add_done_callback(bg.discard)
        except Exception:
            pass
