from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse
from app.config import ConfigManager


_URL_RE = re.compile(r"https?://[^\s<>\"'\]）)]+", re.IGNORECASE)
_SHORT_URL_HOSTS = {
    "bit.ly", "t.cn", "tinyurl.com", "url.cn", "dwz.cn", "suo.im",
    "is.gd", "rb.gy", "shorturl.at", "cutt.ly", "v.gd",
}
_TRUSTED_MEDIA_SUFFIXES = (
    "qq.com", "qpic.cn", "gtimg.cn", "bilibili.com", "b23.tv",
    "github.com", "zhihu.com", "douyin.com", "weibo.com",
)


class ContentFirewall:
    """Filters malicious/short/IP links, oversized or executable files before LLM ingestion."""

    def __init__(self, config: ConfigManager) -> None:
        self.config = config

    def is_suspicious_url(self, url: str) -> tuple[bool, str]:
        try:
            parsed = urlparse(url)
        except Exception:
            return True, "malformed_url"
        if parsed.scheme not in ("http", "https"):
            return True, "unsupported_scheme"
        if parsed.username or parsed.password:
            return True, "embedded_credentials"
        host = (parsed.hostname or "").lower().strip(".")
        if not host:
            return True, "empty_host"
        try:
            ipaddress.ip_address(host)
            return True, "direct_ip_url"
        except ValueError:
            pass
        if host in _SHORT_URL_HOSTS:
            return True, "short_url"
        path_low = parsed.path.lower()
        for ext in self.config.app.guard.blocked_file_extensions:
            if path_low.endswith(ext.lower()):
                return True, f"dangerous_ext:{ext}"
        return False, ""

    def sanitize_text(self, text: str, *, strip_all_urls: bool = False) -> str:
        if not text:
            return ""

        def _clean_bili_url(raw_u: str, host: str) -> str:
            parsed = urlparse(raw_u)
            if "b23.tv" in host:
                code = parsed.path.strip("/").split("/")[0]
                return f"https://b23.tv/{code}" if code else raw_u[:80]
            if "bilibili.com" in host:
                m_bv = re.search(r"(BV[1-9A-HJ-NP-Za-km-z]{10}|av\d{1,12})", parsed.path, re.IGNORECASE)
                if m_bv:
                    return f"https://www.bilibili.com/video/{m_bv.group(1)}"
                return f"{parsed.scheme}://{host}{parsed.path}"[:120]
            return raw_u[:120]

        def _repl(match: re.Match[str]) -> str:
            u = match.group(0)
            bad, _ = self.is_suspicious_url(u)
            if bad:
                return "[已拦截可疑链接]"
            host = (urlparse(u).hostname or "").lower()
            is_bili = any(host == s or host.endswith("." + s) for s in ("bilibili.com", "b23.tv"))
            if is_bili:
                return _clean_bili_url(u, host)
            if strip_all_urls:
                return "[链接]"
            if any(host == s or host.endswith("." + s) for s in _TRUSTED_MEDIA_SUFFIXES):
                return u
            return u[:120]

        cleaned = _URL_RE.sub(_repl, text)
        return cleaned.strip()

    def check_file(self, filename: str, size_bytes: int | None = None) -> tuple[bool, str]:
        name_low = (filename or "").strip().lower()
        for ext in self.config.app.guard.blocked_file_extensions:
            if name_low.endswith(ext.lower()):
                return False, f"[已拦截高风险文件: {filename[:40]}]"
        max_bytes = self.config.app.guard.max_safe_file_bytes
        if size_bytes is not None and size_bytes > max_bytes:
            mb = round(size_bytes / (1024 * 1024), 1)
            return False, f"[已拦截大文件({mb}MB): {filename[:40]}]"
        return True, ""
