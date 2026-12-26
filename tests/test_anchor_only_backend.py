from __future__ import annotations

import json
from pathlib import Path

from app.adapters.anchor import AnchorService
from app.config import ConfigManager


def _config_with_plugins(tmp_path: Path, plugins_yaml: str) -> ConfigManager:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "app.yaml").write_text(plugins_yaml, encoding="utf-8")
    return ConfigManager(tmp_path)


def test_legacy_whalebridge_config_key_loads_as_anchor(tmp_path: Path):
    cfg = _config_with_plugins(
        tmp_path,
        "plugins:\n  whalebridge:\n    install_dir: ''\n    port: 3902\n    http_port: 3000\n    manage_lifecycle: false\n    qr_ttl_sec: 99\n",
    )
    anchor = cfg.app.plugins.anchor
    assert type(anchor).__name__ == "AnchorConfig"
    assert anchor.http_port == 3000
    assert anchor.ws_port == 3001  # the old WhaleBridge-only `port` field is ignored
    assert anchor.manage_lifecycle is False
    assert anchor.qr_ttl_sec == 99
    dumped = cfg.app.plugins.model_dump()
    assert "anchor" in dumped and "whalebridge" not in dumped

    # A customized legacy WS-port override must survive the schema rename; default 3902 must not.
    cfg_override = _config_with_plugins(
        tmp_path,
        "plugins:\n  whalebridge:\n    port: 3101\n",
    )
    assert cfg_override.app.plugins.anchor.ws_port == 3101


def test_anchor_service_uses_explicit_anchor_root_without_legacy_injection_fields(tmp_path: Path, monkeypatch):
    root = tmp_path / "anchor-test"
    root.mkdir()
    for name in ("onebot.cjs", "serve.mjs", "standalone.cjs", "node.exe", "QQNT.dll"):
        (root / name).write_bytes(b"test")
    cfg = _config_with_plugins(
        tmp_path,
        "plugins:\n  anchor:\n    install_dir: " + json.dumps(str(root)) + "\n    http_port: 39123\n    ws_port: 39124\n",
    )
    svc = AnchorService(cfg)
    svc._qq_running_pids = lambda: []  # type: ignore[method-assign]
    monkeypatch.setattr("app.adapters.anchor._port_open", lambda *args, **kwargs: False)
    assert svc._install_root() == root
    assert cfg.app.plugins.anchor.http_port == 39123
    assert cfg.app.plugins.anchor.ws_port == 39124
    info = svc.detect()
    assert info["installed"] is True and info["backend"] == "anchor"
    assert info["port"] == 39124 and info["http_port"] == 39123
    assert info["engine_online"] is False


def test_qq_page_has_no_legacy_backend_selector():
    qq_js = (Path(__file__).resolve().parents[1] / "web" / "js" / "pages" / "qq.js").read_text(encoding="utf-8")
    assert "/api/backends/anchor" in qq_js
    assert "/api/backends/whalebridge" not in qq_js
    assert "wb-backend-pref" not in qq_js
    assert "旧版后端" not in qq_js
    assert "auto | anchor | whalebridge" not in (Path(__file__).resolve().parents[1] / "app" / "config.py").read_text(encoding="utf-8")

async def test_anchor_api_is_live_and_retired_url_aliases_are_gone(tmp_path):
    import httpx
    from app.runtime import SoulFlowRuntime
    from app.server.api import create_app

    runtime = SoulFlowRuntime(tmp_path)
    await runtime.start()
    try:
        assert not hasattr(runtime, "whalebridge")
        async def fake_detect():
            return {"installed": True, "backend": "anchor", "port": 3001, "engine_online": False, "issues": []}
        runtime.anchor.detect_async = fake_detect  # type: ignore[method-assign]
        app = create_app(runtime)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            response = await client.get("/api/backends/anchor")
            assert response.status_code == 200
            assert response.json()["backend"] == "anchor"
            for path in ("/api/backends/whalebridge", "/api/backends/whalebridge/qr"):
                assert (await client.get(path)).status_code == 404
            refused = await client.post("/api/backends/anchor/launch", json={})
            assert refused.status_code == 409
            assert "Anchor" in refused.json()["detail"]
            assert "旧版后端" not in refused.json()["detail"]
    finally:
        await runtime.stop()
