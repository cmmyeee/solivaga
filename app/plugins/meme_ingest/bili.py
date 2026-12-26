from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from app.plugins.bilibili_tools import extract_bvid_or_aid, sign_wbi_params

from .safety import SafetyError, host_allowed

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_VIEW_API = "https://api.bilibili.com/x/web-interface/view"
_PLAYURL_API = "https://api.bilibili.com/x/player/wbi/playurl"
_NAV_API = "https://api.bilibili.com/x/web-interface/nav"


class BiliApiError(RuntimeError):
    """B 站接口返回非 0 code 或结构异常。"""


@dataclass
class VideoInfo:
    bvid: str
    aid: int
    cid: int
    title: str
    duration: int
    cover_url: str
    owner: str = ""
    pages: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "bvid": self.bvid,
            "aid": self.aid,
            "cid": self.cid,
            "title": self.title,
            "duration": self.duration,
            "cover_url": self.cover_url,
            "owner": self.owner,
            "pages": self.pages,
        }


def parse_bvid(target: str) -> str:
    """从 BV 号 / 视频链接 / 分享文本中提取 BV 号，不合法直接抛错。"""
    bvid, _aid = extract_bvid_or_aid(str(target or ""))
    if not bvid:
        raise SafetyError(f"没有识别到合法的 BV 号: {str(target)[:80]}")
    return bvid


def _content_ext(content_type: str, url: str) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in {"image/png", "image/x-png"}:
        return ".png"
    if ct in {"image/webp"}:
        return ".webp"
    if ct in {"image/gif"}:
        return ".gif"
    if ct in {"image/jpeg", "image/jpg"}:
        return ".jpg"
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".webp", ".gif"} else ".jpg"


class BiliClient:
    """同步版 B 站取流客户端（CLI 与工具线程共用），无状态登录，可选 SESSDATA。"""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        sessdata: str = "",
        proxy_url: str = "",
        client: httpx.Client | None = None,
    ) -> None:
        self.timeout = float(timeout)
        self.sessdata = str(sessdata or "")
        self._own_client = client is None
        kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "follow_redirects": True,
            "trust_env": False,
            "headers": {"User-Agent": _UA},
        }
        if proxy_url:
            kwargs["proxy"] = proxy_url
        self.client = client or httpx.Client(**kwargs)
        self._wbi: dict[str, Any] = {"img": "", "sub": "", "expires": 0.0}

    def close(self) -> None:
        if self._own_client:
            self.client.close()

    def __enter__(self) -> "BiliClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _headers(self, referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        headers = {"User-Agent": _UA, "Referer": referer}
        if self.sessdata:
            headers["Cookie"] = f"SESSDATA={self.sessdata}"
        return headers

    def _json(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        resp = self.client.get(url, params=params, headers=self._headers())
        if resp.status_code != 200:
            raise BiliApiError(f"B站接口 HTTP {resp.status_code}: {urlparse(url).path}")
        try:
            payload = resp.json()
        except json.JSONDecodeError as exc:
            raise BiliApiError("B站接口返回了非 JSON 内容") from exc
        code = payload.get("code")
        if code != 0:
            raise BiliApiError(f"B站接口错误 code={code} message={payload.get('message')}")
        return payload.get("data") or {}

    def _ensure_wbi(self) -> tuple[str, str]:
        now = time.time()
        if self._wbi["img"] and now < self._wbi["expires"]:
            return self._wbi["img"], self._wbi["sub"]
        data = self._json(_NAV_API, {})
        wbi = data.get("wbi_img") or {}
        try:
            img_key = str(wbi["img_url"]).rsplit("/", 1)[-1].split(".")[0]
            sub_key = str(wbi["sub_url"]).rsplit("/", 1)[-1].split(".")[0]
        except Exception as exc:
            raise BiliApiError("未能获取 B 站 wbi 签名密钥") from exc
        self._wbi = {"img": img_key, "sub": sub_key, "expires": now + 600}
        return img_key, sub_key

    def video_info(self, target: str) -> VideoInfo:
        bvid = parse_bvid(target)
        data = self._json(_VIEW_API, {"bvid": bvid})
        pages = [
            {
                "cid": p.get("cid"),
                "page": p.get("page"),
                "part": p.get("part"),
                "duration": p.get("duration"),
            }
            for p in (data.get("pages") or [])
        ]
        cid = int(data.get("cid") or (pages[0]["cid"] if pages else 0) or 0)
        if not cid:
            raise BiliApiError(f"{bvid} 缺少 cid，无法取流")
        return VideoInfo(
            bvid=str(data.get("bvid") or bvid),
            aid=int(data.get("aid") or 0),
            cid=cid,
            title=str(data.get("title") or ""),
            duration=int(data.get("duration") or 0),
            cover_url=str(data.get("pic") or ""),
            owner=str(((data.get("owner") or {}).get("name")) or ""),
            pages=pages,
        )

    def download_cover(self, info: VideoInfo, dest_dir: Path, *, max_bytes: int = 20 * 1024 * 1024) -> dict[str, Any]:
        url = info.cover_url
        if not url:
            raise BiliApiError(f"{info.bvid} 没有封面地址")
        if not host_allowed(url, "cover"):
            raise SafetyError(f"封面域名不在白名单: {urlparse(url).hostname}")
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        with self.client.stream("GET", url, headers=self._headers(f"https://www.bilibili.com/video/{info.bvid}")) as resp:
            if resp.status_code != 200:
                raise BiliApiError(f"封面下载 HTTP {resp.status_code}")
            final_host = urlparse(str(resp.url)).hostname or ""
            if not host_allowed(str(resp.url), "cover"):
                raise SafetyError(f"封面重定向到非白名单域名: {final_host}")
            ext = _content_ext(resp.headers.get("content-type", ""), str(resp.url))
            target = dest_dir / f"cover{ext}"
            tmp = target.with_suffix(target.suffix + ".part")
            written = 0
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(64 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        fh.close()
                        tmp.unlink(missing_ok=True)
                        raise SafetyError(f"封面超过 {max_bytes / 1048576:.0f}MB，已中止")
                    fh.write(chunk)
        os.replace(tmp, target)
        return {
            "bvid": info.bvid,
            "title": info.title,
            "cover_url": url,
            "path": str(target),
            "bytes": written,
        }

    def playurl(self, bvid: str, cid: int, *, qn: int = 32) -> list[dict[str, Any]]:
        """返回可下载视频流列表（优先 mp4 单流，其次 dash 最低码率）。"""
        img_key, sub_key = self._ensure_wbi()
        params = {
            "bvid": bvid,
            "cid": int(cid),
            "qn": int(qn),
            "fnval": 1,
            "fnver": 0,
            "fourk": 0,
            "platform": "html5",
            "high_quality": 1,
        }
        signed = sign_wbi_params(params, img_key, sub_key)
        data = self._json(_PLAYURL_API, signed)
        streams: list[dict[str, Any]] = []
        for item in data.get("durl") or []:
            url = str(item.get("url") or "")
            if url and host_allowed(url, "video"):
                streams.append({"url": url, "size": int(item.get("size") or 0), "kind": "mp4", "quality": data.get("quality")})
        if not streams:
            dash = data.get("dash") or {}
            videos = sorted(
                [v for v in (dash.get("video") or []) if v.get("baseUrl")],
                key=lambda v: (int(v.get("bandwidth") or 0), int(v.get("width") or 0)),
            )
            for item in videos:
                url = str(item.get("baseUrl") or "")
                if host_allowed(url, "video"):
                    streams.append({"url": url, "size": 0, "kind": "dash", "quality": item.get("id")})
                    break
        if not streams:
            raise BiliApiError("playurl 未返回可下载的视频流（可能需要登录或该视频受限）")
        return streams

    def download_video(
        self,
        info: VideoInfo,
        dest: Path,
        *,
        qn: int = 32,
        max_bytes: int = 200 * 1024 * 1024,
        progress: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        streams = self.playurl(info.bvid, info.cid, qn=qn)
        stream = streams[0]
        size = int(stream.get("size") or 0)
        if size and size > max_bytes:
            raise SafetyError(f"视频 {size / 1048576:.1f}MB 超过 {max_bytes / 1048576:.0f}MB 上限")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        written = 0
        with self.client.stream(
            "GET",
            stream["url"],
            headers=self._headers(f"https://www.bilibili.com/video/{info.bvid}"),
        ) as resp:
            if resp.status_code != 200:
                raise BiliApiError(f"视频下载 HTTP {resp.status_code}")
            if not host_allowed(str(resp.url), "video"):
                raise SafetyError(f"视频重定向到非白名单域名: {urlparse(str(resp.url)).hostname}")
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(256 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        fh.close()
                        tmp.unlink(missing_ok=True)
                        raise SafetyError(f"视频超过 {max_bytes / 1048576:.0f}MB，已中止")
                    fh.write(chunk)
                    if progress:
                        progress(written)
        if written <= 0:
            tmp.unlink(missing_ok=True)
            raise BiliApiError("视频下载为空")
        os.replace(tmp, dest)
        return {
            "bvid": info.bvid,
            "path": str(dest),
            "bytes": written,
            "kind": stream.get("kind"),
            "quality": stream.get("quality"),
        }
