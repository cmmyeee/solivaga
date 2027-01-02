"""Outbound delivery helpers for HeartFlowEngine (Phase 3 extraction).

The delivery service owns the actual send-loop, review-queue branch, bubble pacing,
meme attachment and self-message persistence.  Fan-out only; no hidden model calls.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.guard.rate_limiter import RateLimiter
from app.schemas import DeliveryReceipt, SelfState, SpeechPlan, TriggerType, UnifiedMessageEvent
from .bubble_text import humanize_chat_bubbles, sanitize_bubbles


def typing_sleep_remaining(sampled_ms: float, elapsed_ms: float) -> float:
    """A022：思考已经花掉的时长可以抵扣打字停顿，只有剩余部分才真的睡。"""
    return max(0.0, float(sampled_ms) - max(0.0, float(elapsed_ms)))


def _strip_ai_corner_brackets(text: str) -> str:
    """QQ 聊天口语去掉 AI 特征极强的直角引号「」『』，保留代码块原样。"""
    s = str(text or "")
    if "```" in s or not any(ch in s for ch in ("「", "」", "『", "』")):
        return s
    # 「祝」字 / 「嗯」字 这类单字后跟量词，直接剥壳最自然
    s = re.sub(r"[「『]([^」』\n]{1,2})[」』](?=[字词梗键])", r"\1", s)
    # 其余极短口语引用（1~6 字）转普通双引号或直接自然呈现
    s = s.replace("「", '"').replace("」", '"').replace("『", '"').replace("』", '"')
    return s



_NON_QQ_FACE_RE = re.compile(r"\[QQ表情(?::[^\[\]]{1,16}|#\d{1,4})\]")
_STRAY_REACT_RE = re.compile(r"[\[【]react\s*[:：][^\]】\n]{1,32}[\]】]", re.IGNORECASE)


def _clean_outbound_text(text: str, *, platform: str, allow_react: bool = False) -> str:
    """Last-mile protocol cleanup for non-QQ channels and react-less windows.

    QQ keeps `[QQ表情:...]` / `[QQ表情#123]` intact so OneBot can turn them into native
    face segments; a platform with a registered react handler keeps `[react:...]`.
    """
    s = str(text or "")
    if platform != "qq":
        s = _NON_QQ_FACE_RE.sub("", s)
    if not allow_react:
        s = _STRAY_REACT_RE.sub("", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


@dataclass(slots=True)
class DeliveryContext:
    """Explicit dependency + shared-state view handed to the delivery service."""

    config: Any
    guard: Any
    streams: Any
    persons: Any
    self_core: Any
    channel_manager: Any
    send_handlers: dict[str, Any]
    meme_handlers: dict[str, Any]
    meme_vault: Any
    _stream_send_locks: dict[str, asyncio.Lock]
    _record_trace: Callable[..., Awaitable[Any]]
    _emit: Callable[..., Awaitable[Any]]
    _log: Callable[[str, str], None]
    react_handlers: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def _get_stream_lock(pool: dict[str, asyncio.Lock], stream_id: str) -> asyncio.Lock:
        lock = pool.get(stream_id)
        if lock is None:
            lock = asyncio.Lock()
            pool[stream_id] = lock
        return lock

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
        ev = UnifiedMessageEvent(
            msg_id=msg_id or f"self_{uuid.uuid4().hex[:12]}",
            stream_id=stream.stream_id,
            platform=stream.platform,
            chat_type=stream.chat_type,
            chat_name=stream.chat_name,
            sender_uid="SELF",
            sender_name=self.config.app.persona.name,
            person_id="SELF",
            is_self=True,
            content_text=text,
            raw_meta=raw_meta or {},
            created_at=int(time.time() * 1000),
        )
        await self.streams.ingest_message(ev)
        payload = {"stream_id": stream.stream_id, "text": emit_text or text, "message_id": ev.msg_id, "created_at": ev.created_at}
        if extra_emit:
            payload.update(extra_emit)
        await self._emit("message_sent", payload)
        return ev


async def _resolve_plan_mention(
    dctx,
    *,
    stream: Any,
    stream_id: str,
    plan: SpeechPlan,
    recent: list[dict[str, Any]],
) -> tuple[str, str]:
    """解析群里要 @ 的成员：跨平台稳定 UID + 当前群名片称呼。

    仅允许 @ 本群已知成员（近期在本群出现过或当前对话对象），防止借 bot 骚扰群外第三人。
    仅 QQ 保留纯数字 UID 约束；其他平台允许非数字稳定 UID（如 wxid）。解析失败返回 ("", "")。
    """
    pid = str(getattr(plan, "mention_person_id", "") or "").strip()
    if stream.chat_type != "group" or not pid:
        return "", ""
    mp = await dctx.persons.get(pid)
    if mp is None:
        return "", ""
    resolver = getattr(dctx.persons, "resolve_platform_uid", None)
    if callable(resolver):
        uid = str(await resolver(mp.person_id, stream.platform) or "").strip()
    elif mp.platform == stream.platform:
        uid = str(mp.platform_uid or "").strip()
    else:
        uid = ""
    if not uid:
        return "", ""
    if stream.platform == "qq" and not uid.isdigit():
        return "", ""
    in_this_group = any(str(m.get("person_id") or "") == mp.person_id for m in (recent or []))
    if not in_this_group:
        s_db = getattr(dctx.streams, "db", None)
        if s_db is not None:
            try:
                seen_row = await s_db.fetchone(
                    "SELECT 1 AS ok FROM raw_messages WHERE stream_id = ? AND person_id = ? LIMIT 1",
                    (stream_id, mp.person_id),
                )
                in_this_group = bool(seen_row)
            except Exception as exc:
                dctx._log("debug", f"@成员群内验证查询失败：{type(exc).__name__}")
                in_this_group = False
    if not in_this_group:
        return "", ""
    label = ""
    display_for_stream = getattr(mp, "display_name_for_stream", None)
    if callable(display_for_stream):
        try:
            label = str(display_for_stream(stream_id) or "").strip()
        except Exception:
            label = ""
    label = label or str(getattr(mp, "display_name", "") or "").strip()
    return uid, label



async def deliver_plans(
    dctx,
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
    ch_adapter = dctx.channel_manager.get(stream.platform) if dctx.channel_manager is not None else None
    handler = dctx.send_handlers.get(stream.platform) or (
        ch_adapter.send_message if ch_adapter is not None else None
    )
    if handler is None:
        return [], f"missing_send_handler:{stream.platform}"

    ch_caps = ch_adapter.capabilities if ch_adapter is not None else None
    has_react_handler = bool((getattr(dctx, "react_handlers", None) or {}).get(stream.platform))
    active_state = self_state if self_state is not None else dctx.self_core.state
    g = dctx.config.app.guard

    # 公开广场 / 开启审阅箱的通道：生成后先落库待主人审阅确认，绝不绕过审阅箱直接外发！
    if (
        ch_adapter is not None
        and dctx.channel_manager is not None
        and ch_adapter.should_review_before_send(
            stream_id=stream_id,
            chat_type=stream.chat_type,
            sender_uid=direct_sender_uid,
            meta=outbound_meta,
        )
    ):
        raw_parts: list[str] = []
        for p in plans:
            for b in sanitize_bubbles(p.bubbles, max_bubbles=3):
                clean_b = _clean_outbound_text(
                    b, platform=stream.platform, allow_react=has_react_handler
                )
                if clean_b:
                    raw_parts.append(clean_b)
        merged_text = " ".join(raw_parts).strip()
        if ch_caps is not None and ch_caps.max_reply_chars > 0:
            merged_text = merged_text[: ch_caps.max_reply_chars].strip()
        if not merged_text:
            return [], ""
        mention_uid_r, mention_label_r = ("", "")
        if plans:
            mention_uid_r, mention_label_r = await _resolve_plan_mention(
                dctx, stream=stream, stream_id=stream_id, plan=plans[0], recent=recent
            )
        target_meta = dict(outbound_meta or {})
        if mention_label_r:
            target_meta["mention_label"] = mention_label_r
        if mention_uid_r:
            target_meta["mention_uid"] = mention_uid_r
        if thread_context:
            target_meta.setdefault("thread_context", dict(thread_context))
        if plans and plans[0].reply_to_msg_id:
            target_meta.setdefault("reply_to_msg_id", str(plans[0].reply_to_msg_id))
        await dctx.channel_manager.enqueue_review_draft(
            platform=stream.platform,
            stream_id=stream_id,
            chat_type=stream.chat_type,
            draft_text=merged_text,
            target_meta=target_meta,
            trace_id=trace_id,
        )
        return [merged_text], "queued_for_review"

    def _followup_block() -> str:
        """Re-check the hard guards before every extra bubble/sticker; '' means go ahead."""
        res = dctx.guard.can_send_followup(
            stream_id,
            platform=stream.platform,
            chat_type=stream.chat_type,
            is_owner=is_owner,
        )
        return "" if res.allowed else res.reason

    if stream.platform != "web" and stream.chat_type != "public_thread":
        sampled_typing = RateLimiter.jitter_delay_sec(g.typing_delay_min_ms, g.typing_delay_max_ms)
        # A022：模型已经想了 3~5 秒，真人此刻早就打完字了 —— 只补剩余的那一点点，
        # 别在 4.6s 思考后面再站 1.5s。client._pace_outbound 的 >=2s 仍是防风控底线。
        elapsed_sec = (time.monotonic() - turn_started_at) if turn_started_at else 0.0
        remain_sec = typing_sleep_remaining(sampled_typing * 1000.0, elapsed_sec * 1000.0) / 1000.0
        if remain_sec > 0:
            await asyncio.sleep(remain_sec)

    delivered_texts: list[str] = []
    meme_handler = dctx.meme_handlers.get(stream.platform)
    if meme_handler is None and ch_adapter is not None and ch_caps is not None and ch_caps.supports_meme:
        meme_handler = ch_adapter.send_meme
    memes_enabled = bool(
        dctx.meme_vault is not None
        and dctx.config.app.plugins.memes.enabled
        and (ch_caps is None or ch_caps.supports_meme)
        and stream.chat_type != "public_thread"
    )
    halted_reason = ""

    for plan_idx, cur_plan in enumerate(plans):
        if plan_idx > 0 and stream.platform != "web":
            await asyncio.sleep(RateLimiter.jitter_delay_sec(g.split_delay_min_ms, g.split_delay_max_ms))

        # A long turn can trip the breaker / hourly cap / quiet hours halfway through:
        # stop before the next plan instead of blindly sending everything.
        if delivered_texts:
            halted_reason = _followup_block()
            if halted_reason:
                break

        chosen_meme = None
        if memes_enabled and dctx.meme_vault is not None:
            explicit_meme = bool(cur_plan.meme_id or cur_plan.meme_query or cur_plan.meme_only)
            react_only_plan = bool(
                getattr(cur_plan, "reaction_emoji", None) and not cur_plan.bubbles and not cur_plan.meme_only
            )
            # 纯甩图（meme_only / 无正文）不受冷却拦阻；文字+附图混发时遵守 cooldown_turns，防止连发刷屏。
            _meme_cd_fn = getattr(dctx.meme_vault, "in_cooldown", None)
            _in_meme_cd = bool(callable(_meme_cd_fn) and _meme_cd_fn())
            _explicit_allowed = bool(explicit_meme and (cur_plan.meme_only or not cur_plan.bubbles or not _in_meme_cd))
            if _explicit_allowed or (plan_idx == 0 and not react_only_plan and dctx.meme_vault.can_auto_attach()):
                chosen_meme = dctx.meme_vault.pick_for_reply(
                    meme_id=cur_plan.meme_id,
                    meme_query=cur_plan.meme_query,
                    intent_text=cur_plan.intent,
                    mood_label=active_state.mood_label,
                    allow_loose=bool(cur_plan.meme_only and not cur_plan.bubbles),
                )

        same_focus_target = (plan_idx == 0) and (
            not cur_plan.reply_to_msg_id
            or not focus_msg_id
            or str(cur_plan.reply_to_msg_id) == str(focus_msg_id)
        )
        plan_preset_focus_ids = planner_focus_ids if (planner_focus_ids is not None and same_focus_target) else None

        # Layer 1: `[react:...]` attaches an emoji reaction; it may be the only output of a plan.
        plan_reacted = False
        plan_sent_msg = False
        react_emoji = str(getattr(cur_plan, "reaction_emoji", "") or "").strip()
        react_handler = (getattr(dctx, "react_handlers", None) or {}).get(stream.platform)
        if react_emoji and react_handler is not None:
            react_target = str(getattr(cur_plan, "reaction_msg_id", "") or focus_msg_id or "").strip()
            if react_target:
                try:
                    react_res = await react_handler(stream_id, react_target, react_emoji)
                except Exception as exc:
                    dctx._log("debug", f"贴表情回应失败（忽略）：{type(exc).__name__}")
                    react_res = False
                if react_res is not False:
                    plan_reacted = True
                    # Trace/UI marker only; never written into raw_messages as fake chat text.
                    delivered_texts.append(f"[react:{react_emoji}]")

        bubbles: list[str] = []
        max_b = (
            2
            if trigger_type == "proactive"
            else (4 if stream.platform == "web" else (2 if stream.chat_type == "group" else 3))
        )
        if cur_plan.meme_only:
            # 没匹配到表情时绝不把内部 intent 当正文泄漏出去。
            if chosen_meme is None and cur_plan.bubbles:
                bubbles = sanitize_bubbles(cur_plan.bubbles, max_bubbles=max_b)
        elif cur_plan.bubbles:
            # 唯一表达者：Planner 基于完整记忆、人物关系、工具和全局心情直接写最终台词。
            # 不再二次改写、随机丢气泡或另发一次模型请求；超过上限时合并尾巴绝不静默丢字。
            cleaned = sanitize_bubbles(cur_plan.bubbles, max_bubbles=max_b)
            if ch_caps is not None and not ch_caps.supports_multi_bubble:
                one = " ".join(cleaned).strip()
                if ch_caps.max_reply_chars > 0:
                    one = one[: ch_caps.max_reply_chars].strip()
                bubbles = [one] if one else []
            elif stream.platform == "web":
                bubbles = cleaned
            else:
                bubbles = humanize_chat_bubbles(
                    cleaned,
                    max_bubbles=max_b,
                    split_threshold=110,
                )

        mention_uid, mention_label = "", ""
        if stream.chat_type == "group" and cur_plan.mention_person_id:
            mention_uid, mention_label = await _resolve_plan_mention(
                dctx, stream=stream, stream_id=stream_id, plan=cur_plan, recent=recent
            )

        cleaned_bubbles = [
            cleaned_text
            for raw_text in bubbles
            if (
                cleaned_text := _clean_outbound_text(
                    raw_text, platform=stream.platform, allow_react=has_react_handler
                )
            )
        ]

        for idx, text in enumerate(cleaned_bubbles):
            if idx > 0 and stream.platform != "web":
                await asyncio.sleep(RateLimiter.jitter_delay_sec(g.split_delay_min_ms, g.split_delay_max_ms))
            if idx > 0:
                halted_reason = _followup_block()
                if halted_reason:
                    break
            reply_id = cur_plan.reply_to_msg_id if idx == 0 else None
            cur_mention = mention_uid if idx == 0 else ""
            if cur_mention and mention_label:
                # 防止 JSON mention 与正文行首 @昵称 叠加造成双重 @（如 `@梅菲斯特 @梅菲斯特 /猜ego`）
                _dup_at = re.match(
                    rf"^@{re.escape(mention_label)}(?:[\s,，:：]+|$)",
                    text.lstrip(),
                    re.IGNORECASE,
                )
                if _dup_at:
                    _stripped = text.lstrip()[_dup_at.end() :].strip()
                    if _stripped:
                        text = _stripped
            h_params = inspect.signature(handler).parameters
            if idx == 0 and cur_mention and mention_label:
                # 全路径透传 @ 称呼：直发通道（如外部桥接通道）据此拼 @<群名片> 前缀
                # 先拷贝再写：绝不原地修改调用方传入的 outbound_meta
                outbound_meta = dict(outbound_meta or {})
                outbound_meta["mention_label"] = mention_label
            accepts_meta = "meta" in h_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in h_params.values()
            )
            extra_kw: dict[str, Any] = {"meta": outbound_meta} if (accepts_meta and outbound_meta) else {}
            if cur_mention and len([p for p in h_params.values() if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]) >= 4:
                receipt = await handler(stream_id, text, reply_id or "", cur_mention, **extra_kw)
            elif cur_mention:
                receipt = await handler(stream_id, f"@{mention_label} {text}", reply_id or "", **extra_kw)
            else:
                receipt = await handler(stream_id, text, reply_id or "", **extra_kw)

            saved_text = f"@{mention_label} {text}" if (idx == 0 and mention_uid and mention_label) else text
            if not receipt.ok:
                if receipt.deferred_to_review and dctx.channel_manager is not None:
                    # 无阻塞回落审阅箱（如外部通道判定用户正忙或会话未可见）：
                    # 不写 error trace、不误记 guard、不继续后续气泡，保留原因字段交主人查看与批准放行。
                    target_meta = dict(outbound_meta or {})
                    if mention_label:
                        target_meta["mention_label"] = mention_label
                    if cur_mention:
                        target_meta["mention_uid"] = cur_mention
                    if reply_id:
                        target_meta.setdefault("reply_to_msg_id", str(reply_id))
                    if thread_context:
                        target_meta.setdefault("thread_context", dict(thread_context))
                    deferred_reason = str(receipt.error or "").strip()[:240]
                    if deferred_reason:
                        target_meta["deferred_reason"] = deferred_reason
                    dctx._log(
                        "warn",
                        f"[{stream.platform}] 自动直发受阻，已转入审阅箱（{stream_id}）：{deferred_reason or 'deferred_to_review'}",
                    )
                    draft = await dctx.channel_manager.enqueue_review_draft(
                        platform=stream.platform,
                        stream_id=stream_id,
                        chat_type=stream.chat_type,
                        draft_text=saved_text,
                        target_meta=target_meta,
                        trace_id=trace_id,
                    )
                    if draft is not None:
                        delivered_texts.append(saved_text)
                        return delivered_texts, "queued_for_review"
                if plan_reacted and not plan_sent_msg:
                    dctx.guard.record_sent(stream_id, stream.platform)
                err_detail = str(receipt.error or "").strip() or "delivery_failed"
                await dctx._record_trace(
                    trace_id=trace_id,
                    stream_id=stream_id,
                    trigger_type=trigger_type,
                    decision="error",
                    compressor_out=sensor_summary,
                    recalled_refs=recalled_refs,
                    tool_calls=tool_calls,
                    planner_out=planner_raw,
                    expressor_out=f"delivery_failed:{err_detail}",
                )
                return delivered_texts, err_detail

            delivered_texts.append(saved_text)
            plan_sent_msg = True
            dctx.guard.record_sent(stream_id, stream.platform)
            # 合并本轮自动聚焦的图 + Planner 主动调用 vision_read 看过的图，供下一轮路由器打标「★我上一轮刚看过」
            turn_focused = list(plan_preset_focus_ids or [])
            for tc in tool_calls or []:
                if isinstance(tc, dict) and tc.get("tool") == "vision_read":
                    v_iid = str((tc.get("args") or {}).get("image_id") or "").strip()
                    if v_iid and v_iid not in turn_focused:
                        turn_focused.append(v_iid)
            self_meta: dict[str, Any] = {}
            if turn_focused:
                self_meta["focused_imgs"] = turn_focused
            if reply_id:
                self_meta["reply_to_msg_id"] = str(reply_id)
            self_ev = await dctx._record_self_message(
                stream,
                saved_text,
                msg_id=receipt.message_id,
                emit_text=text,
                raw_meta=(self_meta or None),
            )
            if delivered_msg_ids_out is not None and getattr(self_ev, "msg_id", ""):
                delivered_msg_ids_out.append(str(self_ev.msg_id))

        if halted_reason:
            if plan_reacted and not plan_sent_msg:
                dctx.guard.record_sent(stream_id, stream.platform)
            break

        if chosen_meme is not None and meme_handler is not None and dctx.meme_vault is not None:
            loaded = dctx.meme_vault.read_bytes(chosen_meme.meme_id)
            if loaded is not None:
                raw_bytes, rec = loaded
                if bubbles and stream.platform != "web":
                    await asyncio.sleep(RateLimiter.jitter_delay_sec(g.split_delay_min_ms, g.split_delay_max_ms))
                if plan_sent_msg:
                    halted_reason = _followup_block()
                    if halted_reason:
                        if plan_reacted and not plan_sent_msg:
                            dctx.guard.record_sent(stream_id, stream.platform)
                        break
                m_reply_id = (cur_plan.reply_to_msg_id or "") if not bubbles else ""
                m_receipt = await meme_handler(
                    stream_id,
                    raw_bytes,
                    mime=rec.mime,
                    reply_to_msg_id=m_reply_id,
                    summary=rec.description[:20],
                )
                if m_receipt.ok:
                    dctx.meme_vault.mark_used(rec.meme_id)
                    media_url = f"/api/memes/{rec.meme_id}/raw"
                    _m_title = str(getattr(rec, "title", "") or "").strip()
                    _m_desc = str(rec.description or "").strip()
                    _m_note = (
                        f"{_m_title}：{_m_desc}"
                        if _m_title and _m_title not in _m_desc[:20]
                        else (_m_desc or _m_title or rec.meme_id)
                    )[:64]
                    meme_txt = f"[表情包:{_m_note}]"
                    delivered_texts.append(meme_txt)
                    plan_sent_msg = True
                    dctx.guard.record_sent(stream_id, stream.platform)
                    meme_meta: dict[str, Any] = {"meme_id": rec.meme_id, "media_url": media_url}
                    if m_reply_id:
                        meme_meta["reply_to_msg_id"] = str(m_reply_id)
                    meme_ev = await dctx._record_self_message(
                        stream,
                        meme_txt,
                        msg_id=m_receipt.message_id or f"self_meme_{uuid.uuid4().hex[:10]}",
                        raw_meta=meme_meta,
                        extra_emit={"meme_id": rec.meme_id, "media_url": media_url},
                    )
                    if delivered_msg_ids_out is not None and getattr(meme_ev, "msg_id", ""):
                        delivered_msg_ids_out.append(str(meme_ev.msg_id))
        elif dctx.meme_vault is not None:
            dctx.meme_vault.note_turn_without_meme()

        # Reaction-only plan still records one outbound event for rate limiting.
        if plan_reacted and not plan_sent_msg:
            dctx.guard.record_sent(stream_id, stream.platform)

    if halted_reason:
        await dctx._record_trace(
            trace_id=trace_id,
            stream_id=stream_id,
            trigger_type=trigger_type,
            decision="stopped_by_guard",
            compressor_out=sensor_summary,
            recalled_refs=recalled_refs,
            tool_calls=tool_calls,
            planner_out=planner_raw,
            expressor_out=f"followup_blocked:{halted_reason}",
        )
    return delivered_texts, ""


async def deliver_meme_direct(dctx, stream_id: str, meme_id: str) -> dict[str, Any]:
    if dctx.meme_vault is None:
        return {"ok": False, "error": "表情包图库未初始化"}
    loaded = dctx.meme_vault.read_bytes(meme_id)
    if loaded is None:
        return {"ok": False, "error": "未找到该表情包"}
    stream = await dctx.streams.get_stream(stream_id)
    if not stream:
        return {"ok": False, "error": "目标窗口不存在"}
    meme_handler = dctx.meme_handlers.get(stream.platform)
    if meme_handler is None:
        return {"ok": False, "error": f"当前平台 {stream.platform} 未注册表情包发送器"}
    raw_bytes, rec = loaded
    async with dctx._get_stream_lock(dctx._stream_send_locks, stream_id):
        receipt = await meme_handler(stream_id, raw_bytes, mime=rec.mime, summary=rec.description[:20])
        if not receipt.ok:
            return {"ok": False, "error": receipt.error}
        dctx.meme_vault.mark_used(rec.meme_id)
        media_url = f"/api/memes/{rec.meme_id}/raw"
        meme_txt = f"[表情包:{rec.description[:28]}]"
        ev = await dctx._record_self_message(
            stream,
            meme_txt,
            msg_id=receipt.message_id or f"self_meme_{uuid.uuid4().hex[:10]}",
            raw_meta={"meme_id": rec.meme_id, "media_url": media_url},
            extra_emit={"meme_id": rec.meme_id, "media_url": media_url},
        )
        return {"ok": True, "message_id": ev.msg_id, "media_url": media_url}
