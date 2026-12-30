"""Autonomy, reflection, sleep consolidation, and social outcome tasks extracted from HeartFlowEngine."""
from __future__ import annotations

import asyncio
from app.memory.indexer import strip_chat_noise_tags
import json
import random
import re
import time
import uuid
from datetime import datetime
from typing import Any

from app.llm.router import llm_flow_scope
from app.guard.quiet_hours import is_quiet_hour
from app.plugins.registry import ToolContext
from app.schemas import format_msg_time
from .social_outcome import evaluate_pending_outcomes, looks_like_bot_template_message

logger = __import__("logging").getLogger("app.brain.heartflow")






def autonomy_backoff_factor(streak: int, *, base: float = 1.6, cap: float = 3.0) -> float:
    """连续 silent 之后把自主间隔往上退避（x1.6，封顶 3x）；有人说话就清零重来。"""
    return min(float(cap), float(base) ** max(0, int(streak)))

def autonomy_zero_token_reason(
    chosen_mode: str,
    *,
    candidates: list[Any],
    quiet_active: bool,
    incubate_digest: str = "",
) -> str:
    """非空字符串 = 这一轮可以 0-Token 直接跳过（不建提示词、不调模型）。

    A022：24h 里 86/98 次 proactive 空转都是「没窗口可说话」或「静默时段」，
    这种回合连 planner 都不该叫。
    P2A：incubate 是离线思考，不需要「有窗口能说话」；只有最近压根没有值得回味的
    公开对话素材时才跳过。
    """
    if chosen_mode == "incubate":
        return "" if str(incubate_digest or "").strip() else "nothing_to_incubate"
    if chosen_mode != "proactive":
        return ""
    if quiet_active:
        return "quiet_hours"
    if not candidates:
        return "no_candidate_stream"
    return ""




def is_sleep_consolidate_due(auto_cfg: Any, last_compiled_ms: int, now_dt: datetime | None = None) -> bool:
    """Pure scheduler predicate for configurable Sleep-Time SELF.md consolidation."""
    if not bool(getattr(auto_cfg, "sleep_consolidate_enabled", True)):
        return False
    now = now_dt or datetime.now()
    now_ms = int(now.timestamp() * 1000)
    mode = str(getattr(auto_cfg, "sleep_consolidate_mode", "interval") or "interval").strip().lower()
    if mode == "daily_time":
        raw_t = str(getattr(auto_cfg, "sleep_consolidate_time", "03:30") or "03:30").strip()
        try:
            hh, mm = [int(x) for x in raw_t.split(":", 1)]
        except Exception as exc:
            logger.debug("睡眠时间解析失败：%s", type(exc).__name__)
            hh, mm = 3, 30
        today_slot = now.replace(hour=max(0, min(23, hh)), minute=max(0, min(59, mm)), second=0, microsecond=0)
        slot_ms = int(today_slot.timestamp() * 1000)
        return now_ms >= slot_ms and int(last_compiled_ms or 0) < slot_ms
    # interval mode (hours)
    hours = max(0.5, float(getattr(auto_cfg, "sleep_consolidate_interval_hours", 6.0) or 6.0))
    return (now_ms - int(last_compiled_ms or 0)) >= int(hours * 3600_000)


class AutonomyRunnerMixin:
    """Mixin: methods rely on HeartFlowEngine shared state (explicit self)."""

    is_sleep_consolidate_due = staticmethod(is_sleep_consolidate_due)

    @staticmethod
    def _bubble_text(raw: Any, limit: int = 48) -> str:
        """把 expressor_out（可能是 JSON 数组气泡）压成一行可读文本。"""
        s = str(raw or "").strip()
        if s.startswith("["):
            try:
                arr = json.loads(s)
                if isinstance(arr, list):
                    s = " / ".join(str(x).strip() for x in arr if str(x).strip())
            except Exception as exc:
                logger.debug("bubble_text JSON 解析失败：%s", type(exc).__name__)
        s = " ".join(s.split())
        return (s[:limit] + "…") if len(s) > limit else s

    @staticmethod
    def _signals_of(raw: Any, limit: int = 2) -> list[str]:
        try:
            arr = json.loads(str(raw or "[]"))
        except Exception as exc:
            logger.debug("_signals_of 降级：%s", type(exc).__name__)
            return []
        if not isinstance(arr, list):
            return []
        return [str(x) for x in arr if str(x).strip()][:limit]

    async def _build_incubate_digest(self, now_ms: int) -> tuple[str, str]:
        """P2A：给 incubate 准备「刚散场的公开对话余温」与近 24h 社交体感统计。

        返回 (incubate_digest, recent_outcomes_block)。**严格只读公开群**（qq:group:*）：
        私聊/网页的内容一个字节都不许进这段素材——它最终可能被写成一句要在群里说出口的话。

        素材优先级：近 15 分钟～6 小时的高误差回合（|score| >= 0.40，最多 3 条）；
        没有高误差回合时，退化成最近活跃的公开群消息摘要（最多 8 条）。
        """
        db = getattr(self.streams, "db", None)
        if db is None:
            return "", ""
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        lo = now - 6 * 3_600_000
        hi = now - 15 * 60_000
        lines: list[str] = []
        rows: list[dict[str, Any]] = []
        from app.memory.scopes import scope_is_group

        try:
            rows = await db.fetchall(
                """SELECT o.stream_id, o.outcome_label, o.outcome_score, o.signals_json,
                          o.created_at, t.expressor_out
                   FROM turn_outcomes o
                   LEFT JOIN thought_traces t ON t.trace_id = o.trace_id
                   WHERE o.stream_id LIKE '%:group:%'
                     AND o.created_at BETWEEN ? AND ?
                     AND ABS(o.outcome_score) >= 0.40
                   ORDER BY ABS(o.outcome_score) DESC, o.created_at DESC LIMIT 3""",
                (lo, hi),
            )
        except Exception as exc:
            self._log("debug", f"_build_incubate_digest 降级：{type(exc).__name__}")
            rows = []
        for r in rows or []:
            sid = str(r.get("stream_id") or "")
            if not scope_is_group(sid):
                continue
            ts = int(r.get("created_at") or 0)
            stamp = datetime.fromtimestamp(ts / 1000).strftime("%H:%M") if ts > 0 else "--:--"
            label = str(r.get("outcome_label") or "neutral")
            score = float(r.get("outcome_score") or 0.0)
            said = self._bubble_text(r.get("expressor_out"), limit=40)
            if not said:
                said = "（那次没留下原话）"
            sig = self._signals_of(r.get("signals_json"))
            tail = f"，信号：{'/'.join(sig)}" if sig else ""
            lines.append(f"- [{stamp} · 公开群] 我说「{said}」之后体感 {label}({score:+.2f}){tail}")
        if not lines:
            msgs: list[dict[str, Any]] = []
            try:
                msgs = await db.fetchall(
                    """SELECT m.stream_id, m.sender_name, m.content_text, m.created_at
                       FROM raw_messages m
                       JOIN chat_streams s ON s.stream_id = m.stream_id
                       LEFT JOIN persons p ON p.person_id = m.person_id
                       WHERE m.stream_id LIKE '%:group:%'
                         AND s.chat_type = 'group' AND s.enabled = 1
                         AND m.is_self = 0
                         AND COALESCE(p.relationship, '') != 'bot'
                         AND m.created_at BETWEEN ? AND ?
                       ORDER BY m.created_at DESC LIMIT 8""",
                    (lo, hi),
                )
            except Exception as exc:
                self._log("debug", f"_build_incubate_digest 降级：{type(exc).__name__}")
                msgs = []
            for r in reversed(msgs or []):
                sid = str(r.get("stream_id") or "")
                if not scope_is_group(sid):
                    continue
                txt = " ".join(str(r.get("content_text") or "").split())[:60]
                if not txt:
                    continue
                ts = int(r.get("created_at") or 0)
                stamp = datetime.fromtimestamp(ts / 1000).strftime("%H:%M") if ts > 0 else "--:--"
                who = str(r.get("sender_name") or "群友")[:12]
                lines.append(f"- [{stamp} · 公开群] {who}：{txt}")

        # 近 24h 社交体感统计：只统计公开群，避免把私聊里的互动节奏泄露成公开情报
        stat_line = ""
        try:
            agg = await db.fetchall(
                """SELECT outcome_label AS label, COUNT(*) AS c, AVG(outcome_score) AS avg_s
                   FROM turn_outcomes
                   WHERE stream_id LIKE '%:group:%' AND created_at >= ?
                   GROUP BY outcome_label""",
                (now - 24 * 3_600_000,),
            )
        except Exception as exc:
            self._log("debug", f"_build_incubate_digest 降级：{type(exc).__name__}")
            agg = []
        total = sum(int(r.get("c") or 0) for r in (agg or []))
        if total > 0:
            counts = {str(r.get("label") or "neutral"): int(r.get("c") or 0) for r in agg or []}
            weighted = sum(float(r.get("avg_s") or 0.0) * int(r.get("c") or 0) for r in agg or [])
            stat_line = (
                f"近24小时我在公开群里说完话之后的反馈："
                f"warm {counts.get('warm', 0)} / engaged {counts.get('engaged', 0)} / "
                f"friction {counts.get('friction', 0)} / confused {counts.get('confused', 0)} / "
                f"cold_drop {counts.get('cold_drop', 0)}（平均 {weighted / total:+.2f}）"
            )
        return "\n".join(lines), stat_line

    def _remember_autonomy_day_stream(self, chosen_mode: str, decision: Any, ctx: Any) -> None:
        """P2A：自主回合落幕时把「这轮真的看到了点什么」写进内在意识流。

        只有两种情形才值得记：本轮真的成功用了 联网/看视频/记东西 类工具（且不是私聊目标），
        或者 incubate 静下来想出的那句体会够长（>= 10 字）。异常一律只记日志。
        """
        if self.day_stream is None or chosen_mode not in ("explore", "proactive", "incubate"):
            return
        try:
            thought = self._clean_day_stream_thought(getattr(decision, "thought", "") or "")
            if not thought:
                return
            used: set[str] = set()
            for call in getattr(ctx, "trace_calls", None) or []:
                if not isinstance(call, dict) or not call.get("ok"):
                    continue
                blob = json.dumps(call.get("args") or {}, ensure_ascii=False)
                # 目标是私聊/主人专属的记忆与搜索，绝不能变成全群可见的意识流
                if ":private:" in blob or "private_confidential" in blob or "owner_only" in blob:
                    continue
                used.add(str(call.get("tool") or ""))
            looked = bool(used & {"web_search", "web_read", "bili_search", "remember"})
            if chosen_mode == "incubate":
                if len(thought) < 10:
                    return
            elif not looked:
                return
            self.day_stream.append(
                kind="incubate" if chosen_mode == "incubate" else "explore",
                text=thought,
                source_stream="autonomy:self",
                visibility="public_safe",
            )
        except Exception as exc:
            self._log("warn", f"意识流写入跳过（autonomy）：{type(exc).__name__}")

    @staticmethod
    def _clean_day_stream_thought(raw: Any) -> str:
        """去掉 JSON / meta 前缀，压成一行，便于当一条意识流用。"""
        s = " ".join(str(raw or "").split()).strip()
        if not s:
            return ""
        s = re.sub(r"^(?:thought|reason|内心|念头)\s*[:：]\s*", "", s)
        if s[:1] in "{[":
            try:
                obj = json.loads(s)
            except Exception as exc:
                logger.debug("_clean_day_stream_thought 降级：%s", type(exc).__name__)
                obj = None
            if isinstance(obj, dict):
                s = " ".join(
                    str(obj.get(k) or "") for k in ("thought", "reason", "summary") if obj.get(k)
                ).strip()
            elif isinstance(obj, list):
                s = " / ".join(str(x).strip() for x in obj if str(x).strip())
        s = re.sub(r"^(?:thought|reason)\s*[:：]\s*", "", s)
        return " ".join(s.split()).strip()

    def _remember_social_outcomes(self, written: list[dict[str, Any]]) -> None:
        """P2A：把公开群里「刚才那句接偏了 / 聊得挺投机」沉淀成群聊余温。"""
        if not written or self.day_stream is None:
            return
        for row in written:
            try:
                sid = str(row.get("stream_id") or "")
                if not sid.startswith("qq:group:"):
                    continue
                label = str(row.get("outcome_label") or "")
                score = float(row.get("outcome_score") or 0.0)
                signals = [str(s) for s in (row.get("signals") or []) if str(s).strip()]
                if label == "friction":
                    hint = ",".join(signals[:2]) or "没人接话"
                    text = f"刚才群里那句接偏了（{hint}），先缓一下别硬圆"
                elif label == "warm" and score >= 0.65:
                    text = f"刚才群里聊得挺投机（+{score:.2f}），气氛不错"
                else:
                    continue
                self.day_stream.append(
                    kind="social",
                    text=text,
                    source_stream=sid,
                    visibility="public_safe",
                )
            except Exception as exc:
                self._log("warn", f"意识流写入跳过（social）：{type(exc).__name__}")
                continue

    async def evaluate_social_outcomes_once(
        self, *, now_ms: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """给「说满 3 分钟、还没评过」的发言补社交反馈分（零 LLM，纯 SQL + 规则）。

        单独抽成公开方法而不是塞进循环里，是为了让测试和后续 WebUI 手动触发都能直接调。
        """
        db = getattr(self.streams, "db", None)
        if db is None:
            return []
        bot_pids: set[str] = set()
        try:
            bot_rows = await db.fetchall(
                "SELECT person_id, platform_uid FROM persons WHERE LOWER(COALESCE(relationship, '')) = 'bot'"
            )
            for r in bot_rows or []:
                pid = str(r.get("person_id") or "").strip()
                if pid:
                    bot_pids.add(pid)
            cfg_bot_uids = {str(u).strip() for u in (self.config.app.onebot.bot_ids or []) if str(u).strip()}
            if cfg_bot_uids:
                q_marks = ",".join("?" for _ in cfg_bot_uids)
                uid_rows = await db.fetchall(
                    f"SELECT person_id FROM persons WHERE platform_uid IN ({q_marks})",
                    tuple(cfg_bot_uids),
                )
                for r in uid_rows or []:
                    pid = str(r.get("person_id") or "").strip()
                    if pid:
                        bot_pids.add(pid)
        except Exception as exc:
            self._log("debug", f"社交反馈 bot 列表读取失败：{type(exc).__name__}")
        written = await evaluate_pending_outcomes(
            db, now_ms=now_ms, limit=limit, bot_person_ids=bot_pids
        )
        # P2A：顺带把公开群里的「余温」写进内在意识流；失败绝不影响评分结果本身。
        self._remember_social_outcomes(written)
        return written

    async def _consolidate_loop(self) -> None:
        await asyncio.sleep(20)
        while self._running:
            try:
                if self._urgent_Waiters == 0 and self._active_chat_turns == 0:
                    _idle_sec = max(300, min(int(getattr(self.config.app.memory, "thread_idle_close_sec", 900) or 900), 900))
                    res = await self.consolidator.run_cycle(min_idle_sec=_idle_sec)
                    await self._emit("memory_consolidated", res)
            except Exception as exc:
                self._log("error", f"记忆巩固轮次异常：{type(exc).__name__}: {exc}")
            # 顺带补评社交反馈：只读 trace/消息，不调模型，失败也绝不能拖累巩固轮。
            try:
                written = await self.evaluate_social_outcomes_once()
                if written:
                    self._log("info", f"社交反馈补评 {len(written)} 条")
            except Exception as exc:
                self._log("error", f"社交反馈评估异常：{type(exc).__name__}: {exc}")
            _cons_iv = int(getattr(self.config.app.memory, "consolidate_interval_sec", 1800) or 1800)
            await asyncio.sleep(max(300, min(_cons_iv, 7200)))

    def _schedule_background_compaction(self, stream_id: str) -> None:
        """A022：把「过水位该压缩」挪到回复收尾之后，仍在 compaction 锁里跑。

        同一窗口只挂一个任务；异常只记日志，绝不影响已经发出去的消息。
        """
        if self.compaction is None:
            return
        existing = self._compaction_tasks.get(stream_id)
        if existing is not None and not existing.done():
            return

        async def _run() -> None:
            from app.llm.router import llm_flow_reset

            try:
                with llm_flow_reset():
                    async with self._get_stream_lock(self._stream_compaction_locks, stream_id):
                        c_res = await self.compaction.compact_stream_if_needed(stream_id, force=False)
                        if isinstance(c_res, dict) and c_res.get("compacted"):
                            # 只在热窗游标消息（last_msg_id）真的被压进日记时才作废热窗；
                            # 压掉更早的老消息时，活跃热会话里的近期对话与工具证据（如刚打开的 B 站字幕）保持完整不失忆。
                            compacted_ids = c_res.get("compacted_msg_ids")
                            sess = self.hot_sessions.get(stream_id)
                            if sess is not None and (
                                compacted_ids is None
                                or (sess.last_msg_id and sess.last_msg_id in set(compacted_ids))
                            ):
                                self.hot_sessions.invalidate(stream_id, reason="diary_compacted")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log("warn", f"后台压缩补刀失败（{stream_id}）：{type(exc).__name__}")

        task = asyncio.create_task(_run())
        self._compaction_tasks[stream_id] = task

        def _drop(finished: asyncio.Task[None], sid: str = stream_id) -> None:
            if self._compaction_tasks.get(sid) is finished:
                self._compaction_tasks.pop(sid, None)

        task.add_done_callback(_drop)

    def _note_autonomy_silent(self) -> None:
        self._autonomy_silent_streak = min(30, self._autonomy_silent_streak + 1)

    def _reset_autonomy_backoff(self) -> None:
        self._autonomy_silent_streak = 0

    async def run_autonomy_tick_once(self, *, force: bool = False, mode: str = "auto") -> dict[str, Any]:
        auto_cfg = self.config.app.autonomy
        if not force and not auto_cfg.enabled:
            return {"decision": "skipped", "reason": "autonomy_disabled"}
        if not force and self.config.app.guard.paused_speaking:
            return {"decision": "skipped", "reason": "paused_speaking"}

        now_ms = int(time.time() * 1000)
        quiet_active = bool(
            auto_cfg.respect_quiet_hours
            and self.config.app.guard.quiet_hours_enabled
            and is_quiet_hour(self.config.app.guard.quiet_start_hour, self.config.app.guard.quiet_end_hour)
        )

        chosen_mode = mode if mode in {"explore", "self_evolve", "proactive", "incubate"} else "auto"
        if chosen_mode == "auto":
            # 自我演化收口到安静的低频睡眠整合循环（或手动点击触发），不再在高频自主摸鱼里随机抽签改 SELF.md。
            weights = [
                ("explore", max(0.05, auto_cfg.explore_prob)),
                ("proactive", 0.05 if quiet_active else max(0.05, auto_cfg.proactive_chat_prob)),
                ("incubate", 0.20),
            ]
            pick, acc = random.uniform(0, sum(w for _, w in weights)), 0.0
            for label, w in weights:
                acc += w
                if pick <= acc:
                    chosen_mode = label
                    break

        if not force and self._urgent_Waiters > 0:
            return {"decision": "skipped", "reason": "urgent_chat_active"}

        async with self._autonomy_lock:
            if not force and self._urgent_Waiters > 0:
                return {"decision": "skipped", "reason": "urgent_chat_active"}
            # 只有后台自主循环本体才能被"聊天抢占"取消；控制台/API 触发时这里是请求任务，
            # 登记它会被一条群消息直接掐断 HTTP 请求。
            current_task = asyncio.current_task()
            if current_task is not None and current_task is self._autonomy_task:
                self._active_autonomy_exec = current_task
            try:
                trace_id = f"tr_{uuid.uuid4().hex[:12]}"
                self._trace_origin[trace_id] = {"msg_id": "", "reason": f"autonomy:{chosen_mode}"}
                max_unrep = max(1, int(auto_cfg.max_unreplied_proactive))
                min_idle_ms = max(0, int(getattr(auto_cfg, "proactive_min_idle_sec", 1800) or 0)) * 1000
                candidates: list[dict[str, Any]] = []
                for st in await self.streams.list_streams():
                    if not st.enabled:
                        continue
                    # 公开评论区与声明 supports_proactive=False 的通道（如 B 站）一律不可作为主动搭话候选
                    if st.chat_type == "public_thread":
                        continue
                    if self.channel_manager is not None:
                        caps = self.channel_manager.capabilities_for(st.platform)
                        if not caps.supports_proactive:
                            continue
                    # Anti-risk-control: do not send unprompted proactive messages to QQ unless explicitly enabled
                    if st.platform == "qq" and (quiet_active or not auto_cfg.allow_qq_proactive):
                        continue
                    if self._unreplied_proactive.get(st.stream_id, 0) >= max_unrep:
                        continue
                    if not force:
                        # 正在聊或刚聊完（未达冷场阈值）时，绝不半路插嘴播报新闻
                        last_act = max(int(st.last_msg_at or 0), int(st.last_spoke_at or 0))
                        if min_idle_ms > 0 and last_act > 0 and (now_ms - last_act) < min_idle_ms:
                            continue
                    candidates.append({
                        "stream_id": st.stream_id,
                        "platform": st.platform,
                        "chat_type": st.chat_type,
                        "chat_name": st.chat_name,
                        "last_spoke_rel": format_msg_time(st.last_spoke_at, now_ms) if st.last_spoke_at else "从未发言",
                    })

                # P2A：反刍是「静下来想」，默认不往任何 QQ 群直接发消息；
                # 只有控制台/API 手动 force 触发时才允许它挑窗口说话。
                if chosen_mode == "incubate" and not force:
                    candidates = []
                try:
                    incubate_digest, recent_outcomes_block = await self._build_incubate_digest(now_ms)
                except Exception as exc:
                    incubate_digest, recent_outcomes_block = "", ""
                    self._log("warn", f"反刍素材构建失败：{type(exc).__name__}")
                skip_reason = autonomy_zero_token_reason(
                    chosen_mode,
                    candidates=candidates,
                    quiet_active=quiet_active,
                    incubate_digest=incubate_digest,
                )
                if skip_reason:
                    # A022：没有可说话窗口 / 静默时段 —— 连 planner 都不叫，0 token 直接跳过
                    return {"decision": "skipped", "mode": chosen_mode, "reason": skip_reason, "zero_token": True}

                # P1-14: 当自主候选窗口包含群聊（且不是纯自我复盘）时，降级为群可见域召回，
                # 防止把 owner_only / private:* 私域记忆带进可能投向群聊的主动发言上下文。
                # 若存在多个候选群，只按第一个群收窄候选集，避免召回 group_A 的记忆却投向 group_B。
                group_candidates = [
                    str(c.get("stream_id") or "") for c in candidates if str(c.get("chat_type") or "") == "group"
                ]
                has_group_cand = chosen_mode != "self_evolve" and bool(group_candidates)
                first_group_sid = group_candidates[0] if group_candidates else ""
                if len(group_candidates) > 1:
                    candidates = [
                        c for c in candidates
                        if str(c.get("chat_type") or "") != "group" or str(c.get("stream_id") or "") == first_group_sid
                    ]
                # 打通「群聊 ↔ 独处」好奇心桥接：只读近 24h 公开群/网页里真人群友聊过的新鲜片段（绝不读私聊），
                # 取代过去写死的「自主探索 自我进化 近况 念头」，让独处逛网跟真实日常相连。
                recent_chat_topics: list[str] = []
                try:
                    c_db = getattr(self.streams, "db", None)
                    if c_db is not None:
                        if has_group_cand:
                            c_rows = await c_db.fetchall(
                                "SELECT sender_name, content_text FROM raw_messages "
                                "WHERE stream_id = ? "
                                "AND is_self = 0 AND created_at >= ? "
                                "ORDER BY created_at DESC LIMIT 24",
                                (first_group_sid, now_ms - 24 * 3600_000),
                            )
                        else:
                            c_rows = await c_db.fetchall(
                                "SELECT sender_name, content_text FROM raw_messages "
                                "WHERE (stream_id LIKE '%:group:%' OR stream_id = 'web:main') "
                                "AND is_self = 0 AND created_at >= ? "
                                "ORDER BY created_at DESC LIMIT 24",
                                (now_ms - 24 * 3600_000,),
                            )
                        for cr in c_rows or []:
                            txt_c = re.sub(r"\[[^\]]+\]", " ", str(cr.get("content_text") or "")).strip()
                            txt_c = re.sub(r"\s+", " ", txt_c)
                            if len(txt_c) >= 4:
                                recent_chat_topics.append(f"{str(cr.get('sender_name') or '群友')}: {txt_c[:48]}")
                            if len(recent_chat_topics) >= 6:
                                break
                except Exception as exc:
                    self._log("debug", f"run_autonomy_tick_once 降级：{type(exc).__name__}")
                    recent_chat_topics = []
                live_query = " ".join(recent_chat_topics[:4])[:160] or "近况 念头"
                recall_bundle = await self.recall.gather(
                    chat_type="group" if has_group_cand else "web",
                    participant_ids=[],
                    query_text=live_query,
                    is_owner_context=not has_group_cand,
                    focus_text=live_query,
                    stream_id=first_group_sid if has_group_cand else "web:main",
                )
                recent_traces = await self.streams.recent_traces(limit=12)
                recent_proactive_lines: list[str] = []
                proactive_dedup_keys: set[str] = set()
                proactive_dedup_texts: list[str] = []
                try:
                    from app.brain.local_offload import extract_proactive_dedup_state

                    p_db = getattr(self.streams, "db", None)
                    if p_db is not None:
                        if has_group_cand:
                            pro_rows = await p_db.fetchall(
                                "SELECT stream_id, expressor_out, tool_calls_json, planner_out, created_at FROM thought_traces "
                                "WHERE trigger_type = 'proactive' AND decision = 'spoke' "
                                "AND stream_id LIKE '%:group:%' AND created_at >= ? "
                                "ORDER BY created_at DESC LIMIT 12",
                                (now_ms - 24 * 3600_000,),
                            )
                        else:
                            pro_rows = await p_db.fetchall(
                                "SELECT stream_id, expressor_out, tool_calls_json, planner_out, created_at FROM thought_traces "
                                "WHERE trigger_type = 'proactive' AND decision = 'spoke' AND created_at >= ? "
                                "ORDER BY created_at DESC LIMIT 12",
                                (now_ms - 24 * 3600_000,),
                            )
                        proactive_dedup_keys, proactive_dedup_texts = extract_proactive_dedup_state(pro_rows or [])
                        for pr in pro_rows or []:
                            raw_e = str(pr.get("expressor_out") or "").strip()
                            if raw_e.startswith("["):
                                try:
                                    arr = json.loads(raw_e)
                                    if isinstance(arr, list):
                                        raw_e = " / ".join(str(x).strip() for x in arr if str(x).strip())
                                except Exception as exc:
                                    self._log("debug", f"近期主动发言 JSON 解析失败：{type(exc).__name__}")
                            # 以前这里算完 raw_e 就丢了，导致【近 24 小时已经主动分享过什么】永远不渲染，
                            # 一边要求"严禁重发"、一边不给清单。
                            if raw_e:
                                recent_proactive_lines.append(raw_e[:120])
                        if recent_proactive_lines:
                            recent_proactive_lines = list(dict.fromkeys(recent_proactive_lines))[:6]
                except Exception as exc:
                    self._log("debug", f"run_autonomy_tick_once 降级：{type(exc).__name__}")
                    recent_proactive_lines = []
                    proactive_dedup_keys = set()
                    proactive_dedup_texts = []
                intentions_snap = (
                    self.intentions.render_all_snapshot(limit=8, exclude_private_web=has_group_cand)
                    if self.intentions is not None
                    else "（暂无）"
                )
                if chosen_mode == "self_evolve":
                    with llm_flow_scope(trace_id, stream_id="autonomy:self", stream_name="证据复盘与睡眠整合", trigger_type="autonomy:self_evolve"):
                        result = await self.reflection.review_once(
                            self_notes=recall_bundle.self_notes, intentions_snapshot=intentions_snap,
                        )
                        if self.self_model is not None and result.get("reviewed"):
                            sleep_res = await self.run_sleep_consolidate(force_compile=False)
                            result["sleep_consolidation"] = sleep_res
                    await self._record_trace(
                        trace_id=trace_id, stream_id="autonomy:self", trigger_type="proactive",
                        decision="reflected" if result.get("reviewed") else "silent",
                        recalled_refs=[f"self:{n.get('note_id')}" for n in recall_bundle.self_notes],
                        tool_calls=result.get("tools") or [], planner_out=result.get("raw") or result.get("thought") or result.get("reason") or "",
                        emit_payload={"mode": chosen_mode, "reviewed": result.get("reviewed") or 0},
                    )
                    return {"mode": chosen_mode, **result}

                msgs = self.prompt_builder.build_autonomy_messages(
                    self_state=self.self_core.effective_state(),
                    recall=recall_bundle,
                    intentions_snapshot=intentions_snap,
                    candidate_streams=candidates,
                    recent_traces=recent_traces,
                    mode_hint=chosen_mode,
                    quiet_hours_active=quiet_active,
                    recent_proactive_lines=recent_proactive_lines,
                    recent_outcomes_block=recent_outcomes_block,
                    incubate_digest=incubate_digest,
                    recent_chat_topics=recent_chat_topics,
                )

                ctx = ToolContext(
                    stream_id="autonomy:self",
                    platform="web" if not has_group_cand else "qq",
                    chat_type="web" if not has_group_cand else "group",
                    sender_uid="SELF",
                    person_id="SELF",
                    is_owner=not has_group_cand,
                    trigger_type="proactive",
                    proactive_dedup_keys=proactive_dedup_keys,
                    proactive_dedup_texts=proactive_dedup_texts,
                )
                try:
                    with llm_flow_scope(trace_id, stream_id="autonomy:self", stream_name="自主探索", trigger_type=f"autonomy:{chosen_mode}"):
                        decision, planner_raw = await self.planner.decide(msgs, ctx, force_must_reply=False)
                except asyncio.CancelledError:
                    await self._record_trace(
                        trace_id=trace_id,
                        stream_id="autonomy:self",
                        trigger_type="proactive",
                        decision="preempted_by_chat",
                        recalled_refs=recall_bundle.recalled_refs,
                        tool_calls=ctx.trace_calls,
                        planner_out="preempted_by_incoming_chat",
                    )
                    return {"decision": "preempted", "reason": "incoming_chat_message", "tool_calls": ctx.trace_calls}

                # P2A：本轮独处/反刍真的「看到了点什么」才写进内在意识流（0 额外 LLM 调用，
                # 异常只记日志，绝不影响这一轮自己的决策与投递）。
                self._remember_autonomy_day_stream(chosen_mode, decision, ctx)

                auto_injected_notes = {str(n.get("note_id") or "") for n in recall_bundle.self_notes}
                auto_used_notes = [x for x in decision.used_self_note_ids if x in auto_injected_notes]
                if auto_used_notes and self.recall.self_notes is not None:
                    try:
                        await self.recall.self_notes.record_use(auto_used_notes)
                    except Exception as exc:
                        self._log("debug", f"自动回合 self_note 使用回执失败：{type(exc).__name__}")
                auto_used_refs = list(
                    dict.fromkeys([*decision.used_memory_ids, *[f"self:{x}" for x in auto_used_notes]])
                )
                if decision.used_memory_ids:
                    try:
                        await self.recall.indexer.bump_cited(decision.used_memory_ids)
                    except Exception as exc:
                        self._log("debug", f"自动回合 cited 统计失败：{type(exc).__name__}")

                async with self._state_lock:
                    await self.self_core.apply_delta(
                        decision.mood_delta,
                        focus_stream="autonomy:self",
                        monologue=decision.thought or decision.reason or self.self_core.state.inner_monologue,
                        source="autonomy",
                    )
                await self._emit("self_state_updated", self.self_core.state.model_dump())

                if decision.action != "speak" or not decision.speech_plan:
                    await self._record_trace(
                        trace_id=trace_id,
                        stream_id="autonomy:self",
                        trigger_type="proactive",
                        decision="silent",
                        recalled_refs=recall_bundle.recalled_refs,
                        used_refs=auto_used_refs,
                        tool_calls=ctx.trace_calls,
                        planner_out=planner_raw,
                        emit_payload={"mode": chosen_mode, "tools": [c.get("tool") for c in ctx.trace_calls]},
                    )
                    self._note_autonomy_silent()
                    return {"decision": "silent", "mode": chosen_mode, "reason": decision.reason, "tool_calls": ctx.trace_calls}

                plan = decision.speech_plan
                valid_ids = {c["stream_id"] for c in candidates}
                target_sid = plan.target_stream_id if plan.target_stream_id in valid_ids else ("web:main" if "web:main" in valid_ids else (candidates[0]["stream_id"] if candidates else ""))
                if not target_sid:
                    self._note_autonomy_silent()
                    return {"decision": "silent", "mode": chosen_mode, "reason": "no_eligible_stream", "tool_calls": ctx.trace_calls}

                target_stream = await self.streams.get_stream(target_sid)
                if not target_stream or not target_stream.enabled:
                    self._note_autonomy_silent()
                    return {"decision": "silent", "mode": chosen_mode, "reason": "target_stream_unavailable"}

                guard_res = self.guard.can_send(
                    target_sid,
                    platform=target_stream.platform,
                    chat_type=target_stream.chat_type,
                    is_direct_trigger=False,
                    is_owner=(target_stream.platform == "web"),
                )
                if not guard_res.allowed:
                    await self._record_trace(
                        trace_id=trace_id,
                        stream_id=target_sid,
                        trigger_type="proactive",
                        decision="blocked_by_guard",
                        recalled_refs=recall_bundle.recalled_refs,
                        tool_calls=ctx.trace_calls,
                        planner_out=planner_raw,
                        expressor_out=guard_res.reason,
                    )
                    return {"decision": "blocked_by_guard", "reason": guard_res.reason, "tool_calls": ctx.trace_calls}

                recent = await self.streams.recent_messages(target_sid, limit=16)
                state_snapshot = self.self_core.state.model_copy()
            except asyncio.CancelledError:
                # 取消点可能落在 planner.decide 之外的任意 await（DB/召回/提示词构建）；
                # 这里统一兜住，避免取消穿透到 _autonomy_loop（上面的内层 handler 只覆盖 decide）。
                self._log("info", "自主 tick 被聊天抢占，本轮已安全中止")
                return {"decision": "preempted", "reason": "incoming_chat_message"}
            finally:
                self._active_autonomy_exec = None

        async with self._get_stream_lock(self._stream_send_locks, target_sid):
            if not force:
                now_send_ms = int(time.time() * 1000)
                if min_idle_ms > 0:
                    fresh_st = await self.streams.get_stream(target_sid)
                    fresh_act = (
                        max(int(getattr(fresh_st, "last_msg_at", 0) or 0), int(getattr(fresh_st, "last_spoke_at", 0) or 0))
                        if fresh_st is not None
                        else 0
                    )
                    if fresh_act > 0 and (now_send_ms - fresh_act) < min_idle_ms:
                        return {"decision": "skipped", "mode": chosen_mode, "reason": "stream_became_active", "tool_calls": ctx.trace_calls}

            guard_res2 = self.guard.can_send(
                target_sid,
                platform=target_stream.platform,
                chat_type=target_stream.chat_type,
                is_direct_trigger=False,
                is_owner=(target_stream.platform == "web"),
            )
            if not guard_res2.allowed:
                await self._record_trace(
                    trace_id=trace_id,
                    stream_id=target_sid,
                    trigger_type="proactive",
                    decision="blocked_by_guard",
                    recalled_refs=recall_bundle.recalled_refs,
                    tool_calls=ctx.trace_calls,
                    planner_out=planner_raw,
                    expressor_out=guard_res2.reason,
                )
                return {"decision": "blocked_by_guard", "reason": guard_res2.reason, "tool_calls": ctx.trace_calls}

            delivered, err_reason = await self._deliver_plans(
                stream_id=target_sid,
                stream=target_stream,
                plans=[plan],
                recent=recent,
                trace_id=trace_id,
                trigger_type="proactive",
                sensor_summary="",
                recalled_refs=recall_bundle.recalled_refs,
                tool_calls=ctx.trace_calls,
                planner_raw=planner_raw,
                is_owner=(target_stream.platform == "web"),
                self_state=state_snapshot,
            )
            if err_reason:
                return {"decision": "error", "reason": err_reason, "tool_calls": ctx.trace_calls}
            if not delivered:
                await self._record_trace(
                    trace_id=trace_id,
                    stream_id=target_sid,
                    trigger_type="proactive",
                    decision="silent",
                    recalled_refs=recall_bundle.recalled_refs,
                    tool_calls=ctx.trace_calls,
                    planner_out=planner_raw,
                )
                self._note_autonomy_silent()
                return {"decision": "silent", "mode": chosen_mode, "reason": "no_bubble_or_meme_delivered", "tool_calls": ctx.trace_calls}

            self._reset_autonomy_backoff()
            self._unreplied_proactive[target_sid] = self._unreplied_proactive.get(target_sid, 0) + 1
            if not decision.used_memory_ids:
                from .citation_infer import infer_used_memory_ids

                inferred_auto = infer_used_memory_ids(
                    searched_ids=getattr(ctx, "searched_memory_ids", ()),
                    injected_ids=recall_bundle.recalled_refs,
                    spoken_texts=delivered,
                    memories=getattr(recall_bundle, "memories", ()),
                )
                if inferred_auto:
                    auto_used_refs = list(dict.fromkeys([*auto_used_refs, *inferred_auto]))
                    try:
                        await self.recall.indexer.bump_cited(inferred_auto)
                    except Exception as exc:
                        self._log("debug", f"自动回合 cited 推断回执失败：{type(exc).__name__}")
            await self._record_trace(
                trace_id=trace_id,
                stream_id=target_sid,
                trigger_type="proactive",
                decision="spoke",
                recalled_refs=recall_bundle.recalled_refs,
                used_refs=auto_used_refs,
                tool_calls=ctx.trace_calls,
                planner_out=planner_raw,
                expressor_out=json.dumps(delivered, ensure_ascii=False),
            )
            return {"decision": "spoke", "mode": chosen_mode, "target_stream_id": target_sid, "bubbles": delivered, "tool_calls": ctx.trace_calls}

    async def on_bili_watch_finished(self, payload: dict[str, Any]) -> None:
        if not payload.get("ok"):
            self._log("warn", f"后台看B站失败（{payload.get('target', '')}）：{payload.get('error', 'unknown')}")
            return
        await self._emit("bili_watch_finished", payload)
        sid = str(payload.get("stream_id") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        title = str(payload.get("title") or "").strip()
        bvid = str(payload.get("bvid") or "").strip()
        if not sid or not summary:
            return
        try:
            st = await self.streams.get_stream(sid)
            if st is None or not st.enabled:
                return
            if hasattr(self.consolidator.indexer, "write_memory"):
                from app.memory.scopes import stream_visibility

                if st.chat_type == "web":
                    _mem_cfg = getattr(getattr(self.config, "app", None), "memory", None)
                    strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
                    bili_vis = "owner_only" if strict_priv else stream_visibility(sid)
                elif st.chat_type == "private":
                    parts = sid.split(":", 2)
                    peer_plat = parts[0] if len(parts) == 3 else st.platform
                    peer_uid = parts[2] if len(parts) == 3 and parts[1] == "private" else ""
                    peer_rec = await self.persons.get_by_platform(peer_plat, peer_uid) if peer_uid else None
                    bili_vis = f"private:{peer_rec.person_id}" if peer_rec is not None else "owner_only"
                else:
                    bili_vis = stream_visibility(sid) if sid else "owner_only"
                try:
                    from app.memory.indexer import MAX_MEMORY_SUMMARY_CHARS, clip_memory_summary
                    await self.consolidator.indexer.write_memory(
                        summary=clip_memory_summary(
                            f"我({self.config.app.persona.name})在后台看完B站《{title}》({bvid})：{summary}",
                            MAX_MEMORY_SUMMARY_CHARS,
                        ),
                        entities=[x for x in [title, bvid] if x],
                        keywords_aliases=f"B站 {bvid} {title}",
                        category="knowledge",
                        source_scope="autonomy",
                        visibility=bili_vis,
                        stream_id=sid,
                        thread_id="th_bili_watch",
                        source_msg_ids=[],
                        importance=0.65,
                    )
                except Exception as exc:
                    self._log("warn", f"B站记忆写入 V2 事件池失败 ({bvid}): {type(exc).__name__}: {exc}")

            # P2A：只有公开群看完的视频才写进意识流；私聊/网页看过的内容绝不外溢（防火墙再挡一道）
            if st.chat_type == "group" and self.day_stream is not None:
                try:
                    self.day_stream.append(
                        kind="bili",
                        text=f"刚看完B站《{title}》：{summary}"[:90],
                        tags=[title[:12]],
                        source_stream=sid,
                        visibility="public_safe",
                    )
                except Exception as exc:
                    self._log("warn", f"意识流写入跳过（bili）：{type(exc).__name__}")
            if not self._running:
                return
            await self.process_stream_turn(
                sid,
                trigger_type="bili_done",
                # 权限按「谁发起的观看」算：以前用"窗口是私聊/网页"推断，等于把任何陌生人的
                # 私聊都提权成主人回合（owner 工具、DSH 进化全开）。
                direct_is_owner=bool(payload.get("is_owner")) or st.platform == "web",
                sensor_summary=summary,
                sensor_hint=f"你刚才在后台看完了《{title}》({bvid})，可以把要点顺嘴跟对方说一下（只发1~2句大白话，不用报参数）",
            )
        except Exception as exc:
            self._log("warn", f"B站观看回调回合跳过 ({sid}): {type(exc).__name__}: {exc}")

    async def _autonomy_loop(self) -> None:
        await asyncio.sleep(75)
        while self._running:
            try:
                if self.config.app.autonomy.enabled:
                    await self.run_autonomy_tick_once(force=False, mode="auto")
            except asyncio.CancelledError:
                # 聊天抢占用的是 cancel()，CancelledError 属于 BaseException，以前会直接结束
                # 这个协程 → 自主意识永久停摆（_running 仍是 True，start() 也不会重启）。
                if not self._running:
                    break
                self._log("warn", "自主 tick 被聊天抢占，已跳过本轮并继续循环")
            except Exception as exc:
                self._log("error", f"自主意识轮次异常：{type(exc).__name__}: {exc}")
            base = max(90, int(self.config.app.autonomy.proactive_interval_sec or 420))
            # A022：连着空转就拉开间隔（x1.6，封顶 3x），免得一天几十次白问一遍模型
            backoff = autonomy_backoff_factor(self._autonomy_silent_streak)
            await asyncio.sleep(base * backoff * random.uniform(0.65, 1.45))
    async def run_sleep_consolidate(self, *, force_compile: bool = False) -> dict[str, Any]:
        """串行化的睡眠整合入口：定时循环、手动触发都走这里，防止并发双写。"""
        async with self._sleep_lock:
            res = await self.reflection.sleep_consolidate(force_compile=force_compile)
            if isinstance(res, dict) and res.get("decision") == "consolidated":
                self.hot_sessions.invalidate_all(reason="sleep_consolidate")
            return res

    async def _sleep_consolidate_loop(self) -> None:
        await asyncio.sleep(90)
        while self._running:
            try:
                if self.self_model is not None and self._urgent_Waiters <= 0:
                    auto_cfg = self.config.app.autonomy
                    _sm = self.self_model.state_dict() or {}
                    # 「已尝试」也算一次：没有新证据的轮次不会推进 last_compiled_at，
                    # 只看它会让循环每 60s 白调一次整编模型。
                    last_ms = max(
                        int(_sm.get("last_compiled_at") or 0),
                        int(_sm.get("last_attempt_at") or 0),
                    )
                    if self.is_sleep_consolidate_due(auto_cfg, last_ms):
                        async with self._autonomy_lock:
                            res = await self.run_sleep_consolidate(force_compile=False)
                            if res.get("decision") == "consolidated":
                                self._log("info", f"定时睡眠整合完成：SELF.md v{res.get('version')}（Delta {len(res.get('applied') or [])} 条）")
            except asyncio.CancelledError:
                if not self._running:
                    break
            except Exception as exc:
                self._log("warn", f"定时睡眠整合轮次跳过：{type(exc).__name__}: {exc}")
            await asyncio.sleep(60)
