from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx
import websockets
from fastapi import WebSocket

from app.adapters.qq_onebot.cache import OneBotLazyCache
from app.adapters.qq_onebot.media import OneBotMediaParser, _format_human_size
from app.adapters.qq_onebot.image_summary import ImageSummaryBatcher
from app.adapters.qq_onebot.qq_faces import format_qq_face, resolve_qq_face_id, text_to_onebot_segments
from app.adapters.qq_onebot import media_outbound as _media_outbound
from app.config import ConfigManager, mask_account
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker
from app.plugins.meme_vault import MemeVault
from app.schemas import DeliveryReceipt, UnifiedMessageEvent

_RISK_NOTICE_RE = re.compile(r"风控|安全|冻结|账号异常|环境异常|禁言|kicked|security\s*risk|account\s*risk|banned", re.IGNORECASE)
_RISK_SEND_ACTIONS = frozenset({"send_msg", "send_group_msg", "send_private_msg"})
_CLEAN_LABEL_RE = re.compile(r"[\x00-\x1f\x7f\[\]]")
# _fetch_image_bytes error codes -> human readable reason (kept visible in chat context)
_IMAGE_ERR_LABELS = {
    "untrusted_host": "图片域名不在媒体白名单",
    "download_error": "图片下载失败",
    "unavailable": "OneBot 没有给出可读取的图片文件",
}


def _clean_label(val: Any, max_len: int = 40) -> str:
    if not isinstance(val, str):
        return ""
    return re.sub(r"\s+", " ", _CLEAN_LABEL_RE.sub(" ", val)).strip()[:max_len]


_MEDIA_MAX_BYTES = _media_outbound._MEDIA_MAX_BYTES
_MEDIA_EXTENSIONS = _media_outbound._MEDIA_EXTENSIONS
_MEDIA_ENGINE_KINDS = _media_outbound._MEDIA_ENGINE_KINDS
_EXECUTABLE_FILE_MAGIC = _media_outbound._EXECUTABLE_FILE_MAGIC
_media_name_and_ext = _media_outbound._media_name_and_ext
_safe_media_display_name = _media_outbound._safe_media_display_name
_inspect_image_ext = _media_outbound._inspect_image_ext
_sniff_media_ext = _media_outbound._sniff_media_ext
_validate_media_payload = _media_outbound._validate_media_payload


_VOICE_PLACEHOLDER_RE = re.compile(r"\[语音([·\s]?)([^\]|]*)\]")


def _has_record_segment(raw_msg: Any, raw_str: str) -> bool:
    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if isinstance(seg, dict) and str(seg.get("type") or "").lower() == "record":
                return True
    if isinstance(raw_msg, str) and "[CQ:record" in raw_msg:
        return True
    if raw_str and "[CQ:record" in raw_str:
        return True
    return False


def _inject_voice_transcript(content_text: str, transcript: str) -> str:
    """Upgrade the first [语音...] placeholder with an inline transcript; keep its separator/seconds."""
    txt = str(content_text or "")
    body = str(transcript or "").strip()
    if not txt or not body:
        return txt
    m = _VOICE_PLACEHOLDER_RE.search(txt)
    if not m:
        return txt
    sep = m.group(1) or ""
    inner = (m.group(2) or "").strip()
    tag = f"[语音{sep}{inner}|转写: {body}]"
    return txt[: m.start()] + tag + txt[m.end():]


def _mood_to_online_status(mood_label: str, quiet_sleeping: bool) -> tuple[str, str]:
    m = str(mood_label or "")
    sleep_face = resolve_qq_face_id("睡") or "8"
    happy_face = resolve_qq_face_id("呲牙") or "13"
    chill_face = resolve_qq_face_id("摸鱼") or "285"
    if quiet_sleeping or any(k in m for k in ("困", "睡", "累", "倦")):
        return "睡大觉", sleep_face
    if any(k in m for k in ("开心", "高兴", "快乐", "愉快", "兴奋", "笑")):
        return "开心", happy_face
    if any(k in m for k in ("安静", "平静", "发呆", "放空", "低落", "难过", "烦")):
        return "安静发呆", chill_face
    return "摸鱼中", chill_face


class QQOneBotAdapter:
    """OneBot v11 forward/reverse WebSocket client with persistent cache and delivery pacing."""

    _UNAVAILABLE_IMG_RETRY_DELAYS: tuple[float, ...] = (1.5, 3.0)

    @staticmethod
    def _has_napuketto_unavailable_image(raw_msg: Any) -> bool:
        """Detect Napuketto's fallback literal `[图片不可用]` text segment emitted when QQNT media hasn't landed yet."""
        if isinstance(raw_msg, list):
            for seg in raw_msg:
                if not isinstance(seg, dict) or seg.get("type") != "text":
                    continue
                txt = str((seg.get("data") or {}).get("text") or "")
                if "[图片不可用]" in txt:
                    return True
            return False
        if isinstance(raw_msg, str):
            return "[图片不可用]" in raw_msg or "&#91;图片不可用&#93;" in raw_msg
        return False

    async def _retry_unavailable_image_msg(
        self,
        raw_mid: str,
        raw_msg: Any,
        raw_str: str,
        *,
        max_attempts: int | None = None,
    ) -> tuple[Any, str]:
        """Re-fetch a message via OneBot `get_msg` after a brief delay if Napuketto emitted `[图片不可用]`.

        Napuketto's `get_msg` re-runs `picToCanonical` with a fresh `statSync` against QQNT's local
        media cache, recovering images whose asynchronous download finished after the initial event.
        """
        if not self._has_napuketto_unavailable_image(raw_msg):
            return raw_msg, raw_str
        if not self.online or not str(raw_mid or "").strip().isdigit():
            return raw_msg, raw_str
        delays = self._UNAVAILABLE_IMG_RETRY_DELAYS
        if max_attempts is not None:
            delays = delays[:max(0, int(max_attempts))]
        for delay in delays:
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                refetched = await self.request("get_msg", {"message_id": int(raw_mid)}, timeout_sec=3.5)
            except Exception:
                continue
            if not isinstance(refetched, dict) or not refetched:
                continue
            new_msg = refetched.get("message")
            new_raw = str(refetched.get("raw_message") or raw_str)
            if new_msg is not None and not self._has_napuketto_unavailable_image(new_msg):
                return new_msg, new_raw
        return raw_msg, raw_str

    def __init__(
        self,
        config: ConfigManager,
        firewall: ContentFirewall,
        risk_breaker: RiskBreaker,
        *,
        on_event: Callable[[UnifiedMessageEvent], Awaitable[None]],
        on_status: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_log: Callable[[str, str, str], None] | None = None,
        vision_describe: Callable[[bytes, str, str], Awaitable[str]] | None = None,
        vision_describe_batch: Callable[[list[dict[str, Any]]], Awaitable[dict[str, str]]] | None = None,
        meme_vault: MemeVault | None = None,
        image_cache: Any = None,
    ) -> None:
        self.config = config
        self.firewall = firewall
        self.risk_breaker = risk_breaker
        self.on_event = on_event
        self.on_status = on_status
        self.on_log = on_log
        self.vision_describe = vision_describe
        self.vision_describe_batch = vision_describe_batch
        self.meme_vault = meme_vault
        self.image_cache = image_cache
        self._summary_batcher = (
            ImageSummaryBatcher(
                summarize_one=self._summarize_image_one,
                summarize_batch=self._summarize_image_batch if vision_describe_batch is not None else None,
                on_summary=self._store_image_summary,
                summary_lookup=(image_cache.summary_for if image_cache is not None and hasattr(image_cache, "summary_for") else None),
            )
            if image_cache is not None and (vision_describe is not None or vision_describe_batch is not None)
            else None
        )

        self.cache = OneBotLazyCache(
            ttl_sec=1800,
            cache_file=config.data_dir / "qq_contacts_cache.json",
            friends_ttl_sec=43200,
        )
        self.online = False
        self.status = "disabled"
        self.last_error = ""
        self.self_nickname = ""
        self._ws: Any = None
        self._ws_is_fastapi = False
        self._task: asyncio.Task[None] | None = None
        self._friend_sync_task: asyncio.Task[None] | None = None
        self._stopped = False
        self._reconnect_attempt = 0
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._pending_actions: dict[str, str] = {}
        self._inflight: set[str] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._bg_enrich_sem = asyncio.Semaphore(1)
        self._enrich_inflight: set[str] = set()
        self._send_lock = asyncio.Lock()
        self._last_send_ts = 0.0
        self._last_steal_ts = 0.0
        # Napuketto's MessageUnique resets cursor=1 on every restart; isolate ephemeral IDs per boot
        # (`ob_n<6hex>_<id>`) so raw_messages INSERT OR IGNORE never silently drops messages after restart.
        self._ob_session_tag: str = f"n{uuid.uuid4().hex[:6]}"
        self._ob_boot_key: str = ""
        self._use_ephemeral_ids: bool = False
        self._backend_app_name: str = ""
        # Layer 0 automation debounce / cooldown state
        self._typing_last: dict[str, float] = {}
        self._typing_fail: dict[str, int] = {}
        self._typing_unsupported: set[str] = set()
        self._last_online_wording: str = ""
        self._last_online_status_ts: float = 0.0
        self._online_status_fail: int = 0
        self._online_status_unsupported: bool = False

    async def _summarize_image_one(self, job: dict[str, Any]) -> str:
        if self.vision_describe is None:
            return ""
        return str(
            await self.vision_describe(
                job["raw"], str(job.get("mime") or "image/jpeg"), str(job.get("qq_summary") or ""),
            )
            or ""
        )

    async def _summarize_image_batch(self, jobs: list[dict[str, Any]]) -> dict[str, str]:
        if self.vision_describe_batch is None:
            return {}
        return await self.vision_describe_batch(jobs)

    def _store_image_summary(self, job: dict[str, Any], text: str) -> None:
        if self.image_cache is not None and hasattr(self.image_cache, "update_summary"):
            self.image_cache.update_summary(str(job.get("image_id") or ""), str(text or ""))

    def request_image_summary(self, image_id: str, stream_id: str = "") -> bool:
        """Queue an on-demand first-pass summary (called by prompt_context for older images)."""
        if self._summary_batcher is None or self.image_cache is None:
            return False
        iid = str(image_id or "").strip()
        if not iid:
            return False
        try:
            if hasattr(self.image_cache, "summary_for") and str(self.image_cache.summary_for(iid) or "").strip():
                return False
            got = self.image_cache.get(iid) if hasattr(self.image_cache, "get") else None
        except Exception:
            return False
        if not got:
            return False
        rec, raw = got
        return self._summary_batcher.enqueue(
            iid,
            raw,
            str(getattr(rec, "mime", "image/jpeg") or "image/jpeg"),
            stream_id=str(stream_id or getattr(rec, "stream_id", "") or ""),
        )

    def summary_stats(self) -> dict[str, Any]:
        if self._summary_batcher is None:
            return {"enabled": False}
        return {"enabled": True, **self._summary_batcher.stats()}

    def _should_namespace_msg_id(self) -> bool:
        if self._use_ephemeral_ids:
            return True
        return str(getattr(self.config.app.onebot, "engine_mode", "") or "").strip().lower() == "napuketto"

    def _probe_napuketto_boot_key(self) -> str:
        """Read current Napuketto runtime (pid, startedAt) if local, to preserve tag across brief WS reconnects."""
        try:
            npk_cfg = getattr(getattr(self.config.app, "plugins", None), "napuketto", None)
            data_dir = str(getattr(npk_cfg, "data_dir", "") or "").strip() if npk_cfg is not None else ""
            if data_dir:
                droot = Path(data_dir)
                droot = droot if droot.is_absolute() else self.config.resolve_path(droot)
            else:
                droot = Path(getattr(self.config, "napuketto_dir", self.config.root_dir / "napuketto")) / "data"
            uin = str((getattr(npk_cfg, "qq_uin", "") if npk_cfg else "") or self.config.app.onebot.account_id or "").strip()
            sup_key = ""
            sup = droot / "supervisor.json"
            if sup.is_file():
                j = json.loads(sup.read_text(encoding="utf-8-sig"))
                if isinstance(j, dict) and j.get("pid"):
                    sup_key = f"sup:{j.get('pid')}:{j.get('startedAt') or ''}"
            acct_key = ""
            if uin and (droot / uin / "runtime.json").is_file():
                j = json.loads((droot / uin / "runtime.json").read_text(encoding="utf-8-sig"))
                if isinstance(j, dict) and j.get("pid"):
                    acct_key = f"acct:{j.get('pid')}:{j.get('startedAt') or ''}"
            if acct_key and sup_key:
                return f"{sup_key}|{acct_key}"
            return acct_key or sup_key
        except Exception:
            pass
        return ""

    def format_onebot_msg_id(self, raw_id: str) -> str:
        """Normalize a OneBot wire message_id into a DB-safe `ob_...` ID (session-scoped for Napuketto)."""
        s = str(raw_id or "").strip()
        if not s:
            return ""
        bare = s[3:] if s.startswith("ob_") else s
        if re.fullmatch(r"n[0-9a-f]{6}_-?\d+", bare):
            return f"ob_{bare}"
        if self._should_namespace_msg_id() and re.fullmatch(r"-?\d+", bare):
            return f"ob_{self._ob_session_tag}_{bare}"
        return f"ob_{bare}"

    def extract_onebot_wire_id(self, msg_id: str) -> str | None:
        """Extract numeric OneBot wire message_id if valid for the active backend session; else None."""
        s = str(msg_id or "").strip()
        if not s:
            return None
        bare = s[3:] if s.startswith("ob_") else s
        if bare.startswith(("poke_", "self_", "manual_", "recall_", "notice_")):
            return None
        m = re.fullmatch(r"(n[0-9a-f]{6})_(-?\d+)", bare)
        if m:
            # Session-namespaced Napuketto ID: ONLY valid within the exact same boot session.
            return m.group(2) if m.group(1) == self._ob_session_tag else None
        if re.fullmatch(r"-?\d+", bare):
            if self._should_namespace_msg_id() and 0 <= int(bare) < 10_000_000:
                # Un-namespaced small monotonic ID from before restart/upgrade -> do not send stale wire ID.
                return None
            return bare
        return None

    def friend_name(self, user_id: str) -> str:
        return self.cache.friend_name(user_id)

    async def notify_private_typing(self, user_id: str) -> None:
        """Layer 0-B: best-effort private "typing" indicator with 10s per-chat debounce."""
        if not self.online:
            return
        if not bool(getattr(self.config.app.onebot, "private_input_status", True)):
            return
        uid = str(user_id or "").strip()
        if not uid.isdigit() or uid in self._typing_unsupported:
            return
        now = time.time()
        if now - float(self._typing_last.get(uid, 0.0) or 0.0) < 10.0:
            return
        self._typing_last[uid] = now
        try:
            await asyncio.wait_for(
                self.request("set_input_status", {"user_id": int(uid), "event_type": 1}),
                timeout=2.0,
            )
            self._typing_fail.pop(uid, None)
        except Exception as exc:
            err_s = str(exc)
            transient = (
                isinstance(exc, asyncio.TimeoutError)
                or not self.online
                or any(tok in err_s for tok in ("未连接", "断开", "队列已满", "尚未连接"))
            )
            if not transient:
                self._typing_fail[uid] = self._typing_fail.get(uid, 0) + 1
                if self._typing_fail[uid] >= 2:
                    self._typing_unsupported.add(uid)
            self._log("debug", f"私聊输入状态同步失败（忽略）：{type(exc).__name__}")

    async def send_private_typing(self, user_id: str) -> None:
        """Alias kept for callers that prefer the action-style name."""
        await self.notify_private_typing(user_id)

    async def sync_mood_online_status(self, mood_label: str, *, quiet_sleeping: bool = False) -> bool:
        """Layer 0-C: low-frequency custom online status synced with mood/schedule."""
        if not self.online:
            return False
        if not bool(getattr(self.config.app.onebot, "sync_online_status", True)):
            return False
        if self._online_status_unsupported:
            return False
        wording, face_id = _mood_to_online_status(mood_label, quiet_sleeping)
        if not wording:
            return False
        if wording == self._last_online_wording:
            return False
        now = time.time()
        if self._last_online_status_ts > 0 and now - self._last_online_status_ts < 900.0:
            return False
        try:
            await self.request(
                "set_diy_online_status",
                {"wording": wording, "face_id": str(face_id), "face_type": "1"},
            )
            self._last_online_status_ts = now
            self._last_online_wording = wording
            self._online_status_fail = 0
            return True
        except Exception as exc:
            err_s = str(exc)
            transient = (
                isinstance(exc, asyncio.TimeoutError)
                or not self.online
                or any(tok in err_s for tok in ("未连接", "断开", "队列已满", "尚未连接"))
            )
            if not transient:
                self._online_status_fail += 1
                if self._online_status_fail >= 2 or "unsupported" in err_s.lower() or "retcode=1404" in err_s.lower():
                    self._online_status_unsupported = True
                    self._log("debug", f"同步在线状态失败（已停止重试）：{type(exc).__name__}")
                else:
                    self._log("debug", f"同步在线状态失败（稍后可重试）：{type(exc).__name__}")
            return False

    async def react_message(self, stream_id: str, msg_id: str, emoji_name: str) -> bool:
        """Layer 1: attach a QQ face reaction to a message (set_msg_emoji_like)."""
        if not self.online:
            return False
        wire = self.extract_onebot_wire_id(str(msg_id or ""))
        eid = resolve_qq_face_id(str(emoji_name or ""))
        if not wire or not eid:
            return False
        try:
            await self.request(
                "set_msg_emoji_like",
                {"message_id": int(wire), "emoji_id": str(eid), "emoji_type": "1", "set": True},
            )
            return True
        except Exception as exc:
            self._log("debug", f"贴表情回应失败（忽略）：{type(exc).__name__}")
            return False

    def _log(self, level: str, msg: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(level, "onebot", msg)
            except Exception:
                pass

    async def _emit_status(self) -> None:
        if self.on_status is not None:
            try:
                await self.on_status(self.status_dict())
            except Exception:
                pass

    def status_dict(self) -> dict[str, Any]:
        ob = self.config.app.onebot
        srv = self.config.app.server
        return {
            "enabled": bool(ob.enabled),
            "engine_mode": ob.engine_mode,
            "connection_mode": ob.connection_mode,
            "status": self.status,
            "online": bool(self.online),
            "account_id_masked": mask_account(ob.account_id),
            "self_nickname": self.self_nickname,
            "ws_url": ob.ws_url,
            "reverse_ws_endpoint": f"ws://{srv.host}:{srv.port}/ws/onebot",
            "friends_cached": len(self.cache.friends),
            "groups_cached": len(self.cache.groups),
            "last_error": self.last_error,
            "risk_breaker": self.risk_breaker.status_dict(),
            "image_summary": self.summary_stats(),
        }

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopped = False
        self._reconnect_attempt = 0
        ob = self.config.app.onebot
        if not ob.enabled:
            self.online, self.status = False, "disabled"
            await self._emit_status()
            return
        if ob.connection_mode == "reverse":
            if not (ob.access_token or "").strip():
                self.last_error = "反向 WS 模式必须配置 access_token，未配置前已拒绝所有连入"
                self._log("warn", self.last_error)
            self.status = "listening_reverse"
            await self._emit_status()
            return
        self._task = asyncio.create_task(self._connect_loop(), name="qq-onebot-loop")

    async def stop(self) -> None:
        self._stopped = True
        self.online = False
        self.status = "stopped"
        if self._friend_sync_task and not self._friend_sync_task.done():
            self._friend_sync_task.cancel()
        await self._close_ws()
        self._reject_all_pending(RuntimeError("OneBot 连接已停止"))
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        bg_pending = [t for t in list(self._bg_tasks) if not t.done()]
        for t in bg_pending:
            t.cancel()
        if bg_pending:
            await asyncio.gather(*bg_pending, return_exceptions=True)
        if self._summary_batcher is not None:
            await self._summary_batcher.close()
        self._task = None
        await self._emit_status()

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            await ws.close()
        except Exception:
            pass

    def _reject_all_pending(self, exc: Exception) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _connect_loop(self) -> None:
        while not self._stopped:
            ob = self.config.app.onebot
            if not ob.enabled:
                self.online, self.status = False, "disabled"
                await self._emit_status()
                await asyncio.sleep(3.0)
                continue

            if not ob.ws_url:
                self.online, self.status = False, "unconfigured"
                await self._emit_status()
                await asyncio.sleep(5.0)
                continue

            if self.risk_breaker.is_tripped():
                self.online, self.status = False, "risk_paused"
                await self._emit_status()
                await asyncio.sleep(15.0)
                continue

            self.status = "connecting"
            await self._emit_status()
            headers = {"Authorization": f"Bearer {ob.access_token}"} if ob.access_token else {}
            connected_at = 0.0
            try:
                async with websockets.connect(
                    ob.ws_url,
                    additional_headers=headers,
                    max_size=36 * 1024 * 1024,
                    ping_interval=20.0,
                    ping_timeout=20.0,
                    compression=None,
                ) as ws:
                    self._ws = ws
                    self._ws_is_fastapi = False
                    reader = asyncio.create_task(self._read_client_ws(ws))
                    try:
                        await self._on_connected()
                        connected_at = time.time()
                        await reader
                    finally:
                        if not reader.done():
                            reader.cancel()
                            try:
                                await reader
                            except (asyncio.CancelledError, Exception):
                                pass
                    # 走到这说明连接已结束：websockets 对 close 1000/1001（或无 code）的优雅关闭
                    # 是**正常返回**而不是抛异常，以前这里什么都不做 → 无退避、online 不复位地热重连。
                    if connected_at and (time.time() - connected_at) >= 30.0:
                        self._reconnect_attempt = 0
                    self.online = False
                    self._ws = None
                    self.status = "disconnected"
                    self.last_error = "OneBot 连接已被协议端关闭"
                    self._reject_all_pending(RuntimeError(self.last_error))
                    await self._emit_status()
                    delay = min(float(ob.reconnect_max_sec or 60.0), 2.0 * (2 ** min(self._reconnect_attempt, 6)))
                    self._reconnect_attempt += 1
                    self._log("warn", f"OneBot 连接被协议端关闭，{delay:.0f}s 后重连")
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.online = False
                self._ws = None
                err_text = str(exc)[:160]
                if ob.connection_mode == "forward":
                    err_text = (
                        f"{err_text}｜连不上 {ob.ws_url}：请确认 OneBot v11 协议端已启动"
                        "（Napuketto / 外部 OneBot v11 如 NapCat·Lagrange / 锚 Anchor），并核对 Access Token"
                    )
                self.last_error = err_text[:260]
                self._reject_all_pending(RuntimeError(f"OneBot 连接断开: {self.last_error}"))
                if connected_at and (time.time() - connected_at) >= 30.0:
                    self._reconnect_attempt = 0
                self.status = "disconnected"
                await self._emit_status()
                delay = min(float(ob.reconnect_max_sec or 60.0), 2.0 * (2 ** min(self._reconnect_attempt, 6)))
                self._reconnect_attempt += 1
                self._log("warn", f"OneBot 连接断开 ({self.last_error})，{delay:.0f}s 后重试")
                await asyncio.sleep(delay)

    async def _read_client_ws(self, ws: Any) -> None:
        async for raw in ws:
            if self._stopped:
                break
            txt = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else raw
            await self._handle_raw_text(txt)

    async def accept_reverse_ws(self, ws: WebSocket) -> None:
        ob = self.config.app.onebot
        if not ob.enabled or ob.connection_mode != "reverse":
            # 只有显式配成反向 WS 时才接受连入；否则这个端点会被任意本机程序/网页当成入口。
            await ws.close(code=4003)
            return
        token = (ob.access_token or "").strip()
        if not token:
            # 反向 WS 未配 access_token 时绝不放行，防止本机任意进程/网页伪造 QQ 事件。
            self._log("warn", "反向 WS 拒绝连入：reverse 模式必须配置 onebot.access_token")
            await ws.close(code=4003)
            return
        auth = ws.headers.get("authorization", "")
        if auth != f"Bearer {token}":
            await ws.close(code=4003)
            return
        await ws.accept()
        self._ws = ws
        self._ws_is_fastapi = True
        try:
            reader = asyncio.create_task(self._read_reverse_ws(ws))
            try:
                await self._on_connected()
                await reader
            finally:
                if not reader.done():
                    reader.cancel()
                    try:
                        await reader
                    except (asyncio.CancelledError, Exception):
                        pass
        except Exception as exc:
            self.last_error = str(exc)[:180]
        finally:
            # 半开的旧连接要等 RST/超时才收尾；若期间已有新连接接管，绝不能把新连接的
            # online/_pending 一起清掉（否则机器人在新连接上表现为"假离线"）。
            if self._ws is ws:
                self.online = False
                self._ws = None
                self.status = "listening_reverse" if ob.enabled else "disabled"
                self._reject_all_pending(RuntimeError("反向 WS 连接已关闭"))
                await self._emit_status()

    async def _read_reverse_ws(self, ws: WebSocket) -> None:
        while not self._stopped:
            txt = await ws.receive_text()
            await self._handle_raw_text(txt)

    async def _on_connected(self) -> None:
        ob = self.config.app.onebot
        info = await self.request("get_login_info", {}, handshake=True)
        uid = str((info or {}).get("user_id") or "").strip()
        nick = _clean_label((info or {}).get("nickname") or "")
        if ob.account_id and uid and uid != str(ob.account_id).strip():
            self.online = False
            self.status = "account_mismatch"
            self.last_error = f"登录账号与配置 account_id 不一致"
            raise RuntimeError(self.last_error)
        if uid and not ob.account_id:
            ob.account_id = uid
        self.self_nickname = nick
        # Detect Napuketto even in `external` mode via read-only `get_version_info`, and isolate ephemeral IDs per boot.
        app_name = ""
        try:
            vinfo = await self.request("get_version_info", {}, handshake=True, timeout_sec=3.0)
            if isinstance(vinfo, dict):
                app_name = str(vinfo.get("app_name") or "").strip().lower()
        except Exception:
            app_name = ""
        self._backend_app_name = app_name
        is_npk = (str(getattr(ob, "engine_mode", "") or "").strip().lower() == "napuketto") or ("napuketto" in app_name)
        self._use_ephemeral_ids = is_npk
        if is_npk:
            boot_key = self._probe_napuketto_boot_key()
            if not boot_key or boot_key != self._ob_boot_key:
                self._ob_boot_key = boot_key
                self._ob_session_tag = f"n{uuid.uuid4().hex[:6]}"
        self.online = True
        self.status = "online"
        self.last_error = ""
        self._log("info", f"OneBot 已上线 ({self.self_nickname or mask_account(ob.account_id)})")
        await self._emit_status()

        # Anti-risk-control: skip get_friend_list if disk cache is fresh (12h TTL); else delay 22-35s
        if self.cache.has_fresh_friends(ob.account_id):
            self._log("info", f"复用本地好友缓存 ({len(self.cache.friends)} 人)，跳过启动时 get_friend_list 探测")
        else:
            if self._friend_sync_task and not self._friend_sync_task.done():
                self._friend_sync_task.cancel()
            self._friend_sync_task = asyncio.create_task(self._delayed_friend_sync())

    async def _delayed_friend_sync(self) -> None:
        try:
            await asyncio.sleep(random.uniform(22.0, 35.0))
            ob = self.config.app.onebot
            if not self.online or self._stopped or self.risk_breaker.is_tripped():
                return
            if self.cache.has_fresh_friends(ob.account_id):
                return
            friends = await self.request("get_friend_list", {})
            if isinstance(friends, list):
                self.cache.update_friends(friends, self_id=ob.account_id)
        except Exception:
            pass

    async def _send_ws_text(self, payload: str) -> None:
        if self._ws is None:
            raise RuntimeError("OneBot WebSocket 未连接")
        if self._ws_is_fastapi:
            await self._ws.send_text(payload)
        else:
            await self._ws.send(payload)

    async def request(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        handshake: bool = False,
        timeout_sec: float | None = None,
    ) -> Any:
        if self._stopped or self._ws is None or (not self.online and not handshake):
            raise RuntimeError("QQ OneBot 尚未连接在线")
        if len(self._pending) >= 64:
            raise RuntimeError("QQ OneBot 并发请求队列已满")

        echo = uuid.uuid4().hex
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        self._pending_actions[echo] = str(action or "")
        t_sec = timeout_sec if timeout_sec is not None else float(self.config.app.onebot.request_timeout_sec or 15.0)
        try:
            await self._send_ws_text(json.dumps({"action": action, "params": params or {}, "echo": echo}, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=t_sec)
        finally:
            self._pending.pop(echo, None)
            self._pending_actions.pop(echo, None)

    async def _handle_raw_text(self, raw_text: str) -> None:
        max_bytes = max(
            2 * 1024 * 1024,
            min(32 * 1024 * 1024, int(self.config.app.onebot.max_media_bytes or 10 * 1024 * 1024) * 2),
        )
        if len(raw_text.encode("utf-8", "ignore")) > max_bytes:
            self._log("warn", f"入站 payload 超过上限（{max_bytes} 字节），已丢弃")
            return
        try:
            data = json.loads(raw_text)
        except Exception:
            return
        if not isinstance(data, dict):
            return

        echo = data.get("echo")
        if isinstance(echo, str) and echo in self._pending:
            fut = self._pending.pop(echo, None)
            act_name = self._pending_actions.pop(echo, "")
            if fut and not fut.done():
                if data.get("status") == "ok" and data.get("retcode") == 0:
                    fut.set_result(data.get("data"))
                else:
                    msg = f"{data.get('message') or ''} {data.get('wording') or ''}".strip()
                    retcode = data.get("retcode")
                    # 仅对发送类动作（或明确冻结/禁言/下线告警）触发全局熔断，避免普通查询频繁/参数异常导致 30 分钟断线
                    if _RISK_NOTICE_RE.search(msg) and (not act_name or act_name in _RISK_SEND_ACTIONS):
                        self.risk_breaker.trigger(f"OneBot 风险告警: {msg[:100]}", duration_sec=int(self.config.app.guard.risk_pause_sec or 1800))
                        t1 = asyncio.create_task(self._close_ws())
                        t2 = asyncio.create_task(self._emit_status())
                        for _t in (t1, t2):
                            self._bg_tasks.add(_t)
                            _t.add_done_callback(self._bg_tasks.discard)
                    fut.set_exception(RuntimeError(f"OneBot 操作失败 (retcode={retcode}): {msg or data.get('status')}"))
            return

        if data.get("post_type") in ("message", "notice"):
            t = asyncio.create_task(self._process_incoming_payload(data))
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)

    async def handle_raw_event_for_test(self, payload: dict[str, Any]) -> None:
        await self._process_incoming_payload(payload)

    async def _process_incoming_payload(self, payload: dict[str, Any]) -> None:
        """入站处理的统一兜底：以前是 fire-and-forget，解析/入库异常只会变成
        "Task exception was never retrieved"，消息静默消失且无日志。"""
        try:
            await self._process_incoming_payload_impl(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log(
                "error",
                f"处理入站消息失败（{payload.get('post_type')}/{payload.get('message_type')}）："
                f"{type(exc).__name__}: {exc}",
            )

    async def _process_incoming_payload_impl(self, payload: dict[str, Any]) -> None:
        post_type = str(payload.get("post_type") or "")
        ob = self.config.app.onebot
        self_id = str(ob.account_id or "").strip()

        if post_type == "notice":
            ntype = str(payload.get("notice_type") or "")
            sub = str(payload.get("sub_type") or "")
            uid = str(payload.get("user_id") or payload.get("sender_id") or "").strip()
            ban_dur = 0
            try:
                ban_dur = int(payload.get("duration") or 0)
            except (TypeError, ValueError):
                ban_dur = 0
            is_lift_or_zero = (sub == "lift_ban") or (
                payload.get("duration") is not None and ban_dur <= 0
            )
            if (ntype == "kicked_offline" and (not self_id or uid == self_id)) or (
                ntype == "group_ban" and bool(self_id) and uid == self_id and not is_lift_or_zero
            ):
                self.risk_breaker.trigger(f"OneBot notice risk: {ntype}", duration_sec=int(self.config.app.guard.risk_pause_sec or 1800))
                if self._ws is not None:
                    t = asyncio.create_task(self._close_ws())
                    self._bg_tasks.add(t)
                    t.add_done_callback(self._bg_tasks.discard)
                await self._emit_status()
                return

            if (ntype == "notify" and sub == "poke") or ntype == "friend_poke":
                target = str(payload.get("target_id") or "").strip()
                if self_id and target and target != self_id:
                    return
                gid = str(payload.get("group_id") or "").strip()
                if gid and gid != "0":
                    if not ob.group_enabled or (ob.allowed_groups and gid not in ob.allowed_groups):
                        return
                    stream_id, chat_type = f"qq:group:{gid}", "group"
                else:
                    gid = ""
                    if not uid or (ob.allowed_private_users and uid not in ob.allowed_private_users and uid not in ob.owner_ids):
                        return
                    stream_id, chat_type = f"qq:private:{uid}", "private"
                poke_sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
                if gid:
                    poke_name = (
                        _clean_label(poke_sender.get("card"))
                        or _clean_label(poke_sender.get("nickname"))
                        or _clean_label(payload.get("sender_name"))
                        or self.cache.member_name(uid, group_id=gid)
                        or self.cache.friend_name(uid)
                    )
                else:
                    poke_name = (
                        _clean_label(poke_sender.get("remark") or poke_sender.get("nickname") or payload.get("sender_name"))
                        or self.cache.friend_name(uid)
                        or self.cache.member_name(uid)
                    )
                if not poke_name and gid and self.online and self._ws is not None and self.cache.can_lookup_member(uid, group_id=gid):
                    self.cache.mark_member_attempt(uid, group_id=gid)
                    try:
                        mi = await self.request(
                            "get_group_member_info",
                            {"group_id": int(gid) if gid.isdigit() else gid, "user_id": int(uid) if uid.isdigit() else uid, "no_cache": False},
                        )
                        if isinstance(mi, dict):
                            poke_name = _clean_label(mi.get("card") or mi.get("nickname"))
                    except Exception:
                        pass
                if poke_name:
                    self.cache.set_member_name(uid, poke_name, group_id=gid)
                act_txt = " ".join(str(x.get("txt") or "") for x in (payload.get("raw_info") or []) if isinstance(x, dict)).strip()
                ev = UnifiedMessageEvent(
                    msg_id=f"poke_{uuid.uuid4().hex[:8]}",
                    stream_id=stream_id,
                    platform="qq",
                    chat_type=chat_type,  # type: ignore[arg-type]
                    chat_name=self.cache.group_name(gid) if gid else self.cache.friend_name(uid),
                    sender_uid=uid,
                    sender_name=poke_name or uid,
                    is_owner=(uid in ob.owner_ids),
                    is_at_bot=True,
                    is_poke=True,
                    content_text=f"[{poke_name or '群友'} 戳了戳你] {act_txt}".strip(),
                    raw_meta=payload,
                    created_at=int(payload.get("time") or time.time()) * 1000,
                )
                await self.on_event(ev)
                return

            if ntype in ("group_recall", "friend_recall"):
                op_id = str(payload.get("operator_id") or uid).strip()
                if self_id and op_id == self_id and uid == self_id:
                    return
                gid = str(payload.get("group_id") or "").strip() if ntype == "group_recall" else ""
                if gid and gid != "0":
                    if not ob.group_enabled or (ob.allowed_groups and gid not in ob.allowed_groups):
                        return
                    stream_id, chat_type = f"qq:group:{gid}", "group"
                else:
                    gid = ""
                    if not uid or (ob.allowed_private_users and uid not in ob.allowed_private_users and uid not in ob.owner_ids):
                        return
                    stream_id, chat_type = f"qq:private:{uid}", "private"
                if gid:
                    sender_name = (
                        _clean_label(payload.get("sender_name"))
                        or self.cache.member_name(uid, group_id=gid)
                        or self.cache.friend_name(uid)
                        or f"QQ{uid[-4:]}"
                    )
                    op_name = (
                        _clean_label(payload.get("operator_name"))
                        or self.cache.member_name(op_id, group_id=gid)
                        or self.cache.friend_name(op_id)
                        or sender_name
                    )
                else:
                    sender_name = (
                        _clean_label(payload.get("sender_name"))
                        or self.cache.friend_name(uid)
                        or self.cache.member_name(uid)
                        or f"QQ{uid[-4:]}"
                    )
                    op_name = (
                        _clean_label(payload.get("operator_name"))
                        or self.cache.friend_name(op_id)
                        or self.cache.member_name(op_id)
                        or sender_name
                    )
                recalled_mid = str(payload.get("message_id") or "").strip()
                norm_mid = self.format_onebot_msg_id(recalled_mid) if recalled_mid else ""
                if gid and op_id and op_id != uid:
                    base_note = f"[{op_name} 撤回了 {sender_name} 的一条消息"
                else:
                    base_note = f"[{sender_name} 撤回了一条消息"
                if norm_mid:
                    base_note += f" (id={norm_mid})"
                base_note += "]"
                safe_meta = {k: v for k, v in payload.items() if k != "recalled_text"}
                safe_meta["recalled_msg_id"] = norm_mid
                # 撤回通知用于擦除原消息（G12）和留存现场记录，但不应被当作新对话唤醒 followup
                safe_meta["passive_notice"] = True
                ev = UnifiedMessageEvent(
                    msg_id=f"recall_{norm_mid or uuid.uuid4().hex[:8]}",
                    stream_id=stream_id,
                    platform="qq",
                    chat_type=chat_type,  # type: ignore[arg-type]
                    chat_name=self.cache.group_name(gid) if gid else self.cache.friend_name(uid),
                    sender_uid=op_id or uid,
                    sender_name=op_name or sender_name,
                    is_owner=((op_id or uid) in ob.owner_ids),
                    is_at_bot=False,
                    content_text=base_note,
                    raw_meta=safe_meta,
                    created_at=int(payload.get("time") or time.time()) * 1000,
                )
                await self.on_event(ev)
                return

            if ntype == "anchor_alert":
                alert_msg = str(payload.get("message") or f"锚协议告警 ({sub or 'alert'})").strip()
                self._log("warn", f"Anchor 协议告警: {alert_msg}")
                return

            # 真人在群聊里能直接看到的群动态：改群名片、贴表情回应、入退群、他人被禁言、群精华、群文件、荣誉/头衔/运气王。
            # 这些事件以 passive_notice=True 静默记入上下文流，绝不触发快通道或复读机，但下次发言时她能像真人一样看到前情。
            gid_n = str(payload.get("group_id") or "").strip()
            if gid_n and gid_n != "0" and ob.group_enabled and (not ob.allowed_groups or gid_n in ob.allowed_groups):
                stream_id = f"qq:group:{gid_n}"
                chat_name = self.cache.group_name(gid_n)
                who_name = (
                    _clean_label(payload.get("sender_name") or payload.get("nickname"))
                    or self.cache.member_name(uid, group_id=gid_n)
                    or self.cache.friend_name(uid)
                    or (f"QQ{uid[-4:]}" if uid else "群友")
                )
                passive_txt = ""
                if ntype == "group_card":
                    new_card = _clean_label(payload.get("card_new") or payload.get("card"), max_len=32)
                    old_card = _clean_label(payload.get("card_old"), max_len=32)
                    if new_card:
                        self.cache.set_member_name(uid, new_card, group_id=gid_n)
                        if old_card and old_card != new_card:
                            passive_txt = f"[群动态: {old_card} 把群名片改成了「{new_card}」]"
                        else:
                            passive_txt = f"[群动态: {who_name} 把群名片改成了「{new_card}」]"
                elif ntype == "group_msg_emoji_like":
                    likes = payload.get("likes") if isinstance(payload.get("likes"), list) else []
                    mid_l = str(payload.get("message_id") or "").strip()
                    emojis = [
                        format_qq_face({"id": str(item.get("emoji_id") or "")})
                        for item in likes[:3]
                        if isinstance(item, dict) and item.get("emoji_id")
                    ]
                    if emojis:
                        mid_hint = f"(id={self.format_onebot_msg_id(mid_l)})" if mid_l else ""
                        passive_txt = f"[群动态: {who_name} 给消息{mid_hint}贴了 {' '.join(emojis)}]"
                elif ntype == "group_increase":
                    passive_txt = f"[群动态: {who_name} 加入了群聊]"
                elif ntype == "group_decrease":
                    act_word = "被移出了群聊" if sub == "kick" else "退出了群聊"
                    passive_txt = f"[群动态: {who_name} {act_word}]"
                elif ntype == "group_ban" and self_id and uid and uid != self_id:
                    dur_s = int(payload.get("duration") or 0)
                    if sub == "lift_ban" or dur_s <= 0:
                        passive_txt = f"[群动态: {who_name} 被解除了禁言]"
                    else:
                        mins = max(1, round(dur_s / 60))
                        passive_txt = f"[群动态: {who_name} 被管理员禁言了 {mins} 分钟]"
                elif ntype in ("essence", "group_essence"):
                    mid_e = str(payload.get("message_id") or "").strip()
                    verb = "移出了群精华" if sub == "delete" else "设为群精华"
                    passive_txt = f"[群动态: 一条消息{f'(id={self.format_onebot_msg_id(mid_e)})' if mid_e else ''}被{verb}]"
                elif ntype == "group_upload":
                    fobj = payload.get("file") if isinstance(payload.get("file"), dict) else {}
                    fname = _clean_label(fobj.get("name"), max_len=40) or "未知文件"
                    fsz = _format_human_size(fobj.get("size"))
                    passive_txt = f"[群动态: {who_name} 上传了群文件「{fname}{f' ({fsz})' if fsz else ''}」]"
                elif ntype == "notify" and sub == "honor":
                    honor_map = {"talkative": "龙王", "performer": "群聊之火", "emotion": "快乐源泉"}
                    htype = honor_map.get(str(payload.get("honor_type") or ""), str(payload.get("honor_type") or "荣誉"))
                    passive_txt = f"[群动态: {who_name} 获得了「{htype}」称号]"
                elif ntype == "notify" and sub == "title":
                    new_t = _clean_label(payload.get("title"), max_len=24)
                    if new_t:
                        passive_txt = f"[群动态: {who_name} 获得了群专属头衔「{new_t}」]"
                elif ntype == "notify" and sub == "lucky_king":
                    target_uid = str(payload.get("target_id") or "").strip()
                    t_name = self.cache.member_name(target_uid, group_id=gid_n) or self.cache.friend_name(target_uid) or (f"QQ{target_uid[-4:]}" if target_uid else "群友")
                    passive_txt = f"[群动态: {t_name} 成了 {who_name} 红包的运气王]"

                if passive_txt:
                    ev = UnifiedMessageEvent(
                        msg_id=f"notice_{ntype}_{uuid.uuid4().hex[:8]}",
                        stream_id=stream_id,
                        platform="qq",
                        chat_type="group",
                        chat_name=chat_name,
                        sender_uid=uid or "0",
                        sender_name=who_name,
                        is_owner=(uid in ob.owner_ids) if uid else False,
                        is_at_bot=False,
                        content_text=passive_txt,
                        raw_meta={**payload, "passive_notice": True},
                        created_at=int(payload.get("time") or time.time()) * 1000,
                    )
                    await self.on_event(ev)
            return

        if post_type != "message":
            return

        msg_id = str(payload.get("message_id") or uuid.uuid4().hex[:10])
        sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        uid = str(payload.get("user_id") or sender.get("user_id") or payload.get("sender_id") or "").strip()
        gid = str(payload.get("group_id") or "").strip()
        msg_type = str(payload.get("message_type") or "")
        if not uid or uid == "0" or (self_id and uid == self_id):
            return

        is_group = msg_type == "group" or bool(gid)
        if is_group:
            if not ob.group_enabled or (ob.allowed_groups and gid not in ob.allowed_groups):
                return
            stream_id, chat_type = f"qq:group:{gid}", "group"
        else:
            if ob.allowed_private_users and uid not in ob.allowed_private_users and uid not in ob.owner_ids:
                return
            stream_id, chat_type = f"qq:private:{uid}", "private"

        dedup_key = f"{stream_id}:{msg_id}"
        if dedup_key in self._inflight:
            return
        if len(self._inflight) >= 64:
            self._log("warn", f"入站消息在飞数量已满（{len(self._inflight)}），丢弃 {dedup_key}")
            return
        self._inflight.add(dedup_key)
        try:
            if is_group:
                sender_name = (
                    _clean_label(sender.get("card"))
                    or _clean_label(sender.get("nickname"))
                    or self.cache.member_name(uid, group_id=gid)
                    or self.cache.friend_name(uid)
                    or f"QQ{uid[-4:]}"
                )
                self.cache.set_member_name(uid, sender_name, group_id=gid)
            else:
                sender_name = (
                    self.cache.friend_name(uid)
                    or _clean_label(sender.get("remark") or sender.get("nickname"))
                    or f"QQ{uid[-4:]}"
                )

            def resolve_member_name(q: str) -> str:
                if is_group:
                    return self.cache.member_name(q, group_id=gid) or self.cache.friend_name(q)
                return self.cache.friend_name(q) or self.cache.member_name(q)

            chat_name = ""
            if is_group:
                chat_name = _clean_label(payload.get("group_name")) or self.cache.group_name(gid)
                if not chat_name and self.online and self._ws is not None and self.cache.can_fetch_group(gid):
                    self.cache.mark_group_attempt(gid)
                    try:
                        gi = await self.request("get_group_info", {"group_id": int(gid) if gid.isdigit() else gid})
                        if isinstance(gi, dict) and gi.get("group_name"):
                            chat_name = _clean_label(gi["group_name"])
                            self.cache.set_group_name(gid, chat_name)
                    except Exception:
                        pass
            else:
                chat_name = sender_name

            parser = OneBotMediaParser(self.firewall, self_account_id=self_id)
            raw_msg = payload.get("message")
            raw_str = str(payload.get("raw_message") or "")
            raw_msg, raw_str = await self._retry_unavailable_image_msg(msg_id, raw_msg, raw_str)
            parsed = parser.parse_message(
                raw_msg,
                raw_str,
                name_resolver=resolve_member_name,
                id_formatter=self.format_onebot_msg_id,
            )

            # Standard OneBot v11 (Napuketto / NapCat / Lagrange) sends bare `reply` segments `{id}` without
            # inline text/name/images. Fail-soft resolve via `get_msg` so quoted text and quoted images are visible.
            content_text = parsed.text
            resolved_quote_meta: dict[str, Any] | None = None
            if parsed.reply_refs and self.online:
                for ref in parsed.reply_refs[:1]:
                    raw_qid = str(ref.get("raw_id") or "").strip()
                    norm_qid = str(ref.get("norm_id") or "").strip()
                    if not raw_qid.isdigit() or not norm_qid:
                        continue
                    if ref.get("has_text") and ref.get("has_name"):
                        continue
                    try:
                        q_res = await self.request("get_msg", {"message_id": int(raw_qid)}, timeout_sec=3.5)
                    except Exception:
                        q_res = None
                    if not isinstance(q_res, dict) or not q_res:
                        continue
                    q_sender_obj = q_res.get("sender") if isinstance(q_res.get("sender"), dict) else {}
                    q_uid = str(q_sender_obj.get("user_id") or q_res.get("user_id") or "").strip()
                    if is_group:
                        q_sender = (
                            _clean_label(q_sender_obj.get("card"))
                            or _clean_label(q_sender_obj.get("nickname"))
                            or (self.cache.member_name(q_uid, group_id=gid) if q_uid else "")
                            or (self.cache.friend_name(q_uid) if q_uid else "")
                        )
                    else:
                        q_sender = (
                            _clean_label(q_sender_obj.get("remark") or q_sender_obj.get("card") or q_sender_obj.get("nickname"))
                            or (self.cache.friend_name(q_uid) if q_uid else "")
                            or (self.cache.member_name(q_uid) if q_uid else "")
                        )
                    q_raw_msg = q_res.get("message") if q_res.get("message") is not None else (q_res.get("raw_message") or "")
                    q_raw_str = str(q_res.get("raw_message") or "")
                    q_raw_msg, q_raw_str = await self._retry_unavailable_image_msg(
                        raw_qid, q_raw_msg, q_raw_str, max_attempts=1
                    )
                    q_parsed = parser.parse_message(
                        q_raw_msg,
                        q_raw_str,
                        name_resolver=resolve_member_name,
                        id_formatter=self.format_onebot_msg_id,
                    )
                    q_full_text = q_parsed.text
                    if q_parsed.images:
                        existing_imgs = (
                            self.image_cache.find_by_msg_id(norm_qid)
                            if (self.image_cache is not None and hasattr(self.image_cache, "find_by_msg_id"))
                            else []
                        )
                        if existing_imgs:
                            reuse_tags = [
                                (f"[图片#{rec.image_id}|{rec.summary}]" if rec.summary else f"[图片#{rec.image_id}]")
                                for rec in existing_imgs[:2]
                            ]
                            q_full_text = f"{q_full_text} {' '.join(reuse_tags)}".strip()
                        else:
                            q_img_notes: list[str] = []
                            for q_img in q_parsed.images[:2]:
                                q_note = await self._inspect_image_and_maybe_steal(
                                    q_img,
                                    is_group=is_group,
                                    is_at_bot=parsed.is_at_bot,
                                    stream_id=stream_id,
                                    chat_type=chat_type,
                                    msg_id=norm_qid,
                                )
                                if q_note:
                                    q_img_notes.append(q_note)
                            if q_img_notes:
                                q_full_text = f"{q_full_text} {' '.join(q_img_notes)}".strip()

                    q_snip = re.sub(r"\s+", " ", q_parsed.text or "").strip()[:110]
                    old_tok = str(ref.get("token") or "")
                    who_tag = f" ({q_sender})" if q_sender else ""
                    new_tok = f"[引用:{norm_qid}{who_tag} “{q_snip}”]" if q_snip else f"[引用:{norm_qid}{who_tag}]"
                    if old_tok and new_tok != old_tok and old_tok in content_text:
                        content_text = content_text.replace(old_tok, new_tok, 1)
                    if q_full_text:
                        resolved_quote_meta = {
                            "msg_id": norm_qid,
                            "stream_id": stream_id,
                            "sender_name": q_sender or (f"QQ{q_uid[-4:]}" if q_uid else "群友"),
                            "is_self": 1 if (self_id and q_uid == self_id) else 0,
                            "content_text": q_full_text,
                            "created_at": int(q_res.get("time") or 0) * 1000,
                        }

            # Lazy resolve unresolved @qq names in groups
            for at_item in parsed.at_targets:
                target_qq = at_item["qq"]
                if at_item["name"] == target_qq and is_group and self.online and self.cache.can_lookup_member(target_qq, group_id=gid):
                    self.cache.mark_member_attempt(target_qq, group_id=gid)
                    try:
                        mi = await self.request(
                            "get_group_member_info",
                            {"group_id": int(gid) if gid.isdigit() else gid, "user_id": int(target_qq) if target_qq.isdigit() else target_qq, "no_cache": False},
                        )
                        if isinstance(mi, dict):
                            mname = _clean_label(mi.get("card") or mi.get("nickname"))
                            if mname:
                                self.cache.set_member_name(target_qq, mname, group_id=gid)
                                content_text = content_text.replace(f"[@{target_qq}]", f"[@{mname}]")
                    except Exception:
                        pass

            norm_msg_id = self.format_onebot_msg_id(msg_id)
            # Enrich incoming images with vision_describe + safe auto-steal stickers
            if parsed.images:
                img_notes: list[str] = []
                for idx, img_data in enumerate(parsed.images[:4]):
                    desc_note = await self._inspect_image_and_maybe_steal(
                        img_data,
                        is_group=is_group,
                        is_at_bot=parsed.is_at_bot,
                        stream_id=stream_id,
                        chat_type=chat_type,
                        msg_id=norm_msg_id,
                    )
                    if desc_note:
                        img_notes.append(desc_note)
                if img_notes:
                    note_str = " ".join(img_notes)
                    content_text = f"{content_text} {note_str}".strip() if content_text else note_str

            # Layer 0-A: inbound voice -> auto transcript via fetch_ptt_text (never blocks ingress).
            if bool(getattr(ob, "voice_ptt_enabled", True)) and _has_record_segment(raw_msg, raw_str):
                _wire_voice_mid = ""
                _raw_voice_mid = payload.get("message_id")
                _raw_voice_str = str(_raw_voice_mid).strip() if _raw_voice_mid is not None else ""
                if _raw_voice_str and re.fullmatch(r"-?\d+", _raw_voice_str):
                    _wire_voice_mid = _raw_voice_str
                if _wire_voice_mid:
                    try:
                        _ptt_res = await asyncio.wait_for(
                            self.request("fetch_ptt_text", {"message_id": int(_wire_voice_mid)}),
                            timeout=4.0,
                        )
                        _ptt_txt = ""
                        if isinstance(_ptt_res, dict):
                            _ptt_txt = str(_ptt_res.get("text") or "").strip()
                        if _ptt_txt:
                            _ptt_txt = self.firewall.sanitize_text(_ptt_txt).strip()[:200]
                            if _ptt_txt:
                                content_text = _inject_voice_transcript(content_text, _ptt_txt)
                    except Exception:
                        # Timeout / unsupported backend: silently keep the original placeholder.
                        pass

            if not content_text:
                self._log("warn", f"入站消息正文为空已忽略 ({stream_id} msg={msg_id})")
                return

            raw_meta_out: dict[str, Any] = {**payload, "at_targets": list(parsed.at_targets)}
            if resolved_quote_meta is not None:
                raw_meta_out["resolved_quote"] = resolved_quote_meta

            ev = UnifiedMessageEvent(
                msg_id=norm_msg_id,
                stream_id=stream_id,
                platform="qq",
                chat_type=chat_type,  # type: ignore[arg-type]
                chat_name=chat_name,
                sender_uid=uid,
                sender_name=sender_name,
                is_self=False,
                is_owner=(uid in ob.owner_ids),
                is_at_bot=parsed.is_at_bot,
                content_text=content_text,
                raw_meta=raw_meta_out,
                created_at=int(payload.get("time") or time.time()) * 1000,
            )
            await self.on_event(ev)
        finally:
            self._inflight.discard(dedup_key)

    def _is_trusted_media_url(self, url: str) -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        # Allow local Anchor /media endpoint matching configured OneBot ws_url host/port
        ws_parsed = urlparse(str(self.config.app.onebot.ws_url or ""))
        ws_host = (ws_parsed.hostname or "").lower()
        ws_port = ws_parsed.port or (443 if ws_parsed.scheme == "wss" else 80)
        cur_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if (
            host in ("127.0.0.1", "localhost", "::1")
            and host == ws_host
            and cur_port == ws_port
            and parsed.path == "/media"
        ):
            return True
        if self.firewall.is_suspicious_url(url)[0]:
            return False
        return any(host == h or host.endswith("." + h) for h in self.config.app.onebot.media_hosts)

    @staticmethod
    def _mime_for_path(p: Path) -> str:
        suf = p.suffix.lower()
        return {
            ".png": "image/png",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
            ".mp4": "video/mp4",
            ".webm": "video/webm",
            ".mov": "video/quicktime",
        }.get(suf, "image/jpeg")

    def _is_allowed_local_media_path(self, p: Path, allowed_exts: set[str], max_bytes: int) -> bool:
        """Restrict local media reads to known QQ/Anchor/SoulFlow cache directories & allowed extensions."""
        try:
            if p.suffix.lower() not in allowed_exts:
                return False
            rp = p.resolve()
            if not rp.is_file():
                return False
            sz = rp.stat().st_size
            if sz <= 0 or sz > max_bytes:
                return False
            repo_root = Path(self.config.root_dir).resolve()
            code_root = Path(getattr(self.config, "code_dir", repo_root)).resolve()
            data_root = Path(getattr(self.config, "data_dir", repo_root / "data")).resolve()
            forbidden_roots = [
                Path(self.config.config_dir).resolve(),
                (repo_root / ".git").resolve(),
                (code_root / ".git").resolve(),
                (code_root / "app").resolve(),
                (Path.home() / ".ssh").resolve(),
            ]
            for fr in forbidden_roots:
                try:
                    rp.relative_to(fr)
                    return False
                except ValueError:
                    pass
            allowed_roots: list[Path] = [
                (data_root / "images").resolve(),
                (data_root / "memes").resolve(),
                (data_root / "sv").resolve(),
                (data_root / "visual_entities").resolve(),
                Path(tempfile.gettempdir()).resolve(),
                Path(getattr(self.config, "anchor_dir", repo_root / "anchor")).resolve(),
                Path(getattr(self.config, "napuketto_dir", repo_root / "napuketto")).resolve(),
                (Path.home() / ".anchor").resolve(),
                (Path.home() / ".napuketto").resolve(),
                Path(r"D:\Anchor").resolve(),
                (Path.home() / "Documents" / "Tencent Files").resolve(),
            ]
            npk_cfg = getattr(getattr(self.config.app, "plugins", None), "napuketto", None)
            if npk_cfg is not None:
                for raw_dir in (getattr(npk_cfg, "install_dir", ""), getattr(npk_cfg, "data_dir", "")):
                    s_dir = str(raw_dir or "").strip()
                    if s_dir:
                        p_dir = Path(s_dir)
                        allowed_roots.append((p_dir if p_dir.is_absolute() else self.config.resolve_path(p_dir)).resolve())
                # Also allow QQNT's recorded globalPath from Napuketto qq-ready.json (e.g. custom drive Tencent Files)
                try:
                    d_raw = str(getattr(npk_cfg, "data_dir", "") or "").strip()
                    npk_droot = (
                        (Path(d_raw) if Path(d_raw).is_absolute() else self.config.resolve_path(Path(d_raw)))
                        if d_raw
                        else (Path(getattr(self.config, "napuketto_dir", repo_root / "napuketto")) / "data")
                    )
                    uin_k = str(getattr(npk_cfg, "qq_uin", "") or self.config.app.onebot.account_id or "").strip()
                    if uin_k and (npk_droot / uin_k / "qq-ready.json").is_file():
                        qrj = json.loads((npk_droot / uin_k / "qq-ready.json").read_text(encoding="utf-8-sig"))
                        gp = str((qrj or {}).get("globalPath") or "").strip()
                        if gp:
                            gp_path = Path(gp).resolve()
                            if any(part.lower() in ("tencent files", "nt_qq") for part in gp_path.parts):
                                allowed_roots.append(gp_path.parent if gp_path.name.lower() == "global" else gp_path)
                except Exception:
                    pass
            import os as _os

            for env_k in ("ANCHOR_HOME", "NAPUKETTO_HOME", "APPDATA", "LOCALAPPDATA"):
                ev = _os.environ.get(env_k, "").strip()
                if ev:
                    ep = Path(ev).resolve()
                    if env_k in ("ANCHOR_HOME", "NAPUKETTO_HOME"):
                        allowed_roots.append(ep)
                    else:
                        allowed_roots.append((ep / "Tencent").resolve())
            for ar in allowed_roots:
                try:
                    rp.relative_to(ar)
                    return True
                except ValueError:
                    continue
            return False
        except Exception:
            return False

    async def _fetch_image_bytes(self, img_data: dict[str, Any]) -> tuple[bytes | None, str, str]:
        ob = self.config.app.onebot
        url = str(img_data.get("url") or "").strip()
        file_val = str(img_data.get("file") or "").strip()
        path_val = str(img_data.get("path") or "").strip()
        _allowed_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".mp4", ".webm", ".mov"}
        url_err = ""

        # Anchor sets `path` and `url: "file://<fp>"`; Napuketto sets local path or `file://<fp>` in `file`.
        def _decode_local_ref(raw_ref: str) -> Path | None:
            s = str(raw_ref or "").strip()
            if not s:
                return None
            if s.startswith("file://"):
                from urllib.parse import unquote

                raw_local = unquote(s[len("file://"):])
                if re.match(r"^/[A-Za-z]:", raw_local):
                    raw_local = raw_local[1:]
                return Path(raw_local)
            p = Path(s)
            return p if p.is_absolute() else None

        local_candidates: list[Path] = []
        for raw_cand in (path_val, url if url.startswith("file://") else "", file_val):
            decoded = _decode_local_ref(raw_cand)
            if decoded is not None:
                local_candidates.append(decoded)
        for cand in local_candidates:
            try:
                if self._is_allowed_local_media_path(cand, _allowed_exts, ob.max_media_bytes):
                    return cand.read_bytes(), self._mime_for_path(cand), ""
            except Exception:
                continue

        async def _stream_download(client: httpx.AsyncClient, target_url: str, max_bytes: int) -> tuple[int, bytes | None, str]:
            async with client.stream("GET", target_url) as resp:
                if resp.status_code != 200:
                    return resp.status_code, None, ""
                clen = resp.headers.get("content-length")
                if clen and str(clen).isdigit() and int(clen) > max_bytes:
                    return 200, None, ""
                chunks: list[bytes] = []
                total_b = 0
                async for chunk in resp.aiter_bytes(65536):
                    total_b += len(chunk)
                    if total_b > max_bytes:
                        return 200, None, ""
                    chunks.append(chunk)
                mime_out = resp.headers.get("content-type", "image/jpeg").split(";")[0]
                return 200, b"".join(chunks), mime_out

        if url and not url.startswith("file://"):
            if not self._is_trusted_media_url(url):
                url_err = "untrusted_host"
            else:
                try:
                    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False) as client:
                        sc, body, mime_val = await _stream_download(client, url, ob.max_media_bytes)
                        if sc == 404 and "/media?" in url:
                            # QQ NT may still be flushing large stickers/images right when onRecvActiveMsg fires
                            await asyncio.sleep(0.35)
                            sc, body, mime_val = await _stream_download(client, url, ob.max_media_bytes)
                        if sc == 200 and body is not None:
                            return body, mime_val, ""
                        url_err = "download_error"
                except Exception:
                    url_err = "download_error"
            if not file_val:
                return None, "", url_err or "download_error"

        # Try local file path or OneBot get_image RPC (supports Anchor's base64:// and local file payloads)
        candidate_file = file_val
        if candidate_file and not Path(candidate_file).is_file():
            try:
                res = await self.request("get_image", {"file": candidate_file})
                if isinstance(res, dict):
                    b64_raw = str(res.get("base64") or "").strip()
                    if b64_raw:
                        if b64_raw.startswith("base64://"):
                            b64_raw = b64_raw[len("base64://"):]
                        raw_dec = base64.b64decode(b64_raw, validate=False)
                        if raw_dec and len(raw_dec) <= ob.max_media_bytes:
                            mime = (
                                "image/png" if raw_dec.startswith(b"\x89PNG")
                                else ("image/gif" if raw_dec.startswith(b"GIF8")
                                else ("image/webp" if raw_dec[:4] == b"RIFF" and raw_dec[8:12] == b"WEBP"
                                else "image/jpeg"))
                            )
                            return raw_dec, mime, ""
                    if res.get("url") and self._is_trusted_media_url(str(res["url"])):
                        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=False) as client:
                            sc2, body2, mime2 = await _stream_download(client, str(res["url"]), ob.max_media_bytes)
                            if sc2 == 200 and body2 is not None:
                                return body2, mime2, ""
                    candidate_file = str(res.get("file") or "")
            except Exception:
                candidate_file = ""

        if candidate_file:
            p = Path(candidate_file)
            if self._is_allowed_local_media_path(p, _allowed_exts, ob.max_media_bytes):
                return p.read_bytes(), self._mime_for_path(p), ""
        return None, "", url_err or "unavailable"

    async def _inspect_image_and_maybe_steal(
        self,
        img_data: dict[str, Any],
        *,
        is_group: bool,
        is_at_bot: bool,
        stream_id: str = "",
        chat_type: str = "",
        msg_id: str = "",
    ) -> str:
        raw_bytes, mime, err = await self._fetch_image_bytes(img_data)
        if not raw_bytes:
            if str(img_data.get("media_kind") or "") == "video":
                return ""
            label = _IMAGE_ERR_LABELS.get(err, "图片无法读取")
            # Never drop an image silently: the Planner gets an explicit placeholder instead.
            self._log("warn", f"入站图片未能读取（{label}），已留可见占位")
            return f"[图片加载失败:{label}]"

        summary = str(img_data.get("summary") or "").strip()
        from app.plugins.vision_tools import format_media_tag_meta, probe_media_meta

        media_kind, n_frames, duration_sec = probe_media_meta(raw_bytes, mime or "")
        if str(img_data.get("media_kind") or "") == "video" and media_kind == "image":
            media_kind = "video"
        media_badge = format_media_tag_meta(media_kind, n_frames, duration_sec)

        # 缓存原图，让 Planner 之后可以 vision_read 再细看（缓存有上限，会自动滚动清理）。
        # 不把 QQ 协议自带的占位标签（[图片]/[动画表情]/[忘了]）写进视觉存根，避免短路后台 _bg_enrich。
        cached_id = ""
        cached_w = 0
        cached_h = 0
        if self.image_cache is not None:
            try:
                rec = self.image_cache.save(
                    raw_bytes,
                    mime or "image/jpeg",
                    stream_id=stream_id,
                    platform="qq" if stream_id.startswith("qq:") else "",
                    chat_type=chat_type,
                    msg_id=msg_id,
                    summary="",
                    media_kind=media_kind,
                    n_frames=n_frames,
                    duration_sec=duration_sec,
                )
                cached_id = rec.image_id if rec is not None else ""
                cached_w = int(getattr(rec, "width", 0) or 0) if rec is not None else 0
                cached_h = int(getattr(rec, "height", 0) or 0) if rec is not None else 0
            except Exception:
                cached_id = ""
        tag = f"图片#{cached_id}" if cached_id else "图片"
        if media_badge:
            tag = f"{tag}|{media_badge}"
        sub_type = img_data.get("sub_type")

        def _maybe_steal(desc_text: str) -> None:
            vault = self.meme_vault
            if not (vault and self.config.app.plugins.memes.enabled and self.config.app.plugins.memes.auto_steal):
                return
            clean_desc = str(desc_text or "").strip()
            # 严禁把无画面描述或纯占位符（[动画表情]/[图片]）偷进表情库，防止主脑发自己都不认识的盲盒图
            if not clean_desc or clean_desc in ("[动画表情]", "[图片]", "[表情]", "QQ表情包", "动画表情", "图片") or (
                clean_desc.startswith("[") and clean_desc.endswith("]") and len(clean_desc) <= 12
            ):
                return
            if vault.looks_like_meme(
                sub_type=sub_type,
                summary=summary,
                description=clean_desc,
                width=cached_w,
                height=cached_h,
            ):
                now = time.time()
                if (not is_group or is_at_bot or (now - self._last_steal_ts >= 60.0)) and 1024 <= len(raw_bytes) <= 6 * 1024 * 1024:
                    try:
                        vault.save_meme_bytes(raw_bytes, description=clean_desc, source="stolen_qq")
                        self._last_steal_ts = now
                    except Exception:
                        pass

        # When local ImageCache is active, deliver immediately so Planner sees the actual image
        # in the same multimodal window without blocking on VLM prose. Ordinary images are not
        # eagerly summarized here: prompt_context requests a lazy background summary when an older,
        # non-attached image actually needs one. Meme-steal candidates keep the old eager path.
        if self.image_cache is not None and cached_id:
            # A022：同一张图（同 sha256 = 同 image_id）之前已经存过档，别再花 9 秒问一次 VLM
            existing_summary = ""
            try:
                existing_summary = str(self.image_cache.summary_for(cached_id) or "").strip()
            except Exception:
                existing_summary = str(getattr(rec, "summary", "") or "").strip()
            if self.vision_describe is not None and not existing_summary:
                is_group_sticker = is_group and not is_at_bot and (
                    str(sub_type or "") == "1"
                    or "动画表情" in summary
                )
                memes_cfg = getattr(getattr(self.config.app, "plugins", None), "memes", None)
                auto_steal_enabled = bool(
                    self.meme_vault is not None
                    and memes_cfg is not None
                    and bool(getattr(memes_cfg, "enabled", False))
                    and bool(getattr(memes_cfg, "auto_steal", False))
                )
                sticker_like = str(sub_type or "") == "1" or "动画表情" in summary
                long_screenshot = bool(
                    cached_w > 0
                    and cached_h >= 1600
                    and (cached_h / cached_w) >= 2.2
                )
                # 并发保护：同一张图在飞去重；群聊斗图积压（在飞后台任务 >= 3）时直接跳过非 @我 的动画表情背景 VLM，
                # 防止斗图风暴堵死主脑网关，只保留普通静态图/截图走串行信号量补存根。
                # 长截图首轮必须能看到本地 OCR 速记，因此保留入站即时异步通道；普通图片仍按需懒加载。
                if not (long_screenshot or (auto_steal_enabled and sticker_like)):
                    pass
                elif cached_id in self._enrich_inflight:
                    pass
                elif is_group_sticker and len(self._bg_tasks) >= 3:
                    pass
                else:
                    self._enrich_inflight.add(cached_id)

                    async def _bg_enrich(
                        _cid: str = cached_id,
                        _raw: bytes = raw_bytes,
                        _mime: str = mime or "image/png",
                        _sum: str = summary,
                    ) -> None:
                        try:
                            async with self._bg_enrich_sem:
                                if self.image_cache is not None and str(self.image_cache.summary_for(_cid) or "").strip():
                                    return
                                desc_bg = str(await self.vision_describe(_raw, _mime, _sum) or "").strip()
                                if desc_bg and self.image_cache is not None:
                                    self.image_cache.update_summary(_cid, desc_bg)
                                if desc_bg:
                                    _maybe_steal(desc_bg)
                        except Exception:
                            pass
                        finally:
                            self._enrich_inflight.discard(_cid)

                    task = asyncio.create_task(_bg_enrich())
                    self._bg_tasks.add(task)
                    task.add_done_callback(self._bg_tasks.discard)
            else:
                # 存根已有 → 只补一次偷表情包判定，不再调模型
                _maybe_steal(existing_summary)
            clean_sum = summary.strip("[] ")
            if clean_sum and clean_sum not in ("动画表情", "图片", "视频", "表情"):
                return f"[{tag}|QQ备注:{clean_sum[:24]}]"
            return f"[{tag}]"

        desc = ""
        if self.vision_describe is None:
            self._log("warn", "未注册视觉描述回调，入站图片只能留占位")
            return f"[{tag}|未能识别:未配置视觉模型]"
        try:
            desc = str(await self.vision_describe(raw_bytes, mime or "image/png", summary) or "").strip()
        except Exception as exc:
            self._log("warn", f"视觉描述调用异常（{str(exc)[:120]}），已留可见占位")
            return f"[{tag}|未能识别:视觉模型调用异常]"

        _maybe_steal(desc)

        if not desc:
            # Vision model answered with nothing usable (empty, or only reasoning noise that
            # clean_vision_description() stripped). Keep the failure visible to the brain.
            self._log("warn", f"视觉模型未给出可用描述（summary={summary or '无'}），已留可见占位")
            return f"[{tag}|未能识别:视觉模型没给出可用描述]"
        safe_desc = desc.replace("[", "〔").replace("]", "〕")
        return f"[{tag}|内容:{safe_desc}]"

    async def _pace_outbound(self) -> None:
        # Pace live WebSocket outbound calls to avoid Tencent burst detection; keep mocked unit tests instant
        if self._ws is None:
            return
        min_gap = 2.0 + random.uniform(0.2, 0.8)
        elapsed = time.time() - self._last_send_ts
        if elapsed < min_gap:
            await asyncio.sleep(min_gap - elapsed)
        self._last_send_ts = time.time()

    @staticmethod
    def _format_exc_error(exc: Exception) -> str:
        detail = str(exc).strip()
        msg = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
        return msg[:180]

    async def send_message(
        self,
        stream_id: str,
        text: str,
        reply_to_msg_id: str = "",
        mention_uid: str = "",
    ) -> DeliveryReceipt:
        if not self.online:
            return DeliveryReceipt(ok=False, error="QQ OneBot 未在线")

        segments: list[dict[str, Any]] = []
        wire_rid = self.extract_onebot_wire_id(reply_to_msg_id)
        if wire_rid:
            segments.append({"type": "reply", "data": {"id": wire_rid}})
        uid_at = str(mention_uid or "").strip()
        if uid_at:
            segments.append({"type": "at", "data": {"qq": uid_at}})
        segments.extend(text_to_onebot_segments(text))

        async def _dispatch(segs: list[dict[str, Any]]) -> Any:
            if stream_id.startswith("qq:group:"):
                gid = stream_id.split("qq:group:", 1)[1]
                return await self.request("send_group_msg", {
                    "group_id": int(gid) if gid.isdigit() else gid,
                    "message": segs,
                    "auto_escape": True,
                })
            uid = stream_id.split("qq:private:", 1)[1] if stream_id.startswith("qq:private:") else stream_id
            return await self.request("send_private_msg", {
                "user_id": int(uid) if uid.isdigit() else uid,
                "message": segs,
                "auto_escape": True,
            })

        def _can_retry_without_reply(exc: Exception) -> bool:
            if not (segments and segments[0].get("type") == "reply"):
                return False
            if self.risk_breaker.is_tripped() or isinstance(exc, asyncio.TimeoutError):
                return False
            err_s = str(exc)
            if any(tok in err_s for tok in ("未连接", "断开", "队列已满", "尚未连接")):
                return False
            return True

        async with self._send_lock:
            await self._pace_outbound()
            try:
                try:
                    res = await _dispatch(segments)
                except Exception as first_exc:
                    # Stale/recalled/cross-session reply IDs fail with retcode=100 (Anchor), 102/999 (Napuketto), etc.;
                    # retry once without the reply prefix instead of dropping the whole message.
                    if _can_retry_without_reply(first_exc):
                        res = await _dispatch(segments[1:])
                    else:
                        raise
                mid = str((res or {}).get("message_id") or "")
                if not mid or mid == "0":
                    return DeliveryReceipt(ok=False, error="协议端未返回有效消息 ID（状态不确定）")
                return DeliveryReceipt(ok=True, message_id=self.format_onebot_msg_id(mid))
            except Exception as exc:
                return DeliveryReceipt(ok=False, error=self._format_exc_error(exc))

    @staticmethod
    def _sniff_image_ext(image_bytes: bytes, mime: str) -> str:
        return _media_outbound.sniff_image_ext(image_bytes, mime)

    def _stage_local_meme_file(self, image_bytes: bytes, ext: str) -> str | None:
        return _media_outbound.stage_local_meme_file(self, image_bytes, ext)

    async def send_meme(
        self,
        stream_id: str,
        image_bytes: bytes,
        *,
        mime: str = "image/png",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        return await _media_outbound.send_meme(
            self,
            stream_id,
            image_bytes,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
        )

    def _stage_local_media_file(self, media_bytes: bytes, ext: str) -> str | None:
        return _media_outbound.stage_local_media_file(self, media_bytes, ext)

    async def send_media(
        self,
        stream_id: str,
        media_bytes: bytes,
        *,
        kind: str = "image",
        filename: str = "",
        mime: str = "",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        """Send rich media through the engine-specific OneBot capability matrix."""
        return await _media_outbound.send_media(
            self,
            stream_id,
            media_bytes,
            kind=kind,
            filename=filename,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
        )
