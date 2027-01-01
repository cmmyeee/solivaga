"""SSRF-safe outbound HTTP helpers shared by PluginAPI and bundled plugins."""

from __future__ import annotations

import asyncio
import fnmatch
import ipaddress
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any
from urllib.parse import urljoin

import httpx

from . import url_safety


REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3

ClientFactory = Callable[..., httpx.AsyncClient]
UrlValidator = Callable[[str], tuple[bool, str] | Awaitable[tuple[bool, str]]]
HeadersArg = Mapping[str, str] | Callable[[str], Mapping[str, str]]


def _normalize_patterns(values: Iterable[str] | str | None) -> tuple[str, ...]:
    if isinstance(values, str):
        return (values.lower(),)
    return tuple(str(pattern).strip().lower() for pattern in (values or ()) if str(pattern).strip())


def _content_type_matches(
    headers: Mapping[str, str], patterns: tuple[str, ...], allow_missing: bool
) -> bool:
    if not patterns:
        return True
    content_type = str(headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if not content_type:
        return allow_missing
    return any(fnmatch.fnmatchcase(content_type, pattern) for pattern in patterns)


def validate_public_url(url: str, firewall: Any = None, *, resolve_dns: bool = True) -> tuple[bool, str]:
    """Apply syntax + firewall checks, optionally resolving DNS to global-only IPs."""
    if resolve_dns:
        return url_safety.is_public_http_url(url, firewall)
    return url_safety.is_public_url_syntax(url, firewall)


async def _run_validator(validator: UrlValidator, url: str) -> tuple[bool, str]:
    try:
        if inspect.iscoroutinefunction(validator):
            result = await validator(url)
        else:
            result = await asyncio.to_thread(validator, url)
            if inspect.isawaitable(result):
                result = await result
    except Exception:
        return False, "url_validation_failed"
    try:
        ok, reason = result
    except Exception:
        return False, "url_validation_failed"
    return bool(ok), str(reason or "")


async def request_once(
    client_factory: ClientFactory,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    params: Any = None,
    data: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allowed_content_types: Iterable[str] | str | None = None,
    allow_missing_content_type: bool = False,
) -> dict[str, Any]:
    """One bounded request without following redirects or validating the URL.

    The returned mapping keeps the historical plugin shape:
    ``status`` / ``headers`` / ``body`` / ``error``.  Optional Content-Type
    patterns are checked from response headers before any body bytes are read.
    """
    max_bytes = max(1, int(max_bytes))
    patterns = _normalize_patterns(allowed_content_types)
    try:
        async with client_factory(timeout=timeout) as client:
            async with client.stream(
                method, url, headers=dict(headers) if headers else None, params=params, data=data,
                follow_redirects=False,
            ) as resp:
                try:
                    net = resp.extensions.get("network_stream")
                    peer = net.get_extra_info("server_addr") if net is not None and hasattr(net, "get_extra_info") else None
                    if peer:
                        peer_host = peer[0] if isinstance(peer, (tuple, list)) else peer
                        if peer_host and not ipaddress.ip_address(str(peer_host)).is_global:
                            return {"status": 0, "headers": {}, "body": b"", "error": "private_or_internal_ip"}
                except ValueError:
                    pass
                except Exception:
                    pass
                status = int(resp.status_code)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if status in REDIRECT_STATUSES or status != 200:
                    return {"status": status, "headers": resp_headers, "body": b"", "error": ""}
                if not _content_type_matches(resp_headers, patterns, allow_missing_content_type):
                    return {"status": status, "headers": resp_headers, "body": b"", "error": "bad_content_type"}
                raw_len = resp_headers.get("content-length")
                if raw_len:
                    try:
                        if int(raw_len) > max_bytes:
                            return {"status": status, "headers": resp_headers, "body": b"", "error": "response_too_large"}
                    except ValueError:
                        pass
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        return {"status": status, "headers": resp_headers, "body": b"", "error": "response_too_large"}
                    buf.extend(chunk)
                return {"status": status, "headers": resp_headers, "body": bytes(buf), "error": ""}
    except httpx.TimeoutException:
        return {"status": 0, "headers": {}, "body": b"", "error": "timeout"}
    except (httpx.HTTPError, OSError):
        return {"status": 0, "headers": {}, "body": b"", "error": "http_error"}
    except Exception:
        return {"status": 0, "headers": {}, "body": b"", "error": "request_failed"}


def _headers_for(headers: HeadersArg | None, url: str) -> dict[str, str] | None:
    source = headers(url) if callable(headers) else headers
    return dict(source) if source else None


async def fetch(
    url: str,
    *,
    client_factory: ClientFactory,
    method: str = "GET",
    headers: HeadersArg | None = None,
    params: Any = None,
    data: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    firewall: Any = None,
    validate: UrlValidator | None = None,
    stop_if: Callable[[str], bool] | None = None,
    allowed_content_types: Iterable[str] | None = None,
    allow_missing_content_type: bool = False,
    tolerate_too_large: bool = False,
) -> dict[str, Any]:
    """Fetch a public URL with validation on every hop and bounded streaming.

    Redirects are followed manually from ``Location`` headers while the underlying
    httpx request always uses ``follow_redirects=False``.  Non-GET redirects are
    rejected because replaying request bodies across hosts is unsafe.
    """
    method = str(method or "GET").upper()
    max_bytes = max(1, int(max_bytes))
    max_redirects = max(0, int(max_redirects))
    validator: UrlValidator = validate or (lambda candidate: validate_public_url(candidate, firewall))
    patterns = _normalize_patterns(allowed_content_types)
    current = str(url)
    redirects = 0
    while True:
        ok, reason = await _run_validator(validator, current)
        if not ok:
            return {"ok": False, "error": reason or "url_rejected", "url": current}
        if stop_if is not None and stop_if(current):
            return {
                "ok": True, "status": 0, "headers": {}, "body": b"", "url": current,
                "error": "", "stopped": True,
            }
        try:
            hdrs = _headers_for(headers, current)
        except Exception:
            return {"ok": False, "error": "request_failed", "url": current}
        res = await request_once(
            client_factory,
            method,
            current,
            headers=hdrs,
            params=params if redirects == 0 else None,
            data=data if redirects == 0 else None,
            timeout=timeout,
            max_bytes=max_bytes,
            allowed_content_types=patterns,
            allow_missing_content_type=allow_missing_content_type,
        )
        err = str(res.get("error") or "")
        status = int(res.get("status") or 0)
        if err:
            if err == "response_too_large" and tolerate_too_large and status == 200:
                return {
                    "ok": True, "status": status, "headers": res["headers"], "body": b"", "url": current,
                    "error": "", "truncated": True,
                }
            return {"ok": False, "error": err, "status": status, "url": current}
        if status in REDIRECT_STATUSES:
            if method != "GET":
                return {"ok": False, "error": "redirect_not_allowed", "status": status, "url": current}
            location = str(res["headers"].get("location") or "")
            if not location:
                return {"ok": False, "error": "redirect_without_location", "status": status, "url": current}
            redirects += 1
            if redirects > max_redirects:
                return {"ok": False, "error": "too_many_redirects", "url": current}
            current = urljoin(current, location)
            continue
        if status != 200:
            return {"ok": False, "error": f"http_{status}", "status": status, "url": current}
        return {
            "ok": True, "status": status, "headers": res["headers"], "body": res["body"],
            "url": current, "error": "",
        }
