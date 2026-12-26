from __future__ import annotations

import httpx
from PIL import Image
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


async def test_fastapi_endpoints_end_to_end(tmp_path):
    rt = SoulFlowRuntime(
        tmp_path,
        stream_vision_hooks={
            "capture_fn": lambda: (Image.new("RGB", (160, 90), (40, 80, 120)), 1280, 720),
            "title_fn": lambda: "Test Window",
            "ocr_hook": lambda crop: "Hello SoulFlow",
        },
    )
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300", headers={"X-SF-Token": app.state.console_token}) as client:
            h = await client.get("/api/health")
            assert h.status_code == 200 and h.json()["ok"] is True

            st = await client.get("/api/brain/state")
            assert st.status_code == 200
            assert st.json()["guard"]["paused_speaking"] is False

            # Pause & Resume speaking
            p = await client.post("/api/brain/control", json={"action": "pause_speaking"})
            assert p.status_code == 200 and p.json()["self_state"]["paused_speaking"] is True
            r = await client.post("/api/brain/control", json={"action": "resume"})
            assert r.status_code == 200 and r.json()["self_state"]["paused_speaking"] is False

            # Web chat intervene & timeline
            iv = await client.post(
                "/api/streams/web:main/intervene",
                json={"mode": "owner_chat", "text": "你好呀 SoulBot"},
            )
            assert iv.status_code == 200

            tl = await client.get("/api/streams/web:main/timeline")
            assert tl.status_code == 200
            assert len(tl.json()["messages"]) >= 1
            assert isinstance(tl.json()["diaries"], list)

            # Memory traversal rejected with 403
            bad = await client.get("/api/memory/file", params={"ref": "../../config/app.yaml"})
            assert bad.status_code == 403

            # StreamVision toggle + sample_once
            en = await client.post("/api/plugins/stream_vision/control", json={"action": "enable"})
            assert en.status_code == 200 and en.json()["enabled"] is True
            smp = await client.post("/api/plugins/stream_vision/control", json={"action": "sample_once"})
            assert smp.status_code == 200 and smp.json()["recorded"] is True

            # Models masked PUT preserves secret api_key
            await client.put(
                "/api/config/models",
                json={
                    "providers": [
                        {
                            "id": "main",
                            "name": "DeepSeek",
                            "base_url": "https://api.deepseek.com/v1",
                            "api_key": "sk-real-secret-value-1234",
                            "model": "deepseek-chat",
                        }
                    ],
                    "roles": {"planner": "main"},
                },
            )
            got_m = await client.get("/api/config/models")
            masked_key = got_m.json()["providers"][0]["api_key"]
            assert "sk-real-secret-value-1234" not in masked_key
            assert "***" in masked_key

            # Re-submitting masked payload preserves real secret
            await client.put("/api/config/models", json=got_m.json())
            assert rt.config.models.providers[0].api_key == "sk-real-secret-value-1234"

            # Mocked /models fetch using masked key resolves stored secret
            async def fake_list_models(base_url, api_key="", proxy_url="", timeout_seconds=15.0):
                assert api_key == "sk-real-secret-value-1234"
                return ["deepseek-chat", "deepseek-reasoner"]

            rt.gateway.list_models = fake_list_models  # type: ignore[method-assign]
            mf = await client.post(
                "/api/config/models/fetch",
                json={"provider_id": "main", "base_url": "https://api.deepseek.com/v1", "api_key": masked_key},
            )
            assert mf.status_code == 200 and mf.json()["models"] == ["deepseek-chat", "deepseek-reasoner"]

            # Plugins, logs, OneBot probe endpoints
            plg = await client.get("/api/plugins")
            assert plg.status_code == 200
            assert {"stream_vision", "memory", "surf", "bilibili", "qq", "memes", "autonomy"} <= {
                p["id"] for p in plg.json()["plugins"]
            }

            prb = await client.post("/api/onebot/probe")
            assert prb.status_code == 200 and prb.json()["ok"] is True

            rt.add_log("info", "test", "hello log")
            lg = await client.get("/api/logs")
            assert lg.status_code == 200 and any(x["message"] == "hello log" for x in lg.json()["items"])

            # Legacy desktop-injection endpoints are gone; only Anchor/OneBot forward/reverse remain.
            for retired_path in ("/api/onebot/attach/scan", "/api/onebot/attach/connect"):
                gone = await client.post(retired_path, json={"candidate_id": "cand1"})
                assert gone.status_code == 404
            assert not hasattr(rt, "qq_attach")
    finally:
        await rt.stop()


async def test_console_guard_requires_token_and_loopback_host(tmp_path):
    """控制台令牌 + Host 回环白名单：无令牌 401、外部域名 403、健康探活仍公开。"""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        web_dir = tmp_path / "web"
        web_dir.mkdir(exist_ok=True)
        (web_dir / "index.html").write_text(
            "<!doctype html><html><head><title>ui</title></head><body>console</body></html>",
            encoding="utf-8",
        )
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        token = app.state.console_token
        assert len(token) >= 24

        # 回环 Host 但没有令牌 -> 401
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as anon:
            assert (await anon.get("/api/brain/state")).status_code == 401
            assert (await anon.post("/api/brain/control", json={"action": "pause_speaking"})).status_code == 401
            # 健康探活保持公开，方便本地监控
            assert (await anon.get("/api/health")).status_code == 200

        # 外部域名（DNS rebinding）：无论有没有 token/cookie，连 GET / 都要 403，绝不吐出控制台令牌
        async with httpx.AsyncClient(transport=transport, base_url="http://evil.example") as rebind:
            assert (await rebind.get("/")).status_code == 403
            assert (await rebind.get("/api/brain/state")).status_code == 403
            assert (await rebind.get("/api/brain/state", headers={"X-SF-Token": token})).status_code == 403
            assert (await rebind.get("/api/brain/state", headers={"Cookie": f"sf_token={token}"})).status_code == 403

        # 外部 Origin 带有效 Cookie 发起写操作（CSRF）-> 403
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as csrf:
            res_csrf = await csrf.post(
                "/api/brain/control",
                json={"action": "pause_speaking"},
                headers={"Origin": "https://evil.example", "Cookie": f"sf_token={token}"},
            )
            assert res_csrf.status_code == 403

        # 带令牌（URL 查询串形式，供命令行排查）-> 200；令牌错误 -> 401
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as cli:
            ok = await cli.get("/api/brain/state", params={"token": token})
            assert ok.status_code == 200
            bad = await cli.get("/api/brain/state", headers={"X-SF-Token": "wrong-token-value"})
            assert bad.status_code == 401

        # 首屏会下发 HttpOnly cookie，让 <img src="/api/memes/.../raw"> 这类标签请求也能过闸
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:9300") as browser:
            page = await browser.get("/")
            assert page.status_code == 200 and "__SF_TOKEN__" in page.text
            cookie = page.cookies.get("sf_token")
            assert cookie == token
            # cookie 被浏览器自动带上后，图片/接口都应该放行
            via_cookie = await browser.get("/api/brain/state")
            assert via_cookie.status_code == 200
    finally:
        await rt.stop()
