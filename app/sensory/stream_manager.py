from __future__ import annotations

import json
import time
from typing import Any
from app.db.sqlite import Database
from app.schemas import ChatStreamState, UnifiedMessageEvent

# 断线补发判定：同一秒 ≥N 条、且前一条已安静 ≥GAP 毫秒 → 这一簇的时间是补发时刻，不是真实发生时刻。
_DEFAULT_BURST_MIN = 5
_BURST_GAP_MS = 60_000


class StreamManager:
    """Manages per-window sensory buffers (chat_streams + raw_messages) feeding the single brain."""

    def __init__(self, db: Database, config: Any | None = None) -> None:
        self.db = db
        self.config = config

    def _burst_min(self) -> int:
        try:
            return int(self.config.app.memory.offline_burst_min)  # type: ignore[union-attr]
        except Exception:
            return _DEFAULT_BURST_MIN

    async def ensure_stream(
        self,
        stream_id: str,
        *,
        platform: str,
        chat_type: str,
        chat_name: str = "",
    ) -> ChatStreamState:
        row = await self.db.fetchone("SELECT * FROM chat_streams WHERE stream_id = ?", (stream_id,))
        if row is None:
            # INSERT OR IGNORE：并发首条消息时两个任务会同时走到这里，主键冲突以前会抛
            # IntegrityError 让后到的那条消息连同入库一起丢掉。
            await self.db.execute(
                """
                INSERT OR IGNORE INTO chat_streams (stream_id, platform, chat_type, chat_name, enabled)
                VALUES (?, ?, ?, ?, 1)
                """,
                (stream_id, platform, chat_type, chat_name or stream_id),
            )
            row = await self.db.fetchone("SELECT * FROM chat_streams WHERE stream_id = ?", (stream_id,))
            if row is None:
                return ChatStreamState(
                    stream_id=stream_id,
                    platform=platform,
                    chat_type=chat_type,
                    chat_name=chat_name or stream_id,
                    enabled=True,
                )
        if chat_name and chat_name != row["chat_name"] and not chat_name.isdigit():
            await self.db.execute(
                "UPDATE chat_streams SET chat_name = ? WHERE stream_id = ?",
                (chat_name, stream_id),
            )
            row["chat_name"] = chat_name
        return self._row_to_stream(row)

    def _row_to_stream(self, row: dict[str, Any]) -> ChatStreamState:
        try:
            cfg = json.loads(row.get("config_json") or "{}")
        except Exception:
            cfg = {}
        return ChatStreamState(
            stream_id=row["stream_id"],
            platform=row["platform"],
            chat_type=row["chat_type"],
            chat_name=row["chat_name"],
            enabled=bool(row["enabled"]),
            vibe_summary=row.get("vibe_summary") or "",
            unread_count=int(row.get("unread_count") or 0),
            last_msg_at=int(row.get("last_msg_at") or 0),
            last_spoke_at=int(row.get("last_spoke_at") or 0),
            cooldown_until=int(row.get("cooldown_until") or 0),
            config=cfg if isinstance(cfg, dict) else {},
        )

    async def ingest_message(self, ev: UnifiedMessageEvent) -> None:
        await self.ensure_stream(
            ev.stream_id,
            platform=ev.platform,
            chat_type=ev.chat_type,
            chat_name=ev.chat_name,
        )
        seq = 0
        try:
            seq = int((ev.raw_meta or {}).get("message_seq") or 0)
        except Exception:
            seq = 0
        cur = await self.db.execute(
            """
            INSERT OR IGNORE INTO raw_messages (
                msg_id, stream_id, person_id, sender_name, is_self, is_at_bot,
                content_text, raw_meta_json, consolidated, created_at, message_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                ev.msg_id,
                ev.stream_id,
                ev.person_id or "UNKNOWN",
                ev.sender_name,
                1 if ev.is_self else 0,
                1 if ev.is_at_bot else 0,
                ev.content_text,
                json.dumps(ev.raw_meta, ensure_ascii=False),
                ev.created_at,
                seq,
            ),
        )
        inserted = int(getattr(cur, "rowcount", 1) or 0) > 0
        if ev.is_self:
            await self.db.execute(
                "UPDATE chat_streams SET last_spoke_at = ?, unread_count = 0, last_checked_at = ? WHERE stream_id = ?",
                (ev.created_at, ev.created_at, ev.stream_id),
            )
        elif inserted:
            # 协议端重连重放/双通道可能把同一条消息投递两次：只有真的插入新行才累加未读，
            # 否则 list_pending_group_streams 会被虚高的未读数反复唤醒。
            await self.db.execute(
                "UPDATE chat_streams SET last_msg_at = ?, unread_count = unread_count + 1 WHERE stream_id = ?",
                (ev.created_at, ev.stream_id),
            )
        if inserted:
            await self._tag_offline_burst(ev.stream_id, ev.created_at)
        return inserted

    async def _tag_offline_burst(self, stream_id: str, created_at: int) -> None:
        """把「断线后一次性补发」的那一簇消息标上 batch_id。

        判据：同一秒已经攒到 ≥offline_burst_min 条，且这一秒之前该窗口已经安静满 60 秒。
        真人在同一秒发 5 条几乎不可能，而补发必然是同秒成簇；"前面安静 60 秒"用来放过
        群里本来就在刷屏的场景。标错只是提示词多一句说明，漏标则是模型把昨天的事当刚刚。
        """
        min_n = self._burst_min()
        if min_n <= 0:
            return
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS c FROM raw_messages WHERE stream_id = ? AND created_at = ?",
            (stream_id, created_at),
        )
        if int((row or {}).get("c") or 0) < max(2, min_n):
            return
        prev = await self.db.fetchone(
            "SELECT MAX(created_at) AS m FROM raw_messages WHERE stream_id = ? AND created_at < ?",
            (stream_id, created_at),
        )
        prev_ts = int((prev or {}).get("m") or 0)
        if prev_ts and created_at - prev_ts < _BURST_GAP_MS:
            return
        await self.db.execute(
            "UPDATE raw_messages SET batch_id = ? WHERE stream_id = ? AND created_at = ? AND batch_id = ''",
            (f"off_{created_at}", stream_id, created_at),
        )

    async def recent_messages(self, stream_id: str, limit: int = 25) -> list[dict[str, Any]]:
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
        return rows

    async def unread_messages(self, stream_id: str, limit: int = 50) -> list[dict[str, Any]]:
        row = await self.db.fetchone(
            "SELECT last_spoke_at, COALESCE(last_checked_at, 0) AS last_checked_at "
            "FROM chat_streams WHERE stream_id = ?",
            (stream_id,),
        )
        # 游标取「上次发言 / 上次看过的位置」的较大者：以前只按 last_spoke_at，机器人不说话的群
        # 会永远重复取回同一批最旧消息，新话题永远落在 LIMIT 之外。
        since = max(int((row or {}).get("last_spoke_at") or 0), int((row or {}).get("last_checked_at") or 0))
        rows = await self.db.fetchall(
            """
            SELECT * FROM raw_messages
            WHERE stream_id = ? AND is_self = 0 AND created_at > ?
            ORDER BY created_at DESC, message_seq DESC, rowid DESC
            LIMIT ?
            """,
            (stream_id, since, limit),
        )
        rows.reverse()
        return rows

    async def mark_checked(self, stream_id: str, vibe_summary: str | None = None) -> None:
        now_ms = int(time.time() * 1000)
        if vibe_summary is not None:
            await self.db.execute(
                "UPDATE chat_streams SET unread_count = 0, vibe_summary = ?, last_checked_at = ? WHERE stream_id = ?",
                (vibe_summary[:600], now_ms, stream_id),
            )
        else:
            await self.db.execute(
                "UPDATE chat_streams SET unread_count = 0, last_checked_at = ? WHERE stream_id = ?",
                (now_ms, stream_id),
            )

    async def get_stream(self, stream_id: str) -> ChatStreamState | None:
        row = await self.db.fetchone("SELECT * FROM chat_streams WHERE stream_id = ?", (stream_id,))
        return self._row_to_stream(row) if row else None

    async def list_streams(self) -> list[ChatStreamState]:
        rows = await self.db.fetchall(
            "SELECT * FROM chat_streams ORDER BY last_msg_at DESC, stream_id ASC"
        )
        return [self._row_to_stream(r) for r in rows]

    async def set_enabled(self, stream_id: str, enabled: bool) -> bool:
        row = await self.db.fetchone("SELECT stream_id FROM chat_streams WHERE stream_id = ?", (stream_id,))
        if not row:
            return False
        await self.db.execute(
            "UPDATE chat_streams SET enabled = ? WHERE stream_id = ?",
            (1 if enabled else 0, stream_id),
        )
        return True

    async def list_pending_group_streams(
        self,
        min_unread: int = 5,
        min_speakers: int = 2,
        *,
        quiet_min_unread: int = 2,
        quiet_stale_sec: int = 180,
    ) -> list[ChatStreamState]:
        floor_unread = max(1, min(int(min_unread), int(quiet_min_unread)))
        rows = await self.db.fetchall(
            """
            SELECT * FROM chat_streams
            WHERE chat_type = 'group' AND enabled = 1 AND unread_count >= ?
            ORDER BY unread_count DESC, last_msg_at DESC
            """,
            (floor_unread,),
        )
        now_ms = int(time.time() * 1000)
        stale_ms = max(0, int(quiet_stale_sec)) * 1000
        eligible: list[ChatStreamState] = []
        for r in rows:
            st = self._row_to_stream(r)
            msgs = await self.unread_messages(st.stream_id, limit=50)
            speakers = {m["person_id"] for m in msgs if m["person_id"] and not m["is_self"]}
            if len(msgs) >= min_unread and len(speakers) >= min_speakers:
                eligible.append(st)
                continue
            if len(msgs) >= quiet_min_unread and len(speakers) >= min_speakers:
                newest_ts = max((int(m.get("created_at") or 0) for m in msgs), default=0)
                has_substance = any(
                    (txt := str(m.get("content_text") or "").strip())
                    and "[已撤回]" not in txt[:16]
                    and "[动画表情" not in txt
                    and not txt.startswith("[表情:")
                    for m in msgs
                )
                if has_substance and newest_ts > 0 and (now_ms - newest_ts) >= stale_ms:
                    eligible.append(st)
        return eligible

    async def record_thought_trace(
        self,
        *,
        trace_id: str,
        stream_id: str,
        trigger_type: str,
        trigger_msg_id: str = "",
        trigger_reason: str = "",
        compressor_out: str = "",
        recalled_refs: list[str] | None = None,
        used_refs: list[str] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        planner_out: str = "",
        expressor_out: str = "",
        decision: str,
    ) -> None:
        now = int(time.time() * 1000)
        await self.db.execute(
            """
            INSERT OR REPLACE INTO thought_traces (
                trace_id, stream_id, trigger_type, trigger_msg_id, trigger_reason, compressor_out,
                recalled_refs, used_refs, tool_calls_json, planner_out, expressor_out, decision, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trace_id,
                stream_id,
                trigger_type,
                str(trigger_msg_id or ""),
                str(trigger_reason or "")[:120],
                compressor_out,
                json.dumps(recalled_refs or [], ensure_ascii=False),
                json.dumps(used_refs or [], ensure_ascii=False),
                json.dumps(tool_calls or [], ensure_ascii=False),
                planner_out,
                expressor_out,
                decision,
                now,
            ),
        )

    async def list_traces(self, stream_id: str, limit: int = 25) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM thought_traces WHERE stream_id = ? ORDER BY created_at DESC LIMIT ?",
            (stream_id, limit),
        )
        rows.reverse()
        return rows

    async def recent_traces(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM thought_traces ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        rows.reverse()
        return rows
