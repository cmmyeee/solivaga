"""httpx client factory.

Why this exists: httpx reads system proxy settings by default (`trust_env=True`). On this
machine `no_proxy` contains `[::1]` — a value httpx's URLPattern parser rejects — so every
`httpx.AsyncClient()` raised `InvalidURL: Invalid port: ':1]'` at *construction* time, before
any request. That silently killed whole chat turns (the exception happened inside the planner
call). Requests should never depend on the shell's proxy env; only explicit config counts.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import normalize_proxy_url


def async_client(**kwargs: Any) -> httpx.AsyncClient:
    kwargs.setdefault("trust_env", False)
    proxy = kwargs.pop("proxy_url", None)
    if proxy is not None:
        clean = normalize_proxy_url(str(proxy))
        if clean:
            kwargs.setdefault("proxy", clean)
    return httpx.AsyncClient(**kwargs)


def sync_client(**kwargs: Any) -> httpx.Client:
    kwargs.setdefault("trust_env", False)
    proxy = kwargs.pop("proxy_url", None)
    if proxy is not None:
        clean = normalize_proxy_url(str(proxy))
        if clean:
            kwargs.setdefault("proxy", clean)
    return httpx.Client(**kwargs)
