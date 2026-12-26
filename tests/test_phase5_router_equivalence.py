from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute

from app.config import ConfigManager
from app.server.api import create_app

FIXTURE = Path(__file__).parent / "fixtures" / "phase5_route_table.json"


def _ann(a):
    if a is inspect._empty:
        return None
    if isinstance(a, type):
        return a.__name__
    return str(a)


def _snapshot(app):
    out = []
    for route in app.routes:
        kind = "http" if isinstance(route, APIRoute) else ("websocket" if isinstance(route, APIWebSocketRoute) else type(route).__name__.lower())
        item = {
            "kind": kind,
            "path": getattr(route, "path", None),
            "methods": sorted(getattr(route, "methods", None) or []),
            "name": getattr(route, "name", None),
        }
        if kind in ("http", "websocket") and hasattr(route, "endpoint"):
            sig = inspect.signature(route.endpoint)
            item["signature"] = [[p.name, str(p.kind), p.default is not inspect._empty, _ann(p.annotation)] for p in sig.parameters.values()]
            item["returns"] = _ann(sig.return_annotation)
            item["endpoint"] = route.endpoint.__name__
        out.append(item)
    return out


def _app(tmp_path):
    cm = ConfigManager(tmp_path)
    return create_app(SimpleNamespace(config=cm)), cm


def test_route_table_matches_pre_split_snapshot(tmp_path):
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    app, _ = _app(tmp_path)
    got = _snapshot(app)
    assert got == expected
    assert len(got) == 160  # 159 HTTP/WS route records + /static Mount
    assert sum(1 for r in got if r["kind"] == "http") == 156
    assert sum(1 for r in got if r["kind"] == "websocket") == 3
    # api_route catch-all keeps all four verbs
    catch_all = next(r for r in got if r["path"].endswith("/ext/{subpath:path}"))
    assert catch_all["methods"] == ["DELETE", "GET", "POST", "PUT"]


def _materialize(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


@pytest.mark.asyncio
async def test_console_guard_matrix_and_headers(tmp_path):
    app, cm = _app(tmp_path)
    token = app.state.console_token
    transport = httpx.ASGITransport(app=app)
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as anon:
        h = await anon.get("/api/health")
        assert h.status_code == 200 and h.json()["ok"] is True
        assert h.headers["x-frame-options"] == "DENY"
        assert h.headers["x-content-type-options"] == "nosniff"
        assert h.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in h.headers["content-security-policy"]
        unauth = await anon.get("/api/brain/state")
        assert unauth.status_code == 401
        assert unauth.headers["x-frame-options"] == "DENY"
        assert unauth.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in unauth.headers["content-security-policy"]
        # every protected /api route answers 401 before anything else (including validation)
        for r in expected:
            if r["kind"] != "http" or not r["path"].startswith("/api/") or r["path"] == "/api/health":
                continue
            resp = await anon.get(_materialize(r["path"]))
            assert resp.status_code == 401, (r["path"], resp.status_code)
        # 401 beats 422 for a body-bearing endpoint
        resp = await anon.post("/api/brain/control")
        assert resp.status_code == 401
        for p in ("/docs", "/redoc", "/openapi.json"):
            assert (await anon.get(p)).status_code == 404

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as trusted:
        assert (await trusted.post("/api/brain/control", headers={"X-SF-Token": token})).status_code == 422
        assert (await trusted.get("/api/desktop/info", headers={"X-SF-Token": token})).status_code == 200
        assert (await trusted.get("/api/desktop/info", cookies={"sf_token": token})).status_code == 200
        assert (await trusted.get("/api/desktop/info", params={"token": token})).status_code == 200
        # CSRF: valid token but foreign Origin on a write is refused
        csrf = await trusted.post(
            "/api/brain/control",
            json={"action": "pause_speaking"},
            headers={"X-SF-Token": token, "Origin": "https://evil.example"},
        )
        assert csrf.status_code == 403
        for retired in ("/api/onebot/attach/scan", "/api/onebot/attach/connect"):
            assert (await trusted.post(retired, json={}, headers={"X-SF-Token": token})).status_code == 404

    async with httpx.AsyncClient(transport=transport, base_url="http://evil.example") as rebind:
        assert (await rebind.get("/api/brain/state", headers={"X-SF-Token": token})).status_code == 403

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as page:
        r = await page.get("/")
        assert r.status_code == 200 and "__SF_TOKEN__" in r.text
        assert page.cookies.get("sf_token") == token


@pytest.mark.asyncio
async def test_two_apps_use_isolated_tokens_and_config(tmp_path):
    app1, cm1 = _app(tmp_path / "a")
    app2, cm2 = _app(tmp_path / "b")
    t1, t2 = app1.state.console_token, app2.state.console_token
    assert t1 != t2
    assert cm1.data_dir != cm2.data_dir

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://127.0.0.1:9300") as c1:
        assert (await c1.get("/api/desktop/info", headers={"X-SF-Token": t1})).status_code == 200
        assert (await c1.get("/api/desktop/info", headers={"X-SF-Token": t2})).status_code == 401
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://127.0.0.1:9300") as c2:
        assert (await c2.get("/api/desktop/info", headers={"X-SF-Token": t2})).status_code == 200
        assert (await c2.get("/api/desktop/info", headers={"X-SF-Token": t1})).status_code == 401


@pytest.mark.asyncio
async def test_untested_endpoint_families_and_removed_attach(tmp_path):
    from app.runtime import SoulFlowRuntime

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        headers = {"X-SF-Token": app.state.console_token}
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300", headers=headers) as client:
            for path in (
                "/api/autonomy/state", "/api/config/persona", "/api/memory/overview",
                "/api/memory/threads", "/api/guard/status", "/api/streams",
                "/api/visual_entities", "/api/memes",
            ):
                resp = await client.get(path)
                assert resp.status_code == 200, (path, resp.status_code, resp.text[:200])
            assert (await client.patch("/api/streams/web:main", json={"enabled": False})).status_code == 200
            assert (await client.patch("/api/streams/web:main", json={"enabled": True})).status_code == 200
            for retired in ("/api/onebot/attach/scan", "/api/onebot/attach/connect"):
                assert (await client.post(retired, json={})).status_code == 404
    finally:
        await rt.stop()
