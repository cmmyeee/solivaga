from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Any

from app.brain.prompt_overrides import (
    DEFAULT_REFLECTION_INTERACT,
    DEFAULT_REFLECTION_SLEEP_PRIVATE,
    DEFAULT_REFLECTION_SLEEP_PUBLIC,
)
from app.brain.self_model import filter_private_self_deltas
from app.llm.gateway import extract_json_object
from app.llm.router import llm_stage
from app.memory.scopes import scope_is_private, scope_is_public_thread, scope_is_web


class SelfReflectionEngine:
    """Source-grounded review + Sleep-Time Delta Curator for the unified Living Self-Model (`SELF.md`).

    - `review_once`: reviews real human-followup turns with original message receipts; never hallucinates growth.
    - `sleep_consolidate`: ACE-style Reflector + Curator that applies incremental Delta updates
      (`add`/`reinforce`/`revise`/`retire`) and compiles a rich, cohesive `SELF.md` with versioned snapshots.
    """

    def __init__(
        self,
        *,
        streams: Any,
        db: Any,
        router: Any,
        planner: Any,
        tools: Any,
        self_model: Any = None,
        self_notes_store: Any = None,
        persona_store: Any = None,
        proposal_store: Any = None,
        config: Any = None,
        on_log: Any = None,
    ) -> None:
        self.streams = streams
        self.db = db
        self.router = router
        self.planner = planner
        self.tools = tools
        self.self_model = self_model
        self.self_notes_store = self_notes_store
        self.persona_store = persona_store
        self.proposal_store = proposal_store
        self.config = config
        self.on_log = on_log

    def _log(self, message: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log("info", "reflection", message)
            except Exception:
                pass

    def _prompt(self, key: str, default: str) -> str:
        """读取可热改的系统提示词（未覆盖时返回 DEFAULT_* 原字节）。"""
        cfg = getattr(self, "config", None)
        if cfg is not None and hasattr(cfg, "get_prompt"):
            try:
                return str(cfg.get_prompt(key, default) or default)
            except Exception:
                pass
        return default

    async def _recent_review_turns(
        self,
        *,
        limit: int = 4,
        scope: str = "public",
        consumer: str = "review_once",
        multi_day: bool = False,
    ) -> list[dict[str, Any]]:
        """取复盘素材：`public` 只看公开场景，`private` 只看私聊。

        两条口径分开取，而不是把私聊一刀切丢掉：私聊里发生的事也是我的经历，
        只是它只能用结构化门禁（filter_private_self_deltas）提炼成「我自己的模式」，
        不能把对方的话带进全局 SELF.md。
        """
        if self.db is None:
            return []
        scope_name = "private" if str(scope or "public").strip().lower() == "private" else "public"
        consumer_name = str(consumer or "review_once").strip()
        private_only = scope_name == "private"
        _mem_cfg = getattr(getattr(self.config, "app", None), "memory", None)
        strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
        # 公开广场评论区（*:comment:* / *:thread:*）禁止直接驱动核心自我复盘，防止被路人带偏 SELF.md；
        # 仅在严格群隐私模式下把 web 主窗口划入 private 通道，宽松模式下保留网页直聊对自我认知的连续校准。
        if private_only:
            scope_clause = (
                "(t.stream_id LIKE '%:private:%' OR t.stream_id = 'web' OR t.stream_id LIKE 'web:%')"
                if strict_priv
                else "(t.stream_id LIKE '%:private:%')"
            )
        else:
            scope_clause = (
                "(t.stream_id NOT LIKE '%:private:%' AND t.stream_id != 'web'"
                " AND t.stream_id NOT LIKE 'web:%' AND t.stream_id NOT LIKE '%:comment:%'"
                " AND t.stream_id NOT LIKE '%:thread:%')"
                if strict_priv
                else "(t.stream_id NOT LIKE '%:private:%' AND t.stream_id NOT LIKE '%:comment:%'"
                " AND t.stream_id NOT LIKE '%:thread:%')"
            )
        # evidence_watermark 严格封顶在 post_rows 实际读取的前 12 条消息窗口内：
        # 否则活跃群里数小时/数天后的无关新消息会不断拉高 MAX(created_at)，让所有历史 trace 游标永久失效。
        _post_wm_sql = (
            "COALESCE("
            "(SELECT m.created_at FROM raw_messages m "
            " WHERE m.stream_id = t.stream_id AND m.created_at > t.created_at "
            " ORDER BY m.created_at ASC, m.rowid ASC LIMIT 1 OFFSET 11), "
            "(SELECT MAX(m.created_at) FROM raw_messages m "
            " WHERE m.stream_id = t.stream_id AND m.created_at > t.created_at), "
            "0)"
        )
        traces = await self.db.fetchall(
            f"""SELECT t.trace_id, t.stream_id, t.decision, t.planner_out, t.expressor_out,
                      t.tool_calls_json, t.recalled_refs, t.used_refs, t.created_at,
                      {_post_wm_sql} AS evidence_watermark
               FROM thought_traces t
               LEFT JOIN reflection_cursors rc
                      ON rc.consumer = ? AND rc.scope = ? AND rc.trace_id = t.trace_id
               WHERE t.decision = 'spoke' AND t.trigger_type != 'proactive'
                 AND t.stream_id NOT LIKE 'autonomy:%'
                 AND {scope_clause}
                 AND t.expressor_out != ''
                 AND (
                     rc.trace_id IS NULL
                     OR COALESCE(rc.evidence_watermark, 0) != {_post_wm_sql}
                 )
               ORDER BY t.created_at DESC
               LIMIT 80""",
            (consumer_name, scope_name),
        )
        out: list[dict[str, Any]] = []
        per_stream: dict[str, int] = {}
        per_stream_day: dict[tuple[str, str], int] = {}
        for tr in traces:
            sid = str(tr.get("stream_id") or "")
            if not sid:
                continue
            trace_ts = int(tr.get("created_at") or 0)
            if multi_day:
                # 睡眠期跨日分层抽样：每个 (窗口, 自然日) 最多取 2 条、每窗口最多取 4 条，
                # 避免同一天最新 2 条塞满限额，让多日多证据门禁真正看得到跨天真实人类反馈。
                day_key = datetime.fromtimestamp(trace_ts / 1000).strftime("%Y-%m-%d") if trace_ts > 0 else ""
                if per_stream_day.get((sid, day_key), 0) >= 2 or per_stream.get(sid, 0) >= 4:
                    continue
            else:
                # 同一窗口最多留 2 条：一条高误差 + 一条最新，避免一个群的连发刷满素材。
                if per_stream.get(sid, 0) >= 2:
                    continue
            # 拆成「发前上下文(最多10条)」+「发后真实回执(最多12条)」独立查询，
            # 避免高活跃群在发前 120s 内超过 20 条就把发后人类反馈完全挤出 LIMIT（P2-06）。
            pre_rows = await self.db.fetchall(
                """SELECT msg_id, sender_name, person_id, is_self, content_text, created_at
                   FROM raw_messages WHERE stream_id = ? AND created_at >= ? AND created_at <= ?
                   ORDER BY created_at DESC, rowid DESC LIMIT 10""",
                (sid, max(0, trace_ts - 120_000), trace_ts),
            )
            pre_rows = list(reversed(pre_rows or []))
            post_rows = await self.db.fetchall(
                """SELECT msg_id, sender_name, person_id, is_self, content_text, created_at
                   FROM raw_messages WHERE stream_id = ? AND created_at > ?
                   ORDER BY created_at ASC, rowid ASC LIMIT 12""",
                (sid, trace_ts),
            )
            human_after = any(not r.get("is_self") for r in (post_rows or []))
            if not human_after:
                continue
            seen_mids: set[str] = set()
            rows: list[dict[str, Any]] = []
            for r in [*pre_rows, *(post_rows or [])]:
                mid = str(r.get("msg_id") or "")
                if mid and mid in seen_mids:
                    continue
                if mid:
                    seen_mids.add(mid)
                rows.append(dict(r))
            per_stream[sid] = per_stream.get(sid, 0) + 1
            if multi_day:
                day_key = datetime.fromtimestamp(trace_ts / 1000).strftime("%Y-%m-%d") if trace_ts > 0 else ""
                per_stream_day[(sid, day_key)] = per_stream_day.get((sid, day_key), 0) + 1
            out.append({"trace": dict(tr), "messages": rows})
            if len(out) >= limit:
                break
        return out

    async def _mark_reviewed(
        self, turns: list[dict[str, Any]], *, consumer: str, scope: str
    ) -> None:
        """Advance per-consumer source cursors only after a successful LLM parse."""
        if self.db is None:
            return
        now = int(time.time() * 1000)
        for item in turns or []:
            tr = item.get("trace") if isinstance(item, dict) else None
            if not isinstance(tr, dict):
                continue
            trace_id = str(tr.get("trace_id") or "").strip()
            if not trace_id:
                continue
            watermark = int(tr.get("evidence_watermark") or 0)
            await self.db.execute(
                """INSERT INTO reflection_cursors(
                       consumer, scope, trace_id, evidence_watermark, reviewed_at
                   ) VALUES(?, ?, ?, ?, ?)
                   ON CONFLICT(consumer, scope, trace_id) DO UPDATE SET
                       evidence_watermark = excluded.evidence_watermark,
                       reviewed_at = excluded.reviewed_at""",
                (str(consumer), str(scope), trace_id, watermark, now),
            )

    async def _render_review_material(
        self,
        turns: list[dict[str, Any]],
        self_notes: list[dict[str, Any]],
        *,
        private_mode: bool = False,
    ) -> str:
        chunks: list[str] = []
        for item in turns:
            tr = item["trace"]
            lines = []
            for m in item["messages"]:
                if m.get("is_self"):
                    who = "我"
                elif private_mode:
                    # 私聊里对方是谁、ID 是什么都不该出现在素材里：素材只要够我判断自己的行为。
                    who = "对方"
                else:
                    who = str(m.get("sender_name") or m.get("person_id") or "对方")
                stamp = datetime.fromtimestamp(int(m.get("created_at") or 0) / 1000).strftime("%m-%d %H:%M")
                text = str(m.get("content_text") or "").replace("[", "〔").replace("]", "〕")[:500]
                lines.append(f"[id={m.get('msg_id')} | {stamp}] {who}: {text}")
            window = "私聊（对方身份已隐去）" if private_mode else tr.get("stream_id")
            chunks.append(
                f"【对话现场与我的真实发言回执 | trace={tr.get('trace_id')} | 窗口={window}】\n"
                + "\n".join(lines)
                + f"\n我当时的决策依据：{str(tr.get('planner_out') or '')[:600]}"
                + f"\n本轮注入给我的记忆：{str(tr.get('recalled_refs') or '[]')}"
                + f"\n我本轮声明真用上的记忆：{str(tr.get('used_refs') or '[]')}"
            )
        note_lines = [
            f"- [self:{n.get('note_id')}] {n.get('narrative')} | 起因:{n.get('trigger_text') or '无'}"
            f" | 证据:{n.get('evidence_json') or '[]'} | 已明确使用:{n.get('used_count') or 0}次"
            for n in self_notes
        ]
        return (
            "\n\n".join(chunks)
            + "\n\n【现有自我结论（可被证据支持、修正或反驳）】\n"
            + ("\n".join(note_lines) or "（暂无）")
        )

    async def review_once(
        self,
        *,
        self_notes: list[dict[str, Any]] | None = None,
        intentions_snapshot: str = "",
    ) -> dict[str, Any]:
        turns = await self._recent_review_turns()
        if not turns:
            return {"decision": "silent", "reason": "no_human_followup_evidence", "reviewed": 0}
        notes = list(self_notes or [])
        material = await self._render_review_material(turns, notes)
        from app.plugins.registry import ToolContext

        ctx = ToolContext(
            stream_id="autonomy:self",
            platform="autonomy",
            chat_type="autonomy",
            sender_uid="SELF",
            person_id="SELF",
            is_owner=False,
            trigger_type="self_evolve",
            autonomy_mode="self_evolve",
        )
        messages = [
            {
                "role": "system",
                "content": self._prompt("reflection_interact", DEFAULT_REFLECTION_INTERACT),
            },
            {
                "role": "user",
                "content": (
                    material
                    + "\n\n【尚未闭环的事】\n"
                    + intentions_snapshot
                    + "\n（可用 intention_manage 的 action=complete/abandon 闭环；"
                    "evolution_idea 仅作备忘参考，不自动生成成长提案。）"
                ),
            },
        ]
        decision, raw = await self.planner.decide(messages, ctx, force_must_reply=False)
        await self._mark_reviewed(turns, consumer="review_once", scope="public")
        return {
            "decision": "reflected",
            "reviewed": len(turns),
            "thought": decision.thought,
            "reason": decision.reason,
            "tools": ctx.trace_calls,
            "raw": raw,
        }

    async def sleep_consolidate(self, *, force_compile: bool = False) -> dict[str, Any]:
        """记录「已尝试整合」的时间戳，再跑一次睡眠期整合。

        时间戳放在 finally：无论本轮有没有产出（deltas 为空）、模型有没有报错，都算「已尝试」。
        否则调度只看「上次成功编译」，没有新证据时时间戳不前进，定时循环会每 60s 重跑一次整编。
        """
        try:
            res = await self._sleep_consolidate_once(force_compile=force_compile)
            # 私聊素材单独走一遍：只用结构化门禁沉淀「我自己的模式」，
            # 既不让私聊原话漏进全局 SELF.md，也不让这些经历从自我认知里消失。
            try:
                priv = await self._apply_private_self_knowledge()
            except Exception as exc:
                priv = {"ok": False, "decision": "error", "reason": str(exc)[:120]}
            if isinstance(res, dict):
                res = {**res, "private": priv}
            return res
        finally:
            if self.self_model is not None and hasattr(self.self_model, "mark_attempt"):
                try:
                    self.self_model.mark_attempt()
                except Exception:
                    pass

    async def _sleep_consolidate_once(self, *, force_compile: bool = False) -> dict[str, Any]:
        """Sleep-Time Reflector + ACE Delta Curator:
        1. Auto-bootstraps `SelfModelStore` if needed.
        2. Reads recent real human-followup turns + active self_notes (with usage receipts) + current `SELF.md` beliefs.
        3. Produces incremental Delta updates (`add`/`reinforce`/`revise`/`retire`) + cohesive first-person section prose.
        4. Auto-applies with deterministic guardrails + versioned snapshot for instant rollback.
        """
        if self.self_model is None:
            return {"ok": False, "decision": "skipped", "reason": "self_model_unwired"}

        # Ensure v1 is bootstrapped from existing legacy stores first
        await self.self_model.ensure_bootstrapped(
            persona_store=self.persona_store,
            self_notes=self.self_notes_store,
            force=False,
        )

        turns = await self._recent_review_turns(limit=6, consumer="sleep_public", multi_day=True)
        notes: list[dict[str, Any]] = []
        if self.self_notes_store is not None and hasattr(self.self_notes_store, "list_active"):
            try:
                _mem_cfg = getattr(getattr(self.config, "app", None), "memory", None)
                strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
                notes = [
                    n
                    for n in (await self.self_notes_store.list_active(limit=20))
                    if str(n.get("source_stream") or "") != "dsh_evolution"
                    and not scope_is_private(str(n.get("source_stream") or ""))
                    and not (strict_priv and scope_is_web(str(n.get("source_stream") or "")))
                    and not scope_is_public_thread(str(n.get("source_stream") or ""))
                ]
            except Exception:
                notes = []

        if not turns and not notes and not force_compile:
            return {"ok": True, "decision": "silent", "reason": "no_evidence_or_notes", "reviewed": 0}

        # Pick best available LLM role (prefer planner for deep self-cognition, fallback to consolidator)
        role = ""
        if self.router is not None and hasattr(self.router, "is_ready"):
            if self.router.is_ready("planner"):
                role = "planner"
            elif self.router.is_ready("consolidator"):
                role = "consolidator"
        if not role:
            # Deterministic fallback: re-synthesize from existing stores
            res = await self.self_model.ensure_bootstrapped(
                persona_store=self.persona_store,
                self_notes=self.self_notes_store,
                force=True,
            )
            return {
                "ok": True,
                "decision": "resynced_no_llm",
                "reason": "no_llm_router_ready",
                "reviewed": len(turns),
                **res,
            }

        cur_state = self.self_model.state_dict()
        beliefs_text = "\n".join(
            f"- [{b['belief_id']} | {b['section']} | 印证{b.get('confirmed_count', 1)}次] {b['statement']}"
            + (f"（因：{b['trigger']}）" if b.get("trigger") else "")
            for b in (cur_state.get("beliefs") or [])
        ) or "（暂无）"
        locked_text = ", ".join(cur_state.get("locked_sections") or []) or "无"
        core_persona = ""
        if self.config is not None and hasattr(self.config, "read_core_persona_text"):
            try:
                core_persona = self.config.read_core_persona_text()[:1200]
            except Exception:
                core_persona = ""

        material = await self._render_review_material(turns, notes) if turns else (
            "【近期活跃自我笔记（供整合进活体自我模型）】\n"
            + (
                "\n".join(
                    f"- [self:{n.get('note_id')}] {n.get('narrative')} | 起因:{n.get('trigger_text') or '无'} | 已用:{n.get('used_count') or 0}次"
                    for n in notes
                )
                or "（暂无）"
            )
        )

        system_prompt = self._prompt("reflection_sleep_public", DEFAULT_REFLECTION_SLEEP_PUBLIC)

        user_prompt = (
            f"【不可变核心主干（只读参考）】\n{core_persona or '（默认）'}\n\n"
            f"【当前活体自我模型 SELF.md（v{cur_state.get('version', 0)} · 已锁定章节：{locked_text}）】\n"
            f"{cur_state.get('markdown') or '（空白，待首次合成）'}\n\n"
            f"【当前支撑信念库】\n{beliefs_text}\n\n"
            f"{material}"
        )

        sleep_effort: str | None = "high"
        if self.config is not None:
            raw_se = str(getattr(self.config.app.autonomy, "sleep_reasoning_effort", "high") or "").strip().lower()
            if raw_se == "":
                sleep_effort = None
            elif raw_se in ("none", "low", "high", "max"):
                sleep_effort = raw_se
        try:
            with llm_stage("autonomy"):
                resp = await self.router.complete(
                    role,
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.4,
                    max_tokens=4096 if sleep_effort == "max" else (1600 if sleep_effort in ("none", "low") else 3200),
                    reasoning_effort=sleep_effort,
                )
        except Exception as exc:
            self._log(f"睡眠整合模型调用失败：{exc}")
            return {"ok": False, "decision": "error", "reason": str(exc)[:160], "reviewed": len(turns)}

        parsed = extract_json_object(str(getattr(resp, "content", "") or ""))
        if not isinstance(parsed, dict):
            return {"ok": False, "decision": "parse_failed", "reason": "invalid_json", "reviewed": len(turns)}
        await self._mark_reviewed(turns, consumer="sleep_public", scope="public")

        thought = str(parsed.get("thought") or "").strip()
        raw_deltas = parsed.get("deltas") if isinstance(parsed.get("deltas"), list) else []
        deltas = [d for d in raw_deltas if isinstance(d, dict)]
        synth = parsed.get("synthesis_sections") if isinstance(parsed.get("synthesis_sections"), dict) else None
        retire_nids = [str(x).strip() for x in (parsed.get("retire_note_ids") or []) if str(x).strip()]

        # 受控 PR 提案模式：当挂接了 proposal_store 且配置开启 proposal_review_required 时，
        # 模型无权直接覆写生效态 SELF.md，必须过「多日多证据门禁 + 对抗 Critic 审稿 → 待审提案箱」。
        pr_required = bool(
            self.proposal_store is not None
            and self.config is not None
            and getattr(getattr(self.config.app, "growth", None), "proposal_review_required", True)
        )
        async def _retire_unused_notes(note_ids: list[str], *, unused_only: bool = False) -> list[str]:
            retired: list[str] = []
            if not note_ids or self.self_notes_store is None or self.db is None:
                return retired
            for nid in note_ids[:6]:
                try:
                    row = await self.db.fetchone(
                        "SELECT note_id, source_stream, used_count FROM self_notes WHERE note_id = ? AND archived = 0",
                        (nid,),
                    )
                    if not row or str(row.get("source_stream") or "") == "dsh_evolution":
                        continue
                    if unused_only and int(row.get("used_count") or 0) > 0:
                        continue
                    await self.db.execute("UPDATE self_notes SET archived = 1 WHERE note_id = ?", (nid,))
                    retired.append(nid)
                except Exception:
                    pass
            if retired and hasattr(self.self_notes_store, "_sync_active_file"):
                try:
                    await self.self_notes_store._sync_active_file()
                except Exception:
                    pass
            return retired

        if pr_required:
            if not deltas:
                # 仅淘汰过时未用的 self_notes（不改 SELF.md 信念）属于低风险卫生清理，不受跨日提案门槛阻塞。
                retired_only = await _retire_unused_notes(retire_nids, unused_only=True)
                return {
                    "ok": True,
                    "decision": "retired_notes" if retired_only else "unchanged",
                    "reviewed": len(turns),
                    "thought": thought,
                    "applied": [],
                    "skipped": [],
                    "retired_notes": retired_only,
                    "version": cur_state.get("version"),
                }
            first_stmt = str((deltas[0] or {}).get("statement") or thought or "自我认知更新")[:48]
            delta_ev_ids: list[str] = []
            for d in deltas:
                if not isinstance(d, dict):
                    continue
                for raw_id in (d.get("evidence_msg_ids") or d.get("evidence_ids") or []):
                    sid_ev = str(raw_id or "").strip()
                    if sid_ev and sid_ev not in delta_ev_ids:
                        delta_ev_ids.append(sid_ev)
            pr_res = await self.proposal_store.submit_proposal(
                kind="self_belief",
                title=f"SELF.md 提案：{first_stmt}",
                summary=thought[:200] or f"睡眠复盘 {len(turns)} 轮产出的 {len(deltas)} 条信念变更",
                payload={"deltas": deltas, "synthesis_sections": synth, "retire_note_ids": retire_nids},
                evidence_msg_ids=delta_ev_ids,
                source="sleep_curator",
                current_self_md=str(cur_state.get("markdown") or ""),
            )
            return {
                "ok": bool(pr_res.get("ok", True)),
                "decision": str(pr_res.get("decision") or "proposed"),
                "reason": str(pr_res.get("reason") or ""),
                "reviewed": len(turns),
                "thought": thought,
                "proposal": pr_res.get("proposal"),
                "applied": [],
                "skipped": [],
                "retired_notes": [],
                "version": cur_state.get("version"),
            }

        apply_res = self.self_model.apply_deltas(
            deltas,
            synthesis_sections=synth,
            summary=thought[:80] or f"睡眠整合（复盘 {len(turns)} 轮）",
            source="sleep_curator",
        )

        # Cleanly archive stale self_notes that were absorbed/retired (never touch dsh_evolution)
        retired_notes: list[str] = []
        applied_ok = bool(apply_res.get("ok", True) and apply_res.get("changed", False))
        # 仅当信念确实落地变更，或本轮本身未提信念改动（纯粹清理未用陈旧笔记）时归档；
        # 若信念改动被锁定/拒绝导致 changed=False，绝不提前归档旧笔记。
        if retire_nids and (applied_ok or not deltas):
            retired_notes = await _retire_unused_notes(retire_nids, unused_only=(not deltas))

        self._log(
            f"睡眠整合完成 v{apply_res.get('version')}: "
            f"deltas={len(apply_res.get('applied') or [])}, retired_notes={len(retired_notes)}"
        )
        return {
            "ok": True,
            "decision": "consolidated" if apply_res.get("changed") else "unchanged",
            "reviewed": len(turns),
            "thought": thought,
            "applied": apply_res.get("applied") or [],
            "skipped": apply_res.get("skipped") or [],
            "retired_notes": retired_notes,
            "version": apply_res.get("version"),
        }
    def _private_self_policy(self) -> str:
        try:
            p = str(getattr(self.config.app.memory, "private_self_policy", "abstracted") or "abstracted")
        except Exception:
            p = "abstracted"
        return p if p in ("isolated", "abstracted", "open") else "abstracted"

    async def _apply_private_self_knowledge(self) -> dict[str, Any]:
        """私聊素材单独一遍：把「我在私聊里的模式」沉淀进自我层，但不带出对方的话。

        素材侧：对方姓名/ID/窗口号全部隐去；输出侧：只接受第一人称、无引文、
        不点名任何已知人物的 add，且只写 identity / voice_awareness 两节。
        这样私聊里的经历不会从自我认知里消失（不割裂），也不会流到别的群聊。
        """
        if self.self_model is None or self.router is None or self.db is None:
            return {"ok": True, "decision": "skipped", "reason": "unwired", "reviewed": 0}
        if self._private_self_policy() == "isolated":
            # 完全隔离档位：连"脱敏后的自我认知"都不从私聊沉淀（有数据没数据都一样直接跳过）
            return {
                "ok": True,
                "decision": "skipped_policy_isolated",
                "reason": "private_self_policy=isolated",
                "reviewed": 0,
                "kept": 0,
                "dropped": [],
                "applied": [],
            }
        turns = await self._recent_review_turns(
            limit=3, scope="private", consumer="sleep_private"
        )
        if not turns:
            return {"ok": True, "decision": "silent", "reason": "no_private_evidence", "reviewed": 0}
        # 过滤掉极短打卡/试探（如「1」「对」「没事」「在吗」），避免把单次琐碎交互过度归纳成长期自我画像
        substantive_turns = []
        for t in turns:
            msgs = t.get("messages") or []
            human_len = sum(
                len(re.sub(r"\[[^\]]*\]|\s+", "", str(m.get("content_text") or "")))
                for m in msgs
                if not m.get("is_self")
            )
            if human_len >= 10:
                substantive_turns.append(t)
        if not substantive_turns:
            return {"ok": True, "decision": "silent", "reason": "trivial_private_turns", "reviewed": len(turns)}
        turns = substantive_turns
        role = ""
        if hasattr(self.router, "is_ready"):
            for cand in ("planner", "consolidator"):
                if self.router.is_ready(cand):
                    role = cand
                    break
        if not role:
            return {"ok": True, "decision": "silent", "reason": "no_llm_router_ready", "reviewed": len(turns)}

        cur_beliefs = "\n".join(
            f"- [{b.get('section')}] {b.get('statement')}"
            for b in ((self.self_model.state_dict().get("beliefs") or []) if hasattr(self.self_model, "state_dict") else [])
        ) or "（暂无）"
        material = await self._render_review_material(turns, [], private_mode=True)
        system_prompt = self._prompt("reflection_sleep_private", DEFAULT_REFLECTION_SLEEP_PRIVATE)
        try:
            with llm_stage("autonomy"):
                resp = await self.router.complete(
                    role,
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"【当前已有自我模型（勿重复）】\n{cur_beliefs}\n\n{material}"},
                    ],
                    temperature=0.3,
                    max_tokens=900,
                )
        except Exception as exc:
            return {"ok": False, "decision": "error", "reason": str(exc)[:120], "reviewed": len(turns)}
        parsed = extract_json_object(str(getattr(resp, "content", "") or ""))
        if not isinstance(parsed, dict):
            return {"ok": False, "decision": "parse_failed", "reviewed": len(turns)}
        await self._mark_reviewed(turns, consumer="sleep_private", scope="private")
        raw_deltas = parsed.get("deltas") if isinstance(parsed.get("deltas"), list) else []
        self_name = ""
        if self.config is not None:
            try:
                self_name = str(getattr(self.config.app.persona, "name", "") or "")
            except Exception:
                self_name = ""
        rows = await self.db.fetchall("SELECT display_name, canonical_name, group_cards_json FROM persons")
        known: set[str] = set()
        for r in rows:
            for k in ("display_name", "canonical_name"):
                v = str(r.get(k) or "").strip()
                if v:
                    known.add(v)
            raw_cards = r.get("group_cards_json")
            if raw_cards:
                try:
                    cards_obj = json.loads(raw_cards) if isinstance(raw_cards, str) else raw_cards
                    if isinstance(cards_obj, dict):
                        for cv in cards_obj.values():
                            sv = str(cv or "").strip()
                            if sv:
                                known.add(sv)
                except Exception:
                    pass
        try:
            id_rows = await self.db.fetchall("SELECT latest_nickname, aliases_json FROM person_identities")
            for ir in id_rows:
                ln = str(ir.get("latest_nickname") or "").strip()
                if ln:
                    known.add(ln)
                raw_al = ir.get("aliases_json")
                if raw_al:
                    arr = json.loads(raw_al) if isinstance(raw_al, str) else raw_al
                    if isinstance(arr, list):
                        for a in arr:
                            sa = str(a or "").strip()
                            if sa:
                                known.add(sa)
        except Exception:
            pass
        policy = self._private_self_policy()
        if policy == "open":
            kept, dropped = list(raw_deltas), []
        else:
            kept, dropped = filter_private_self_deltas(
                raw_deltas, self_name=self_name, known_names=known
            )
        # 每次私聊自我沉淀最多落库 1 条高信噪比条目，防止把单次交互过度拆成多条临床总结
        kept = kept[:1]
        pr_required = bool(
            self.proposal_store is not None
            and self.config is not None
            and getattr(getattr(self.config.app, "growth", None), "proposal_review_required", True)
        )
        if pr_required:
            if not kept:
                return {
                    "ok": True,
                    "decision": "unchanged",
                    "reviewed": len(turns),
                    "kept": 0,
                    "dropped": dropped,
                    "applied": [],
                }
            ev_ids = [
                str(m.get("msg_id") or "")
                for t in turns
                for m in (t.get("messages") or [])
                if not m.get("is_self") and m.get("msg_id")
            ][:8]
            pr_res = await self.proposal_store.submit_proposal(
                kind="self_belief",
                title=f"私聊模式提案：{str(kept[0].get('statement') or '')[:42]}",
                summary=str(parsed.get("thought") or "私聊互动提炼的第一人称自我模式")[:200],
                payload={"deltas": kept},
                evidence_msg_ids=ev_ids,
                source="sleep_curator_private",
                source_scope="private:reflection",
                current_self_md=str(self.self_model.render_markdown() if self.self_model else ""),
            )
            return {
                "ok": bool(pr_res.get("ok", True)),
                "decision": str(pr_res.get("decision") or "proposed"),
                "reviewed": len(turns),
                "kept": len(kept),
                "dropped": dropped,
                "proposal": pr_res.get("proposal"),
                "applied": [],
            }
        res = self.self_model.apply_deltas(
            kept,
            summary=f"私聊素材自我沉淀（{len(kept)} 条）",
            source="sleep_curator_private",
        )
        self._log(
            f"私聊自我沉淀: kept={len(kept)}, dropped={len(dropped)}, version={res.get('version')}"
        )
        return {
            "ok": True,
            "decision": "consolidated" if res.get("changed") else "unchanged",
            "reviewed": len(turns),
            "kept": len(kept),
            "dropped": dropped,
            "applied": res.get("applied") or [],
        }
