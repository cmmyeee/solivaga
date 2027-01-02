from __future__ import annotations

import asyncio
from datetime import datetime
import json
import re
import time
from typing import Any
import uuid

from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import extract_json_object
from app.llm.router import BrainModelRouter
from .vault import MemoryVault


_PRUNE_MARKER = "\n\n[... 工具输出中间部分已折叠 ...]\n\n"
_DIARY_MAX_CHARS = 16_000


def estimate_text_tokens(text: str) -> int:
    """Fast token estimator calibrated for DeepSeek/Qwen/OpenAI tokenizers (CJK + UTF-8)."""
    if not text:
        return 0
    cjk = 0
    ascii_chars = 0
    other = 0
    for ch in text:
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF or 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFFEF:
            cjk += 1
        elif cp < 128:
            ascii_chars += 1
        else:
            other += 1
    # DeepSeek V3/V4 tokenizer averages ~0.65 token per CJK char, ~0.28 per ASCII char
    return max(1, int(cjk * 0.68 + ascii_chars * 0.28 + other * 0.85) + 2)


def estimate_raw_msg_tokens(msg: dict[str, Any], max_single_chars: int = 12_000) -> int:
    txt = str(msg.get("content_text") or "")
    if max_single_chars > 0 and len(txt) > max_single_chars:
        txt = txt[:max_single_chars]
    sender = str(msg.get("sender_name") or msg.get("person_id") or "")
    return estimate_text_tokens(txt) + estimate_text_tokens(sender) + 14


def prune_tool_result_text(
    text: str,
    *,
    threshold_chars: int = 8192,
    head_chars: int = 4096,
    tail_chars: int = 1024,
) -> str:
    """Deterministic Head + Marker + Tail middle-pruning (inspired by @deepseek-ai/dsh-compaction-tool-result-pruner)."""
    if not text or len(text) <= threshold_chars:
        return text
    safe_head = max(256, min(head_chars, threshold_chars // 2))
    safe_tail = max(128, min(tail_chars, threshold_chars - safe_head - len(_PRUNE_MARKER)))
    if safe_head + len(_PRUNE_MARKER) + safe_tail >= len(text):
        return text
    return text[:safe_head] + _PRUNE_MARKER + text[-safe_tail:]


def select_kv_stable_tail_start(
    total_len: int,
    first_fit_idx: int,
    *,
    block: int = 16,
    min_keep: int = 12,
) -> int:
    """将超预算窗口的裁剪起点对齐到块边界，避免每新来 1 条消息就滑动丢弃 1 条旧消息导致整段 KV Cache 失效。

    - 若全部消息都在预算内（first_fit_idx <= 0），原样返回 0；
    - 若超预算（first_fit_idx > 0），将起点向上对齐到 block 的整数倍，并保证绝不低于 first_fit_idx
      （不超预算），且不会在本来消息不多时把保留条数砍得低于 min_keep。
    """
    if first_fit_idx <= 0 or total_len <= 0:
        return 0
    step = max(1, int(block))
    snapped = ((first_fit_idx + step - 1) // step) * step
    max_start = max(first_fit_idx, total_len - max(1, int(min_keep)))
    return min(snapped, max_start, total_len - 1)


def _exchange_boundaries(rows: list[dict[str, Any]]) -> list[int]:
    """Selects valid cut indices right before a non-self (user/peer) message so user->bot exchanges stay intact."""
    boundaries: list[int] = []
    for idx in range(1, len(rows)):
        if not rows[idx].get("is_self"):
            boundaries.append(idx)
    if rows and rows[-1].get("is_self"):
        boundaries.append(len(rows))
    if not boundaries and len(rows) >= 2:
        boundaries.append(len(rows) // 2)
    return boundaries


class ContextCompactionEngine:
    """1M-Context High/Low-Watermark & Source-Bound First-Person Experience Diary Compactor.

    Design principles (synthesized from legacy design, DSH compaction-basic,
    AstrBot watermark compression, and Letta/MemGPT):
    1. Generous Verbatim Window for 1M Models: keeps active history 100% verbatim up to the high watermark
       (default 80% of context_budget_tokens, e.g. 96,000 tokens / hundreds of messages) and always preserves
       at least `short_term_min_messages` (default 100) verbatim.
    2. High/Low Watermark Compaction (80% -> 50%): when uncovered messages cross the high watermark (or age
       past `short_term_days` beyond `short_term_min_messages`), binary-searches complete oldest user->assistant
       exchanges to compact down to the low watermark (`50%`).
    3. Source-Bound First-Person Experience Diaries (Zero Drift): each compacted span of raw messages is
       summarized ONCE from original records into a first-person diary (`context_diaries`). Previous diaries
       are never re-summarized into new diaries.
    4. Fail-Closed Guarantee: if summarization fails or does not save tokens, original raw messages remain
       untouched in the verbatim window.
    """

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        vault: MemoryVault,
        router: BrainModelRouter,
        persons: Any = None,
    ) -> None:
        self.config = config
        self.db = db
        self.vault = vault
        self.router = router
        self.persons = persons
        self._stream_locks: dict[str, asyncio.Lock] = {}

    def _get_stream_lock(self, stream_id: str) -> asyncio.Lock:
        lock = self._stream_locks.get(stream_id)
        if lock is None:
            lock = asyncio.Lock()
            self._stream_locks[stream_id] = lock
        return lock

    def resolve_capacities(self) -> dict[str, int]:
        m_cfg = self.config.app.memory
        planner_provider = self.router.resolve_provider("planner")
        provider_win = int(getattr(planner_provider, "context_window", 0) or 0) if planner_provider else 0
        context_window = provider_win if provider_win > 0 else max(8_000, int(m_cfg.context_window_tokens or 1_000_000))
        budget = max(2_000, min(context_window - 4_000, int(m_cfg.context_budget_tokens or 120_000)))
        trigger_pct = max(15, min(95, int(m_cfg.compression_trigger_percent or 80)))
        target_pct = max(10, min(trigger_pct - 5, int(m_cfg.compression_target_percent or 50)))
        trigger_tokens = max(500, int(budget * trigger_pct / 100))
        target_tokens = max(250, int(budget * target_pct / 100))
        grp_max = max(24, int(getattr(m_cfg, "group_max_verbatim_messages", 120) or 120))
        grp_keep = max(12, min(grp_max - 8, int(getattr(m_cfg, "group_keep_verbatim_messages", 64) or 64)))
        return {
            "context_window_tokens": context_window,
            "budget_tokens": budget,
            "trigger_percent": trigger_pct,
            "target_percent": target_pct,
            "trigger_tokens": trigger_tokens,
            "target_tokens": target_tokens,
            "short_term_min_messages": max(4, int(m_cfg.short_term_min_messages or 100)),
            "short_term_days": max(1, int(m_cfg.short_term_days or 7)),
            "group_max_verbatim_messages": grp_max,
            "group_keep_verbatim_messages": grp_keep,
            "single_msg_max_chars": max(1_000, int(m_cfg.single_msg_max_chars or 12_000)),
        }

    @staticmethod
    def _active_diary_slice(
        stream_id: str,
        diaries: list[dict[str, Any]],
        caps: dict[str, int],
    ) -> tuple[list[dict[str, Any]], int]:
        """计算真正会进入当前窗口 prompt 的活跃日记子集与 token（四处口径统一）。

        群聊 prompt_builder 最多展示最近 2 篇日记，私聊/网页端最多展示最近 4 篇日记（更早的前情靠 V2 记忆检索召回），
        避免私聊每轮硬灌十几二十篇旧日记压过当前现场。
        """
        from app.memory.scopes import scope_is_group

        diary_budget = max(1_200, int(caps["budget_tokens"] * 0.35))
        pool = list(diaries[-2:]) if scope_is_group(stream_id) else list(diaries[-4:])
        kept: list[dict[str, Any]] = []
        used = 0
        for d in reversed(pool):
            dtok = int(d.get("diary_tokens") or estimate_text_tokens(str(d.get("diary_text") or "")))
            if kept and used + dtok > diary_budget:
                break
            used += dtok
            kept.append(d)
        kept.reverse()
        return kept, min(used, diary_budget)

    async def pressure(self, stream_id: str) -> dict[str, Any]:
        """便宜地量一下窗口压力（两把 SQL，不调模型），供热路径判断要不要当场压缩。

        A022：常规水位交给后台压缩，热路径只想确认「是不是已经极端超预算」。
        """
        diaries, uncovered = await self._uncovered_stream_messages(stream_id)
        caps = self.resolve_capacities()
        _active_diaries, active_diary_tokens = self._active_diary_slice(stream_id, diaries, caps)
        from app.memory.scopes import scope_is_group

        _prefix, meter = self.select_compaction_prefix(
            uncovered,
            active_diary_tokens,
            force=False,
            is_group=scope_is_group(stream_id),
        )
        return meter

    async def list_diaries(
        self, stream_id: str = "", limit: int = 30, *, newest_first: bool = False
    ) -> list[dict[str, Any]]:
        if stream_id:
            order = "DESC" if newest_first else "ASC"
            rows = await self.db.fetchall(
                f"SELECT * FROM context_diaries WHERE stream_id = ? ORDER BY end_ts {order} LIMIT ?",
                (stream_id, limit),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM context_diaries ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["source_msg_ids"] = json.loads(d.get("source_msg_ids_json") or "[]")
            except Exception:
                d["source_msg_ids"] = []
            out.append(d)
        return out

    async def _uncovered_stream_messages(self, stream_id: str, limit: int = 1500) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        # 取最新的 40 篇（而不是最旧的）：以前 ASC+LIMIT 会让覆盖集与水位在日记超过 40 篇后
        # 永久冻结在最旧那篇，导致同一段历史被反复重新压缩。
        newest_diaries = await self.list_diaries(stream_id=stream_id, limit=40, newest_first=True)
        covered_ids: set[str] = set()
        for d in newest_diaries:
            for mid in d.get("source_msg_ids") or []:
                covered_ids.add(str(mid))
        # 水位用 SQL 精确取全表最大值，不受上面的 limit 影响
        edge_row = await self.db.fetchone(
            "SELECT MAX(end_ts) AS mx FROM context_diaries WHERE stream_id = ?", (stream_id,)
        )
        max_diary_end_ts = int((edge_row or {}).get("mx") or 0)
        # 调用方（assemble_stream_context / overview）都按时间正序消费，这里还原成 ASC
        diaries = list(reversed(newest_diaries))

        rows = await self.db.fetchall(
            """
            SELECT * FROM raw_messages
            WHERE stream_id = ?
            ORDER BY created_at DESC, message_seq DESC, rowid DESC
            LIMIT ?
            """,
            (stream_id, limit),
        )
        rows.reverse()
        uncovered = [
            r
            for r in rows
            if str(r["msg_id"]) not in covered_ids and int(r["created_at"]) >= max_diary_end_ts
        ]
        return diaries, uncovered

    def select_compaction_prefix(
        self,
        uncovered_rows: list[dict[str, Any]],
        diary_tokens_sum: int,
        *,
        force: bool = False,
        now_ms: int | None = None,
        is_group: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        caps = self.resolve_capacities()
        now_val = int(now_ms if now_ms is not None else time.time() * 1000)
        single_cap = caps["single_msg_max_chars"]

        msg_costs = [estimate_raw_msg_tokens(m, single_cap) for m in uncovered_rows]
        raw_tokens = sum(msg_costs)
        total_active_tokens = diary_tokens_sum + raw_tokens

        # Check age boundary beyond short_term_min_messages (legacy design)
        min_keep = 2 if force else caps["short_term_min_messages"]
        age_cutoff_ms = now_val - caps["short_term_days"] * 86_400_000
        aged_boundary = 0
        max_age_idx = max(0, len(uncovered_rows) - min_keep)
        while aged_boundary < max_age_idx:
            if int(uncovered_rows[aged_boundary]["created_at"]) >= age_cutoff_ms:
                break
            aged_boundary += 1

        over_watermark = total_active_tokens >= caps["trigger_tokens"]
        # 老化分支至少凑满 12 条才压，避免 5~7 条的碎片空压
        has_aged_overflow = aged_boundary >= 12
        # 群聊未压缩原文超过宽裕上限（默认 120 条）时整批压掉最老一段，保留最近 ~64 条现场原文
        has_group_count_overflow = bool(
            is_group and len(uncovered_rows) > caps["group_max_verbatim_messages"]
        )
        should_compact = force or over_watermark or has_aged_overflow or has_group_count_overflow

        meter = {
            **caps,
            "diary_tokens": diary_tokens_sum,
            "verbatim_tokens": raw_tokens,
            "used_tokens": total_active_tokens,
            "pressure_percent": round((total_active_tokens / max(1, caps["budget_tokens"])) * 100, 1),
            "window_percent": round((total_active_tokens / max(1, caps["context_window_tokens"])) * 100, 3),
            "verbatim_count": len(uncovered_rows),
            "should_compact": should_compact,
        }
        if not should_compact or len(uncovered_rows) < 4:
            return [], meter

        # Determine how many rows are eligible to be compacted from the front
        # When over token watermark, allow compacting even within min_keep so we always respect budget!
        if over_watermark:
            eligible_limit = max(2, len(uncovered_rows) - max(4, min(32, min_keep // 3)))
            tokens_to_remove = max(1, total_active_tokens - caps["target_tokens"])
        elif force:
            eligible_limit = max(2, len(uncovered_rows) - max(2, min(8, len(uncovered_rows) // 3)))
            tokens_to_remove = max(1, raw_tokens // 2)
        elif has_group_count_overflow:
            keep_tail = caps["group_keep_verbatim_messages"]
            eligible_limit = max(12, len(uncovered_rows) - keep_tail)
            tokens_to_remove = sum(msg_costs[:eligible_limit])
        else:
            eligible_limit = aged_boundary
            tokens_to_remove = sum(msg_costs[:aged_boundary])

        candidate_Pool = uncovered_rows[:eligible_limit]
        boundaries = _exchange_boundaries(candidate_Pool)
        if not boundaries:
            return [], meter

        # Binary search the smallest complete-exchange prefix that removes at least tokens_to_remove
        prefix_sums: list[int] = []
        acc = 0
        for c in msg_costs[:eligible_limit]:
            acc += c
            prefix_sums.append(acc)

        low = 0
        high = len(boundaries) - 1
        while low < high:
            mid = (low + high) // 2
            b_idx = boundaries[mid]
            removed = prefix_sums[b_idx - 1] if b_idx > 0 else 0
            if removed >= tokens_to_remove:
                high = mid
            else:
                low = mid + 1

        chosen_end = boundaries[low]
        return uncovered_rows[:chosen_end], meter

    async def _collect_diary_scaffolding(
        self,
        stream_id: str,
        rows: list[dict[str, Any]],
    ) -> tuple[str, list[str], dict[str, Any]]:
        """Builds deterministic participant roster, quote map, speaker counts, and spam-folded transcript."""
        from app.brain.thread_graph import extract_quote_ids
        # 1. Resolve quote_map from DB for quoted IDs not already inside `rows`
        seen_ids = {str(r.get("msg_id") or "") for r in rows if r.get("msg_id")}
        raw_texts = [str(r.get("content_text") or "") for r in rows]
        missing_qids = [qid for qid in extract_quote_ids(raw_texts) if qid not in seen_ids][:40]
        quote_map: dict[str, dict[str, Any]] = {}
        if missing_qids:
            phs = ",".join("?" for _ in missing_qids)
            qrows = await self.db.fetchall(
                f"SELECT msg_id, sender_name, person_id, is_self, content_text, created_at FROM raw_messages WHERE stream_id = ? AND msg_id IN ({phs})",
                (stream_id, *missing_qids),
            )
            for qr in qrows:
                quote_map[str(qr["msg_id"])] = qr

        for r in rows:
            if r.get("msg_id"):
                quote_map.setdefault(str(r["msg_id"]), r)

        # 2. Identify bots & collect canonical person roster
        bot_pids: set[str] = set()
        cfg_bot_uids = {str(u).strip() for u in (self.config.app.onebot.bot_ids or []) if str(u).strip()}
        if self.persons is not None:
            bot_rows = await self.db.fetchall("SELECT person_id, platform_uid FROM persons WHERE relationship = 'bot'")
            for br in bot_rows:
                if br.get("person_id"):
                    bot_pids.add(str(br["person_id"]))
            if cfg_bot_uids:
                # onebot.bot_ids 是 QQ 账号配置，只在 QQ 身份上命中，避免跨平台误判机器人。
                p_rows = await self.db.fetchall("SELECT person_id, platform_uid FROM persons WHERE platform = 'qq'")
                for pr in p_rows:
                    if str(pr.get("platform_uid") or "") in cfg_bot_uids and pr.get("person_id"):
                        bot_pids.add(str(pr["person_id"]))
                i_rows = await self.db.fetchall(
                    "SELECT person_id, platform_uid FROM person_identities WHERE platform = 'qq'"
                )
                for ir in i_rows:
                    if str(ir.get("platform_uid") or "") in cfg_bot_uids and ir.get("person_id"):
                        bot_pids.add(str(ir["person_id"]))

        self_name = str(self.config.app.persona.name or "我")
        seen_names_by_pid: dict[str, list[str]] = {}
        ordered_pids: list[str] = []
        self_count = 0
        other_bot_count = 0
        for r in rows:
            if r.get("is_self"):
                self_count += 1
                continue
            pid = str(r.get("person_id") or "").strip()
            sname = str(r.get("sender_name") or "").strip()
            if pid and pid not in ("SELF", "UNKNOWN"):
                if pid not in seen_names_by_pid:
                    seen_names_by_pid[pid] = []
                    ordered_pids.append(pid)
                if sname and sname not in seen_names_by_pid[pid]:
                    seen_names_by_pid[pid].append(sname)
                if pid in bot_pids:
                    other_bot_count += 1

        roster_lines: list[str] = [f"- 【我({self_name})】: 本人第一人称视角，共发言 {self_count} 条"]
        for pid in ordered_pids[:12]:
            used_cards = seen_names_by_pid.get(pid) or []
            prec = await self.persons.get(pid) if self.persons is not None else None
            if prec is not None:
                canon = prec.display_name or (used_cards[0] if used_cards else pid)
                rel_desc = (
                    f"{self_name}的主人(owner)"
                    if prec.relationship == "owner"
                    else ("其他机器人(非我)" if (prec.relationship == "bot" or pid in bot_pids) else "群友")
                )
                extra_cards = [c for c in used_cards if c != canon]
                card_note = f"，本段用过群名片: {'/'.join(extra_cards)}" if extra_cards else ""
                id_facts = [
                    f for f in self.persons.read_profile_facts(prec.profile_ref, limit=4)
                    if "[身份]" in f or "[称呼]" in f or "[规则]" in f
                ][:2] if hasattr(self.persons, "read_profile_facts") else []
                gist = (prec.short_gist or "").strip()
                extra = f": {gist}" if gist else ""
                if id_facts:
                    extra += f"（档案要点: {'；'.join(id_facts)}）"
                roster_lines.append(f"- {canon}(pid={pid}, {rel_desc}{card_note}){extra}")
            else:
                card_str = "/".join(used_cards) if used_cards else pid
                role_d = "其他机器人(非我)" if pid in bot_pids else "群友"
                roster_lines.append(f"- {card_str}(pid={pid}, {role_d})")

        # 3. Format dialogue lines with strict role tag & deterministic quote expansion,
        # collapsing ONLY consecutive identical messages from the exact same sender (>= 3 in a row).
        _q_re = re.compile(r"^\[引用:([^\]\s“\"']+)(?:\s*\([^)\]]+\))?(?:\s*[“\"'](.*?)[”\"'])?\]\s*", re.DOTALL)
        formatted_entries: list[dict[str, Any]] = []
        for r in rows:
            ts_ms = int(r.get("created_at") or 0)
            ts_str = datetime.fromtimestamp(ts_ms / 1000).strftime("%m-%d %H:%M")
            is_self = bool(r.get("is_self"))
            pid = str(r.get("person_id") or "").strip()
            sname = str(r.get("sender_name") or pid or "对方").strip()
            if is_self:
                who = f"【我({self_name})】"
                key_actor = "__SELF__"
            elif pid in bot_pids:
                who = f"[其他机器人:{sname}](pid={pid})"
                key_actor = f"bot:{pid}"
            else:
                who = f"{sname}(pid={pid})" if pid else sname
                key_actor = f"u:{pid or sname}"

            raw_txt = str(r.get("content_text") or "").replace("\n", " ").strip()
            q_match = _q_re.match(raw_txt)
            if q_match:
                qid = q_match.group(1).strip()
                q_snip = (q_match.group(2) or "").strip()
                rest_txt = raw_txt[q_match.end() :].strip()
                parent = quote_map.get(qid)
                if parent:
                    p_who = f"我({self_name})" if parent.get("is_self") else str(parent.get("sender_name") or parent.get("person_id") or "对方")
                    p_body = " ".join(str(parent.get("content_text") or "").split())[:100]
                    txt = f"[引用 -> {p_who}: “{p_body}”] {rest_txt}".strip()
                elif q_snip:
                    txt = f"[引用: “{q_snip[:80]}”] {rest_txt}".strip()
                else:
                    txt = raw_txt
            else:
                txt = raw_txt
            txt = txt[:700]
            norm_key = re.sub(r"\s+", " ", txt).strip()
            is_recall = norm_key.startswith("[已撤回]") or "撤回了一条消息" in norm_key
            formatted_entries.append({
                "ts": ts_str,
                "who": who,
                "actor": key_actor,
                "txt": txt,
                "norm": norm_key,
                "foldable": (not is_recall) and len(norm_key) <= 48,
            })

        records_lines: list[str] = []
        i = 0
        n = len(formatted_entries)
        while i < n:
            cur = formatted_entries[i]
            j = i + 1
            if cur["foldable"]:
                while j < n and formatted_entries[j]["actor"] == cur["actor"] and formatted_entries[j]["norm"] == cur["norm"] and formatted_entries[j]["foldable"]:
                    j += 1
            run_len = j - i
            if run_len >= 3:
                t_end = formatted_entries[j - 1]["ts"]
                records_lines.append(f"[{cur['ts']}~{t_end}] {cur['who']} 连续发送 {run_len} 条相同消息: {cur['txt']}")
            else:
                for k in range(i, j):
                    ek = formatted_entries[k]
                    records_lines.append(f"[{ek['ts']}] {ek['who']}: {ek['txt']}")
            i = j

        stats = {
            "self_count": self_count,
            "other_bot_count": other_bot_count,
            "self_name": self_name,
        }
        return "\n".join(roster_lines), records_lines, stats

    async def _generate_experience_diary(
        self,
        stream_id: str,
        rows: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """Generates a source-bound first-person Experience Diary from original raw messages."""
        t0_str = datetime.fromtimestamp(int(rows[0]["created_at"]) / 1000).strftime("%Y-%m-%d %H:%M")
        t1_str = datetime.fromtimestamp(int(rows[-1]["created_at"]) / 1000).strftime("%Y-%m-%d %H:%M")
        time_range = f"{t0_str} ~ {t1_str}"

        roster_block, records_lines, stats = await self._collect_diary_scaffolding(stream_id, rows)
        joined_records = "\n".join(records_lines)
        model_role = "consolidator" if self.router.is_ready("consolidator") else ("planner" if self.router.is_ready("planner") else "")

        if model_role:
            provider = self.router.resolve_provider(model_role)  # type: ignore[arg-type]
            model_name = provider.model if provider else model_role
            self_name = stats["self_name"]
            zero_guard = (
                f"【硬核对】本时间段内【我({self_name})】共发言 0 条（全程潜水旁观，一句没说）；"
                "下面所有标注 `[其他机器人:...]` 且自称“吾”的话均属于群里别的 AI，绝不是“我”说的！"
                "请务必在日记开头就点明自己全程在潜水看他们聊，严禁把其他机器人的台词或挨审内容安到“我”头上！\n"
                if stats["self_count"] == 0
                else f"【发言核对】本段中只有前缀为 `【我({self_name})】` 的句子才是“我”说的话（共 {stats['self_count']} 条），`[其他机器人:...]` 都是别的群聊机器人。\n"
            )
            from app.brain.prompt_overrides import DEFAULT_COMPACTION_DIARY, safe_render
            from app.llm.router import llm_stage

            diary_tpl = (
                self.config.get_prompt("compaction_diary", DEFAULT_COMPACTION_DIARY)
                if hasattr(self.config, "get_prompt")
                else DEFAULT_COMPACTION_DIARY
            )
            sys_prompt = safe_render(diary_tpl, self_name=self_name)
            user_prompt = (
                f"【会话窗口】{stream_id}\n"
                f"【原始消息时间段】{time_range}（共 {len(rows)} 条）\n"
                f"{zero_guard}"
                f"【本场出场人物与名片对照】\n{roster_block}\n\n"
                f"【原始对话记录】\n{joined_records[:48000]}"
            )
            try:
                with llm_stage("compaction_diary"):
                    resp = await self.router.complete(
                        model_role,  # type: ignore[arg-type]
                        [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
                        temperature=0.2,
                        max_tokens=4000,
                        reasoning_effort="low",
                    )
                parsed = extract_json_object(resp.content)
                diary_txt = str((parsed or {}).get("diary") or "").strip()
                if not diary_txt and resp.content.strip() and not resp.content.strip().startswith("{"):
                    diary_txt = resp.content.strip()
                leak_hit = re.search(
                    r"(?:我们需要回答|需要以第一人称“我”|严格只依据|Desired\s+\w+|We only have listed|JSON：\{\"diary\")",
                    diary_txt,
                )
                if not leak_hit and len(diary_txt) >= 30 and diary_txt not in ("...", "……"):
                    return diary_txt[:_DIARY_MAX_CHARS], model_name
            except Exception:
                pass

        # Deterministic high-density fallback checkpoint if no model is configured or offline
        head_sample = records_lines[:6]
        tail_sample = records_lines[-6:] if len(records_lines) > 6 else []
        fallback = (
            f"在 {time_range} 期间，{stats['self_name']} 在 {stream_id} 共记录 {len(rows)} 条消息（本人发言 {stats['self_count']} 条）。\n"
            + "前段要点：\n"
            + "\n".join(f"- {x[:140]}" for x in head_sample)
            + ("\n后段衔接：\n" + "\n".join(f"- {x[:140]}" for x in tail_sample) if tail_sample else "")
        )
        return fallback[:_DIARY_MAX_CHARS], "fallback_checkpoint"

    async def compact_stream_if_needed(
        self,
        stream_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Checks watermark on `stream_id` and compacts the oldest complete exchanges into a source-bound diary if needed."""
        async with self._get_stream_lock(stream_id):
            if not force and not bool(getattr(self.config.app.memory, "diary_compaction_enabled", False)):
                return {"compacted": False, "reason": "diary_compaction_disabled"}
            diaries, uncovered = await self._uncovered_stream_messages(stream_id)
            from app.memory.scopes import scope_is_group, scope_is_public_thread

            if scope_is_public_thread(stream_id):
                return {"compacted": False, "reason": "public_thread_stateless"}
            caps = self.resolve_capacities()
            is_grp = scope_is_group(stream_id)
            _active_diaries, active_diary_tokens = self._active_diary_slice(stream_id, diaries, caps)
            prefix_rows, meter = self.select_compaction_prefix(
                uncovered,
                active_diary_tokens,
                force=force,
                is_group=is_grp,
            )
            if not prefix_rows:
                return {"compacted": False, "reason": "below_watermark", "meter": meter}

            orig_tokens = sum(estimate_raw_msg_tokens(m, meter["single_msg_max_chars"]) for m in prefix_rows)
            diary_text, model_name = await self._generate_experience_diary(stream_id, prefix_rows)
            diary_tokens = estimate_text_tokens(diary_text) + 24

            # Fail-closed check: diary must meaningfully save tokens (杜绝 135->134 tok 碎片空压) and contain real content
            clean_diary = diary_text.strip()
            saved_tokens = orig_tokens - diary_tokens
            min_save = max(60, int(orig_tokens * 0.15)) if orig_tokens >= 180 else 1
            if not force and (saved_tokens < min_save or len(clean_diary) < 30 or clean_diary in ("...", "……")):
                return {
                    "compacted": False,
                    "reason": "diary_did_not_save_tokens" if saved_tokens < min_save else "diary_too_short",
                    "original_tokens": orig_tokens,
                    "diary_tokens": diary_tokens,
                    "meter": meter,
                }

            now = int(time.time() * 1000)
            start_ts = int(prefix_rows[0]["created_at"])
            end_ts = int(prefix_rows[-1]["created_at"])
            t0_str = datetime.fromtimestamp(start_ts / 1000).strftime("%Y-%m-%d %H:%M")
            t1_str = datetime.fromtimestamp(end_ts / 1000).strftime("%Y-%m-%d %H:%M")
            time_range_label = f"{t0_str} ~ {t1_str}"
            diary_id = f"diary_{uuid.uuid4().hex[:10]}"
            source_ids = [str(r["msg_id"]) for r in prefix_rows]

            safe_stream = re.sub(r"[^A-Za-z0-9_-]", "_", stream_id)
            date_tag = datetime.fromtimestamp(end_ts / 1000).strftime("%Y-%m-%d")
            file_ref = f"diaries/{safe_stream}_{date_tag}_{diary_id}.md"
            self.vault.write_markdown(
                file_ref,
                {
                    "diary_id": diary_id,
                    "stream_id": stream_id,
                    "time_range": time_range_label,
                    "source_count": len(source_ids),
                    "original_tokens": orig_tokens,
                    "diary_tokens": diary_tokens,
                    "model": model_name,
                    "created_at": now,
                },
                f"# 经历日记 ({time_range_label})\n\n{diary_text}",
            )

            await self.db.execute(
                """
                INSERT INTO context_diaries (
                    diary_id, stream_id, time_range_label, start_ts, end_ts,
                    source_msg_ids_json, source_count, original_tokens, diary_tokens,
                    diary_text, file_ref, model_name, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    diary_id,
                    stream_id,
                    time_range_label,
                    start_ts,
                    end_ts,
                    json.dumps(source_ids, ensure_ascii=False),
                    len(source_ids),
                    orig_tokens,
                    diary_tokens,
                    diary_text,
                    file_ref,
                    model_name,
                    now,
                ),
            )
            await self.db.execute(
                "UPDATE chat_streams SET vibe_summary = ? WHERE stream_id = ? AND (vibe_summary IS NULL OR vibe_summary = '')",
                (diary_text[:600], stream_id),
            )

            new_diaries, remaining = await self._uncovered_stream_messages(stream_id)
            _, new_diary_tokens = self._active_diary_slice(stream_id, new_diaries, caps)
            _, new_meter = self.select_compaction_prefix(
                remaining,
                new_diary_tokens,
                force=False,
                is_group=is_grp,
            )
            return {
                "compacted": True,
                "diary_id": diary_id,
                "stream_id": stream_id,
                "time_range": time_range_label,
                "compacted_messages": len(source_ids),
                "compacted_msg_ids": source_ids,
                "original_tokens": orig_tokens,
                "diary_tokens": diary_tokens,
                "saved_tokens": max(0, orig_tokens - diary_tokens),
                "file_ref": file_ref,
                "diary_text": diary_text,
                "meter": new_meter,
            }

    async def assemble_stream_context(self, stream_id: str) -> dict[str, Any]:
        """Assembles source-bound diaries + full verbatim message window within the 1M-model token budget."""
        caps = self.resolve_capacities()
        from app.memory.scopes import scope_is_group

        single_cap = caps["single_msg_max_chars"]
        is_grp = scope_is_group(stream_id)
        inject_enabled = bool(getattr(self.config.app.memory, "diary_inject_enabled", False))
        if not inject_enabled:
            # 停用日记注入时不受旧 max_diary_end_ts 截断，直接取尾部纯净原话并对齐 KV 块边界
            rows = await self.db.fetchall(
                """
                SELECT * FROM raw_messages
                WHERE stream_id = ?
                ORDER BY created_at DESC, message_seq DESC, rowid DESC
                LIMIT ?
                """,
                (stream_id, 1500),
            )
            rows.reverse()
            msg_budget = max(1_000, caps["budget_tokens"])
            max_keep_msgs = caps["group_keep_verbatim_messages"] if is_grp else caps["short_term_min_messages"]
            fit_count = 0
            used_msg_tokens = 0
            for m in reversed(rows):
                mtok = estimate_raw_msg_tokens(m, single_cap)
                if fit_count > 0 and used_msg_tokens + mtok > msg_budget:
                    break
                used_msg_tokens += mtok
                fit_count += 1
            fit_idx = max(0, len(rows) - fit_count)
            if is_grp:
                keep_min = caps["group_keep_verbatim_messages"]
                keep_max = max(keep_min, caps["group_max_verbatim_messages"])
                min_idx = max(0, len(rows) - keep_max)
                max_idx = max(0, len(rows) - keep_min)
                # 群聊受 [group_keep_verbatim_messages, group_max_verbatim_messages] 双边界封顶，
                # 既不因 18k 大预算灌入 500+ 条跨多日旧水聊，也保住至少 keep_min 条近期现场与 KV 块对齐。
                base_idx = min(max_idx, max(fit_idx, min_idx))
                start_idx = select_kv_stable_tail_start(
                    len(rows), base_idx, block=16, min_keep=keep_min
                )
            else:
                keep_idx = max(0, len(rows) - max_keep_msgs)
                start_idx = select_kv_stable_tail_start(
                    len(rows), min(fit_idx, keep_idx), block=16, min_keep=max_keep_msgs
                )
            kept_msgs: list[dict[str, Any]] = list(rows[start_idx:])
            _, meter = self.select_compaction_prefix(kept_msgs, 0, force=False, is_group=is_grp)
            meter["diary_count"] = 0
            meter["retained_verbatim_count"] = len(kept_msgs)
            return {
                "diaries": [],
                "verbatim_messages": kept_msgs,
                "meter": meter,
            }

        diaries, uncovered = await self._uncovered_stream_messages(stream_id)

        kept_diaries, used_diary_tokens = self._active_diary_slice(stream_id, diaries, caps)

        msg_budget = max(1_000, caps["budget_tokens"] - used_diary_tokens)
        fit_count = 0
        used_msg_tokens = 0
        for m in reversed(uncovered):
            mtok = estimate_raw_msg_tokens(m, single_cap)
            if fit_count > 0 and used_msg_tokens + mtok > msg_budget:
                break
            used_msg_tokens += mtok
            fit_count += 1
        first_fit_idx = max(0, len(uncovered) - fit_count)
        start_idx = select_kv_stable_tail_start(len(uncovered), first_fit_idx, block=16, min_keep=12)
        kept_msgs: list[dict[str, Any]] = list(uncovered[start_idx:])

        _, meter = self.select_compaction_prefix(uncovered, used_diary_tokens, force=False, is_group=is_grp)
        meter["diary_count"] = len(kept_diaries)
        meter["retained_verbatim_count"] = len(kept_msgs)
        return {
            "diaries": kept_diaries,
            "verbatim_messages": kept_msgs,
            "meter": meter,
        }

    async def run_watermark_pass(self) -> list[dict[str, Any]]:
        """Scans active chat streams and runs high-watermark compaction on any stream crossing trigger_percent."""
        if not bool(getattr(self.config.app.memory, "diary_compaction_enabled", False)):
            return []
        rows = await self.db.fetchall("SELECT stream_id FROM chat_streams ORDER BY last_msg_at DESC LIMIT 20")
        results: list[dict[str, Any]] = []
        for r in rows:
            sid = str(r["stream_id"])
            res = await self.compact_stream_if_needed(sid, force=False)
            if res.get("compacted"):
                results.append(res)
        return results

    async def overview_status(self, active_stream_id: str = "web:main") -> dict[str, Any]:
        streams = await self.db.fetchall("SELECT stream_id, chat_name, chat_type FROM chat_streams ORDER BY last_msg_at DESC LIMIT 15")
        caps = self.resolve_capacities()
        stream_meters: list[dict[str, Any]] = []
        from app.memory.scopes import scope_is_group

        for st in streams:
            sid = str(st["stream_id"])
            is_grp = scope_is_group(sid)
            diaries, uncovered = await self._uncovered_stream_messages(sid)
            active_diaries, active_d_tok = self._active_diary_slice(sid, diaries, caps)
            _, meter = self.select_compaction_prefix(uncovered, active_d_tok, force=False, is_group=is_grp)
            stream_meters.append(
                {
                    "stream_id": sid,
                    "chat_name": st["chat_name"] or sid,
                    "chat_type": st["chat_type"],
                    "diary_count": len(diaries),
                    "active_diary_count": len(active_diaries),
                    "verbatim_count": len(uncovered),
                    "used_tokens": meter["used_tokens"],
                    "budget_tokens": meter["budget_tokens"],
                    "trigger_tokens": meter["trigger_tokens"],
                    "target_tokens": meter["target_tokens"],
                    "pressure_percent": meter["pressure_percent"],
                    "window_percent": meter["window_percent"],
                    "should_compact": meter["should_compact"],
                }
            )
        all_diaries = await self.list_diaries(limit=30)
        return {
            "capacities": self.resolve_capacities(),
            "streams": stream_meters,
            "diaries": all_diaries,
        }

    async def delete_diary(self, diary_id: str) -> bool:
        row = await self.db.fetchone("SELECT diary_id, file_ref FROM context_diaries WHERE diary_id = ?", (diary_id,))
        if not row:
            return False
        await self.db.execute("DELETE FROM context_diaries WHERE diary_id = ?", (diary_id,))
        file_ref = str(row.get("file_ref") or "").strip()
        if file_ref and self.vault is not None and hasattr(self.vault, "delete_file"):
            try:
                self.vault.delete_file(file_ref)
            except Exception:
                pass
        return True
