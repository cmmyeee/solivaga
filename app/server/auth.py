from __future__ import annotations

import logging
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

TOKEN_HEADER = "x-sf-token"
TOKEN_COOKIE = "sf_token"
TOKEN_FILE_NAME = ".console_token"

_QUERY_TOKEN_RE = re.compile(r"([?&](?:token|access_token)=)[^&\s\"'<>]+", re.IGNORECASE)
_ACCESS_LOG_FILTER: "TokenRedactLogFilter | None" = None


def redact_token_text(text: str, extra_secrets: set[str] | None = None) -> str:
    """Mask query-string tokens (and optional raw secret values) before hitting logs."""
    out = _QUERY_TOKEN_RE.sub(r"\1***", str(text))
    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(secret) >= 8 and secret in out:
                out = out.replace(secret, "***")
    return out


class TokenRedactLogFilter(logging.Filter):
    """Redacts console/OneBot tokens from uvicorn access/error logs without breaking %-formatting."""

    def __init__(self) -> None:
        super().__init__()
        self.secrets: set[str] = set()

    def add_secret(self, token: str) -> None:
        tok = str(token or "").strip()
        if len(tok) >= 8:
            self.secrets.add(tok)

    def _mask_val(self, val: Any) -> Any:
        if isinstance(val, str):
            return redact_token_text(val, self.secrets)
        return val

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_token_text(record.msg, self.secrets)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(self._mask_val(a) for a in args)
        elif isinstance(args, dict):
            record.args = {k: self._mask_val(v) for k, v in args.items()}
        elif isinstance(args, str):
            record.args = redact_token_text(args, self.secrets)
        return True


def install_access_log_redaction(secret_token: str = "") -> TokenRedactLogFilter:
    """Attach a shared token-redacting filter idempotently to uvicorn loggers."""
    global _ACCESS_LOG_FILTER
    if _ACCESS_LOG_FILTER is None:
        _ACCESS_LOG_FILTER = TokenRedactLogFilter()
    if secret_token:
        _ACCESS_LOG_FILTER.add_secret(secret_token)
    for logger_name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        lg = logging.getLogger(logger_name)
        if _ACCESS_LOG_FILTER not in lg.filters:
            lg.addFilter(_ACCESS_LOG_FILTER)
    return _ACCESS_LOG_FILTER


def _normalize_host(raw: str) -> str:
    """Lower-case a Host header and drop a default port so comparisons stay stable."""
    host = str(raw or "").strip().lower()
    if not host:
        return ""
    if host.endswith(":80"):
        host = host[:-3]
    elif host.endswith(":443"):
        host = host[:-4]
    return host


class ConsoleAuth:
    """Loopback-only console guard: Host allowlist (anti DNS-rebinding) + per-install bearer token.

    Threat model: the server only ever listens on 127.0.0.1, so anything that can read the
    token file already owns the account. The token exists to stop *browser* cross-origin
    requests (CSRF) and DNS-rebinding pages from driving the console, and the Host allowlist
    keeps a rebound public domain name from being accepted as a first-party origin.
    """

    def __init__(self, data_dir: Path, *, host: str, port: int) -> None:
        self.path = Path(data_dir) / TOKEN_FILE_NAME
        self.token = self._load_or_create()
        self.allowed_hosts = self._build_allowed_hosts(host, port)

    def _load_or_create(self) -> str:
        try:
            existing = self.path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            existing = ""
        except Exception:
            existing = ""
        if len(existing) >= 24:
            return existing
        token = secrets.token_urlsafe(32)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(token, encoding="utf-8")
        except Exception:
            pass
        return token

    @staticmethod
    def _build_allowed_hosts(host: str, port: int) -> set[str]:
        hosts: set[str] = set()
        names = {"127.0.0.1", "localhost", "::1", "[::1]"}
        if host and host not in {"0.0.0.0", "::"}:
            names.add(host)
        for name in names:
            hosts.add(_normalize_host(name))
            if port:
                hosts.add(_normalize_host(f"{name}:{port}"))
        return hosts

    def host_allowed(self, host_header: str) -> bool:
        return _normalize_host(host_header) in self.allowed_hosts

    def token_matches(self, candidate: str | None) -> bool:
        value = str(candidate or "").strip()
        if not value:
            return False
        # compare_digest 对非 ASCII 的 str 会抛 TypeError（→ 500）。按 bytes 比较对任意
        # 输入都安全，且仍是常量时间。
        try:
            return secrets.compare_digest(value.encode("utf-8"), self.token.encode("utf-8"))
        except (UnicodeError, TypeError):
            return False

    @staticmethod
    def token_from_request(headers: dict[str, str], query_token: str = "") -> str:
        """Header wins, then cookie, then explicit query token (kept for one-off curl checks)."""
        direct = headers.get(TOKEN_HEADER) or headers.get("x-sf-token") or ""
        if direct:
            return direct
        cookie_header = headers.get("cookie") or ""
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == TOKEN_COOKIE and value:
                return value
        return query_token


def origin_allowed(origin: str, allowed_origins: list[str]) -> bool:
    """Only used for state-changing verbs; a present-but-foreign Origin is always rejected."""
    raw = str(origin or "").strip()
    if not raw:
        return True
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if not parsed.scheme or not parsed.hostname:
        return False
    for item in allowed_origins:
        try:
            want = urlparse(str(item))
        except Exception:
            continue
        if want.scheme == parsed.scheme and want.netloc.lower() == parsed.netloc.lower():
            return True
    return False
