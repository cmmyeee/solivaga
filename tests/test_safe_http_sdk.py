from __future__ import annotations

import re
import socket
from pathlib import Path
from types import SimpleNamespace

import httpx

from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.plugins import safe_http
from app.plugins.loader import PluginAPI

ROOT = Path(__file__).resolve().parents[1]


def _api(tmp_path: Path) -> PluginAPI:
    firewall = ContentFirewall(ConfigManager(tmp_path))
    return PluginAPI(SimpleNamespace(firewall=firewall), "safe_http_test", tmp_path / "plugin_data")


def _factory(handler):
    transport = httpx.MockTransport(handler)

    def factory(**kwargs):
        kwargs.setdefault("trust_env", False)
        return httpx.AsyncClient(transport=transport, **kwargs)

    return factory


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class _ExplodingBodyStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        if False:
            yield b""
        raise AssertionError("body must not be read after Content-Type rejection")


def _public_dns(monkeypatch) -> None:
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 0)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def test_validate_public_url_blocks_ssrf_syntax_and_private_dns(tmp_path, monkeypatch):
    fw = ContentFirewall(ConfigManager(tmp_path))
    assert safe_http.validate_public_url("https://example.org/doc", fw) == (True, "")
    for bad in ("file:///etc/passwd", "http://127.0.0.1/admin", "https://user:pass@example.org/x"):
        assert safe_http.validate_public_url(bad, fw)[0] is False, bad
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", int(port or 0)))],
    )
    assert safe_http.validate_public_url("https://example.org/doc", fw) == (False, "private_or_internal_ip")
    assert safe_http.validate_public_url("https://example.org/doc", fw, resolve_dns=False) == (True, "")


async def test_fetch_public_url_revalidates_redirects_each_hop(tmp_path, monkeypatch):
    _public_dns(monkeypatch)
    api = _api(tmp_path)
    seen: list[str] = []
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.host == "a.example" and request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "http://10.0.0.1/admin"})
        if request.url.host == "a.example" and request.url.path == "/safe":
            return httpx.Response(302, headers={"Location": "https://b.example/final"})
        if request.url.host == "b.example" and request.url.path == "/final":
            return httpx.Response(200, json={"ok": True})
        raise AssertionError("unexpected request " + str(request.url))

    def validate(url: str) -> tuple[bool, str]:
        seen.append(url)
        return api.validate_public_url(url)

    res = await api.fetch_public_url(
        "https://a.example/start", validate=validate, client_factory=_factory(handler)
    )
    assert res["ok"] is False and res["error"] == "direct_ip_url"
    assert requests == ["https://a.example/start"]
    assert seen == ["https://a.example/start", "http://10.0.0.1/admin"]

    seen.clear()
    requests.clear()
    ok = await api.fetch_public_url(
        "https://a.example/safe", validate=validate, client_factory=_factory(handler)
    )
    assert ok["ok"] is True and ok["url"] == "https://b.example/final"
    assert ok["body"] == b'{"ok":true}'
    assert seen == ["https://a.example/safe", "https://b.example/final"]
    assert requests == ["https://a.example/safe", "https://b.example/final"]


async def test_fetch_public_url_limits_stream_bytes_and_filters_content_type(tmp_path, monkeypatch):
    _public_dns(monkeypatch)
    api = _api(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chunks":
            return httpx.Response(200, headers={"Content-Type": "application/json"}, stream=_ChunkStream([b"x" * 8, b"y" * 8]))
        if request.url.path == "/html":
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, content=b"<html></html>")
        if request.url.path == "/empty-type":
            return httpx.Response(200, content=b"{}")
        if request.url.path == "/wrong-type-stream":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_ExplodingBodyStream())
        raise AssertionError("unexpected request " + str(request.url))

    factory = _factory(handler)
    huge = await api.fetch_public_url("https://a.example/chunks", max_bytes=10, client_factory=factory)
    assert huge["ok"] is False and huge["error"] == "response_too_large"
    assert "body" not in huge

    bad_type = await api.fetch_public_url(
        "https://a.example/html", allowed_content_types=("application/json",), client_factory=factory
    )
    assert bad_type["ok"] is False and bad_type["error"] == "bad_content_type"
    bad_stream = await api.fetch_public_url(
        "https://a.example/wrong-type-stream", allowed_content_types=("application/json",), client_factory=factory
    )
    assert bad_stream["ok"] is False and bad_stream["error"] == "bad_content_type"
    assert bad_stream["status"] == 200

    missing = await api.fetch_public_url(
        "https://a.example/empty-type", allowed_content_types=("application/json",), client_factory=factory
    )
    assert missing["error"] == "bad_content_type"
    allowed_missing = await api.fetch_public_url(
        "https://a.example/empty-type", allowed_content_types=("application/json",),
        allow_missing_content_type=True, client_factory=factory,
    )
    assert allowed_missing["ok"] is True and allowed_missing["body"] == b"{}"


async def test_fetch_public_url_handles_timeout_and_redirect_policy(tmp_path, monkeypatch):
    _public_dns(monkeypatch)
    api = _api(tmp_path)
    hits: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append((request.method, str(request.url)))
        if request.url.path == "/slow":
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if request.url.path == "/loop":
            return httpx.Response(302, headers={"Location": "/loop"})
        if request.method == "POST":
            return httpx.Response(302, headers={"Location": "https://b.example/final"})
        return httpx.Response(200, text="ok")

    factory = _factory(handler)
    slow = await api.fetch_public_url("https://a.example/slow", timeout=0.01, client_factory=factory)
    assert slow["ok"] is False and slow["error"] == "timeout"

    loop = await api.fetch_public_url("https://a.example/loop", max_redirects=1, client_factory=factory)
    assert loop["ok"] is False and loop["error"] == "too_many_redirects"
    assert len([u for m, u in hits if u.endswith("/loop")]) == 2

    post = await api.fetch_public_url(
        "https://a.example/submit", method="POST", data={"x": "1"}, client_factory=factory
    )
    assert post["ok"] is False and post["error"] == "redirect_not_allowed"


def test_bundled_plugins_use_public_sdk_without_legacy_fetch_helpers():
    for path in sorted((ROOT / "plugins").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "api._manager" not in text, path
        assert "._manager" not in text, path
        assert "_firewall(api)" not in text, path
        assert not re.search(r"^(?:async )?def (_request_once|_fetch_follow|_new_client)\b", text, re.M), path
