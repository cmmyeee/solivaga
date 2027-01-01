"""Ingress, debounce scheduling, repeater, and addressee helpers for HeartFlowEngine."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from app.schemas import UnifiedMessageEvent, TriggerType

logger = __import__("logging").getLogger("app.brain.heartflow")






def repeat_candidate(text: str) -> str | None:
    raw = str(text or "")
    if "[@" in raw or "@我" in raw or _FAST_LANE_HEAVY_RE.search(raw):
        # 点名/带图/带引用/带链接的消息本来就不是「同一句话」，别拿来复读
        return None
    plain = _FAST_LANE_TAG_RE.sub("", raw).strip()
    if not (_REPEAT_MIN_CHARS <= len(plain) <= _REPEAT_MAX_CHARS):
        return None
    if _REPEAT_BLOCK_RE.search(plain):
        return None
    return plain

def repeater_hit(window: list[dict[str, Any]], *, text: str, now_ms: int, min_speakers: int = 2) -> bool:
    """90 秒窗口内，至少 N 个不同真人发过同一句短话 → 可复读。"""
    fresh = [w for w in window if now_ms - int(w.get("at") or 0) <= _REPEAT_WINDOW_SEC * 1000]
    speakers = {str(w.get("uid") or "") for w in fresh if str(w.get("text") or "") == text}
    speakers.discard("")
    return len(speakers) >= min_speakers

def merge_pending_focus(
    prev_meta: dict[str, Any] | None,
    *,
    trigger: str,
    msg_id: str,
    person_id: str,
    limit: int = 2,
) -> list[dict[str, str]]:
    """防抖窗口里的「被点名焦点」合并：最多留 limit 条、每人一条、新的优先。

    以前 2s 内 A、B 前后脚 @我，B 的事件会 cancel 掉 A 的任务，只留 B 的 msg_id，
    A 的提问就只剩聊天窗里一行，锚点不再提它 —— 表现就是「问了两个问题只答一个」。
    """
    prev_focus: list[dict[str, str]] = []
    if prev_meta:
        prev_focus = [dict(x) for x in (prev_meta.get("focus") or []) if isinstance(x, dict)]
        if prev_meta.get("trigger") in ("at_mention", "name_mention", "poke") and prev_meta.get("msg_id"):
            prev_focus.append(
                {"msg_id": str(prev_meta["msg_id"]), "person_id": str(prev_meta.get("person_id") or "")}
            )
    if trigger in ("at_mention", "name_mention", "poke") and msg_id:
        prev_focus.append({"msg_id": msg_id, "person_id": person_id})

    merged: list[dict[str, str]] = []
    seen_pids: set[str] = set()
    seen_mids: set[str] = set()
    for item in reversed(prev_focus):
        mid = str(item.get("msg_id") or "")
        fpid = str(item.get("person_id") or "")
        if not mid or mid in seen_mids or (fpid and fpid in seen_pids):
            continue
        merged.append({"msg_id": mid, "person_id": fpid})
        seen_mids.add(mid)
        if fpid:
            seen_pids.add(fpid)
        if len(merged) >= max(1, int(limit)):
            break
    merged.reverse()
    return merged


def followup_debounce_delay(
    base_delay_sec: float,
    *,
    now_ms: int,
    last_followup_spoke_at: int,
    min_gap_sec: int,
) -> float:
    """接话冷却期内的消息不丢弃：把防抖截止时间顺延到冷却结束之后。"""
    gap_ms = max(0, int(min_gap_sec or 0)) * 1000
    last_ms = int(last_followup_spoke_at or 0)
    if gap_ms <= 0 or last_ms <= 0:
        return float(base_delay_sec)
    remaining_ms = gap_ms - (int(now_ms) - last_ms)
    if remaining_ms <= 0:
        return float(base_delay_sec)
    return max(float(base_delay_sec), remaining_ms / 1000.0 + 0.15)


import re
_REPEAT_WINDOW_SEC = 90
_REPEAT_MIN_CHARS = 2
_REPEAT_MAX_CHARS = 35
_REPEAT_PROBABILITY = 0.30
_REPEAT_TAG_RE = re.compile(r"\[[^\]]{0,80}\]")
_REPEAT_HEAVY_RE = re.compile(r"[\[〔](?:图片|引用|转发|视频|语音|文件)|图片不可用|图片加载失败|https?://|www\.|BV[0-9A-Za-z]{8,}")
_REPEAT_BLOCK_RE = re.compile(r"@|[\[〔\]〕]|https?://|^[/／!！]|命令|帮我|给我|禁言|退群|踢了|举报")
_AT_NAME_RE = re.compile(r"[\[〔]@([^\]〕\s]{1,24})[\]〕]")

from app.guard.rate_limiter import RateLimiter
from app.memory.indexer import strip_chat_noise_tags
from app.memory.bot_aliases import looks_like_bot_template_message
_REPEAT_COOLDOWN_SEC = 120
_FAST_LANE_TAG_RE = _REPEAT_TAG_RE
_FAST_LANE_HEAVY_RE = _REPEAT_HEAVY_RE

class TurnIngressMixin:
    """Mixin: methods rely on HeartFlowEngine shared state (explicit self)."""

    async def _maybe_repeat(
        self,
        stream: Any,
        ev: UnifiedMessageEvent,
        person: Any,
        *,
        now_ms: int,
    ) -> dict[str, Any] | None:
        """0-Token 复读机：≥2 个不同真人在 90s 内刷同一句短话，就跟着复读一遍。

        全程不调用任何模型；但仍必须过 DeliveryGuard、窗口发送锁，并写回消息库。
        """
        text = repeat_candidate(ev.content_text)
        if text is None:
            return None
        sid = stream.stream_id
        ch_adapter = (
            self.channel_manager.get(stream.platform)
            if getattr(self, "channel_manager", None) is not None
            else None
        )
        if ch_adapter is not None:
            # 外部通道可禁用复读机；开启审阅箱的通道绝不允许复读机绕过审阅箱直发。
            allows_repeater = getattr(ch_adapter, "allows_repeater", None)
            if callable(allows_repeater) and not allows_repeater(stream_id=sid):
                return None
            if ch_adapter.should_review_before_send(stream_id=sid, chat_type=stream.chat_type):
                return None
        window = self._repeat_window.setdefault(sid, [])
        window.append({"uid": str(person.person_id or ""), "text": text, "at": now_ms})
        cutoff = now_ms - _REPEAT_WINDOW_SEC * 1000
        self._repeat_window[sid] = [w for w in window if int(w.get("at") or 0) >= cutoff][-40:]

        if not repeater_hit(self._repeat_window[sid], text=text, now_ms=now_ms):
            return None
        if now_ms < self._repeat_cooldown.get(sid, 0):
            return None
        _cfg_hf = self.config.app.heartflow
        _prob = float(getattr(_cfg_hf, "repeater_probability", _REPEAT_PROBABILITY))
        if self._repeat_rng.random() >= _prob:
            return None
        handler = self.send_handlers.get(stream.platform)
        if handler is None:
            return None

        async with self._get_stream_lock(self._stream_send_locks, sid):
            guard_res = self.guard.can_send(
                sid,
                platform=stream.platform,
                chat_type=stream.chat_type,
                is_direct_trigger=False,
                is_owner=False,
            )
            if not guard_res.allowed:
                return None
            g = self.config.app.guard
            if stream.platform != "web":
                await asyncio.sleep(RateLimiter.jitter_delay_sec(g.typing_delay_min_ms, g.typing_delay_max_ms))
            receipt = await handler(sid, text, "")
            if not receipt.ok:
                self._log("warn", f"复读机发送失败（{sid}）：{receipt.error}")
                return None
            self.guard.record_sent(sid, stream.platform)
            self._repeat_count += 1
            _cd = int(getattr(self.config.app.heartflow, "repeater_cooldown_sec", _REPEAT_COOLDOWN_SEC))
            self._repeat_cooldown[sid] = now_ms + _cd * 1000
            await self._record_self_message(stream, text, msg_id=receipt.message_id or "", raw_meta={"repeat": True})
            await self._emit("repeater_sent", {"stream_id": sid, "text": text})
            return {"text": text}

    async def _resolve_turn_addressee(self, stream_id: str, msg_id: str) -> str:
        """只认本条消息里的显式结构：真实 @ 了谁，或显式引用了谁的原话。

        不再用「谁上一条 @ 过谁」「线程箭头」之类的跨消息时间窗猜测收件人。
        返回空串表示没有显式第三人指向（冲群里 / 就是我 / 认不出）。
        """
        mid = str(msg_id or "").strip()
        if not mid:
            return ""
        try:
            rows = [dict(r) for r in await self.streams.recent_messages(stream_id, limit=64)]
        except Exception:
            return ""
        row = next((r for r in rows if str(r.get("msg_id") or "") == mid), None)
        if row is None:
            return ""
        bot_name = (self.config.app.persona.name or "").strip().lower()
        txt = str(row.get("content_text") or "")
        for name in _AT_NAME_RE.findall(txt):
            nm = str(name).strip()
            if not nm or nm == "我":
                continue
            if bot_name and nm.lower() == bot_name:
                continue
            return nm[:24]
        try:
            from app.brain.thread_graph import parse_msg_reference

            by_id = {str(r.get("msg_id") or ""): r for r in rows if r.get("msg_id")}
            qid, _snip, _body, _qseq, _ats = parse_msg_reference(dict(row), by_id=by_id, window=rows)
            parent = by_id.get(str(qid or ""))
            if parent is not None and not parent.get("is_self"):
                nm = str(parent.get("sender_name") or "").strip()
                if nm and (not bot_name or nm.lower() != bot_name):
                    return nm[:24]
        except Exception as exc:
            self._log("debug", f"引用对象解析失败：{type(exc).__name__}")
        return ""

    async def on_incoming_event(self, ev: UnifiedMessageEvent, *, schedule_turn: bool = True) -> None:
        ev.content_text = self.firewall.sanitize_text(ev.content_text)
        if not ev.content_text:
            return
        if not ev.is_self:
            # A022：只要还有真人说话，自主间隔立刻回到基准，别让退避越滚越大
            self._reset_autonomy_backoff()

        from app.memory.scopes import resolve_trust_tier

        if not ev.trust_tier:
            ev.trust_tier = resolve_trust_tier(
                platform=ev.platform,
                chat_type=ev.chat_type,
                is_owner=ev.is_owner,
                stream_id=ev.stream_id,
            )

        if ev.platform == "qq" and (ev.is_owner or ev.sender_uid in self.config.app.onebot.allowed_private_users):
            for m in re.findall(r"\b\d{5,13}\b", ev.content_text):
                self.recent_mentions[m] = time.time() + 900.0

        # 双轨人物识别：
        # - public_thread（B站评论等公开广场）绝不为陌生路人建档污染 person_store，
        #   仅只读匹配已关联的熟人/主人档案（保轨 A 熟人关系与称呼，绝不失忆变脸）。
        # - 其他私聊/群聊/Web 正常 upsert_seen 建档更新。
        person: Any = None
        if ev.chat_type == "public_thread" and hasattr(self.persons, "resolve_existing"):
            person = await self.persons.resolve_existing(ev.platform, ev.sender_uid)
            if person is not None:
                ev.person_id = person.person_id
                if person.relationship == "owner":
                    ev.is_owner = True
            else:
                ev.person_id = f"guest:{ev.platform}:{ev.sender_uid}"
        elif ev.platform == "qq" and str(ev.sender_uid or "").strip() in ("", "0"):
            # 系统/被动通知可能带空 UID 或 "0"；绝不为它创建幽灵人物档案。
            ev.person_id = ""
            person = None
        else:
            person = await self.persons.upsert_seen(
                ev.platform,
                ev.sender_uid,
                ev.sender_name,
                stream_id=ev.stream_id,
                stream_tag=ev.chat_name or ev.stream_id,
                is_owner=ev.is_owner,
            )
            ev.person_id = person.person_id
            # 跨平台合并档案：外部平台账号已在 WebUI 并入主人档案时，入站也要认出主人。
            # 群内主人仍由 app/policy.py 锁定 group_social，只有私聊会升到 owner_private。
            if (
                person is not None
                and str(person.relationship or "").strip().lower() == "owner"
                and not ev.is_owner
            ):
                ev.is_owner = True
                ev.trust_tier = resolve_trust_tier(
                    platform=ev.platform,
                    chat_type=ev.chat_type,
                    is_owner=True,
                    stream_id=ev.stream_id,
                )
        # Prefer already-known PersonStore display_name when an event arrives with only a raw numeric UID/placeholder
        cur_name = str(ev.sender_name or "").strip()
        stream_name = (
            person.display_name_for_stream(ev.stream_id)
            if person is not None and person.person_id
            else ""
        )
        if (
            person is not None
            and stream_name
            and not stream_name.isdigit()
            and not stream_name.startswith("用户_")
            and (not cur_name or cur_name.isdigit() or cur_name == ev.sender_uid or cur_name.startswith(("用户_", "QQ")))
        ):
            ev.sender_name = stream_name

        # If this is a recall notice, annotate the original message in raw_messages as [已撤回]
        # and enrich the recall notice with the original snippet if not already included.
        recalled_mid = str((ev.raw_meta or {}).get("recalled_msg_id") or "").strip()
        if recalled_mid and ev.msg_id.startswith("recall_"):
            r_db = getattr(self.streams, "db", None)
            if r_db is not None:
                try:
                    orig_row = await r_db.fetchone(
                        "SELECT msg_id, content_text FROM raw_messages WHERE stream_id = ? AND msg_id = ?",
                        (ev.stream_id, recalled_mid),
                    )
                    if not orig_row and str((ev.raw_meta or {}).get("message_seq") or "").isdigit():
                        mseq = int(ev.raw_meta["message_seq"])
                        if mseq > 0:
                            orig_row = await r_db.fetchone(
                                "SELECT msg_id, content_text FROM raw_messages WHERE stream_id = ? "
                                "AND CAST(json_extract(raw_meta_json, '$.message_seq') AS INTEGER) = ?",
                                (ev.stream_id, mseq),
                            )
                    if orig_row:
                        orig_txt = str(orig_row.get("content_text") or "").strip()
                        if orig_txt != "[已撤回]":
                            await r_db.execute(
                                "UPDATE raw_messages SET content_text = ? WHERE msg_id = ?",
                                ("[已撤回]", orig_row["msg_id"]),
                            )
                        if self.image_cache is not None and hasattr(self.image_cache, "delete_by_msg_id"):
                            try:
                                self.image_cache.delete_by_msg_id(str(orig_row["msg_id"]))
                            except Exception as exc:
                                self._log("debug", f"撤回消息图片缓存删除失败：{type(exc).__name__}")
                    elif self.image_cache is not None and hasattr(self.image_cache, "delete_by_msg_id"):
                        try:
                            self.image_cache.delete_by_msg_id(recalled_mid)
                        except Exception as exc:
                            self._log("debug", f"撤回消息图片缓存删除失败（短号）：{type(exc).__name__}")
                except Exception as exc:
                    self._log("debug", f"撤回消息数据库/图片清理失败：{type(exc).__name__}")
            # 若本群正在防抖等待触发的恰恰是刚被撤回的这条消息，立即取消防抖任务，
            # 避免 2~3 秒后仍醒来对着一条「[已撤回]」空发回复。
            pending_meta = self._pending_direct_meta.get(ev.stream_id)
            recalled_candidates = {recalled_mid}
            if recalled_mid.startswith("ob_"):
                recalled_candidates.add(recalled_mid[3:])
            elif recalled_mid.isdigit():
                recalled_candidates.add(f"ob_{recalled_mid}")
            self.hot_sessions.invalidate_if_contains_msg(ev.stream_id, recalled_candidates, reason="msg_recalled")
            if pending_meta:
                raw_focus = [x for x in (pending_meta.get("focus") or []) if isinstance(x, dict)]
                kept_focus = [x for x in raw_focus if str(x.get("msg_id") or "") not in recalled_candidates]
                if len(kept_focus) != len(raw_focus):
                    pending_meta["focus"] = kept_focus
                if str(pending_meta.get("msg_id") or "") in recalled_candidates:
                    if not kept_focus:
                        old_db = self._debounce_tasks.pop(ev.stream_id, None)
                        if old_db and not old_db.done():
                            old_db.cancel()
                        self._pending_direct_meta.pop(ev.stream_id, None)
                    else:
                        nxt = kept_focus[-1]
                        nxt_mid = str(nxt.get("msg_id") or "")
                        meta_map = pending_meta.get("meta_by_msg") if isinstance(pending_meta.get("meta_by_msg"), dict) else {}
                        snap = meta_map.get(nxt_mid) if nxt_mid else None
                        if isinstance(snap, dict):
                            pending_meta.update(snap)
                            pending_meta["focus"] = kept_focus
                        elif "is_owner" in nxt:
                            pending_meta["msg_id"] = nxt_mid
                            if nxt.get("person_id"):
                                pending_meta["person_id"] = str(nxt.get("person_id") or "")
                            if nxt.get("trigger"):
                                pending_meta["trigger"] = str(nxt.get("trigger") or "")
                            pending_meta["is_owner"] = bool(nxt.get("is_owner"))
                            pending_meta["is_bot"] = bool(nxt.get("is_bot", False))
                            pending_meta["sender_uid"] = str(nxt.get("sender_uid") or "")
                            pending_meta["is_explicit_at"] = bool(nxt.get("is_explicit_at", False))
                            pending_meta["addressee"] = str(nxt.get("addressee") or "")
                            pending_meta["reason"] = str(nxt.get("reason") or "")
                            pending_meta["thread_context"] = dict(nxt.get("thread_context") or {})
                            pending_meta["outbound_meta"] = dict(nxt.get("outbound_meta") or {})
                        else:
                            # Cannot safely reconstruct original sender/owner flags; cancel debounce instead of leaking recalled owner privilege.
                            old_db = self._debounce_tasks.pop(ev.stream_id, None)
                            if old_db and not old_db.done():
                                old_db.cancel()
                            self._pending_direct_meta.pop(ev.stream_id, None)

        inserted = await self.streams.ingest_message(ev)
        if not inserted:
            return
        await self._emit(
            "message_received",
            {
                "stream_id": ev.stream_id,
                "person_id": person.person_id if person is not None else ev.person_id,
                "sender_name": (
                    person.display_name_for_stream(ev.stream_id) if person is not None and person.person_id else ev.sender_name
                ),
                "content_text": ev.content_text,
                "is_self": ev.is_self,
                "created_at": ev.created_at,
            },
        )
        if ev.is_self:
            return
        if bool((ev.raw_meta or {}).get("passive_notice")):
            # G14: 退群/被移出群时给该人在本群留下状态记录，避免之后仍将其当作本群在场者
            if (
                ev.chat_type == "group"
                and str((ev.raw_meta or {}).get("notice_type") or "") == "group_decrease"
                and person is not None
                and person.person_id
                and person.person_id != "SELF"
            ):
                try:
                    grp_label = str(ev.chat_name or ev.stream_id)[:24]
                    note_txt = f"已离开群聊「{grp_label}」"
                    if hasattr(self.persons, "apply_fact_operations"):
                        await self.persons.apply_fact_operations(
                            person.person_id,
                            [{"op": "add", "tag": "状态", "fact": note_txt}],
                        )
                    else:
                        await self.persons.update_impression(person.person_id, append_fact=note_txt)
                except Exception as exc:
                    self._log("debug", f"退群状态记录失败：{type(exc).__name__}")
            # 改群名片/贴表情/入退群等群动态只写入现场记录供下次发言参考，绝不主动唤醒或触发复读。
            return
        self._unreplied_proactive[ev.stream_id] = 0

        stream = await self.streams.get_stream(ev.stream_id)
        if stream and not stream.enabled:
            return

        ch_adapter = (
            self.channel_manager.get(ev.platform)
            if getattr(self, "channel_manager", None) is not None
            else None
        )
        allow_unprompted_wake = True
        if ch_adapter is not None:
            wake_gate = getattr(ch_adapter, "allows_unprompted_group_wake", None)
            if callable(wake_gate):
                allow_unprompted_wake = bool(wake_gate(stream_id=ev.stream_id))

        hf_cfg = self.config.app.heartflow
        is_known_bot = bool(
            ev.chat_type == "group"
            and not ev.is_owner
            and (
                (ev.platform == "qq" and ev.sender_uid in set(self.config.app.onebot.bot_ids))
                or (person is not None and str(person.relationship or "").strip().lower() == "bot")
                or looks_like_bot_template_message(ev.content_text)
            )
        )
        bot_name = (self.config.app.persona.name or "").strip().lower()
        raw_meta_dict = ev.raw_meta if isinstance(ev.raw_meta, dict) else {}
        if "at_targets" in raw_meta_dict:
            mentions_other = bool(raw_meta_dict.get("at_targets"))
        else:
            mentions_other = bool(re.search(r"\[@(?!我\])[^\]]+\]", ev.content_text))
        # 「名字出现在正文」和「真的 @ 我」是两件事：前者多半是第三人称聊我（「你评价一下机器人」），
        # 可能是评论我、也可能是替我说话；后者才是对方在叫我。两者混成同一个 at_mention，提示词就会写
        # 「触发:@我」，把转录里已经算对的「甲 -> 乙」盖掉——模型于是去答一条不属于自己的问题。
        name_in_text = bool(bot_name and bot_name in ev.content_text.lower())
        name_called = bool(
            allow_unprompted_wake
            and hf_cfg.wake_on_name
            and ev.chat_type == "group"
            and bot_name
            and name_in_text
            and not ev.is_at_bot
            and not mentions_other
        )
        # 触发留痕：事后能一条条查出「凭什么判成在叫我」（以前这类误判只能人工翻聊天记录）。
        trigger_reason = "explicit_at" if ev.is_at_bot else ""
        turn_addressee = ""
        if name_called:
            # 名字在句首基本就是「在叫我」（机器人你过来）；不在句首多半是被当成对象聊（评价一下机器人），
            # 这时才去查「这句其实是跟谁说的」。查错了也只是少了提示，不会错判成必答。
            lead_txt = re.sub(r"^[\s\[@，,：:。.！!？?~～]+", "", str(ev.content_text or "").lower())
            trigger_reason = "name_in_text+leading" if lead_txt.startswith(bot_name) else "name_in_text"
            if not lead_txt.startswith(bot_name):
                turn_addressee = await self._resolve_turn_addressee(ev.stream_id, str(ev.msg_id or ""))
                if turn_addressee:
                    trigger_reason = f"name_in_text->{turn_addressee}"
        plain_no_tags = strip_chat_noise_tags(ev.content_text)
        now_ms = int(time.time() * 1000)
        recently_spoke = bool(
            ev.chat_type == "group"
            and hf_cfg.focus_followup_sec > 0
            and stream
            and stream.last_spoke_at > 0
            and (now_ms - stream.last_spoke_at) <= hf_cfg.focus_followup_sec * 1000
        )
        # 群聊被动接话节流：仅按客观节奏冷却（followup_min_gap_sec），不再用关键词正则硬猜「水贴」或「闭嘴」代模型决定内容。
        # 冷却期内到达的接话**不丢弃**：仍然入队，只把防抖尾巴顺延到冷却结束（旧逻辑会静默少回一轮）。
        last_fu_ms = int(self._last_followup_spoke_at.get(ev.stream_id, 0) or 0)
        in_followup = bool(
            allow_unprompted_wake
            and recently_spoke
            and not is_known_bot
            and not (mentions_other and not ev.is_at_bot and not name_called)
            and bool(plain_no_tags)
        )

        # 0-Token 复读机：群里好几个人同时刷同一句短话时跟着复读一遍（不花任何模型 token）
        if (
            ev.chat_type == "group"
            and stream is not None
            and not is_known_bot
            and not ev.is_at_bot
            and not name_called
            and bool(getattr(self.config.app.heartflow, "repeater_enabled", True))
        ):
            try:
                await self._maybe_repeat(stream, ev, person, now_ms=now_ms)
            except Exception as exc:
                self._log("warn", f"复读机跳过（{ev.stream_id}）：{type(exc).__name__}")

        # Known bots never wake via plain name_called/followup; explicit @ still enters Planner
        # with bot situational context so the model itself chooses whether to continue or go silent.
        should_start_turn = (
            ev.platform == "web"
            or ev.chat_type == "private"
            or ev.chat_type == "public_thread"
            or (ev.chat_type == "group" and ((ev.is_at_bot) or (not is_known_bot and (name_called or in_followup))))
        )

        # schedule_turn=False：入口已完成持久化与副作用，但由调用方直接执行回合
        # （Web 主人直聊）。取消尚未开始的本窗口旧防抖并清掉旧锚点；已经开始
        # 的回合不在这里，它由 _stream_turn_locks 自然串行，绝不能被这里取消。
        if not schedule_turn:
            old_db = self._debounce_tasks.pop(ev.stream_id, None)
            if old_db is not None and not old_db.done():
                old_db.cancel()
            self._pending_direct_meta.pop(ev.stream_id, None)
            return

        if should_start_turn:
            if ev.platform == "web":
                trigger: TriggerType = "web_chat"
                delay_sec = 0.05
            elif ev.chat_type == "public_thread":
                trigger = "comment_mention" if ev.is_at_bot else "comment_reply"
                delay_sec = 0.2
            elif ev.chat_type == "private":
                priv_ms = int(getattr(hf_cfg, "private_debounce_ms", 1000) or 1000)
                if "private_debounce_ms" not in getattr(hf_cfg, "model_fields_set", set()):
                    priv_ms = min(priv_ms, int(hf_cfg.fast_debounce_ms or 2000))
                txt_clean = str(ev.content_text or "").strip()
                looks_split_fragment = (
                    priv_ms >= 500
                    and (
                        "[图片" in txt_clean
                        or (len(txt_clean) <= 14 and not txt_clean.endswith(("。", "？", "！", "?", "!", "~", "～")))
                    )
                )
                if looks_split_fragment:
                    priv_ms = max(priv_ms, 2400)
                trigger, delay_sec = ("private_dm" if ev.platform == "qq" else "channel_dm"), max(0.01, priv_ms / 1000.0)
            elif getattr(ev, "is_poke", False):
                # 戳一戳只是「碰你一下」，不是提问：单独成类，不按 @ 处理，
                # 提示词里会显示「触发:poke」，由模型自己判断要不要应声。
                trigger, delay_sec = "poke", hf_cfg.fast_debounce_ms / 1000.0
            elif ev.is_at_bot:
                base_at_delay = hf_cfg.fast_debounce_ms / 1000.0
                # 群里收到纯图/无正文 @ 时（如先甩截图、2~3 秒后再补「这图咋回事」），
                # 防抖略拉长到 ~3s 等待对方补字，避免第 1 拍空图抢答后第 2 拍丢图。
                if "[图片" in str(ev.content_text or "") and len(plain_no_tags.strip()) <= 4 and base_at_delay >= 0.5:
                    base_at_delay = max(base_at_delay, 3.0)
                trigger, delay_sec = "at_mention", base_at_delay
            elif name_called:
                # 只叫了名字、没 @：照样第一时间醒过来（不装没听见），但标签说真话，
                # 是否真在叫我由模型结合上下文自己判断。
                trigger, delay_sec = "name_mention", hf_cfg.fast_debounce_ms / 1000.0
            else:
                trigger = "followup"
                delay_sec = followup_debounce_delay(
                    max(3.2, hf_cfg.fast_debounce_ms / 1000.0),
                    now_ms=now_ms,
                    last_followup_spoke_at=last_fu_ms,
                    min_gap_sec=int(getattr(hf_cfg, "followup_min_gap_sec", 15) or 0),
                )

            old = self._debounce_tasks.pop(ev.stream_id, None)
            prev_meta = self._pending_direct_meta.get(ev.stream_id)
            cur_explicit_at = bool(ev.is_at_bot) if trigger == "at_mention" else False
            cur_pid = str(person.person_id) if person is not None else str(ev.person_id or "")
            if old and not old.done():
                old.cancel()
                # Never let a casual passerby 'followup' steal focus from an active @mention in the same 2s window
                if (
                    prev_meta
                    and prev_meta.get("trigger") == "at_mention"
                    and trigger == "followup"
                    and prev_meta.get("person_id") != cur_pid
                ):
                    trigger = "at_mention"
                    eff_sender_uid = str(prev_meta.get("sender_uid") or ev.sender_uid)
                    eff_person_id = str(prev_meta.get("person_id") or cur_pid)
                    eff_is_owner = bool(prev_meta.get("is_owner", ev.is_owner))
                    eff_msg_id = str(prev_meta.get("msg_id") or ev.msg_id)
                    eff_is_explicit_at = bool(prev_meta.get("is_explicit_at", True))
                else:
                    eff_sender_uid, eff_person_id, eff_is_owner, eff_msg_id = (
                        ev.sender_uid, cur_pid, ev.is_owner, ev.msg_id
                    )
                    eff_is_explicit_at = cur_explicit_at or bool(
                        prev_meta and prev_meta.get("trigger") == "at_mention" and trigger == "at_mention" and prev_meta.get("is_explicit_at")
                    )
            else:
                eff_sender_uid, eff_person_id, eff_is_owner, eff_msg_id = (
                    ev.sender_uid, cur_pid, ev.is_owner, ev.msg_id
                )
                eff_is_explicit_at = cur_explicit_at

            # A020：2s 内 A、B 先后 @我时，两条问题都要留在锚点里（别只答后一条）
            merged_focus = merge_pending_focus(
                prev_meta,
                trigger=trigger,
                msg_id=str(ev.msg_id or ""),
                person_id=cur_pid,
            )

            # 锚点可能被合并成上一条（A020：2s 内两人先后 @我），触发来源要跟着锚点走，别张冠李戴。
            anchor_is_prev = str(eff_msg_id or "") != str(ev.msg_id or "")
            anchor_addressee = (str((prev_meta or {}).get("addressee") or "") if anchor_is_prev else turn_addressee)
            anchor_reason = (str((prev_meta or {}).get("reason") or "") if anchor_is_prev else trigger_reason)
            anchor_is_bot = bool((prev_meta or {}).get("is_bot", False)) if anchor_is_prev else is_known_bot
            anchor_thread_ctx = (
                dict((prev_meta or {}).get("thread_context") or {})
                if anchor_is_prev
                else dict(ev.thread_context or {})
            )
            anchor_outbound_meta = (
                dict((prev_meta or {}).get("outbound_meta") or {})
                if anchor_is_prev
                else dict(ev.raw_meta or {})
            )
            meta_by_msg: dict[str, dict[str, Any]] = {}
            if isinstance((prev_meta or {}).get("meta_by_msg"), dict):
                meta_by_msg.update(prev_meta["meta_by_msg"])  # type: ignore[index]
            if ev.msg_id:
                meta_by_msg[str(ev.msg_id)] = {
                    "trigger": trigger,
                    "sender_uid": str(ev.sender_uid),
                    "person_id": cur_pid,
                    "is_owner": bool(ev.is_owner),
                    "is_bot": bool(is_known_bot),
                    "is_explicit_at": bool(cur_explicit_at),
                    "msg_id": str(ev.msg_id),
                    "addressee": turn_addressee,
                    "reason": trigger_reason,
                    "thread_context": dict(ev.thread_context or {}),
                    "outbound_meta": dict(ev.raw_meta or {}),
                }
            self._pending_direct_meta[ev.stream_id] = {
                "trigger": trigger,
                "sender_uid": eff_sender_uid,
                "person_id": eff_person_id,
                "is_owner": eff_is_owner,
                "is_bot": anchor_is_bot,
                "is_explicit_at": eff_is_explicit_at,
                "msg_id": eff_msg_id,
                "focus": merged_focus,
                "addressee": anchor_addressee,
                "reason": anchor_reason,
                "thread_context": anchor_thread_ctx,
                "outbound_meta": anchor_outbound_meta,
                "meta_by_msg": meta_by_msg,
            }

            async def _run_turn() -> None:
                # 进到这里说明防抖窗口已经结束：先取消同窗口残留的僵尸防抖任务，防止它在下一秒醒来误把 _turn_again 置 True 吞掉本轮回复。
                _stale_db = self._debounce_tasks.pop(ev.stream_id, None)
                if _stale_db is not None and not _stale_db.done() and _stale_db is not asyncio.current_task():
                    _stale_db.cancel()
                # 真正开跑前再取一次锚点，拿到这期间合并进来的新消息。
                meta_now = self._pending_direct_meta.pop(ev.stream_id, {})
                try:
                    await self.process_stream_turn(
                        ev.stream_id,
                        trigger_type=meta_now.get("trigger", trigger),
                        direct_sender_uid=str(meta_now.get("sender_uid") or eff_sender_uid),
                        direct_person_id=str(meta_now.get("person_id") or eff_person_id),
                        direct_is_owner=bool(meta_now.get("is_owner", eff_is_owner)),
                        direct_is_bot=bool(meta_now.get("is_bot", is_known_bot)),
                        direct_is_explicit_at=bool(meta_now.get("is_explicit_at", eff_is_explicit_at)),
                        direct_addressee=str(meta_now.get("addressee") or ""),
                        direct_trigger_reason=str(meta_now.get("reason") or ""),
                        focus_msg_id=str(meta_now.get("msg_id") or eff_msg_id),
                        focus_msg_ids=[
                            str(x.get("msg_id") or "")
                            for x in (meta_now.get("focus") or [])
                            if isinstance(x, dict) and str(x.get("msg_id") or "")
                        ],
                        thread_context=meta_now.get("thread_context") or None,
                        outbound_meta=meta_now.get("outbound_meta") or None,
                    )
                except asyncio.CancelledError:
                    # 回合已经开始（可能已投递部分气泡）：只有关闭流程会取消到这里。
                    # 不能静默——静默就是「消息不回」，且事后完全无从排查。
                    self._log("warn", f"心流回合被取消（{ev.stream_id} / {trigger}），可能已部分投递")
                    raise
                except Exception as exc:
                    # 以前这里异常会被 asyncio 任务吞掉：消息进了库、但没有任何回复也没有日志，
                    # 表现就是「对话不回」。至少要留下一条可见日志和一条 error 轨迹。
                    self._log("error", f"心流回合异常（{ev.stream_id} / {trigger}）：{type(exc).__name__}: {exc}")
                    try:
                        await self._record_trace(
                            trace_id=f"tr_err_{uuid.uuid4().hex[:10]}",
                            stream_id=ev.stream_id,
                            trigger_type=trigger,
                            decision="error",
                            planner_out=f"{type(exc).__name__}: {exc}"[:300],
                        )
                    except Exception as exc:
                        self._log("debug", f"回合异常轨迹写入失败：{type(exc).__name__}")

            def _turn_done(finished: asyncio.Task[Any], _sid: str = ev.stream_id) -> None:
                if self._turn_tasks.get(_sid) is finished:
                    self._turn_tasks.pop(_sid, None)
                if finished.cancelled():
                    self._turn_again.pop(_sid, None)
                    return
                # 这一轮跑的过程中又来了新消息：只补一轮（用最新合并锚点），不排队 N 轮完整 LLM。
                # 锚点已被消费掉就不补，避免对着同一条消息重复回答。
                if self._turn_again.pop(_sid, False) and self._pending_direct_meta.get(_sid):
                    _spawn_turn()

            def _spawn_turn() -> None:
                current = self._turn_tasks.get(ev.stream_id)
                if current is not None and not current.done():
                    self._turn_again[ev.stream_id] = True
                    return
                turn = asyncio.create_task(_run_turn())
                self._turn_tasks[ev.stream_id] = turn
                turn.add_done_callback(_turn_done)

            async def _debounced() -> None:
                try:
                    await asyncio.sleep(delay_sec)
                except asyncio.CancelledError:
                    # 还在防抖窗口里就被同窗口的新消息取代：合并交给新任务，这里安静退出。
                    raise
                # 从这里往下不再有 await：本任务不可能在「回合已开始」的中间被取消，
                # 新消息只能取消还在 sleep 的防抖任务。
                _spawn_turn()

            debounce_task = asyncio.create_task(_debounced())
            self._debounce_tasks[ev.stream_id] = debounce_task

            def _drop_done(finished: asyncio.Task[Any], _sid: str = ev.stream_id) -> None:
                # 防抖任务结束后摘掉，否则每个活跃过的窗口都会永久钉住一个 Task。
                if self._debounce_tasks.get(_sid) is finished:
                    self._debounce_tasks.pop(_sid, None)

            debounce_task.add_done_callback(_drop_done)
