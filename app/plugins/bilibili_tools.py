from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urlparse
import httpx

from app.config import ConfigManager, normalize_proxy_url
from .registry import ToolContext, ToolRegistry, ToolSpec


_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_BV_RE = re.compile(r"\b(BV[1-9A-HJ-NP-Za-km-z]{10})\b")
_AV_RE = re.compile(r"\bav(\d{1,12})\b", re.IGNORECASE)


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


def register_bilibili_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    auth_manager: Any = None,
    router: Any = None,
    on_watch_complete: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> Callable[[], Awaitable[None]]:
    wbi_cache: dict[str, Any] = {"img_key": "", "sub_key": "", "buvid3": "", "expires": 0.0}
    watch_sem = asyncio.Semaphore(2)
    watch_tasks: set[asyncio.Task[Any]] = set()
    active_targets: set[str] = set()

    def _enabled() -> bool:
        return config.app.plugins.bilibili.enabled

    def _headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        h = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
        }
        cookies: list[str] = []
        if wbi_cache.get("buvid3"):
            cookies.append(f"buvid3={wbi_cache['buvid3']}")
        sess = config.app.plugins.bilibili.sessdata or (auth_manager.get_sessdata() if auth_manager else "")
        if sess:
            cookies.append(f"SESSDATA={sess}")
        if cookies:
            h["Cookie"] = "; ".join(cookies)
        return h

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
        if not wbi_cache["buvid3"]:
            try:
                buv = await client.get("https://api.bilibili.com/x/web-frontend/getbuvid", headers=_headers())
                if buv.status_code == 200:
                    wbi_cache["buvid3"] = str(((buv.json().get("data") or {}).get("buvid")) or "")
            except Exception:
                pass
        nav = await client.get("https://api.bilibili.com/x/web-interface/nav", headers=_headers())
        data = nav.json().get("data") or {}
        wbi = data.get("wbi_img") or {}
        img_url = str(wbi.get("img_url") or "")
        sub_url = str(wbi.get("sub_url") or "")
        img_key = img_url.rsplit("/", 1)[-1].split(".")[0] if img_url else ""
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0] if sub_url else ""
        wbi_cache["img_key"] = img_key
        wbi_cache["sub_key"] = sub_key
        wbi_cache["expires"] = now + 300.0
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
                    "desc": str(d.get("desc") or "").replace("\n", " ")[:320],
                    "duration_sec": d.get("duration"),
                    "stat": {k: stat.get(k) for k in ("view", "like", "coin", "favorite", "reply")},
                    "pages": pages,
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
                    author = str(((mods.get("module_author") or {}).get("name")) or "")[:32]
                    major = ((mods.get("module_dynamic") or {}).get("major") or {})
                    arch = major.get("archive") or {}
                    if not arch.get("bvid"):
                        continue
                    videos.append(
                        {
                            "bvid": arch.get("bvid"),
                            "title": str(arch.get("title") or "")[:90],
                            "up": author,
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

    async def stop_bili_watchers() -> None:
        for t in list(watch_tasks):
            if not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

    return stop_bili_watchers
