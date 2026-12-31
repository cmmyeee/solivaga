from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
import httpx
import qrcode
import qrcode.constants
import qrcode.image.svg

from app.config import ConfigManager, mask_account, normalize_proxy_url
from .session import BILIBILI_USER_AGENT


def _parse_cookie_string(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(raw or "").split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k and v:
            out[k] = v
    return out


def _build_qr(url: str) -> qrcode.QRCode:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    return qr


def _render_qr_png_data_url(url: str) -> str:
    qr = _build_qr(url)
    img = qr.make_image(fill_color="#000000", back_color="#ffffff").convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _render_qr_svg(url: str) -> str:
    qr = _build_qr(url)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    raw = buf.getvalue().decode("utf-8")
    # Strip XML declaration and inject solid white quiet-zone background + crisp edges
    if raw.startswith("<?xml"):
        raw = raw.split("?>", 1)[-1].lstrip()
    raw = raw.replace("<path ", '<rect width="100%" height="100%" fill="#ffffff"/><path shape-rendering="crispEdges" ', 1)
    return raw


class BilibiliAuthManager:
    """Manages Bilibili QR-code login & Cookie import with local secret persistence."""

    def __init__(self, config: ConfigManager, store_path: Path) -> None:
        self.config = config
        self.store_path = Path(store_path)
        self._qr_keys: dict[str, float] = {}
        self._account: dict[str, Any] = {}
        self.auth_revision: int = 0
        self._load()

    def _load(self) -> None:
        if not self.store_path.exists():
            self._account = {}
            return
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._account = data
                if data.get("sessdata") and not self.config.app.plugins.bilibili.sessdata:
                    self.config.app.plugins.bilibili.sessdata = str(data["sessdata"])
        except Exception:
            self._account = {}

    def _save(self, data: dict[str, Any]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._account = data
        self.store_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.config.app.plugins.bilibili.sessdata = str(data.get("sessdata") or "")
        self.config.save_app(self.config.app)
        self.auth_revision += 1

    def get_sessdata(self) -> str:
        return str(self.config.app.plugins.bilibili.sessdata or self._account.get("sessdata") or "")

    def get_cookies_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        sd = self.get_sessdata()
        if sd:
            out["SESSDATA"] = sd
        if self._account.get("bili_jct"):
            out["bili_jct"] = str(self._account["bili_jct"])
        if self._account.get("dede_user_id"):
            out["DedeUserID"] = str(self._account["dede_user_id"])
        return out

    def status_dict(self) -> dict[str, Any]:
        sd = self.get_sessdata()
        uid = str(self._account.get("dede_user_id") or "")
        return {
            "enabled": self.config.app.plugins.bilibili.enabled,
            "logged_in": bool(sd),
            "uname": str(self._account.get("uname") or ("已配置 Cookie 账号" if sd else "")),
            "uid_masked": mask_account(uid) if uid else "",
            "vip_label": str(self._account.get("vip_label") or ""),
            "has_csrf": bool(self._account.get("bili_jct")),
            "updated_at": int(self._account.get("updated_at") or 0),
        }

    def _client(self) -> httpx.AsyncClient:
        b = self.config.app.plugins.bilibili
        kw: dict[str, Any] = {
            "timeout": float(b.request_timeout_sec or 12.0),
            "follow_redirects": False,
            "trust_env": False,
            "headers": {
                "User-Agent": BILIBILI_USER_AGENT,
                "Referer": "https://www.bilibili.com/",
            },
        }
        proxy = normalize_proxy_url(b.proxy_url)
        if proxy:
            kw["proxy"] = proxy
        return httpx.AsyncClient(**kw)

    async def start_qr_login(self) -> dict[str, Any]:
        async with self._client() as client:
            resp = await client.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
            body = resp.json()
            if body.get("code") != 0:
                raise RuntimeError(f"获取 B 站登录二维码失败: code={body.get('code')}")
            data = body.get("data") or {}
            qr_url = str(data.get("url") or "")
            qr_key = str(data.get("qrcode_key") or "")
            if not qr_url or not qr_key:
                raise RuntimeError("B 站未返回有效的二维码凭据")
            now = time.time()
            for k in [k for k, exp in self._qr_keys.items() if exp <= now]:
                self._qr_keys.pop(k, None)
            self._qr_keys[qr_key] = now + 180.0
            svg = _render_qr_svg(qr_url)
            image_data_url = _render_qr_png_data_url(qr_url)
            return {
                "ok": True,
                "qrcode_key": qr_key,
                "image_data_url": image_data_url,
                "svg": svg,
                "expires_in": 180,
            }

    async def _fetch_profile(self, sessdata: str, bili_jct: str = "", dede_uid: str = "") -> dict[str, Any]:
        cookie_hdr = f"SESSDATA={sessdata}"
        if bili_jct:
            cookie_hdr += f"; bili_jct={bili_jct}"
        async with self._client() as client:
            resp = await client.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers={"Cookie": cookie_hdr},
            )
            body = resp.json()
            if body.get("code") != 0:
                raise RuntimeError("Cookie 校验失败或已失效，请检查 SESSDATA")
            d = body.get("data") or {}
            if not d.get("isLogin"):
                raise RuntimeError("该 B 站凭据未处于登录状态")
            vip = (d.get("vip") or {}).get("label") or {}
            return {
                "sessdata": sessdata,
                "bili_jct": bili_jct,
                "dede_user_id": str(d.get("mid") or dede_uid or ""),
                "uname": str(d.get("uname") or ""),
                "vip_label": str(vip.get("text") or ""),
                "updated_at": int(time.time() * 1000),
            }

    async def poll_qr_login(self, qrcode_key: str) -> dict[str, Any]:
        key = str(qrcode_key or "").strip()
        if not key:
            raise RuntimeError("缺少 qrcode_key")

        async with self._client() as client:
            resp = await client.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                params={"qrcode_key": key},
            )
            body = resp.json()
            if body.get("code") != 0:
                raise RuntimeError(f"轮询登录状态失败: code={body.get('code')}")
            data = body.get("data") or {}
            raw_code = data.get("code")
            code = int(raw_code) if raw_code is not None else -1
            if code == 86101:
                return {"ok": True, "state": "waiting_scan", "message": "请使用哔哩哔哩手机端扫码"}
            if code == 86090:
                return {"ok": True, "state": "scanned", "message": "已扫码，请在手机上点击确认登录"}
            if code == 86038:
                self._qr_keys.pop(key, None)
                return {"ok": True, "state": "expired", "message": "二维码已过期，请点击刷新二维码"}
            if code != 0:
                return {"ok": True, "state": "unknown", "message": str(data.get("message") or f"code={code}")}

            cookies: dict[str, str] = {}
            for c in resp.cookies.jar:
                if c.name and c.value:
                    cookies[c.name] = str(c.value)
            parsed_url = urlparse(str(data.get("url") or ""))
            qs = parse_qs(parsed_url.query)
            sessdata = cookies.get("SESSDATA") or (qs.get("SESSDATA") or [""])[0]
            bili_jct = cookies.get("bili_jct") or (qs.get("bili_jct") or [""])[0]
            dede_uid = cookies.get("DedeUserID") or (qs.get("DedeUserID") or [""])[0]
            if not sessdata:
                raise RuntimeError("登录成功但未获取到 SESSDATA，请改用 Cookie 导入")

            profile = await self._fetch_profile(sessdata, bili_jct, dede_uid)
            if data.get("refresh_token"):
                profile["refresh_token"] = str(data["refresh_token"])
            self._save(profile)
            self._qr_keys.pop(key, None)
            return {"ok": True, "state": "logged_in", "status": self.status_dict()}

    async def import_cookie(self, raw_cookie: str) -> dict[str, Any]:
        parsed = _parse_cookie_string(raw_cookie)
        sessdata = parsed.get("SESSDATA") or (raw_cookie.strip() if "=" not in raw_cookie and len(raw_cookie.strip()) > 16 else "")
        if not sessdata:
            raise RuntimeError("未能从输入中解析出 SESSDATA")
        profile = await self._fetch_profile(
            sessdata,
            bili_jct=parsed.get("bili_jct", ""),
            dede_uid=parsed.get("DedeUserID", ""),
        )
        self._save(profile)
        return self.status_dict()

    def logout(self) -> dict[str, Any]:
        self._account = {}
        if self.store_path.exists():
            self.store_path.unlink(missing_ok=True)
        self.config.app.plugins.bilibili.sessdata = ""
        self.config.save_app(self.config.app)
        self.auth_revision += 1
        return self.status_dict()
