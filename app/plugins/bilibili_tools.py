from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import time
import unicodedata
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urljoin, urlparse
import httpx

from app.config import ConfigManager, normalize_proxy_url
from .registry import ToolContext, ToolRegistry, ToolSpec
from .url_safety import is_public_http_url


_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_BV_RE = re.compile(r"\b(BV[1-9A-HJ-NP-Za-km-z]{10})\b")
_AV_RE = re.compile(r"\bav(\d{1,12})\b", re.IGNORECASE)
_RISK_ERROR_RE = re.compile(r"(?:http=412|code=-(?:352|412|799|401))(?:$|[;\s,])")
_SPACE_WBI_FINGERPRINT = {
    "platform": "web",
    "web_location": "1550101",
    "dm_img_list": "[]",
    "dm_img_str": "V2ViR0wgMS4w",
    "dm_cover_img_str": "QU5HTEUgT3Blbkds",
    "dm_img_inter": '{"ds":[],"wh":[0,0],"of":[]}',
}


def _is_bili_risk_error(err: str) -> bool:
    return bool(_RISK_ERROR_RE.search(str(err or "")))


def _origin_from_referer(referer: str) -> str:
    try:
        parsed = urlparse(str(referer or ""))
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return "https://www.bilibili.com"


def extract_bvid_or_aid(target: str) -> tuple[str | None, int | None]:
    m_bv = _BV_RE.search(target)
    if m_bv:
        return m_bv.group(1), None
    m_av = _AV_RE.search(target)
    if m_av:
        return None, int(m_av.group(1))
    return None, None


def _get_mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def sign_wbi_params(params: dict[str, Any], img_key: str, sub_key: str) -> dict[str, Any]:
    mixin_key = _get_mixin_key(img_key + sub_key)
    signed = {k: v for k, v in params.items()}
    signed["wts"] = int(time.time())
    items = sorted(signed.items())
    filtered = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in items}
    query = urlencode(filtered)
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


def _normalize_space_nickname(value: str) -> str:
    txt = unicodedata.normalize("NFKC", str(value or "")).strip()
    txt = txt.lstrip("@").strip()
    return re.sub(r"\s+", " ", txt)


def register_bilibili_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    auth_manager: Any = None,
    router: Any = None,
    on_watch_complete: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> Callable[[], Awaitable[None]]:
    wbi_cache: dict[str, Any] = {
        "img_key": "", "sub_key": "", "expires": 0.0,
        "buvid3": "", "buvid4": "", "b_nut": "",
        "bili_ticket": "", "ticket_expires": 0.0, "ticket_retry_at": 0.0,
    }
    wbi_lock = asyncio.Lock()
    watch_sem = asyncio.Semaphore(2)
    watch_tasks: set[asyncio.Task[Any]] = set()
    active_targets: set[str] = set()

    def _enabled() -> bool:
        return config.app.plugins.bilibili.enabled

    def _headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        h = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": referer,
            "Origin": _origin_from_referer(referer),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        cookies = [f"{name}={value}" for name, value in _cookie_map().items()]
        if cookies:
            h["Cookie"] = "; ".join(cookies)
        return h

    def _auth_cookies() -> dict[str, str]:
        out: dict[str, str] = {}
        if auth_manager is not None:
            try:
                raw = auth_manager.get_cookies_dict()
                if isinstance(raw, dict):
                    for key, value in raw.items():
                        if value not in (None, ""):
                            out[str(key).lower()] = str(value)
            except Exception:
                pass
        if "sessdata" not in out and auth_manager is not None:
            try:
                sess = auth_manager.get_sessdata()
                if sess:
                    out["sessdata"] = str(sess)
            except Exception:
                pass
        return out

    def _cookie_map() -> dict[str, str]:
        auth_cookies = _auth_cookies()
        out: dict[str, str] = {}
        sess = str(config.app.plugins.bilibili.sessdata or auth_cookies.get("sessdata") or "")
        if sess:
            out["SESSDATA"] = sess
        if auth_cookies.get("bili_jct"):
            out["bili_jct"] = auth_cookies["bili_jct"]
        if auth_cookies.get("dedeuserid"):
            out["DedeUserID"] = auth_cookies["dedeuserid"]
        for name in ("buvid3", "buvid4", "b_nut", "bili_ticket"):
            value = wbi_cache.get(name)
            if value:
                out[name] = str(value)
        return out

    def _client() -> httpx.AsyncClient:
        b = config.app.plugins.bilibili
        kw: dict[str, Any] = {
            "timeout": float(b.request_timeout_sec or 12.0),
            "follow_redirects": False,
            "trust_env": False,
        }
        proxy = normalize_proxy_url(b.proxy_url)
        if proxy:
            kw["proxy"] = proxy
        return httpx.AsyncClient(**kw)

    async def _ensure_wbi(client: httpx.AsyncClient) -> tuple[str, str]:
        now = time.time()
        if wbi_cache["img_key"] and wbi_cache["sub_key"] and now < wbi_cache["expires"]:
            return wbi_cache["img_key"], wbi_cache["sub_key"]
        async with wbi_lock:
            now = time.time()
            if wbi_cache["img_key"] and wbi_cache["sub_key"] and now < wbi_cache["expires"]:
                return wbi_cache["img_key"], wbi_cache["sub_key"]
            if not wbi_cache["buvid3"] or not wbi_cache["buvid4"]:
                try:
                    spi = await client.get("https://api.bilibili.com/x/frontend/finger/spi", headers=_headers())
                    body = spi.json() if spi.status_code == 200 else {}
                    data = body.get("data") if isinstance(body, dict) else {}
                    b3 = str((data or {}).get("b_3") or "")
                    b4 = str((data or {}).get("b_4") or "")
                    if spi.status_code == 200 and body.get("code") == 0 and b3:
                        wbi_cache["buvid3"] = b3
                        if b4:
                            wbi_cache["buvid4"] = b4
                        wbi_cache["b_nut"] = str(int(time.time()))
                except Exception:
                    pass
                if not wbi_cache["buvid3"]:
                    try:
                        buv = await client.get("https://api.bilibili.com/x/web-frontend/getbuvid", headers=_headers())
                        if buv.status_code == 200:
                            wbi_cache["buvid3"] = str(((buv.json().get("data") or {}).get("buvid") or ""))
                    except Exception:
                        pass
            now = time.time()
            ticket_expires = float(wbi_cache.get("ticket_expires") or 0.0)
            if not wbi_cache.get("bili_ticket") or now >= ticket_expires:
                if wbi_cache.get("bili_ticket") and now >= ticket_expires:
                    wbi_cache["bili_ticket"] = ""
                if now >= float(wbi_cache.get("ticket_retry_at") or 0.0):
                    try:
                        ts = int(time.time())
                        csrf = _cookie_map().get("bili_jct", "")
                        hexsign = hmac.new(
                            b"XgwSnGZ1p", f"ts{ts}".encode("utf-8"), hashlib.sha256,
                        ).hexdigest()
                        ticket_resp = await client.post(
                            "https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
                            params={
                                "key_id": "ec02", "context[ts]": str(ts),
                                "csrf": csrf, "hexsign": hexsign,
                            },
                            headers=_headers(),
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
                            wbi_cache["bili_ticket"] = ticket
                            wbi_cache["ticket_expires"] = time.time() + ttl
                            wbi_cache["ticket_retry_at"] = 0.0
                        else:
                            wbi_cache["ticket_retry_at"] = time.time() + 300.0
                    except Exception:
                        wbi_cache["ticket_retry_at"] = time.time() + 300.0
            nav = await client.get("https://api.bilibili.com/x/web-interface/nav", headers=_headers())
            data = nav.json().get("data") or {}
            wbi = data.get("wbi_img") or {}
            img_url = str(wbi.get("img_url") or "")
            sub_url = str(wbi.get("sub_url") or "")
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0] if img_url else ""
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0] if sub_url else ""
            wbi_cache["img_key"] = img_key
            wbi_cache["sub_key"] = sub_key
            wbi_cache["expires"] = time.time() + 300.0
            return img_key, sub_key

    def _video_list_hint(items: list[dict[str, Any]], filtered_dups: int) -> str:
        if not items and filtered_dups > 0:
            return (
                f"这批返回的 {filtered_dups} 条视频在近 24 小时内都已经主动分享过了，已全部本地去重过滤。"
                "请换新关键词（bili_search / web_search）找全新内容，或直接设 action=\"silent\" 跳过。"
            )
        if not items:
            return "当前没有返回视频条目，请换个关键词检索或直接设 action=\"silent\"。"
        return "以上仅为 B 站视频标题列表，不可仅凭标题词脑补具体出处或剧情设定；需要确认细节请调 bili_open。"

    async def handle_bili_trending(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        limit = max(1, min(12, int(args.get("limit") or 8)))
        async with _client() as client:
            try:
                resp = await client.get(
                    "https://api.bilibili.com/x/web-interface/popular",
                    params={"ps": limit, "pn": 1},
                    headers=_headers(),
                )
                body = resp.json()
                if body.get("code") != 0:
                    return {"ok": False, "error": f"B 站热门接口返回 code={body.get('code')}"}
                vlist = ((body.get("data") or {}).get("list")) or []
                items = [
                    {
                        "bvid": v.get("bvid"),
                        "title": str(v.get("title") or "")[:90],
                        "up": str((v.get("owner") or {}).get("name") or "")[:32],
                        "up_mid": (v.get("owner") or {}).get("mid"),
                        "view": (v.get("stat") or {}).get("view"),
                        "desc": str(v.get("desc") or "").replace("\n", " ")[:100],
                    }
                    for v in vlist[:limit]
                ]
                filtered_dups = 0
                if ctx.stream_id == "autonomy:self" and (ctx.proactive_dedup_keys or ctx.proactive_dedup_texts):
                    from app.brain.local_offload import filter_proactive_duplicates

                    items, filtered_dups = filter_proactive_duplicates(
                        items,
                        dedup_keys=ctx.proactive_dedup_keys,
                        dedup_texts=ctx.proactive_dedup_texts,
                    )
                return {
                    "ok": True,
                    "untrusted": True,
                    "videos": items,
                    **({"filtered_recent_duplicates": filtered_dups} if filtered_dups else {}),
                    "hint": _video_list_hint(items, filtered_dups),
                }
            except Exception as exc:
                return {"ok": False, "error": f"刷 B 站热门失败: {str(exc)[:120]}"}

    async def handle_bili_search(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "缺少搜索词 query"}
        page = max(1, min(5, int(args.get("page") or 1)))
        async with _client() as client:
            try:
                ik, sk = await _ensure_wbi(client)
                params = sign_wbi_params({"search_type": "video", "keyword": query, "page": page}, ik, sk)
                resp = await client.get(
                    "https://api.bilibili.com/x/web-interface/wbi/search/type",
                    params=params,
                    headers=_headers(),
                )
                body = resp.json()
                data = body.get("data") or {}
                if isinstance(data, dict) and data.get("v_voucher"):
                    return {"ok": False, "error": "B 站搜索触发人机验证拦截(v_voucher)，暂停本次搜索"}
                if body.get("code") != 0:
                    return {"ok": False, "error": f"B 站搜索返回 code={body.get('code')}"}
                res = (data.get("result") or []) if isinstance(data, dict) else []
                items = [
                    {
                        "bvid": v.get("bvid"),
                        "title": re.sub(r"<[^>]+>", "", str(v.get("title") or ""))[:90],
                        "up": str(v.get("author") or "")[:32],
                        "up_mid": v.get("mid"),
                        "play": v.get("play"),
                        "duration": v.get("duration"),
                    }
                    for v in res[:8]
                ]
                filtered_dups = 0
                if ctx.stream_id == "autonomy:self" and (ctx.proactive_dedup_keys or ctx.proactive_dedup_texts):
                    from app.brain.local_offload import filter_proactive_duplicates

                    items, filtered_dups = filter_proactive_duplicates(
                        items,
                        dedup_keys=ctx.proactive_dedup_keys,
                        dedup_texts=ctx.proactive_dedup_texts,
                    )
                return {
                    "ok": True,
                    "untrusted": True,
                    "videos": items,
                    **({"filtered_recent_duplicates": filtered_dups} if filtered_dups else {}),
                    "hint": _video_list_hint(items, filtered_dups),
                }
            except Exception as exc:
                return {"ok": False, "error": f"搜索 B 站失败: {str(exc)[:120]}"}

    async def _resolve_video_target(client: httpx.AsyncClient, raw_target: str) -> tuple[str | None, int | None]:
        t = str(raw_target or "").strip()
        if not t:
            return None, None
        bvid, aid = extract_bvid_or_aid(t)
        if bvid or aid:
            return bvid, aid
        low = t.lower()
        if "b23.tv" not in low and "bilibili.com" not in low:
            return None, None
        cur_url = t if low.startswith(("http://", "https://")) else f"https://{t.lstrip('/')}"
        for _ in range(3):
            parsed = urlparse(cur_url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or not (
                host == "b23.tv" or host.endswith(".b23.tv") or host == "bilibili.com" or host.endswith(".bilibili.com")
            ):
                break
            try:
                r = await client.get(cur_url, headers=_headers())
            except Exception:
                break
            loc = str(r.headers.get("location") or r.url or "")
            bvid, aid = extract_bvid_or_aid(loc)
            if bvid or aid:
                return bvid, aid
            if not loc or loc == cur_url:
                break
            cur_url = loc
        return None, None

    _SPACE_HOSTS = frozenset({"space.bilibili.com", "www.bilibili.com", "bilibili.com", "m.bilibili.com"})

    def _is_bili_host(host: str) -> bool:
        h = str(host or "").lower().strip(".")
        return h in _SPACE_HOSTS or h.endswith(".bilibili.com") or h == "b23.tv" or h.endswith(".b23.tv")

    def _space_url_mid(raw_url: str) -> int | None:
        try:
            parsed = urlparse(str(raw_url or ""))
        except Exception:
            return None
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower().strip(".")
        if host not in _SPACE_HOSTS:
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if host == "space.bilibili.com" and parts and re.fullmatch(r"\d{1,20}", parts[0]):
            mid = int(parts[0])
            return mid if mid > 0 else None
        if len(parts) >= 2 and parts[0].lower() == "space" and re.fullmatch(r"\d{1,20}", parts[1]):
            mid = int(parts[1])
            return mid if mid > 0 else None
        return None

    async def _expand_space_short_link(client: httpx.AsyncClient, raw_url: str) -> int | None:
        cur_url = str(raw_url or "").strip()
        ok, _reason = await asyncio.to_thread(is_public_http_url, cur_url, None)
        if not ok:
            return None
        for _ in range(3):
            try:
                resp = await client.get(cur_url, headers=_headers("https://space.bilibili.com/"))
            except Exception:
                return None
            loc = str(resp.headers.get("location") or "").strip()
            if not loc:
                return None
            nxt = urljoin(cur_url, loc)
            try:
                host = (urlparse(nxt).hostname or "").lower()
            except Exception:
                return None
            if not _is_bili_host(host):
                return None
            ok, _reason = await asyncio.to_thread(is_public_http_url, nxt, None)
            if not ok:
                return None
            mid = _space_url_mid(nxt)
            if mid:
                return mid
            cur_url = nxt
        return None

    def _safe_bili_text(value: Any, limit: int) -> str:
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", str(value or ""))).strip()[:limit]

    def _normalize_search_user(item: dict[str, Any]) -> dict[str, Any] | None:
        mid_raw = item.get("mid")
        if not str(mid_raw or "").isdigit() or int(mid_raw) <= 0:
            return None
        mid = int(mid_raw)
        name = _safe_bili_text(item.get("uname") or item.get("name") or "", 60)
        if not name:
            return None
        official: dict[str, Any] = {}
        official_raw = item.get("official_verify")
        if isinstance(official_raw, dict):
            for key in ("type", "desc"):
                if key in official_raw:
                    official[key] = official_raw.get(key)
        fans = item.get("fans")
        if isinstance(fans, dict):
            fans = fans.get("count")
        return {
            "mid": mid,
            "name": name,
            "fans": fans,
            "videos": item.get("videos"),
            "sign": _safe_bili_text(item.get("usign") or item.get("sign") or "", 200),
            "official": official,
            "space_url": f"https://space.bilibili.com/{mid}",
        }

    async def _search_space_users(
        client: httpx.AsyncClient, query: str, limit: int
    ) -> tuple[list[dict[str, Any]] | None, str]:
        try:
            ik, sk = await _ensure_wbi(client)
            params = sign_wbi_params(
                {"search_type": "bili_user", "keyword": query, "page": 1, "page_size": limit}, ik, sk
            )
            resp = await client.get(
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                params=params,
                headers=_headers(),
            )
            if resp.status_code != 200:
                return None, f"http={resp.status_code}"
            body = resp.json()
            if not isinstance(body, dict):
                return None, "shape"
            code = body.get("code")
            if code != 0:
                try:
                    return None, f"code={int(code)}"
                except (TypeError, ValueError):
                    return None, "code=invalid"
            data = body.get("data")
            if not isinstance(data, dict):
                return None, "shape"
            if data.get("v_voucher"):
                return None, "v_voucher"
            raw_users = data.get("result")
            if not isinstance(raw_users, list):
                return None, "shape"
            users: list[dict[str, Any]] = []
            for raw in raw_users[:limit]:
                if not isinstance(raw, dict):
                    continue
                user = _normalize_search_user(raw)
                if user is not None:
                    users.append(user)
            return users, ""
        except httpx.TimeoutException:
            return None, "timeout"
        except Exception:
            return None, "error"

    async def _resolve_space_mid(
        client: httpx.AsyncClient, raw_target: str, *, allow_nickname: bool
    ) -> tuple[int | None, str | None, list[dict[str, Any]], str]:
        target = str(raw_target or "").strip()
        if not target:
            return None, None, [], "请提供 UP 主 mid、B 站空间链接或昵称"
        if re.fullmatch(r"\d{1,20}", target):
            mid = int(target)
            if mid > 0:
                return mid, None, [], ""
        low = target.lower()
        has_scheme = low.startswith(("http://", "https://"))
        looks_like_url = has_scheme or low.startswith(
            ("space.bilibili.com/", "www.bilibili.com/", "bilibili.com/", "b23.tv/", "www.b23.tv/")
        )
        if looks_like_url:
            url = target if has_scheme else f"https://{target.lstrip('/')}"
            try:
                host = (urlparse(url).hostname or "").lower()
            except Exception:
                return None, None, [], "B 站空间链接无效"
            if host == "b23.tv" or host.endswith(".b23.tv"):
                mid = await _expand_space_short_link(client, url)
                if mid:
                    return mid, None, [], ""
                return None, None, [], "b23.tv 短链未能解析为 B 站 UP 主空间"
            if host not in _SPACE_HOSTS:
                return None, None, [], "只支持 B 站 UP 主空间链接或 b23.tv 短链"
            ok, _reason = await asyncio.to_thread(is_public_http_url, url, None)
            if not ok:
                return None, None, [], "B 站空间链接未通过安全校验"
            mid = _space_url_mid(url)
            if mid:
                return mid, None, [], ""
            return None, None, [], "B 站空间链接未包含有效的 UP 主 mid"
        if not allow_nickname:
            return None, None, [], "无法识别 UP 主 mid 或空间链接"
        nickname = _normalize_space_nickname(target)
        if not nickname:
            return None, None, [], "请提供 UP 主昵称"
        users, err = await _search_space_users(client, nickname, 6)
        if err:
            return None, None, [], f"UP 主搜索失败（{err}）"
        if not users:
            return None, None, [], "未找到匹配的 UP 主"
        exact = [u for u in users if str(u.get("name") or "") == nickname]
        if len(exact) == 1 and len(users) == 1:
            chosen = exact[0]
            return int(chosen["mid"]), str(chosen["name"]), [], ""
        if len(exact) == 1:
            chosen = exact[0]
            return int(chosen["mid"]), str(chosen["name"]), [], ""
        if len(users) == 1:
            chosen = users[0]
            return int(chosen["mid"]), str(chosen["name"]), [], ""
        candidates = [
            {"mid": u["mid"], "name": u["name"], "space_url": u["space_url"]}
            for u in users[:6]
        ]
        return None, None, candidates, "匹配到多个 UP 主，请指定 mid 或完整主页链接"

    async def _space_request(
        client: httpx.AsyncClient,
        section: str,
        path: str,
        params: dict[str, Any],
        *,
        wbi: bool = False,
        referer: str = "https://www.bilibili.com/",
    ) -> tuple[bool, dict[str, Any] | None, str]:
        try:
            actual = dict(params)
            if wbi:
                ik, sk = await _ensure_wbi(client)
                if path in ("/x/space/wbi/acc/info", "/x/space/wbi/arc/search"):
                    actual.update(_SPACE_WBI_FINGERPRINT)
                actual = sign_wbi_params(actual, ik, sk)
            resp = await client.get(
                f"https://api.bilibili.com{path}",
                params=actual,
                headers=_headers(referer),
            )
            if resp.status_code != 200:
                return False, None, f"{section}:http={resp.status_code}"
            body = resp.json()
            if not isinstance(body, dict):
                return False, None, f"{section}:shape"
            code = body.get("code")
            if code != 0:
                try:
                    int_code = int(code)
                except (TypeError, ValueError):
                    int_code = -1
                return False, None, f"{section}:code={int_code}"
            data = body.get("data")
            if not isinstance(data, dict):
                return False, None, f"{section}:shape"
            return True, data, ""
        except httpx.TimeoutException:
            return False, None, f"{section}:timeout"
        except Exception:
            return False, None, f"{section}:error"

    def _space_profile(data: dict[str, Any]) -> dict[str, Any]:
        profile: dict[str, Any] = {}
        if "sign" in data:
            profile["sign"] = _safe_bili_text(data.get("sign"), 200)
        if "level" in data:
            profile["level"] = data.get("level")
        official_raw = data.get("official")
        if isinstance(official_raw, dict):
            official = {k: official_raw.get(k) for k in ("type", "title", "desc", "role") if k in official_raw}
            if official:
                profile["official"] = official
        elif isinstance(official_raw, str) and official_raw.strip():
            profile["official"] = official_raw.strip()[:120]
        live_raw = data.get("live_room")
        if isinstance(live_raw, dict):
            live = {
                k: live_raw.get(k)
                for k in ("roomid", "title", "url", "live_status")
                if k in live_raw
            }
            if live:
                profile["live_room"] = live
            if "live_status" in live_raw:
                profile["live_status"] = live_raw.get("live_status")
        if "live_status" in data:
            profile["live_status"] = data.get("live_status")
        return profile

    async def _fetch_space_profile(
        client: httpx.AsyncClient, *, mid: int, referer: str,
    ) -> tuple[bool, dict[str, Any] | None, str, dict[str, Any]]:
        ok, data, err = await _space_request(
            client, "profile", "/x/space/wbi/acc/info", {"mid": mid},
            wbi=True, referer=referer,
        )
        if not _is_bili_risk_error(err):
            return ok, data, err, {}
        card_ok, card_data, _card_err = await _space_request(
            client, "profile", "/x/web-interface/card",
            {"mid": mid, "photo": "false"}, referer=referer,
        )
        card = card_data.get("card") if card_ok and isinstance(card_data, dict) else None
        if not isinstance(card, dict):
            return False, None, err, {}
        official_raw = card.get("Official")
        official: dict[str, Any] = {}
        if isinstance(official_raw, dict):
            for key in ("type", "title", "desc", "role"):
                if key in official_raw:
                    official[key] = official_raw[key]
        profile_data: dict[str, Any] = {"name": card.get("name"), "sign": card.get("sign")}
        level_info = card.get("level_info")
        if isinstance(level_info, dict) and level_info.get("current_level") is not None:
            profile_data["level"] = level_info.get("current_level")
        elif card.get("level") is not None:
            profile_data["level"] = card.get("level")
        if official:
            profile_data["official"] = official
        stats: dict[str, Any] = {}
        follower = card.get("fans")
        if follower is None:
            follower = card_data.get("follower")
        if follower is not None:
            stats["follower"] = follower
        if card.get("attention") is not None:
            stats["following"] = card.get("attention")
        return True, profile_data, "", stats

    def _space_keyword_archive_data(data: dict[str, Any]) -> dict[str, Any] | None:
        archives = data.get("archives")
        if not isinstance(archives, list):
            return None
        vlist: list[dict[str, Any]] = []
        for raw in archives:
            if not isinstance(raw, dict):
                continue
            play = raw.get("play")
            if play is None and isinstance(raw.get("stat"), dict):
                play = raw["stat"].get("view")
            length = raw.get("length") if raw.get("length") is not None else raw.get("duration")
            pubdate = raw.get("pubdate") if raw.get("pubdate") is not None else raw.get("ctime")
            vlist.append({
                "bvid": raw.get("bvid"),
                "title": _safe_bili_text(raw.get("title"), 120),
                "play": play,
                "length": length,
                "pubdate": pubdate,
                "desc": _safe_bili_text(raw.get("desc"), 160),
            })
        out: dict[str, Any] = {"list": {"vlist": vlist}}
        page = data.get("page")
        if isinstance(page, dict) and isinstance(page.get("total"), int) and not isinstance(page.get("total"), bool):
            out["page"] = {"count": page.get("total")}
        return out

    async def _fetch_space_videos(
        client: httpx.AsyncClient, *, mid: int, params: dict[str, Any], referer: str,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        ok, data, err = await _space_request(
            client, "videos", "/x/space/wbi/arc/search", params,
            wbi=True, referer=referer,
        )
        if not _is_bili_risk_error(err):
            return ok, data, err
        tid_value = params.get("tid")
        if tid_value not in (None, 0, "0"):
            return ok, data, err
        keyword = str(params.get("keyword") or "")
        order = str(params.get("order") or "pubdate")
        fallback_ok, fallback_data, _fallback_err = await _space_request(
            client, "videos", "/x/series/recArchivesByKeywords",
            {
                "mid": mid, "keywords": keyword,
                "pn": params.get("pn") or 1, "ps": params.get("ps") or 10,
                "orderby": "views" if order == "click" else "pubdate",
            },
            referer=referer,
        )
        if not fallback_ok or not isinstance(fallback_data, dict):
            return ok, data, err
        converted = _space_keyword_archive_data(fallback_data)
        if converted is None:
            return ok, data, err
        return True, converted, ""

    def _space_videos(data: dict[str, Any], limit: int) -> list[dict[str, Any]] | None:
        list_obj = data.get("list")
        vlist = list_obj.get("vlist") if isinstance(list_obj, dict) else None
        if not isinstance(vlist, list):
            return None
        videos: list[dict[str, Any]] = []
        for raw in vlist[:limit]:
            if not isinstance(raw, dict):
                continue
            videos.append({
                "bvid": raw.get("bvid"),
                "title": _safe_bili_text(raw.get("title"), 120),
                "play": raw.get("play"),
                "length": raw.get("length"),
                "pubdate": raw.get("pubdate"),
                "desc": _safe_bili_text(raw.get("desc"), 160),
            })
        return videos

    def _space_dynamics(data: dict[str, Any], limit: int) -> list[dict[str, Any]] | None:
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            return None
        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            mods = raw.get("modules") if isinstance(raw.get("modules"), dict) else {}
            author = mods.get("module_author") if isinstance(mods.get("module_author"), dict) else {}
            dynamic = mods.get("module_dynamic") if isinstance(mods.get("module_dynamic"), dict) else {}
            major = dynamic.get("major") if isinstance(dynamic.get("major"), dict) else {}
            archive = major.get("archive") if isinstance(major.get("archive"), dict) else {}
            opus = major.get("opus") if isinstance(major.get("opus"), dict) else {}
            top_desc = dynamic.get("desc") if isinstance(dynamic.get("desc"), dict) else {}
            major_desc = major.get("desc") if isinstance(major.get("desc"), dict) else {}
            desc = top_desc or major_desc
            kind = "dynamic"
            text_value = ""
            bvid: Any = None
            if archive.get("bvid"):
                kind = "video"
                bvid = archive.get("bvid")
                text_value = archive.get("title") or archive.get("desc") or top_desc.get("text") or ""
            elif opus:
                kind = "opus"
                bvid = opus.get("bvid") or None
                summary_obj = opus.get("summary") if isinstance(opus.get("summary"), dict) else {}
                text_value = opus.get("title") or summary_obj.get("text") or top_desc.get("text") or ""
            elif desc:
                if isinstance(major.get("draw"), dict):
                    kind = "draw"
                text_value = desc.get("text") or ""
            text_value = _safe_bili_text(text_value, 200)
            if not text_value:
                continue
            pub_time = author.get("pub_time") if "pub_time" in author else author.get("pub_ts")
            items.append({"type": kind, "time": pub_time, "text": text_value, "bvid": bvid})
            if len(items) >= limit:
                break
        return items

    def _parse_int_arg(value: Any, name: str, *, minimum: int) -> tuple[int | None, str]:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None, ""
        if isinstance(value, bool):
            return None, f"{name} 必须是 >= {minimum} 的整数"
        if isinstance(value, float):
            if not value.is_integer():
                return None, f"{name} 必须是 >= {minimum} 的整数"
            number = int(value)
        elif isinstance(value, int):
            number = value
        elif isinstance(value, str):
            text = value.strip()
            if not re.fullmatch(r"-?\d+", text):
                return None, f"{name} 必须是 >= {minimum} 的整数"
            number = int(text)
        else:
            return None, f"{name} 必须是 >= {minimum} 的整数"
        if number < minimum:
            return None, f"{name} 必须是 >= {minimum} 的整数"
        return number, ""

    def _space_archive_item(raw: Any, *, with_pubdate: bool = False) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        play = raw.get("play")
        if play is None and isinstance(raw.get("stat"), dict):
            play = raw["stat"].get("view")
        duration = raw.get("duration")
        if duration is None:
            duration = raw.get("length")
        item: dict[str, Any] = {
            "bvid": _safe_bili_text(raw.get("bvid"), 24),
            "title": _safe_bili_text(raw.get("title"), 120),
            "play": play,
            "duration": duration,
            "untrusted": True,
        }
        if with_pubdate:
            item["pubdate"] = raw.get("pubdate") if raw.get("pubdate") is not None else raw.get("ctime")
        return item

    def _space_collection_entries(
        data: dict[str, Any], *, limit: int | None = None, compact: bool = False,
    ) -> list[dict[str, Any]] | None:
        lists = data.get("items_lists")
        if not isinstance(lists, dict):
            return None
        out: list[dict[str, Any]] = []
        for kind, list_key, id_key in (
            ("season", "seasons_list", "season_id"),
            ("series", "series_list", "series_id"),
        ):
            raw_list = lists.get(list_key)
            if raw_list is None:
                continue
            if not isinstance(raw_list, list):
                return None
            for raw in raw_list:
                if not isinstance(raw, dict):
                    continue
                meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
                raw_id = meta.get(id_key) if meta.get(id_key) is not None else raw.get(id_key)
                name = _safe_bili_text(meta.get("name") or raw.get("name"), 120)
                total = meta.get("total") if meta.get("total") is not None else raw.get("total")
                if compact:
                    entry: dict[str, Any] = {
                        "kind": kind, "id": raw_id, id_key: raw_id,
                        "name": name, "total": total, "untrusted": True,
                    }
                else:
                    previews: list[dict[str, Any]] = []
                    raw_archives = raw.get("archives")
                    if isinstance(raw_archives, list):
                        for arc in raw_archives[:3]:
                            item = _space_archive_item(arc)
                            if item is not None:
                                previews.append({
                                    "bvid": item["bvid"], "title": item["title"],
                                    "play": item["play"], "duration": item["duration"],
                                    "untrusted": True,
                                })
                    entry = {
                        "kind": kind, id_key: raw_id, "name": name, "total": total,
                        "description": _safe_bili_text(
                            meta.get("description") or raw.get("description"), 200
                        ),
                        "archives": previews, "untrusted": True,
                    }
                out.append(entry)
                if limit is not None and len(out) >= limit:
                    return out
        return out

    def _space_collection_videos(raw_archives: Any, limit: int = 20) -> list[dict[str, Any]] | None:
        if not isinstance(raw_archives, list):
            return None
        videos: list[dict[str, Any]] = []
        for raw in raw_archives[:limit]:
            item = _space_archive_item(raw, with_pubdate=True)
            if item is not None:
                videos.append(item)
        return videos

    async def handle_bili_search_users(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = _normalize_space_nickname(args.get("query"))
        if not query:
            return {"ok": False, "error": "请提供要搜索的 UP 主昵称或关键词"}
        raw_limit = args.get("limit")
        try:
            limit = max(1, min(10, int(6 if raw_limit is None else raw_limit)))
        except (TypeError, ValueError):
            limit = 6
        async with _client() as client:
            users, err = await _search_space_users(client, query, limit)
            if err:
                return {"ok": False, "error": f"搜索 B 站 UP 主失败（{err}）"}
            return {"ok": True, "untrusted": True, "users": users or []}

    def _space_base(mid: int, name: str) -> dict[str, Any]:
        return {
            "untrusted": True,
            "mid": mid,
            "name": name or "",
            "space_url": f"https://space.bilibili.com/{mid}",
        }

    def _attach_risk_hint(
        out: dict[str, Any], errors: list[str], core_ok: bool,
    ) -> dict[str, Any]:
        has_risk = any(_is_bili_risk_error(err) for err in errors)
        videos_failed = any(
            err.startswith("videos:") and _is_bili_risk_error(err) for err in errors
        )
        if has_risk and (not core_ok or videos_failed):
            out["next_hint"] = (
                "空间投稿接口触发风控，可改试 tab=\"dynamics\" 看近期投稿动态，"
                "或用 bili_search 按 UP 昵称检索"
            )
        return out

    async def handle_bili_user_space(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        raw_tab = args.get("tab")
        tab = str(raw_tab or "overview").strip().lower()
        if tab not in ("overview", "videos", "dynamics", "collections"):
            return {"ok": False, "error": "tab 只支持 overview、videos、dynamics、collections"}
        season_id, season_err = _parse_int_arg(args.get("season_id"), "season_id", minimum=1)
        if season_err:
            return {"ok": False, "error": season_err}
        series_id, series_err = _parse_int_arg(args.get("series_id"), "series_id", minimum=1)
        if series_err:
            return {"ok": False, "error": series_err}
        if season_id is not None and series_id is not None:
            return {"ok": False, "error": "season_id 与 series_id 不能同时指定"}
        tab_explicit = raw_tab is not None and str(raw_tab).strip() != ""
        if season_id is not None or series_id is not None:
            if tab_explicit and tab != "collections":
                return {"ok": False, "error": "season_id 与 series_id 仅支持 tab=\"collections\""}
            tab = "collections"
        keyword = str(args.get("keyword") or "").strip()[:64]
        tid, tid_err = _parse_int_arg(args.get("tid"), "tid", minimum=0)
        if tid_err:
            return {"ok": False, "error": tid_err}
        try:
            page = max(1, min(20, int(args.get("page") or 1)))
        except (TypeError, ValueError):
            page = 1
        requested_order = str(args.get("order") or "pubdate").strip().lower()
        order_fallback = requested_order not in ("pubdate", "click")
        order = "pubdate" if order_fallback else requested_order
        raw_offset = args.get("offset", "")
        if raw_offset is None:
            raw_offset = ""
        if not isinstance(raw_offset, str) or len(raw_offset) > 256:
            return {"ok": False, "error": "offset 必须是不超过 256 字符的字符串"}

        async with _client() as client:
            mid, resolved_name, candidates, err = await _resolve_space_mid(client, target, allow_nickname=True)
            if not mid:
                out: dict[str, Any] = {"ok": False, "error": err}
                if candidates:
                    out["untrusted"] = True
                    out["candidates"] = candidates
                return out
            referer = f"https://space.bilibili.com/{mid}/"
            base = _space_base(mid, resolved_name or "")
            errors: list[str] = []
            core_ok = False

            if tab == "overview":
                profile_res, stat_res, videos_res, dynamics_res, collections_res = await asyncio.gather(
                    _fetch_space_profile(client, mid=mid, referer=referer),
                    _space_request(client, "stat", "/x/relation/stat", {"vmid": mid}, referer=referer),
                    _fetch_space_videos(
                        client, mid=mid,
                        params={"mid": mid, "ps": 6, "pn": 1, "order": order}, referer=referer,
                    ),
                    _space_request(
                        client, "dynamics", "/x/polymer/web-dynamic/v1/feed/space",
                        {"host_mid": mid}, referer=referer,
                    ),
                    _space_request(
                        client, "collections", "/x/polymer/web-space/seasons_series_list",
                        {"mid": mid, "page_num": 1, "page_size": 10}, referer=referer,
                    ),
                )
                profile_ok, profile_data, profile_err, profile_stats = profile_res
                if profile_ok and profile_data:
                    profile = _space_profile(profile_data)
                    base["profile"] = profile
                    for key in ("sign", "level", "official", "live_room", "live_status"):
                        if key in profile:
                            base[key] = profile[key]
                    if profile_data.get("name"):
                        base["name"] = _safe_bili_text(profile_data.get("name"), 60)
                    core_ok = True
                else:
                    errors.append(profile_err or "profile:shape")
                stat_ok, stat_data, stat_err = stat_res
                if stat_ok and stat_data:
                    if "follower" in stat_data:
                        base["follower"] = stat_data.get("follower")
                    if "following" in stat_data:
                        base["following"] = stat_data.get("following")
                    core_ok = True
                else:
                    errors.append(stat_err or "stat:shape")
                for stat_key, stat_value in profile_stats.items():
                    if base.get(stat_key) is None:
                        base[stat_key] = stat_value
                videos_ok, video_data, video_err = videos_res
                if videos_ok and video_data is not None:
                    videos = _space_videos(video_data, 6)
                    if videos is None:
                        errors.append("videos:shape")
                    else:
                        base["videos"] = videos
                        core_ok = True
                else:
                    errors.append(video_err or "videos:shape")
                dynamics_ok, dynamics_data, dynamics_err = dynamics_res
                if dynamics_ok and dynamics_data is not None:
                    dynamics = _space_dynamics(dynamics_data, 4)
                    if dynamics is None:
                        errors.append("dynamics:shape")
                    else:
                        base["dynamics"] = dynamics
                        core_ok = True
                else:
                    errors.append(dynamics_err or "dynamics:shape")
                collections_ok, collections_data, collections_err = collections_res
                if collections_ok and collections_data is not None:
                    collections = _space_collection_entries(collections_data, limit=8, compact=True)
                    if collections is None:
                        errors.append("collections:shape")
                    else:
                        base["collections"] = collections
                else:
                    errors.append(collections_err or "collections:shape")
                base["ok"] = core_ok
                if errors:
                    base["partial_errors"] = errors
                if not core_ok:
                    base["error"] = "B 站空间各核心区段均获取失败"
                return _attach_risk_hint(base, errors, core_ok)

            if tab == "videos":
                video_params: dict[str, Any] = {"mid": mid, "ps": 10, "pn": page, "order": order}
                if keyword:
                    video_params["keyword"] = keyword
                if tid is not None and tid > 0:
                    video_params["tid"] = tid
                profile_res, videos_res = await asyncio.gather(
                    _fetch_space_profile(client, mid=mid, referer=referer),
                    _fetch_space_videos(client, mid=mid, params=video_params, referer=referer),
                )
                profile_ok, profile_data, profile_err, profile_stats = profile_res
                if profile_ok and profile_data:
                    profile = _space_profile(profile_data)
                    base["profile"] = profile
                    for key in ("sign", "level", "official", "live_room", "live_status"):
                        if key in profile:
                            base[key] = profile[key]
                    if profile_data.get("name"):
                        base["name"] = _safe_bili_text(profile_data.get("name"), 60)
                    core_ok = True
                else:
                    errors.append(profile_err or "profile:shape")
                for stat_key, stat_value in profile_stats.items():
                    if base.get(stat_key) is None:
                        base[stat_key] = stat_value
                videos_ok, video_data, video_err = videos_res
                if videos_ok and video_data is not None:
                    videos = _space_videos(video_data, 10)
                    if videos is None:
                        errors.append("videos:shape")
                    else:
                        base["videos"] = videos
                        page_obj = video_data.get("page")
                        if isinstance(page_obj, dict) and isinstance(page_obj.get("count"), int):
                            base["total"] = page_obj.get("count")
                        core_ok = True
                else:
                    errors.append(video_err or "videos:shape")
                base.update({"ok": core_ok, "page": page, "order": order})
                if keyword:
                    base["keyword"] = keyword
                if tid is not None and tid > 0:
                    base["tid"] = tid
                if order_fallback:
                    base["order_fallback"] = True
                if errors:
                    base["partial_errors"] = errors
                if not core_ok:
                    base["error"] = "B 站空间各核心区段均获取失败"
                return _attach_risk_hint(base, errors, core_ok)

            if tab == "collections":
                if season_id is not None:
                    season_ok, season_data, season_failure = await _space_request(
                        client, "collection", "/x/polymer/web-space/seasons_archives_list",
                        {
                            "mid": mid, "season_id": season_id, "sort_reverse": "false",
                            "page_num": page, "page_size": 20,
                        },
                        referer=referer,
                    )
                    if not season_ok or season_data is None:
                        return {**base, "ok": False, "error": f"读取合集失败（{season_failure or 'shape'}）"}
                    videos = _space_collection_videos(season_data.get("archives"), 20)
                    if videos is None:
                        return {**base, "ok": False, "error": "合集数据格式异常"}
                    meta = season_data.get("meta") if isinstance(season_data.get("meta"), dict) else {}
                    page_obj = season_data.get("page") if isinstance(season_data.get("page"), dict) else {}
                    total = page_obj.get("total") if page_obj.get("total") is not None else meta.get("total")
                    collection = {
                        "kind": "season", "season_id": season_id,
                        "name": _safe_bili_text(meta.get("name"), 120),
                        "description": _safe_bili_text(meta.get("description"), 200),
                        "total": total, "untrusted": True,
                    }
                    return {
                        **base, "ok": True, "untrusted": True, "collection": collection,
                        "videos": videos, "page": page, "total": total,
                    }
                if series_id is not None:
                    series_ok, series_data, series_failure = await _space_request(
                        client, "collection", "/x/series/archives",
                        {
                            "mid": mid, "series_id": series_id, "pn": page, "ps": 20,
                            "only_normal": "true", "sort": "desc",
                        },
                        referer=referer,
                    )
                    if not series_ok or series_data is None:
                        return {**base, "ok": False, "error": f"读取系列失败（{series_failure or 'shape'}）"}
                    videos = _space_collection_videos(series_data.get("archives"), 20)
                    if videos is None:
                        return {**base, "ok": False, "error": "系列数据格式异常"}
                    meta = series_data.get("meta") if isinstance(series_data.get("meta"), dict) else {}
                    page_obj = series_data.get("page") if isinstance(series_data.get("page"), dict) else {}
                    total = page_obj.get("total") if page_obj.get("total") is not None else meta.get("total")
                    collection = {"kind": "series", "series_id": series_id, "total": total, "untrusted": True}
                    if meta.get("name"):
                        collection["name"] = _safe_bili_text(meta.get("name"), 120)
                    if meta.get("description"):
                        collection["description"] = _safe_bili_text(meta.get("description"), 200)
                    return {
                        **base, "ok": True, "untrusted": True, "collection": collection,
                        "videos": videos, "page": page, "total": total,
                    }
                list_ok, list_data, list_failure = await _space_request(
                    client, "collections", "/x/polymer/web-space/seasons_series_list",
                    {"mid": mid, "page_num": page, "page_size": 20}, referer=referer,
                )
                if not list_ok or list_data is None:
                    return {**base, "ok": False, "error": f"读取合集/系列失败（{list_failure or 'shape'}）"}
                collections = _space_collection_entries(list_data)
                if collections is None:
                    return {**base, "ok": False, "error": "合集/系列数据格式异常"}
                return {**base, "ok": True, "untrusted": True, "collections": collections, "page": page}

            profile_res, dynamics_res = await asyncio.gather(
                _fetch_space_profile(client, mid=mid, referer=referer),
                _space_request(
                    client, "dynamics", "/x/polymer/web-dynamic/v1/feed/space",
                    {"host_mid": mid, **({'offset': raw_offset} if raw_offset else {})},
                    referer=referer,
                ),
            )
            profile_ok, profile_data, profile_err, profile_stats = profile_res
            if profile_ok and profile_data:
                profile = _space_profile(profile_data)
                base["profile"] = profile
                for key in ("sign", "level", "official", "live_room", "live_status"):
                    if key in profile:
                        base[key] = profile[key]
                if profile_data.get("name"):
                    base["name"] = _safe_bili_text(profile_data.get("name"), 60)
                core_ok = True
            else:
                errors.append(profile_err or "profile:shape")
            for stat_key, stat_value in profile_stats.items():
                if base.get(stat_key) is None:
                    base[stat_key] = stat_value
            dynamics_ok, dynamics_data, dynamics_err = dynamics_res
            if dynamics_ok and dynamics_data is not None:
                dynamics = _space_dynamics(dynamics_data, 20)
                if dynamics is None:
                    errors.append("dynamics:shape")
                else:
                    base["items"] = dynamics
                    base["next_offset"] = str(dynamics_data.get("offset") or dynamics_data.get("next_offset") or "")
                    base["has_more"] = bool(dynamics_data.get("has_more"))
                    core_ok = True
            else:
                errors.append(dynamics_err or "dynamics:shape")
            base["ok"] = core_ok
            if errors:
                base["partial_errors"] = errors
            if not core_ok:
                base["error"] = "B 站空间各核心区段均获取失败"
            return _attach_risk_hint(base, errors, core_ok)

    async def _fetch_ai_conclusion(
        client: httpx.AsyncClient,
        *,
        bvid: str,
        cid: Any,
        up_mid: Any,
    ) -> dict[str, Any]:
        if not (bvid and cid and up_mid):
            return {}
        try:
            ik, sk = await _ensure_wbi(client)
            params = sign_wbi_params({"bvid": bvid, "cid": cid, "up_mid": up_mid}, ik, sk)
            ref = f"https://www.bilibili.com/video/{bvid}/"
            resp = await client.get(
                "https://api.bilibili.com/x/web-interface/view/conclusion/get",
                params=params,
                headers=_headers(ref),
            )
            body = resp.json() if resp.status_code == 200 else {}
            if body.get("code") != 0:
                return {}
            mr = (body.get("data") or {}).get("model_result") or {}
            summary = str(mr.get("summary") or "").strip()[:400]
            outline_items: list[str] = []
            for sec in (mr.get("outline") or [])[:6]:
                st = str(sec.get("title") or "").strip()
                if st:
                    outline_items.append(st[:48])
                for pt in (sec.get("part_outline") or [])[:3]:
                    c = str(pt.get("content") or "").strip()
                    if c:
                        t_sec = int(pt.get("timestamp") or 0)
                        outline_items.append(f"[{t_sec // 60:02d}:{t_sec % 60:02d}] {c[:48]}")
            sub_lines: list[str] = []
            for blk in (mr.get("subtitle") or [])[:2]:
                for ln in (blk.get("part_subtitle") or [])[:40]:
                    c = str(ln.get("content") or "").strip()
                    if c:
                        t_sec = int(ln.get("start_timestamp") or 0)
                        sub_lines.append(f"[{t_sec // 60:02d}:{t_sec % 60:02d}] {c[:80]}")
            return {
                "ai_summary": summary,
                "outline": outline_items[:10],
                "sub_lines": sub_lines,
            }
        except Exception:
            return {}

    async def handle_bili_open(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        if not target:
            return {"ok": False, "error": "请提供 BV 号、av 号或 B 站链接（支持 b23.tv 短链）"}
        async with _client() as client:
            bvid, aid = await _resolve_video_target(client, target)
            if not bvid and not aid:
                return {"ok": False, "error": "未能识别有效的 BV 号、av 号或 b23.tv 链接"}
            params = {"bvid": bvid} if bvid else {"aid": aid}
            try:
                resp = await client.get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params=params,
                    headers=_headers(),
                )
                body = resp.json()
                if body.get("code") != 0:
                    return {"ok": False, "error": f"读取视频详情失败 code={body.get('code')}"}
                d = body.get("data") or {}
                stat = d.get("stat") or {}
                bvid_val = str(d.get("bvid") or bvid or "")
                aid_val = d.get("aid") or aid
                cid_val = d.get("cid")
                up_mid = (d.get("owner") or {}).get("mid")
                pages = [{"page": p.get("page"), "part": str(p.get("part") or "")[:60], "duration": p.get("duration")} for p in (d.get("pages") or [])[:10]]

                out: dict[str, Any] = {
                    "ok": True,
                    "untrusted": True,
                    "bvid": bvid_val,
                    "aid": aid_val,
                    "cid": cid_val,
                    "url": f"https://www.bilibili.com/video/{bvid_val}" if bvid_val else "",
                    "title": str(d.get("title") or "")[:120],
                    "up": str((d.get("owner") or {}).get("name") or "")[:40],
                    "up_mid": up_mid,
                    "desc": str(d.get("desc") or "").replace("\n", " ")[:320],
                    "duration_sec": d.get("duration"),
                    "stat": {k: stat.get(k) for k in ("view", "like", "coin", "favorite", "reply")},
                    "pages": pages,
                }
                tname = _safe_bili_text(d.get("tname"), 40)
                if tname:
                    out["tname"] = tname
                ugc_season = d.get("ugc_season")
                if isinstance(ugc_season, dict):
                    raw_sid = ugc_season.get("id")
                    season_id: int | None = None
                    if not isinstance(raw_sid, bool):
                        if isinstance(raw_sid, int) and raw_sid > 0:
                            season_id = raw_sid
                        elif isinstance(raw_sid, str) and raw_sid.strip().isdigit() and int(raw_sid.strip()) > 0:
                            season_id = int(raw_sid.strip())
                    if season_id is not None:
                        out["collection"] = {
                            "season_id": season_id,
                            "title": _safe_bili_text(ugc_season.get("title"), 80),
                            "ep_count": ugc_season.get("ep_count"),
                        }
                # Enrich one-shot in parallel with B站官方 AI总结 & top 3 hot comments
                async def _fetch_top_comments() -> list[dict[str, Any]]:
                    if not aid_val:
                        return []
                    try:
                        cr = await client.get(
                            "https://api.bilibili.com/x/v2/reply",
                            params={"type": 1, "oid": aid_val, "sort": 2, "ps": 4, "pn": 1},
                            headers=_headers(out.get("url") or "https://www.bilibili.com/"),
                        )
                        c_replies = (((cr.json().get("data") or {}).get("replies")) or [])[:3]
                        return [
                            {
                                "user": str(((r.get("member") or {}).get("uname")) or "")[:20],
                                "like": r.get("like"),
                                "text": str(((r.get("content") or {}).get("message")) or "").replace("\n", " ")[:120],
                            }
                            for r in c_replies
                        ]
                    except Exception:
                        return []

                conc, top_cmts = await asyncio.gather(
                    _fetch_ai_conclusion(client, bvid=bvid_val, cid=cid_val, up_mid=up_mid),
                    _fetch_top_comments(),
                    return_exceptions=True,
                )
                if isinstance(conc, dict):
                    if conc.get("ai_summary"):
                        out["ai_summary"] = conc["ai_summary"]
                    if conc.get("outline"):
                        out["outline"] = conc["outline"]
                    if not conc.get("ai_summary") and conc.get("sub_lines"):
                        out["subtitle_preview"] = conc["sub_lines"][:12]
                if isinstance(top_cmts, list) and top_cmts:
                    out["top_comments"] = top_cmts
                out["hint"] = "需要完整字幕/评论深度总结且不想卡住当前聊天时，请调 bili_watch_async 挂后台看。"
                return out
            except Exception as exc:
                return {"ok": False, "error": f"读取 B 站视频失败: {str(exc)[:120]}"}

    async def handle_bili_comments(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        async with _client() as client:
            bvid, aid = await _resolve_video_target(client, target)
            if not aid and bvid:
                v = await client.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid}, headers=_headers())
                aid = (v.json().get("data") or {}).get("aid")
            if not aid:
                return {"ok": False, "error": "请提供有效的 BV 号、av 号或 b23.tv 链接"}
            try:
                resp = await client.get(
                    "https://api.bilibili.com/x/v2/reply",
                    params={"type": 1, "oid": aid, "sort": 2, "ps": 10, "pn": max(1, int(args.get("page") or 1))},
                    headers=_headers(f"https://www.bilibili.com/video/{bvid or f'av{aid}'}/"),
                )
                body = resp.json()
                replies = ((body.get("data") or {}).get("replies")) or []
                items = [
                    {
                        "user": str(((r.get("member") or {}).get("uname")) or "")[:24],
                        "like": r.get("like"),
                        "text": str(((r.get("content") or {}).get("message")) or "").replace("\n", " ")[:180],
                    }
                    for r in replies[:10]
                ]
                return {"ok": True, "untrusted": True, "comments": items}
            except Exception as exc:
                return {"ok": False, "error": f"读取评论失败: {str(exc)[:120]}"}

    async def _collect_subtitles(
        client: httpx.AsyncClient,
        *,
        bvid: str,
        aid: Any,
        cid: Any,
        up_mid: Any,
    ) -> dict[str, Any]:
        ik, sk = await _ensure_wbi(client)
        params = sign_wbi_params({"aid": aid, "cid": cid}, ik, sk)
        ref = f"https://www.bilibili.com/video/{bvid}/"
        resp = await client.get("https://api.bilibili.com/x/player/wbi/v2", params=params, headers=_headers(ref))
        subs = (((resp.json().get("data") or {}).get("subtitle")) or {}).get("subtitles") or []
        if subs:
            chosen = next((s for s in subs if "zh" in str(s.get("lan") or "").lower()), subs[0])
            sub_url = str(chosen.get("subtitle_url") or "")
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            parsed_sub = urlparse(sub_url)
            sub_host = (parsed_sub.hostname or "").lower()
            if parsed_sub.scheme not in ("http", "https") or not sub_host or not (
                sub_host in ("hdslb.com", "bilibili.com")
                or sub_host.endswith((".hdslb.com", ".bilibili.com"))
            ):
                return {"ok": False, "error": "字幕来源域名不在安全白名单"}
            sr = await client.get(sub_url, headers={"User-Agent": _headers()["User-Agent"]})
            body_lines = (sr.json().get("body") or []) if sr.status_code == 200 else []
            out_lines: list[str] = []
            total = 0
            for ln in body_lines[:60]:
                txt = str(ln.get("content") or "").strip()
                if not txt:
                    continue
                t_sec = int(float(ln.get("from") or 0))
                row = f"[{t_sec // 60:02d}:{t_sec % 60:02d}] {txt}"
                if total + len(row) > 2600:
                    break
                total += len(row)
                out_lines.append(row)
            if out_lines:
                return {"ok": True, "untrusted": True, "has_subtitle": True, "lan": chosen.get("lan"), "lines": out_lines}

        conc = await _fetch_ai_conclusion(client, bvid=bvid, cid=cid, up_mid=up_mid)
        if conc.get("sub_lines") or conc.get("ai_summary"):
            return {
                "ok": True,
                "untrusted": True,
                "has_subtitle": bool(conc.get("sub_lines")),
                "ai_summary": conc.get("ai_summary") or "",
                "outline": conc.get("outline") or [],
                "lines": (conc.get("sub_lines") or [])[:45],
            }
        return {"ok": True, "untrusted": True, "has_subtitle": False, "lines": [], "hint": "该视频暂无 CC/AI 字幕，可改看标题简介或评论区。"}

    async def handle_bili_subtitles(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        part_num = max(1, int(args.get("part") or 1))
        async with _client() as client:
            bvid, aid = await _resolve_video_target(client, target)
            if not bvid and not aid:
                return {"ok": False, "error": "请提供有效的 BV 号、av 号或 b23.tv 链接"}
            view_params = {"bvid": bvid} if bvid else {"aid": aid}
            v = await client.get("https://api.bilibili.com/x/web-interface/view", params=view_params, headers=_headers())
            vd = v.json().get("data") or {}
            bvid = str(vd.get("bvid") or bvid or "")
            aid = vd.get("aid") or aid
            up_mid = (vd.get("owner") or {}).get("mid")
            pages = vd.get("pages") or []
            cid = pages[part_num - 1].get("cid") if len(pages) >= part_num else vd.get("cid")
            if not aid or not cid:
                return {"ok": False, "error": "找不到对应的视频或分 P"}
            try:
                return await _collect_subtitles(client, bvid=bvid, aid=aid, cid=cid, up_mid=up_mid)
            except Exception as exc:
                return {"ok": False, "error": f"读取视频字幕失败: {str(exc)[:120]}"}

    async def _run_watch_job(
        *,
        job_id: str,
        target: str,
        question: str,
        stream_id: str,
        dedup_key: str,
        is_owner: bool = False,
    ) -> None:
        try:
            async with watch_sem:
                result_payload: dict[str, Any] = {
                    "job_id": job_id,
                    "stream_id": stream_id,
                    "target": target,
                    "question": question,
                    "ok": False,
                    # 记住发起人是不是主人：回调那一轮的权限必须按发起人算，
                    # 不能按"窗口是私聊"推断（否则陌生人私聊会被当成主人）。
                    "is_owner": bool(is_owner),
                }
                async with _client() as client:
                    bvid, aid = await _resolve_video_target(client, target)
                    if not bvid and not aid:
                        result_payload["error"] = "未能识别 B 站链接"
                    else:
                        v = await client.get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid} if bvid else {"aid": aid}, headers=_headers())
                        vd = v.json().get("data") or {}
                        bvid_val = str(vd.get("bvid") or bvid or "")
                        aid_val = vd.get("aid") or aid
                        cid_val = vd.get("cid")
                        up_mid = (vd.get("owner") or {}).get("mid")
                        title = str(vd.get("title") or "")[:120]
                        up_name = str((vd.get("owner") or {}).get("name") or "")[:40]
                        desc = str(vd.get("desc") or "").replace("\n", " ")[:300]

                        async def _get_cmts() -> list[dict[str, Any]]:
                            if not aid_val:
                                return []
                            try:
                                cr = await client.get(
                                    "https://api.bilibili.com/x/v2/reply",
                                    params={"type": 1, "oid": aid_val, "sort": 2, "ps": 8, "pn": 1},
                                    headers=_headers(f"https://www.bilibili.com/video/{bvid_val}/"),
                                )
                                return [
                                    {
                                        "user": str(((r.get("member") or {}).get("uname")) or "")[:20],
                                        "like": r.get("like"),
                                        "text": str(((r.get("content") or {}).get("message")) or "").replace("\n", " ")[:140],
                                    }
                                    for r in (((cr.json().get("data") or {}).get("replies")) or [])[:8]
                                ]
                            except Exception:
                                return []

                        sub_res, conc_res, cmts_res = await asyncio.gather(
                            _collect_subtitles(client, bvid=bvid_val, aid=aid_val, cid=cid_val, up_mid=up_mid),
                            _fetch_ai_conclusion(client, bvid=bvid_val, cid=cid_val, up_mid=up_mid),
                            _get_cmts(),
                            return_exceptions=True,
                        )
                        sub_lines = sub_res.get("lines", []) if isinstance(sub_res, dict) else []
                        ai_sum = (conc_res.get("ai_summary") if isinstance(conc_res, dict) else "") or (sub_res.get("ai_summary") if isinstance(sub_res, dict) else "")
                        outline = (conc_res.get("outline") if isinstance(conc_res, dict) else []) or []
                        comments = cmts_res if isinstance(cmts_res, list) else []

                        digest = f"《{title}》(UP:{up_name}, {bvid_val})"
                        raw_bundle = (
                            f"标题: {title}\nUP主: {up_name}\n简介: {desc}\n"
                            f"AI总结: {ai_sum}\n大纲: {outline[:6]}\n"
                            f"字幕片段: {chr(10).join(sub_lines[:30])}\n"
                            f"热评: {comments[:6]}"
                        )
                        summary_note = ""
                        sum_role = "consolidator" if (router and router.is_ready("consolidator")) else ("planner" if (router and router.is_ready("planner")) else "")
                        if router is not None and sum_role:
                            try:
                                q_part = f"\n重点想了解的问题：{question}" if question else ""
                                resp = await router.complete(
                                    sum_role,
                                    [
                                        {
                                            "role": "system",
                                            "content": "请把下面 B 站视频的字幕、AI大纲和热评整理成 120~240 字的客观要点备忘，突出正片核心内容、关键结论和评论区真实风向/热梗，绝不编造没出现的内容。",
                                        },
                                        {"role": "user", "content": raw_bundle[:6000] + q_part},
                                    ],
                                    temperature=0.2,
                                    max_tokens=1200,
                                    reasoning_effort="low",
                                )
                                summary_note = str(resp.content or "").strip()[:400]
                            except Exception:
                                summary_note = ""
                        if not summary_note:
                            pieces = [digest]
                            if ai_sum:
                                pieces.append(f"AI总结:{ai_sum[:140]}")
                            elif sub_lines:
                                pieces.append("字幕:" + " / ".join(sub_lines[:4])[:160])
                            if comments:
                                pieces.append("热评:" + " / ".join(c["text"][:40] for c in comments[:2]))
                            summary_note = "；".join(pieces)

                        result_payload.update(
                            {
                                "ok": True,
                                "bvid": bvid_val,
                                "url": f"https://www.bilibili.com/video/{bvid_val}",
                                "title": title,
                                "up": up_name,
                                "summary": summary_note,
                            }
                        )
                if on_watch_complete is not None:
                    await on_watch_complete(result_payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            active_targets.discard(dedup_key)

    stream_watch_history: dict[str, list[float]] = {}

    async def handle_bili_watch_async(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        target = str(args.get("target") or "").strip()
        question = str(args.get("question") or "").strip()[:120]
        if not target:
            return {"ok": False, "error": "请提供 BV 号、av 号或 B 站链接"}
        dedup_key = f"{ctx.stream_id}:{target[:80]}"
        if dedup_key in active_targets:
            return {"ok": True, "queued": True, "already_watching": True, "hint": "这个视频已经在后台看着了，不用重复挂，你可以正常回消息。"}
        # G15: 非主人/非网页/非自主场景限制每个会话每小时最多 3 个后台看视频任务，防换 BV 刷爆配额
        is_exempt = bool(ctx.is_owner or ctx.platform == "web" or str(ctx.stream_id).startswith("autonomy:"))
        if not is_exempt and ctx.stream_id:
            now_ts = time.time()
            recent_ts = [t for t in stream_watch_history.get(ctx.stream_id, []) if now_ts - t < 3600.0]
            if len(recent_ts) >= 3:
                stream_watch_history[ctx.stream_id] = recent_ts
                return {
                    "ok": False,
                    "error": "这个群这一小时后台看视频次数已满（每小时最多 3 个），先直接用已有简介聊或过会儿再挂。",
                }
            recent_ts.append(now_ts)
            stream_watch_history[ctx.stream_id] = recent_ts
        job_id = f"bili_{uuid.uuid4().hex[:8]}"
        active_targets.add(dedup_key)
        task = asyncio.create_task(
            _run_watch_job(
                job_id=job_id,
                target=target,
                question=question,
                stream_id=ctx.stream_id,
                dedup_key=dedup_key,
                is_owner=bool(ctx.is_owner),
            )
        )
        watch_tasks.add(task)
        task.add_done_callback(watch_tasks.discard)
        return {
            "ok": True,
            "queued": True,
            "job_id": job_id,
            "target": target,
            "hint": "已在后台异步看视频（抓字幕、AI大纲和热评），不会卡住当前聊天；你可以先简单回一句‘我先挂后台看着’或继续聊别的，看完会自动接回来分享。",
        }

    async def handle_bili_following(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        sess = config.app.plugins.bilibili.sessdata or (auth_manager.get_sessdata() if auth_manager else "")
        if not sess:
            return {"ok": False, "error": "尚未登录 B 站账号（请在控制台 插件管理 -> B站账号 先扫码登录或导入 Cookie）"}
        limit = max(1, min(12, int(args.get("limit") or 8)))
        async with _client() as client:
            try:
                resp = await client.get(
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all",
                    params={"type": "video"},
                    headers=_headers(),
                )
                body = resp.json()
                if body.get("code") != 0:
                    return {"ok": False, "error": f"获取关注动态失败 code={body.get('code')}"}
                raw_items = ((body.get("data") or {}).get("items")) or []
                videos = []
                for it in raw_items:
                    mods = it.get("modules") or {}
                    author_info = mods.get("module_author") or {}
                    author = str(author_info.get("name") or "")[:32]
                    major = ((mods.get("module_dynamic") or {}).get("major") or {})
                    arch = major.get("archive") or {}
                    if not arch.get("bvid"):
                        continue
                    videos.append(
                        {
                            "bvid": arch.get("bvid"),
                            "title": str(arch.get("title") or "")[:90],
                            "up": author,
                            "up_mid": author_info.get("mid"),
                            "desc": str(arch.get("desc") or "").replace("\n", " ")[:100],
                        }
                    )
                    if len(videos) >= limit:
                        break
                filtered_dups = 0
                if ctx.stream_id == "autonomy:self" and (ctx.proactive_dedup_keys or ctx.proactive_dedup_texts):
                    from app.brain.local_offload import filter_proactive_duplicates

                    videos, filtered_dups = filter_proactive_duplicates(
                        videos,
                        dedup_keys=ctx.proactive_dedup_keys,
                        dedup_texts=ctx.proactive_dedup_texts,
                    )
                return {
                    "ok": True,
                    "untrusted": True,
                    "videos": videos,
                    **({"filtered_recent_duplicates": filtered_dups} if filtered_dups else {}),
                    "hint": _video_list_hint(videos, filtered_dups),
                }
            except Exception as exc:
                return {"ok": False, "error": f"拉取关注动态失败: {str(exc)[:120]}"}

    def _is_explore_ctx(c: ToolContext) -> bool:
        return c.stream_id == "autonomy:self" or c.platform == "web" or c.chat_type == "private"

    registry.register(ToolSpec("bili_trending", "刷 B 站热门视频。", {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 12}}}, handle_bili_trending, category="bilibili", is_enabled=_enabled, context_filter=_is_explore_ctx, deferred=True, autonomy_core=True, read_only=True))
    registry.register(ToolSpec("bili_following", "刷 B 站关注 UP 最新投稿。", {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 12}}}, handle_bili_following, category="bilibili", is_enabled=_enabled, context_filter=_is_explore_ctx, deferred=True, autonomy_core=True, read_only=True))
    registry.register(ToolSpec("bili_search", "搜 B 站视频。", {"type": "object", "properties": {"query": {"type": "string"}, "page": {"type": "integer"}}, "required": ["query"]}, handle_bili_search, category="bilibili", is_enabled=_enabled, deferred=True, autonomy_core=True, read_only=True, public_safe=True))
    registry.register(ToolSpec("bili_open", "读 BV/av/b23.tv 视频标题、简介、AI总结和热评。", {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}, handle_bili_open, category="bilibili", is_enabled=_enabled, deferred=True, autonomy_core=True, read_only=True, public_safe=True))
    registry.register(ToolSpec("bili_watch_async", "后台异步看 B 站长视频（抓字幕/大纲/热评不阻塞聊天）。", {"type": "object", "properties": {"target": {"type": "string"}, "question": {"type": "string"}}, "required": ["target"]}, handle_bili_watch_async, category="bilibili", is_enabled=_enabled, deferred=True))
    registry.register(ToolSpec("bili_comments", "读 B 站视频热评。", {"type": "object", "properties": {"target": {"type": "string"}, "page": {"type": "integer"}}, "required": ["target"]}, handle_bili_comments, category="bilibili", is_enabled=_enabled, context_filter=_is_explore_ctx, deferred=True, read_only=True))
    registry.register(ToolSpec("bili_subtitles", "读 B 站视频字幕。", {"type": "object", "properties": {"target": {"type": "string"}, "part": {"type": "integer"}}, "required": ["target"]}, handle_bili_subtitles, category="bilibili", is_enabled=_enabled, context_filter=_is_explore_ctx, deferred=True, read_only=True))
    registry.register(ToolSpec(
        "bili_search_users",
        "按昵称或关键词搜索 B 站 UP 主（返回 mid/粉丝/投稿数，不猜同名）。",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 10}},
            "required": ["query"],
        },
        handle_bili_search_users,
        category="bilibili",
        is_enabled=_enabled,
        deferred=True,
        autonomy_core=True,
        read_only=True,
        public_safe=True,
        timeout_sec=20.0,
        short_label="搜B站UP主",
    ))
    registry.register(ToolSpec(
        "bili_user_space",
        "看 B 站 UP 主主页概览、投稿视频、最近动态或合集/系列；支持 mid、空间链接、b23.tv 短链或昵称；videos 可传 keyword/tid，collections 可传 season_id/series_id 钻取。",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "tab": {"type": "string", "enum": ["overview", "videos", "dynamics", "collections"]},
                "page": {"type": "integer", "minimum": 1, "maximum": 20},
                "order": {"type": "string", "enum": ["pubdate", "click"]},
                "offset": {"type": "string", "maxLength": 256},
                "keyword": {"type": "string", "maxLength": 64},
                "tid": {"type": "integer", "minimum": 0},
                "season_id": {"type": "integer", "minimum": 1},
                "series_id": {"type": "integer", "minimum": 1},
            },
            "required": ["target"],
        },
        handle_bili_user_space,
        category="bilibili",
        is_enabled=_enabled,
        deferred=True,
        autonomy_core=True,
        read_only=True,
        public_safe=True,
        timeout_sec=20.0,
        short_label="看B站UP主页",
    ))

    async def stop_bili_watchers() -> None:
        for t in list(watch_tasks):
            if not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

    return stop_bili_watchers
