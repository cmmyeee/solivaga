"""统一通道管理器 (`ChannelManager`) 与 SQLite 持久化外发审阅箱 (`OutboxReviewQueue`)。"""

from __future__ import annotations

import inspect
import json
import time
import uuid
from typing import Any, Awaitable, Callable

from app.db.sqlite import Database
from app.schemas import DeliveryReceipt
from .base import ChannelAdapter, ChannelCapabilities, ChannelModeProfile, OutboxDraft


class OutboxReviewQueue:
    """持久化外发审阅队列：公开广场草稿先落 SQLite，经主人 WebUI 审核后一键发出。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def enqueue(
        self,
        *,
        platform: str,
        stream_id: str,
        chat_type: str,
        draft_text: str,
        target_meta: dict[str, Any] | None = None,
        trace_id: str = "",
    ) -> OutboxDraft:
        now = int(time.time() * 1000)
        draft = OutboxDraft(
            draft_id=f"dr_{uuid.uuid4().hex[:12]}",
            platform=str(platform or "").strip(),
            stream_id=str(stream_id or "").strip(),
            chat_type=str(chat_type or "public_thread").strip(),
            target_meta=dict(target_meta or {}),
            draft_text=str(draft_text or "").strip(),
            edited_text="",
            status="pending",
            error="",
            external_msg_id="",
            trace_id=str(trace_id or ""),
            created_at=now,
            updated_at=now,
            sent_at=0,
        )
        await self.db.execute(
            """INSERT INTO channel_outbox(
                   draft_id, platform, stream_id, chat_type, target_meta_json,
                   draft_text, edited_text, status, error, external_msg_id,
                   trace_id, created_at, updated_at, sent_at
               ) VALUES(?, ?, ?, ?, ?, ?, '', 'pending', '', '', ?, ?, ?, 0)""",
            (
                draft.draft_id,
                draft.platform,
                draft.stream_id,
                draft.chat_type,
                json.dumps(draft.target_meta, ensure_ascii=False),
                draft.draft_text,
                draft.trace_id,
                draft.created_at,
                draft.updated_at,
            ),
        )
        return draft

    @staticmethod
    def _row_to_draft(row: dict[str, Any]) -> OutboxDraft:
        try:
            meta = json.loads(str(row.get("target_meta_json") or "{}"))
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        return OutboxDraft(
            draft_id=str(row.get("draft_id") or ""),
            platform=str(row.get("platform") or ""),
            stream_id=str(row.get("stream_id") or ""),
            chat_type=str(row.get("chat_type") or "public_thread"),
            target_meta=meta,
            draft_text=str(row.get("draft_text") or ""),
            edited_text=str(row.get("edited_text") or ""),
            status=str(row.get("status") or "pending"),
            error=str(row.get("error") or ""),
            external_msg_id=str(row.get("external_msg_id") or ""),
            trace_id=str(row.get("trace_id") or ""),
            created_at=int(row.get("created_at") or 0),
            updated_at=int(row.get("updated_at") or 0),
            sent_at=int(row.get("sent_at") or 0),
        )

    async def get(self, draft_id: str) -> OutboxDraft | None:
        row = await self.db.fetchone(
            "SELECT * FROM channel_outbox WHERE draft_id = ?",
            (str(draft_id or "").strip(),),
        )
        return self._row_to_draft(row) if row else None

    async def list_items(
        self,
        *,
        status: str = "",
        platform: str = "",
        limit: int = 50,
    ) -> list[OutboxDraft]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(platform)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(200, int(limit or 50))))
        rows = await self.db.fetchall(
            f"SELECT * FROM channel_outbox {where} ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [self._row_to_draft(r) for r in (rows or [])]

    async def count_pending(self, platform: str = "") -> int:
        if platform:
            row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM channel_outbox WHERE status = 'pending' AND platform = ?",
                (platform,),
            )
        else:
            row = await self.db.fetchone(
                "SELECT COUNT(*) AS c FROM channel_outbox WHERE status = 'pending'"
            )
        return int((row or {}).get("c") or 0)

    async def mark_sent(
        self,
        draft_id: str,
        *,
        edited_text: str = "",
        external_msg_id: str = "",
    ) -> OutboxDraft | None:
        now = int(time.time() * 1000)
        await self.db.execute(
            """UPDATE channel_outbox
               SET status = 'sent', edited_text = ?, external_msg_id = ?, error = '',
                   updated_at = ?, sent_at = ?
               WHERE draft_id = ? AND status IN ('pending', 'failed')""",
            (str(edited_text or ""), str(external_msg_id or ""), now, now, draft_id),
        )
        return await self.get(draft_id)

    async def mark_failed(self, draft_id: str, error: str, *, edited_text: str = "") -> OutboxDraft | None:
        did = str(draft_id or "").strip()
        now = int(time.time() * 1000)
        await self.db.execute(
            """UPDATE channel_outbox
               SET status = 'failed', edited_text = ?, error = ?, updated_at = ?
               WHERE draft_id = ? AND status IN ('pending', 'failed')""",
            (str(edited_text or ""), str(error or "")[:300], now, did),
        )
        return await self.get(did)

    async def discard(self, draft_id: str) -> OutboxDraft | None:
        did = str(draft_id or "").strip()
        now = int(time.time() * 1000)
        await self.db.execute(
            "UPDATE channel_outbox SET status = 'discarded', updated_at = ? "
            "WHERE draft_id = ? AND status IN ('pending', 'failed')",
            (now, did),
        )
        return await self.get(did)


class ChannelManager:
    """集中管理所有注册通道的生命周期、能力查询、出站路由与草稿审阅箱。"""

    def __init__(
        self,
        db: Database | None = None,
        *,
        on_log: Callable[[str, str, str], None] | None = None,
        broadcast: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
        guard: Any = None,
        on_draft_sent: Callable[[OutboxDraft, str, DeliveryReceipt], Awaitable[Any] | Any] | None = None,
    ) -> None:
        self._adapters: dict[str, ChannelAdapter] = {}
        self.outbox: OutboxReviewQueue | None = OutboxReviewQueue(db) if db is not None else None
        self.on_log = on_log
        self.broadcast = broadcast
        # 审阅箱放行同样必须过 DeliveryGuard（manual_review 语义）并回写自身消息
        self.guard = guard
        self.on_draft_sent = on_draft_sent
        # 原子在途集合：单进程事件循环内同步占坑，零 await 竞态且 100% 兼容既有 channel_outbox CHECK 约束
        self._in_flight_drafts: set[str] = set()

    def _log(self, level: str, msg: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(level, "channels", msg)
            except Exception:
                pass

    _BUILTIN_PLATFORMS = frozenset({"web", "qq", "bilibili"})

    def register(self, adapter: ChannelAdapter) -> None:
        pid = str(adapter.platform_id or "").strip().lower()
        if not pid:
            raise ValueError("ChannelAdapter.platform_id must not be empty")
        self._adapters[pid] = adapter

    def unregister(self, platform_id: str) -> ChannelAdapter | None:
        pid = str(platform_id or "").strip().lower()
        if not pid or pid in self._BUILTIN_PLATFORMS:
            return None
        return self._adapters.pop(pid, None)

    def get(self, platform_id: str) -> ChannelAdapter | None:
        return self._adapters.get(str(platform_id or "").strip().lower())

    def list_adapters(self) -> list[ChannelAdapter]:
        return list(self._adapters.values())

    def capabilities_for(self, platform_id: str) -> ChannelCapabilities:
        adapter = self.get(platform_id)
        return adapter.capabilities if adapter is not None else ChannelCapabilities()

    def label_for(self, platform_id: str) -> str:
        """Short human label for prompts; external adapters only need to declare short_name."""
        adapter = self.get(platform_id)
        if adapter is None:
            return str(platform_id or "").strip()
        return str(
            getattr(adapter, "short_name", "")
            or getattr(adapter, "display_name", "")
            or adapter.platform_id
            or platform_id
        ).strip()

    def mode_profile_for(self, platform_id: str, *, chat_type: str = "", stream_id: str = "") -> ChannelModeProfile:
        adapter = self.get(platform_id)
        if adapter is None:
            return ChannelModeProfile()
        return adapter.mode_profile(chat_type=chat_type, stream_id=stream_id)

    def send_handlers_map(self) -> dict[str, Any]:
        """兼容 HeartFlowEngine.send_handlers[platform] 字典签名。"""
        return {pid: adapter.send_message for pid, adapter in self._adapters.items()}

    def meme_handlers_map(self) -> dict[str, Any]:
        """兼容 HeartFlowEngine.meme_handlers[platform] 字典签名。"""
        return {
            pid: adapter.send_meme
            for pid, adapter in self._adapters.items()
            if adapter.capabilities.supports_meme
        }

    async def start_all(self) -> None:
        for pid, adapter in self._adapters.items():
            try:
                await adapter.start()
            except Exception as exc:
                self._log("error", f"通道 {pid} 启动失败（已隔离，不影响其他通道）: {exc}")

    async def stop_all(self) -> None:
        for pid, adapter in self._adapters.items():
            try:
                await adapter.stop()
            except Exception as exc:
                self._log("warning", f"通道 {pid} 停止时出现异常: {exc}")

    async def start_channel(self, platform_id: str) -> dict[str, Any]:
        adapter = self.get(platform_id)
        if adapter is None:
            return {"ok": False, "error": f"未知通道: {platform_id}"}
        await adapter.start()
        return {"ok": True, "channel": self.snapshot_one(platform_id)}

    async def stop_channel(self, platform_id: str) -> dict[str, Any]:
        adapter = self.get(platform_id)
        if adapter is None:
            return {"ok": False, "error": f"未知通道: {platform_id}"}
        await adapter.stop()
        return {"ok": True, "channel": self.snapshot_one(platform_id)}

    def snapshot_one(self, platform_id: str) -> dict[str, Any]:
        adapter = self.get(platform_id)
        if adapter is None:
            return {}
        cap = adapter.capabilities
        h = adapter.health()
        return {
            "platform_id": adapter.platform_id,
            "display_name": adapter.display_name,
            "description": adapter.description,
            "health": h,
            "capabilities": {
                "supports_dm": cap.supports_dm,
                "supports_group": cap.supports_group,
                "supports_public_thread": cap.supports_public_thread,
                "supports_proactive": cap.supports_proactive,
                "supports_multi_bubble": cap.supports_multi_bubble,
                "supports_quote_reply": cap.supports_quote_reply,
                "supports_image_in": cap.supports_image_in,
                "supports_image_out": cap.supports_image_out,
                "supports_voice_in": cap.supports_voice_in,
                "supports_meme": cap.supports_meme,
                "supports_typing": cap.supports_typing,
                "supports_qr_login": cap.supports_qr_login,
                "default_hot_session": cap.default_hot_session,
                "max_reply_chars": cap.max_reply_chars,
            },
            "config_schema": adapter.config_schema(),
        }

    async def snapshot_all(self) -> dict[str, Any]:
        pending_outbox = await self.outbox.count_pending() if self.outbox is not None else 0
        items = [self.snapshot_one(pid) for pid in self._adapters]
        return {
            "channels": items,
            "pending_outbox": pending_outbox,
        }

    async def enqueue_review_draft(
        self,
        *,
        platform: str,
        stream_id: str,
        chat_type: str,
        draft_text: str,
        target_meta: dict[str, Any] | None = None,
        trace_id: str = "",
    ) -> OutboxDraft | None:
        if self.outbox is None:
            return None
        draft = await self.outbox.enqueue(
            platform=platform,
            stream_id=stream_id,
            chat_type=chat_type,
            draft_text=draft_text,
            target_meta=target_meta,
            trace_id=trace_id,
        )
        self._log("info", f"[{platform}] 回复已进入待发审阅箱 ({draft.draft_id}): {draft.draft_text[:60]}")
        if self.broadcast is not None:
            try:
                await self.broadcast("outbox_update", {"action": "created", "draft": draft.to_dict()})
            except Exception:
                pass
        return draft

    async def approve_draft(self, draft_id: str, *, edited_text: str | None = None) -> dict[str, Any]:
        if self.outbox is None:
            return {"ok": False, "error": "审阅箱未初始化"}
        did = str(draft_id or "").strip()
        if not did:
            return {"ok": False, "error": "草稿不存在"}
        # 同步占坑（在任何 await 之前）：彻底杜绝并发 approve_draft 重复外发
        if did in self._in_flight_drafts:
            return {"ok": False, "error": "该草稿正在发送中，请勿重复提交"}
        self._in_flight_drafts.add(did)
        try:
            draft = await self.outbox.get(did)
            if draft is None:
                return {"ok": False, "error": "草稿不存在"}
            if draft.status == "sent":
                return {"ok": True, "already_sent": True, "draft": draft.to_dict()}
            if draft.status == "discarded":
                return {"ok": False, "error": "该草稿已丢弃，不可再次发送"}
            adapter = self.get(draft.platform)
            if adapter is None:
                return {"ok": False, "error": f"通道 {draft.platform} 未注册"}
            final_text = (edited_text if edited_text is not None else draft.effective_text()).strip()
            if not final_text:
                return {"ok": False, "error": "回复正文不能为空"}
            meta = dict(draft.target_meta or {})
            meta["approved_from_outbox"] = True
            meta["draft_id"] = str(draft.draft_id or did)
            reply_to = str(meta.get("reply_to_msg_id") or "")
            mention_uid = str(meta.get("mention_uid") or "").strip()
            if self.guard is not None:
                gate = self.guard.can_send(
                    draft.stream_id,
                    platform=draft.platform,
                    chat_type=draft.chat_type,
                    is_direct_trigger=True,
                    manual_review=True,
                )
                if not gate.allowed:
                    # 被守卫拒绝 = 根本没发出去：绝不改草稿状态，交主人稍后重试
                    return {"ok": False, "error": gate.reason, "blocked_by_guard": True}
            try:
                receipt = await adapter.send_message(
                    draft.stream_id,
                    final_text,
                    reply_to_msg_id=reply_to,
                    mention_uid=mention_uid,
                    meta=meta,
                )
            except Exception as exc:
                receipt = DeliveryReceipt(ok=False, error=f"send_exception:{type(exc).__name__}:{str(exc)[:120]}")
            if receipt.ok:
                if self.guard is not None:
                    try:
                        self.guard.record_sent(draft.stream_id, draft.platform)
                    except Exception as exc:
                        self._log("warning", f"审阅放行后 guard.record_sent 失败（不影响已发出）: {type(exc).__name__}")
                if self.on_draft_sent is not None:
                    try:
                        cb_res = self.on_draft_sent(draft, final_text, receipt)
                        if inspect.isawaitable(cb_res):
                            await cb_res
                    except Exception as exc:
                        # 已真实发出，回调异常绝不能把结果改写成失败
                        self._log("warning", f"审阅放行后 on_draft_sent 回调失败（不影响已发出）: {type(exc).__name__}: {exc}")
                updated = await self.outbox.mark_sent(
                    draft.draft_id,
                    edited_text=final_text if final_text != draft.draft_text else "",
                    external_msg_id=str(receipt.message_id or ""),
                )
                if self.broadcast is not None and updated is not None:
                    try:
                        await self.broadcast("outbox_update", {"action": "sent", "draft": updated.to_dict()})
                    except Exception:
                        pass
                return {"ok": True, "receipt": receipt.model_dump(), "draft": updated.to_dict() if updated else None}
            updated = await self.outbox.mark_failed(
                draft.draft_id,
                receipt.error or "发送失败",
                edited_text=final_text if final_text != draft.draft_text else "",
            )
            if self.broadcast is not None and updated is not None:
                try:
                    await self.broadcast("outbox_update", {"action": "failed", "draft": updated.to_dict()})
                except Exception:
                    pass
            return {
                "ok": False,
                "error": receipt.error or "发送失败",
                "receipt": receipt.model_dump(),
                "draft": updated.to_dict() if updated else None,
            }
        finally:
            self._in_flight_drafts.discard(did)

    async def discard_draft(self, draft_id: str) -> dict[str, Any]:
        if self.outbox is None:
            return {"ok": False, "error": "审阅箱未初始化"}
        did = str(draft_id or "").strip()
        # 与 approve_draft 共用在途集合：外发已开始时不能再把草稿改成“已丢弃”，
        # 否则外部确实发出的内容会被 UI/重试逻辑误判为没发。此判定必须在任何 await 之前。
        if did in self._in_flight_drafts:
            return {"ok": False, "error": "该草稿正在发送中，发送完成前不能丢弃"}
        self._in_flight_drafts.add(did)
        try:
            return await self._discard_draft_locked(did)
        finally:
            self._in_flight_drafts.discard(did)

    async def _discard_draft_locked(self, did: str) -> dict[str, Any]:
        if self.outbox is None:
            return {"ok": False, "error": "审阅箱未初始化"}
        draft = await self.outbox.get(did)
        if draft is None:
            return {"ok": False, "error": "草稿不存在"}
        if draft.status not in ("pending", "failed"):
            return {"ok": False, "error": f"当前状态（{draft.status}）不可丢弃"}
        updated = await self.outbox.discard(did)
        if self.broadcast is not None and updated is not None:
            try:
                await self.broadcast("outbox_update", {"action": "discarded", "draft": updated.to_dict()})
            except Exception:
                pass
        return {"ok": True, "draft": updated.to_dict() if updated else None}
