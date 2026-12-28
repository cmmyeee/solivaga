"""B 站双向互动通道适配器 (`BilibiliChannelAdapter`).

复用现有 `BilibiliAuthManager`（`SESSDATA` / `bili_jct` / `DedeUserID`），拆成两个可独立开关的子通道：
1. 公开评论互动 (`bilibili:comment:<type>:<oid>:<root_rpid>`, `chat_type="public_thread"` / `public_square`)：
   - 定时低频抖动轮询 `x/msgfeed/at`（@我的）与 `x/msgfeed/reply`（回复我的）；
   - SQLite 高水位游标 + `seen_event_ids` 去重（首次启用自动对齐当前时间戳，绝不挖坟回复历史旧评论）；
   - 四道防风控硬锁：WebUI 草稿审阅箱 (`review_before_send`)、单楼层轮数熔断 (`max_turns_per_thread`)、
     小时/天硬限额 (`max_replies_per_hour` / `max_replies_per_day`)、随机拟人延时与 `-352/-412` 退避。
2. B 站私信 (`bilibili:private:<mid>`, `chat_type="private"` / `trusted_dm` 或 `owner_private`)：
   - 轮询 `session_svr/get_sessions` + `fetch_session_msgs`，出站 `web_im/send_msg`；
   - 默认严格白名单/主人制（`owner_uid` / `allowed_dm_uids`），避免触发 B 站陌生人私信风控。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx

from app.config import ConfigManager, mask_account, normalize_proxy_url
from app.db.sqlite import Database
from app.schemas import DeliveryReceipt, UnifiedMessageEvent
from .base import ChannelAdapter, ChannelCapabilities, ChannelModeProfile, ChannelStatus

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _format_bili_dev_id() -> str:
    """生成 B 站 Web 私信接口所需的固定格式大写作 UUID dev_id。"""
    return str(uuid.uuid4()).upper()


class BilibiliChannelAdapter(ChannelAdapter):
    platform_id = "bilibili"
    display_name = "B站互动 (评论 + 私信)"
    description = "复用 B 站扫码登录态：监听评论区 @/回复（公开广场安全隔离 + 草稿审阅箱）与白名单私信"
    capabilities = ChannelCapabilities(
        supports_dm=True,
        supports_group=False,
        supports_public_thread=True,
        supports_proactive=False,
        supports_multi_bubble=False,
        supports_quote_reply=True,
        supports_image_in=False,
        supports_image_out=False,
        supports_voice_in=False,
        supports_meme=False,
        supports_typing=False,
        supports_qr_login=True,
        default_hot_session=False,
        max_reply_chars=240,
    )

    def __init__(
        self,
        config: ConfigManager,
        auth_manager: Any,
        db: Database | None = None,
        *,
        on_event: Callable[[UnifiedMessageEvent], Awaitable[None]] | None = None,
        on_log: Callable[[str, str, str], None] | None = None,
        day_stream: Any = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.config = config
        self.auth_manager = auth_manager
        self.db = db
        self.on_event = on_event
        self.on_log = on_log
        self.day_stream = day_stream
        self._http_client_factory = http_client_factory

        self._poll_task: asyncio.Task[None] | None = None
        self._running = False
        self._status = ChannelStatus.DISABLED
        self._last_error = ""
        self._last_poll_at = 0
        self._backoff_until = 0.0
        self._consecutive_errors = 0
        self._dev_id = _format_bili_dev_id()

        # 持久化状态缓存（启动时从 channel_kv_state 加载）
        self._state_loaded = False
        self._cursor_at_ts = 0
        self._cursor_reply_ts = 0
        self._cursor_dm_ts = 0
        self._seen_ids: list[str] = []
        self._seen_set: set[str] = set()
        self._thread_turns: dict[str, int] = {}
        self._sent_timestamps: list[float] = []
        self._send_lock = asyncio.Lock()
        self._stats: dict[str, int] = {
            "polls": 0,
            "comments_ingested": 0,
            "dms_ingested": 0,
            "replies_sent": 0,
            "dms_sent": 0,
            "blocked_by_rate_limit": 0,
            "blocked_by_thread_cap": 0,
        }

    def _cfg(self) -> Any:
        return self.config.app.channels.bilibili

    def _log(self, level: str, msg: str) -> None:
        if self.on_log is not None:
            try:
                self.on_log(level, "channel:bilibili", msg)
            except Exception:
                pass

    def mode_profile(self, *, chat_type: str = "", stream_id: str = "") -> ChannelModeProfile:
        cfg = self._cfg()
        if chat_type == "public_thread" or ":comment:" in str(stream_id):
            return ChannelModeProfile(
                tier_default="public_square",
                style_hint=str(cfg.comment_style_hint or "").strip(),
                review_before_send=bool(cfg.review_before_send),
            )
        return ChannelModeProfile(
            tier_default="trusted_dm",
            style_hint="",
            review_before_send=False,
        )

    def should_review_before_send(
        self,
        *,
        stream_id: str,
        chat_type: str = "",
        sender_uid: str = "",
        meta: dict[str, Any] | None = None,
    ) -> bool:
        if meta and meta.get("approved_from_outbox"):
            return False
        if chat_type != "public_thread" and ":comment:" not in str(stream_id):
            return False
        cfg = self._cfg()
        if not cfg.review_before_send:
            return False
        # 若发信人在“免审自动回白名单”中，放行自动发；其余公开评论全部先入审阅箱
        wl = {str(x).strip() for x in (cfg.auto_send_whitelist_uids or []) if str(x).strip()}
        if sender_uid and str(sender_uid).strip() in wl:
            return False
        return True

    def _get_auth_info(self) -> tuple[str, str, str]:
        """返回 (sessdata, bili_jct, my_uid)。绝不把明文写进日志。"""
        cookies = self.auth_manager.get_cookies_dict() if self.auth_manager is not None else {}
        sess = str(cookies.get("SESSDATA") or self.config.app.plugins.bilibili.sessdata or "").strip()
        csrf = str(cookies.get("bili_jct") or "").strip()
        my_uid = str(cookies.get("DedeUserID") or "").strip()
        return sess, csrf, my_uid

    def _headers(self, referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        sess, csrf, my_uid = self._get_auth_info()
        parts: list[str] = []
        if sess:
            parts.append(f"SESSDATA={sess}")
        if csrf:
            parts.append(f"bili_jct={csrf}")
        if my_uid:
            parts.append(f"DedeUserID={my_uid}")
        h = {
            "User-Agent": _DEFAULT_UA,
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
        }
        if parts:
            h["Cookie"] = "; ".join(parts)
        return h

    def _make_client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        b = self.config.app.plugins.bilibili
        kw: dict[str, Any] = {
            "timeout": float(b.request_timeout_sec or 12.0),
            "follow_redirects": False,
            "trust_env": False,
        }
        proxy = normalize_proxy_url(b.proxy_url)
        if proxy:
            kw["proxy"] = proxy
        return httpx.AsyncClient(**kw)

    # ------------------------------------------------------------------ 持久化游标与防风控状态
    async def _load_state(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        now_sec = int(time.time())
        if self.db is None:
            self._cursor_at_ts = now_sec
            self._cursor_reply_ts = now_sec
            self._cursor_dm_ts = now_sec
            return
        try:
            rows = await self.db.fetchall(
                "SELECT state_key, state_value FROM channel_kv_state WHERE platform = 'bilibili'"
            )
            kv = {str(r["state_key"]): str(r["state_value"] or "") for r in (rows or [])}
        except Exception:
            kv = {}

        if kv.get("cursor_at_ts", "").isdigit():
            self._cursor_at_ts = int(kv["cursor_at_ts"])
        else:
            # 首次启动：游标设为当前时间，绝不挖坟批量回复过去几个月的旧通知！
            self._cursor_at_ts = now_sec
            await self._save_kv("cursor_at_ts", str(now_sec))

        if kv.get("cursor_reply_ts", "").isdigit():
            self._cursor_reply_ts = int(kv["cursor_reply_ts"])
        else:
            self._cursor_reply_ts = now_sec
            await self._save_kv("cursor_reply_ts", str(now_sec))

        if kv.get("cursor_dm_ts", "").isdigit():
            self._cursor_dm_ts = int(kv["cursor_dm_ts"])
        else:
            self._cursor_dm_ts = now_sec
            await self._save_kv("cursor_dm_ts", str(now_sec))

        if kv.get("dev_id"):
            self._dev_id = kv["dev_id"]
        else:
            await self._save_kv("dev_id", self._dev_id)

        try:
            seen = json.loads(kv.get("seen_event_ids") or "[]")
            if isinstance(seen, list):
                self._seen_ids = [str(x) for x in seen[-500:]]
                self._seen_set = set(self._seen_ids)
        except Exception:
            pass
        try:
            tt = json.loads(kv.get("thread_turns") or "{}")
            if isinstance(tt, dict):
                self._thread_turns = {str(k): int(v) for k, v in list(tt.items())[-300:]}
        except Exception:
            pass
        try:
            st = json.loads(kv.get("sent_timestamps") or "[]")
            if isinstance(st, list):
                cutoff = time.time() - 86400.0
                self._sent_timestamps = [float(x) for x in st if float(x) >= cutoff]
        except Exception:
            pass

    async def _save_kv(self, key: str, value: str) -> None:
        if self.db is None:
            return
        try:
            await self.db.execute(
                """INSERT INTO channel_kv_state(platform, state_key, state_value, updated_at)
                   VALUES('bilibili', ?, ?, ?)
                   ON CONFLICT(platform, state_key) DO UPDATE
                   SET state_value = excluded.state_value, updated_at = excluded.updated_at""",
                (key, value, int(time.time() * 1000)),
            )
        except Exception:
            pass

    async def _mark_seen(self, event_key: str) -> None:
        if event_key in self._seen_set:
            return
        self._seen_ids.append(event_key)
        self._seen_set.add(event_key)
        if len(self._seen_ids) > 500:
            dropped = self._seen_ids[:-500]
            self._seen_ids = self._seen_ids[-500:]
            for d in dropped:
                self._seen_set.discard(d)
        await self._save_kv("seen_event_ids", json.dumps(self._seen_ids, ensure_ascii=False))

    def _prune_sent_timestamps(self, now_ts: float | None = None) -> tuple[int, int]:
        now = now_ts if now_ts is not None else time.time()
        day_floor = now - 86400.0
        hour_floor = now - 3600.0
        self._sent_timestamps = [t for t in self._sent_timestamps if t >= day_floor]
        hour_cnt = sum(1 for t in self._sent_timestamps if t >= hour_floor)
        day_cnt = len(self._sent_timestamps)
        return hour_cnt, day_cnt

    def _check_rate_limit(self) -> tuple[bool, str]:
        cfg = self._cfg()
        hour_cnt, day_cnt = self._prune_sent_timestamps()
        max_h = max(1, int(cfg.max_replies_per_hour or 6))
        max_d = max(1, int(cfg.max_replies_per_day or 30))
        if hour_cnt >= max_h:
            return False, f"bilibili_hourly_cap({hour_cnt}/{max_h})"
        if day_cnt >= max_d:
            return False, f"bilibili_daily_cap({day_cnt}/{max_d})"
        return True, ""

    async def _record_sent_ts(self, thread_key: str = "") -> None:
        self._sent_timestamps.append(time.time())
        self._prune_sent_timestamps()
        await self._save_kv("sent_timestamps", json.dumps(self._sent_timestamps[-200:]))
        if thread_key:
            self._thread_turns[thread_key] = int(self._thread_turns.get(thread_key, 0)) + 1
            if len(self._thread_turns) > 300:
                keys = list(self._thread_turns.keys())[-300:]
                self._thread_turns = {k: self._thread_turns[k] for k in keys}
            await self._save_kv("thread_turns", json.dumps(self._thread_turns, ensure_ascii=False))

    # ------------------------------------------------------------------ 生命周期与健康状态
    async def start(self) -> None:
        cfg = self._cfg()
        if not cfg.enabled:
            self._status = ChannelStatus.DISABLED
            return
        await self._load_state()
        sess, csrf, _ = self._get_auth_info()
        if not sess:
            self._status = ChannelStatus.DEGRADED
            self._last_error = "尚未登录 B 站账号（请先扫码登录或导入 Cookie）"
            self._log("warn", self._last_error)
            return
        if not csrf:
            self._last_error = "缺少 bili_jct (CSRF)，可监听提醒但无法发送评论/私信，请重新扫码登录"
            self._log("warn", self._last_error)
        if self._poll_task is not None and not self._poll_task.done():
            return
        self._running = True
        self._status = ChannelStatus.RUNNING
        self._last_error = "" if csrf else self._last_error
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._log("info", "B 站双向互动通道已启动")

    async def stop(self) -> None:
        self._running = False
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
        self._poll_task = None
        self._status = ChannelStatus.DISABLED if not self._cfg().enabled else ChannelStatus.STOPPED

    def health(self) -> dict[str, Any]:
        cfg = self._cfg()
        sess, csrf, my_uid = self._get_auth_info()
        hour_cnt, day_cnt = self._prune_sent_timestamps()
        auth_status = self.auth_manager.status_dict() if self.auth_manager is not None else {}
        if not cfg.enabled:
            st = ChannelStatus.DISABLED.value
            detail = "未启用（请在通道设置中开启）"
        elif not sess:
            st = ChannelStatus.DEGRADED.value
            detail = "等待 B 站扫码登录"
        elif self._backoff_until > time.time():
            remain = int(self._backoff_until - time.time())
            st = ChannelStatus.DEGRADED.value
            detail = f"触发风控退避中（约 {remain}s 后重试）"
        elif self._status == ChannelStatus.RUNNING:
            st = ChannelStatus.RUNNING.value
            mode_parts = []
            if cfg.comments_enabled:
                mode_parts.append("评论审阅" if cfg.review_before_send else "评论自动")
            if cfg.dm_enabled:
                mode_parts.append("白名单私信")
            detail = f"运行中 · {' + '.join(mode_parts) or '仅监听'}"
        else:
            st = self._status.value
            detail = self._last_error or "已停止"
        return {
            "status": st,
            "enabled": bool(cfg.enabled),
            "online": bool(cfg.enabled and sess and self._status == ChannelStatus.RUNNING),
            "logged_in": bool(sess),
            "has_csrf": bool(csrf),
            "account_name": str(auth_status.get("uname") or ""),
            "account_masked": mask_account(my_uid) if my_uid else "",
            "last_error": self._last_error,
            "last_poll_at": self._last_poll_at,
            "detail": detail,
            "rate": {
                "hour_sent": hour_cnt,
                "hour_cap": int(cfg.max_replies_per_hour or 6),
                "day_sent": day_cnt,
                "day_cap": int(cfg.max_replies_per_day or 30),
            },
            "stats": dict(self._stats),
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {"key": "enabled", "label": "启用 B 站互动通道", "type": "boolean"},
            {"key": "comments_enabled", "label": "监听评论区 @我的 / 回复我的", "type": "boolean"},
            {"key": "review_before_send", "label": "评论先进入 WebUI 草稿审阅箱（强烈推荐）", "type": "boolean"},
            {"key": "dm_enabled", "label": "监听 B 站私信（白名单）", "type": "boolean"},
            {"key": "poll_interval_sec", "label": "轮询间隔（秒，建议 ≥60）", "type": "integer", "min": 30, "max": 600},
            {"key": "max_replies_per_hour", "label": "每小时外发硬上限", "type": "integer", "min": 1, "max": 30},
            {"key": "max_replies_per_day", "label": "每日外发硬上限", "type": "integer", "min": 1, "max": 100},
            {"key": "max_turns_per_thread", "label": "单楼层最多自动回复轮数（防对线）", "type": "integer", "min": 1, "max": 5},
            {"key": "owner_uid", "label": "主人的 B 站 UID", "type": "string"},
            {"key": "allowed_dm_uids", "label": "允许私信互动的白名单 UID", "type": "string_list"},
            {"key": "auto_send_whitelist_uids", "label": "免审阅自动回复的白名单 UID", "type": "string_list"},
            {"key": "allowed_comment_oids", "label": "仅限指定视频/动态 OID（留空不限）", "type": "string_list"},
            {"key": "comment_style_hint", "label": "评论区场合分寸提示", "type": "text"},
        ]

    # ------------------------------------------------------------------ 轮询主循环
    async def _poll_loop(self) -> None:
        while self._running and self._cfg().enabled:
            cfg = self._cfg()
            try:
                if time.time() >= self._backoff_until:
                    await self.poll_once()
                    self._consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._consecutive_errors += 1
                self._last_error = f"轮询异常: {type(exc).__name__}: {str(exc)[:120]}"
                self._log("warn", self._last_error)
                if self._consecutive_errors >= 3:
                    backoff = min(900.0, 60.0 * (2 ** min(4, self._consecutive_errors - 3)))
                    self._backoff_until = time.time() + backoff
            base_iv = max(30, int(cfg.poll_interval_sec or 90))
            jitter = max(0.0, min(0.5, float(cfg.poll_jitter_ratio or 0.25)))
            sleep_sec = base_iv * random.uniform(1.0 - jitter, 1.0 + jitter)
            try:
                await asyncio.sleep(sleep_sec)
            except asyncio.CancelledError:
                break

    async def poll_once(self) -> dict[str, Any]:
        """执行一轮完整的 B 站提醒与私信拉取（可被单元测试直接驱动）。"""
        await self._load_state()
        cfg = self._cfg()
        sess, _, my_uid = self._get_auth_info()
        if not sess:
            return {"ok": False, "error": "not_logged_in"}
        self._stats["polls"] += 1
        self._last_poll_at = int(time.time() * 1000)
        ingested: list[str] = []

        async with self._make_client() as client:
            if cfg.comments_enabled:
                c1 = await self._poll_comment_feed(client, kind="at", my_uid=my_uid)
                c2 = await self._poll_comment_feed(client, kind="reply", my_uid=my_uid)
                ingested.extend(c1)
                ingested.extend(c2)
            if cfg.dm_enabled:
                d1 = await self._poll_dms(client, my_uid=my_uid)
                ingested.extend(d1)

        return {"ok": True, "ingested": ingested, "count": len(ingested)}

    def _handle_bili_risk_code(self, code: int, label: str) -> bool:
        """遇到 B 站风控或登录失效码时立即进入退避，返回 True 表示已拦截。"""
        if code in (-352, -412, 412, -509):
            self._backoff_until = time.time() + 600.0
            self._last_error = f"{label} 触发 B 站风控码 {code}，已自动退避 10 分钟"
            self._log("warn", self._last_error)
            return True
        if code == -101:
            self._status = ChannelStatus.DEGRADED
            self._last_error = f"{label} 登录态失效 (code=-101)，请重新扫码登录 B 站"
            self._log("error", self._last_error)
            return True
        return False

    async def _poll_comment_feed(
        self,
        client: httpx.AsyncClient,
        *,
        kind: str,
        my_uid: str,
    ) -> list[str]:
        cfg = self._cfg()
        url = (
            "https://api.bilibili.com/x/msgfeed/at"
            if kind == "at"
            else "https://api.bilibili.com/x/msgfeed/reply"
        )
        resp = await client.get(url, headers=self._headers("https://message.bilibili.com/"))
        if resp.status_code == 412:
            self._handle_bili_risk_code(412, f"msgfeed/{kind}")
            return []
        body = resp.json()
        code = int(body.get("code", -1))
        if code != 0:
            self._handle_bili_risk_code(code, f"msgfeed/{kind}")
            return []

        items = ((body.get("data") or {}).get("items")) or []
        cursor_ts = self._cursor_at_ts if kind == "at" else self._cursor_reply_ts
        allowed_oids = {str(x).strip() for x in (cfg.allowed_comment_oids or []) if str(x).strip()}
        owner_uid = str(cfg.owner_uid or "").strip()
        max_turns = max(1, int(cfg.max_turns_per_thread or 2))

        max_seen_ts = cursor_ts
        emitted: list[str] = []
        # 按时间正序处理，保证楼层先后自然
        for it in reversed(items):
            if not isinstance(it, dict):
                continue
            item_ts = int(it.get("at_time") or it.get("reply_time") or 0)
            if item_ts > max_seen_ts:
                max_seen_ts = item_ts
            # 游标是秒级低水位；同一秒内可能有多条通知，必须用持久 seen 集合去重，
            # 不能把 `<= cursor` 一律跳过，否则同秒后到的第二条会永久丢失。
            if cursor_ts > 0 and item_ts < cursor_ts:
                continue

            user = it.get("user") or {}
            sender_uid = str(user.get("mid") or "").strip()
            sender_name = str(user.get("nickname") or "").strip() or f"B站用户_{sender_uid[-4:]}"
            if not sender_uid or (my_uid and sender_uid == my_uid):
                continue

            detail = it.get("item") or {}
            subject_id = str(detail.get("subject_id") or "").strip()
            comment_type = int(detail.get("business_id") or detail.get("type") or 1)
            source_id = str(detail.get("source_id") or it.get("id") or "").strip()
            root_id = str(detail.get("root_id") or source_id or "").strip()
            target_id = str(detail.get("target_id") or source_id or "").strip()
            if not subject_id or not source_id:
                continue
            if allowed_oids and subject_id not in allowed_oids:
                continue

            ev_key = f"{kind}:{source_id}"
            if ev_key in self._seen_set:
                continue

            thread_key = f"{comment_type}:{subject_id}:{root_id}"
            if int(self._thread_turns.get(thread_key, 0)) >= max_turns:
                self._stats["blocked_by_thread_cap"] += 1
                await self._mark_seen(ev_key)
                self._log("info", f"单楼层熔断跳过 ({thread_key} 已回 {max_turns} 轮)")
                continue

            content = str(detail.get("source_content") or "").strip()
            if not content:
                await self._mark_seen(ev_key)
                continue

            title = str(detail.get("title") or "").strip()[:120]
            uri = str(detail.get("uri") or "").strip()
            root_content = str(detail.get("root_reply_content") or "").strip()[:240]
            parent_content = str(detail.get("target_reply_content") or "").strip()[:240]
            stream_id = f"bilibili:comment:{comment_type}:{subject_id}:{root_id}"

            thread_ctx = {
                "title": title,
                "source_url": uri,
                "root_comment": root_content,
                "parent_comment": parent_content,
                "oid": subject_id,
                "comment_type": comment_type,
                "root_rpid": root_id,
                "parent_rpid": source_id,
            }
            raw_meta = {
                "bili_kind": kind,
                "oid": subject_id,
                "comment_type": comment_type,
                "root_rpid": root_id,
                "parent_rpid": source_id,
                "target_rpid": target_id,
                "thread_key": thread_key,
                "title": title,
                "source_url": uri,
                "sender_name": sender_name,
                "trigger_text": content[:200],
            }
            ev = UnifiedMessageEvent(
                msg_id=f"bili_{kind}_{source_id}",
                stream_id=stream_id,
                platform="bilibili",
                chat_type="public_thread",
                chat_name=f"B站评论·{title[:22]}" if title else f"B站评论·{subject_id}",
                sender_uid=sender_uid,
                sender_name=sender_name,
                is_self=False,
                is_owner=bool(owner_uid and sender_uid == owner_uid),
                is_at_bot=(kind == "at"),
                content_text=content,
                raw_meta=raw_meta,
                trust_tier="public_square",
                thread_context=thread_ctx,
                created_at=(item_ts * 1000) if item_ts > 0 else int(time.time() * 1000),
            )
            if self.on_event is not None:
                await self.on_event(ev)
            # 先成功交给中央处理，再持久化已见标记；回调抛错时保留重试机会。
            await self._mark_seen(ev_key)
            self._stats["comments_ingested"] += 1
            emitted.append(ev.msg_id)

        if max_seen_ts > cursor_ts:
            if kind == "at":
                self._cursor_at_ts = max_seen_ts
                await self._save_kv("cursor_at_ts", str(max_seen_ts))
            else:
                self._cursor_reply_ts = max_seen_ts
                await self._save_kv("cursor_reply_ts", str(max_seen_ts))
        return emitted

    def _allowed_dm_uid_set(self) -> set[str]:
        cfg = self._cfg()
        owner_uid = str(cfg.owner_uid or "").strip()
        allowed_uids = {str(x).strip() for x in (cfg.allowed_dm_uids or []) if str(x).strip()}
        if owner_uid:
            allowed_uids.add(owner_uid)
        return allowed_uids

    async def _poll_dms(self, client: httpx.AsyncClient, *, my_uid: str) -> list[str]:
        cfg = self._cfg()
        owner_uid = str(cfg.owner_uid or "").strip()
        allowed_uids = self._allowed_dm_uid_set()
        # 安全兜底：若白名单完全为空且开启了互关/白名单保护，则不主动拉陌生私信以免风控
        if not allowed_uids and cfg.dm_mutual_only:
            return []

        resp = await client.get(
            "https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions",
            params={"session_type": 1, "group_fold": 1, "unfollow_fold": 1, "size": 15},
            headers=self._headers("https://message.bilibili.com/"),
        )
        if resp.status_code == 412:
            self._handle_bili_risk_code(412, "dm/get_sessions")
            return []
        body = resp.json()
        code = int(body.get("code", -1))
        if code != 0:
            self._handle_bili_risk_code(code, "dm/get_sessions")
            return []

        sessions = ((body.get("data") or {}).get("session_list")) or []
        max_dm_ts = self._cursor_dm_ts
        emitted: list[str] = []

        for sess in sessions:
            if not isinstance(sess, dict):
                continue
            talker_id = str(sess.get("talker_id") or "").strip()
            if not talker_id or (my_uid and talker_id == my_uid):
                continue
            if allowed_uids and talker_id not in allowed_uids:
                continue
            last_msg = sess.get("last_msg") or {}
            last_ts = int(last_msg.get("timestamp") or sess.get("session_ts") or 0)
            if last_ts > 10_000_000_000:
                last_ts = last_ts // 1_000_000  # 兼容微秒级 session_ts
            if self._cursor_dm_ts > 0 and last_ts < self._cursor_dm_ts:
                continue

            m_resp = await client.get(
                "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs",
                params={"talker_id": talker_id, "session_type": 1, "size": 10},
                headers=self._headers("https://message.bilibili.com/"),
            )
            if m_resp.status_code == 412:
                self._handle_bili_risk_code(412, "fetch_session_msgs")
                continue
            if m_resp.status_code != 200:
                continue
            try:
                m_body = m_resp.json()
            except Exception:
                continue
            if not isinstance(m_body, dict) or int(m_body.get("code", -1)) != 0:
                continue
            raw_msgs = ((m_body.get("data") or {}).get("messages")) or []
            for m in reversed(raw_msgs):
                if not isinstance(m, dict):
                    continue
                sender_uid = str(m.get("sender_uid") or "").strip()
                if not sender_uid or (my_uid and sender_uid == my_uid):
                    continue
                if allowed_uids and sender_uid not in allowed_uids:
                    continue
                mts = int(m.get("timestamp") or 0)
                if mts > max_dm_ts:
                    max_dm_ts = mts
                if self._cursor_dm_ts > 0 and mts < self._cursor_dm_ts:
                    continue
                msg_key = str(m.get("msg_key") or f"{sender_uid}_{mts}")
                ev_key = f"dm:{msg_key}"
                if ev_key in self._seen_set:
                    continue
                if int(m.get("msg_type") or 1) != 1:
                    await self._mark_seen(ev_key)
                    continue
                text = ""
                raw_c = m.get("content")
                if isinstance(raw_c, str):
                    try:
                        parsed = json.loads(raw_c)
                        text = str(parsed.get("content") or "").strip() if isinstance(parsed, dict) else raw_c.strip()
                    except Exception:
                        text = raw_c.strip()
                if not text:
                    await self._mark_seen(ev_key)
                    continue

                account_info = sess.get("account_info") or {}
                sender_name = str(account_info.get("name") or "").strip() or f"B站用户_{sender_uid[-4:]}"
                is_owner = bool(owner_uid and sender_uid == owner_uid)
                ev = UnifiedMessageEvent(
                    msg_id=f"bili_dm_{msg_key}",
                    stream_id=f"bilibili:private:{sender_uid}",
                    platform="bilibili",
                    chat_type="private",
                    chat_name=f"B站私信·{sender_name}",
                    sender_uid=sender_uid,
                    sender_name=sender_name,
                    is_self=False,
                    is_owner=is_owner,
                    is_at_bot=True,
                    content_text=text,
                    raw_meta={"talker_id": sender_uid, "msg_key": msg_key},
                    trust_tier="owner_private" if is_owner else "trusted_dm",
                    created_at=(mts * 1000) if mts > 0 else int(time.time() * 1000),
                )
                if self.on_event is not None:
                    await self.on_event(ev)
                # 同样在回调成功后再标已见，失败时下一轮至少可重投一次。
                await self._mark_seen(ev_key)
                self._stats["dms_ingested"] += 1
                emitted.append(ev.msg_id)

        if max_dm_ts > self._cursor_dm_ts:
            self._cursor_dm_ts = max_dm_ts
            await self._save_kv("cursor_dm_ts", str(max_dm_ts))
        return emitted

    # ------------------------------------------------------------------ 出站发送
    async def send_message(
        self,
        stream_id: str,
        text: str,
        reply_to_msg_id: str = "",
        mention_uid: str = "",
        *,
        meta: dict[str, Any] | None = None,
    ) -> DeliveryReceipt:
        await self._load_state()
        clean_text = str(text or "").strip()
        if not clean_text:
            return DeliveryReceipt(ok=False, error="empty_message")
        sess, csrf, my_uid = self._get_auth_info()
        if not sess or not csrf:
            return DeliveryReceipt(ok=False, error="bilibili_missing_login_or_csrf")

        sid = str(stream_id or "").strip()
        m = dict(meta or {})
        cfg = self._cfg()

        # 非审阅箱直发场景：加随机拟人延时（在拿锁前等待，不阻塞其他任务），避免秒回触发 B 站风控
        if not m.get("approved_from_outbox") and not m.get("skip_delay"):
            dmin = max(0, int(cfg.reply_delay_min_sec or 0))
            dmax = max(dmin, int(cfg.reply_delay_max_sec or dmin))
            if dmax > 0:
                await asyncio.sleep(random.uniform(dmin, dmax))

        # 串行化限流检查 + 实际外发 + 计数入账，杜绝并发发送越过小时/日限额
        async with self._send_lock:
            ok_rate, rate_reason = self._check_rate_limit()
            if not ok_rate:
                self._stats["blocked_by_rate_limit"] += 1
                self._log("warn", f"B 站外发触发限流保护：{rate_reason}")
                return DeliveryReceipt(ok=False, error=rate_reason)

            if sid.startswith("bilibili:comment:"):
                return await self._send_comment_reply(sid, clean_text, csrf=csrf, meta=m)
            if sid.startswith("bilibili:private:"):
                receiver_uid = sid.split(":", 2)[2]
                return await self._send_dm(receiver_uid, clean_text, csrf=csrf, my_uid=my_uid)
            return DeliveryReceipt(ok=False, error=f"unsupported_bilibili_stream:{sid}")

    async def _send_comment_reply(
        self,
        stream_id: str,
        text: str,
        *,
        csrf: str,
        meta: dict[str, Any],
    ) -> DeliveryReceipt:
        # stream_id 格式: bilibili:comment:<type>:<oid>:<root_rpid>
        parts = stream_id.split(":")
        ctype = int(meta.get("comment_type") or (parts[2] if len(parts) > 2 and parts[2].isdigit() else 1))
        oid = str(meta.get("oid") or (parts[3] if len(parts) > 3 else "")).strip()
        root_rpid = str(meta.get("root_rpid") or (parts[4] if len(parts) > 4 else "")).strip()
        parent_rpid = str(meta.get("parent_rpid") or root_rpid).strip()
        if not oid:
            return DeliveryReceipt(ok=False, error="missing_bilibili_oid")

        thread_key = str(meta.get("thread_key") or f"{ctype}:{oid}:{root_rpid}")
        max_turns = max(1, int(self._cfg().max_turns_per_thread or 2))
        if not meta.get("approved_from_outbox") and int(self._thread_turns.get(thread_key, 0)) >= max_turns:
            self._stats["blocked_by_thread_cap"] += 1
            return DeliveryReceipt(ok=False, error=f"thread_turn_cap({max_turns})")

        clipped = text[: self.capabilities.max_reply_chars].strip()
        payload = {
            "type": ctype,
            "oid": oid,
            "root": root_rpid,
            "parent": parent_rpid,
            "message": clipped,
            "plat": 1,
            "csrf": csrf,
        }
        async with self._make_client() as client:
            resp = await client.post(
                "https://api.bilibili.com/x/v2/reply/add",
                data=payload,
                headers=self._headers("https://www.bilibili.com/"),
            )
            if resp.status_code == 412:
                self._handle_bili_risk_code(412, "reply/add")
                return DeliveryReceipt(ok=False, error="bilibili_http_412", retcode=412)
            if resp.status_code != 200:
                return DeliveryReceipt(ok=False, error=f"bilibili_http_{resp.status_code}", retcode=resp.status_code)
            try:
                body = resp.json()
            except Exception:
                return DeliveryReceipt(ok=False, error="bilibili_invalid_json", retcode=resp.status_code)
            code = int(body.get("code", -1))
            if code != 0:
                self._handle_bili_risk_code(code, "reply/add")
                return DeliveryReceipt(
                    ok=False,
                    error=f"bilibili_reply_code={code}:{str(body.get('message') or '')[:80]}",
                    retcode=code,
                )
            rpid = str(((body.get("data") or {}).get("rpid_str")) or ((body.get("data") or {}).get("rpid")) or "")
            await self._record_sent_ts(thread_key=thread_key)
            self._stats["replies_sent"] += 1

            # 单向经历回流：把在 B 站公开评论区的见闻脱敏写入 day_stream，绝不反向泄密
            if self.day_stream is not None and bool(self._cfg().push_highlights_to_day_stream):
                title = str(meta.get("title") or "").strip()[:50]
                note = f"在B站《{title}》评论区回了一句：{clipped[:60]}" if title else f"在B站评论区回了一句：{clipped[:60]}"
                try:
                    self.day_stream.append(
                        kind="explore",
                        text=note,
                        source_stream="autonomy:self",
                        visibility="public_safe",
                    )
                except Exception:
                    pass
            return DeliveryReceipt(ok=True, message_id=f"bili_rpid_{rpid}" if rpid else f"bili_sent_{uuid.uuid4().hex[:8]}", retcode=0)

    async def _send_dm(
        self,
        receiver_uid: str,
        text: str,
        *,
        csrf: str,
        my_uid: str,
    ) -> DeliveryReceipt:
        if not receiver_uid or not receiver_uid.isdigit():
            return DeliveryReceipt(ok=False, error="invalid_bilibili_receiver_uid")
        if not my_uid or not my_uid.isdigit():
            return DeliveryReceipt(ok=False, error="missing_bilibili_self_uid")
        # 出站私信与入站轮询保持同一套白名单门禁，禁止向未授权陌生 UID 发私信
        cfg = self._cfg()
        allowed_uids = self._allowed_dm_uid_set()
        if allowed_uids:
            if receiver_uid not in allowed_uids:
                self._log("warn", "B 站出站私信拦截：目标不在 allowed_dm_uids / owner_uid 白名单中")
                return DeliveryReceipt(ok=False, error="dm_recipient_not_in_whitelist")
        elif cfg.dm_mutual_only:
            self._log("warn", "B 站出站私信拦截：白名单为空且开启了私信保护")
            return DeliveryReceipt(ok=False, error="dm_whitelist_empty")
        payload = {
            "msg[sender_uid]": my_uid,
            "msg[receiver_id]": receiver_uid,
            "msg[receiver_type]": 1,
            "msg[msg_type]": 1,
            "msg[msg_status]": 0,
            "msg[content]": json.dumps({"content": text[:800]}, ensure_ascii=False),
            "msg[timestamp]": int(time.time()),
            "msg[new_face_version]": 0,
            "msg[dev_id]": self._dev_id,
            "from_firework": 0,
            "build": 0,
            "mobi_app": "web",
            "csrf_token": csrf,
            "csrf": csrf,
        }
        async with self._make_client() as client:
            resp = await client.post(
                "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg",
                data=payload,
                headers=self._headers("https://message.bilibili.com/"),
            )
            if resp.status_code == 412:
                self._handle_bili_risk_code(412, "dm/send_msg")
                return DeliveryReceipt(ok=False, error="bilibili_http_412", retcode=412)
            if resp.status_code != 200:
                return DeliveryReceipt(ok=False, error=f"bilibili_http_{resp.status_code}", retcode=resp.status_code)
            try:
                body = resp.json()
            except Exception:
                return DeliveryReceipt(ok=False, error="bilibili_invalid_json", retcode=resp.status_code)
            code = int(body.get("code", -1))
            if code != 0:
                self._handle_bili_risk_code(code, "dm/send_msg")
                return DeliveryReceipt(
                    ok=False,
                    error=f"bilibili_dm_code={code}:{str(body.get('message') or '')[:80]}",
                    retcode=code,
                )
            msg_key = str(((body.get("data") or {}).get("msg_key")) or "")
            await self._record_sent_ts()
            self._stats["dms_sent"] += 1
            return DeliveryReceipt(
                ok=True,
                message_id=f"bili_dm_{msg_key}" if msg_key else f"bili_dm_{uuid.uuid4().hex[:8]}",
                retcode=0,
            )
