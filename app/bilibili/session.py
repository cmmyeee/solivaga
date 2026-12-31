"""Shared Bilibili login/session, headers, WBI, ticket and risk helpers."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from app.config import ConfigManager, normalize_proxy_url

BILIBILI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_RISK_ERROR_RE = re.compile(r"(?:http=412|code=-(?:352|412|799|401))(?:$|[;\s,])")
SPACE_WBI_FINGERPRINT = {
    "platform": "web",
    "web_location": "1550101",
    "dm_img_list": "[]",
    "dm_img_str": "V2ViR0wgMS4w",
    "dm_cover_img_str": "QU5HTEUgT3Blbkds",
    "dm_img_inter": '{"ds":[],"wh":[0,0],"of":[]}',
}


def is_bilibili_risk_error(err: str) -> bool:
    return bool(_RISK_ERROR_RE.search(str(err or "")))


def origin_from_referer(referer: str) -> str:
    try:
        parsed = urlparse(str(referer or ""))
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return "https://www.bilibili.com"


def get_mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def sign_wbi_params(params: dict[str, Any], img_key: str, sub_key: str) -> dict[str, Any]:
    mixin_key = get_mixin_key(img_key + sub_key)
    signed = {k: v for k, v in params.items()}
    signed["wts"] = int(time.time())
    items = sorted(signed.items())
    filtered = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in items}
    query = urlencode(filtered)
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


class BilibiliSession:
    """One per runtime: shared by Bilibili tools and the Bilibili channel adapter."""

    def __init__(self, config: ConfigManager, auth_manager: Any = None) -> None:
        self.config = config
        self.auth_manager = auth_manager
        self.wbi_cache: dict[str, Any] = {
            "img_key": "", "sub_key": "", "expires": 0.0,
            "buvid3": "", "buvid4": "", "b_nut": "",
            "bili_ticket": "", "ticket_expires": 0.0, "ticket_retry_at": 0.0,
        }
        self._wbi_lock = asyncio.Lock()
        self._auth_fingerprint: tuple[int, str, str] | None = None
        self._last_sessdata: str | None = None

    def invalidate_auth_cache(self) -> None:
        """Clear account-bound WBI/ticket caches after login, cookie import, or logout."""
        self.wbi_cache["img_key"] = ""
        self.wbi_cache["sub_key"] = ""
        self.wbi_cache["expires"] = 0.0
        self.wbi_cache["bili_ticket"] = ""
        self.wbi_cache["ticket_expires"] = 0.0
        self.wbi_cache["ticket_retry_at"] = 0.0
        self._auth_fingerprint = None
        self._last_sessdata = None

    def _sync_auth_cache(self, sess: str, bili_jct: str, dede_uid: str) -> None:
        rev = int(getattr(self.auth_manager, "auth_revision", 0) or 0)
        account_fp = (rev, bili_jct, dede_uid)
        if self._auth_fingerprint is not None and account_fp != self._auth_fingerprint:
            self.invalidate_auth_cache()
        elif self._last_sessdata is not None and sess != self._last_sessdata:
            self.wbi_cache["bili_ticket"] = ""
            self.wbi_cache["ticket_expires"] = 0.0
            self.wbi_cache["ticket_retry_at"] = 0.0
        self._auth_fingerprint = account_fp
        self._last_sessdata = sess

    def _auth_cookies(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.auth_manager is not None:
            try:
                raw = self.auth_manager.get_cookies_dict()
                if isinstance(raw, dict):
                    for key, value in raw.items():
                        if value not in (None, ""):
                            out[str(key).lower()] = str(value)
            except Exception:
                pass
        if "sessdata" not in out and self.auth_manager is not None:
            try:
                sess = self.auth_manager.get_sessdata()
                if sess:
                    out["sessdata"] = str(sess)
            except Exception:
                pass
        return out

    def cookie_map(self) -> dict[str, str]:
        auth_cookies = self._auth_cookies()
        out: dict[str, str] = {}
        sess = str(self.config.app.plugins.bilibili.sessdata or auth_cookies.get("sessdata") or "")
        bili_jct = auth_cookies.get("bili_jct", "")
        dede_uid = auth_cookies.get("dedeuserid", "")
        self._sync_auth_cache(sess, bili_jct, dede_uid)
        if sess:
            out["SESSDATA"] = sess
        if bili_jct:
            out["bili_jct"] = bili_jct
        if dede_uid:
            out["DedeUserID"] = dede_uid
        for name in ("buvid3", "buvid4", "b_nut", "bili_ticket"):
            value = self.wbi_cache.get(name)
            if value:
                out[name] = str(value)
        return out

    def auth_info(self) -> tuple[str, str, str]:
        cookies = self.cookie_map()
        return (
            str(cookies.get("SESSDATA") or ""),
            str(cookies.get("bili_jct") or ""),
            str(cookies.get("DedeUserID") or ""),
        )

    def headers(self, referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        h = {
            "User-Agent": BILIBILI_USER_AGENT,
            "Referer": referer,
            "Origin": origin_from_referer(referer),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        cookies = [f"{name}={value}" for name, value in self.cookie_map().items()]
        if cookies:
            h["Cookie"] = "; ".join(cookies)
        return h

    def client(self) -> httpx.AsyncClient:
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

    async def ensure_wbi(self, client: httpx.AsyncClient) -> tuple[str, str]:
        self.cookie_map()
        now = time.time()
        cache = self.wbi_cache
        if cache["img_key"] and cache["sub_key"] and now < cache["expires"]:
            return cache["img_key"], cache["sub_key"]
        async with self._wbi_lock:
            self.cookie_map()
            now = time.time()
            if cache["img_key"] and cache["sub_key"] and now < cache["expires"]:
                return cache["img_key"], cache["sub_key"]
            if not cache["buvid3"] or not cache["buvid4"]:
                try:
                    spi = await client.get("https://api.bilibili.com/x/frontend/finger/spi", headers=self.headers())
                    body = spi.json() if spi.status_code == 200 else {}
                    data = body.get("data") if isinstance(body, dict) else {}
                    b3 = str((data or {}).get("b_3") or "")
                    b4 = str((data or {}).get("b_4") or "")
                    if spi.status_code == 200 and body.get("code") == 0 and b3:
                        cache["buvid3"] = b3
                        if b4:
                            cache["buvid4"] = b4
                        cache["b_nut"] = str(int(time.time()))
                except Exception:
                    pass
                if not cache["buvid3"]:
                    try:
                        buv = await client.get("https://api.bilibili.com/x/web-frontend/getbuvid", headers=self.headers())
                        if buv.status_code == 200:
                            cache["buvid3"] = str(((buv.json().get("data") or {}).get("buvid") or ""))
                    except Exception:
                        pass
            now = time.time()
            ticket_expires = float(cache.get("ticket_expires") or 0.0)
            if not cache.get("bili_ticket") or now >= ticket_expires:
                if cache.get("bili_ticket") and now >= ticket_expires:
                    cache["bili_ticket"] = ""
                if now >= float(cache.get("ticket_retry_at") or 0.0):
                    try:
                        ts = int(time.time())
                        csrf = self.cookie_map().get("bili_jct", "")
                        hexsign = hmac.new(
                            b"XgwSnGZ1p", f"ts{ts}".encode("utf-8"), hashlib.sha256,
                        ).hexdigest()
                        ticket_resp = await client.post(
                            "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
                            params={
                                "key_id": "ec02", "context[ts]": str(ts),
                                "csrf": csrf, "hexsign": hexsign,
                            },
                            headers=self.headers(),
                        )
                        ticket_body = ticket_resp.json() if ticket_resp.status_code == 200 else {}
                        ticket_data = ticket_body.get("data") if isinstance(ticket_body, dict) else {}
                        ticket = str((ticket_data or {}).get("ticket") or "")
                        if ticket_resp.status_code == 200 and ticket_body.get("code") == 0 and ticket:
                            try:
                                ttl = int((ticket_data or {}).get("ttl") or 43200)
                            except (TypeError, ValueError):
                                ttl = 43200
                            ttl = max(300, min(86400, ttl))
                            cache["bili_ticket"] = ticket
                            cache["ticket_expires"] = time.time() + ttl
                            cache["ticket_retry_at"] = 0.0
                        else:
                            cache["ticket_retry_at"] = time.time() + 300.0
                    except Exception:
                        cache["ticket_retry_at"] = time.time() + 300.0
            nav = await client.get("https://api.bilibili.com/x/web-interface/nav", headers=self.headers())
            data = nav.json().get("data") or {}
            wbi = data.get("wbi_img") or {}
            img_url = str(wbi.get("img_url") or "")
            sub_url = str(wbi.get("sub_url") or "")
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0] if img_url else ""
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0] if sub_url else ""
            cache["img_key"] = img_key
            cache["sub_key"] = sub_key
            cache["expires"] = time.time() + 300.0
            return img_key, sub_key
