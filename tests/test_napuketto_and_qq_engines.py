from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from app.adapters.napuketto import (
    NapukettoService,
    is_valid_qq_uin,
    node_version_supported,
    parse_node_version,
)
from app.config import ConfigManager, mask_account, mask_secret
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def _make_fake_napuketto(root: Path, version: str = "1.0.1") -> Path:
    cli_dir = root / "node_modules" / "@napuketto" / "cli"
    (cli_dir / "dist").mkdir(parents=True, exist_ok=True)
    (cli_dir / "dist" / "index.mjs").write_text("// fake napuketto cli\n", encoding="utf-8")
    (cli_dir / "package.json").write_text(json.dumps({"name": "@napuketto/cli", "version": version}), encoding="utf-8")
    return root


def test_node_version_and_uin_validators():
    assert parse_node_version("v24.16.0") == (24, 16, 0)
    assert parse_node_version("24.11.0\n") == (24, 11, 0)
    assert parse_node_version("not-a-version") is None

    assert node_version_supported((24, 11, 0)) is True
    assert node_version_supported((24, 16, 0)) is True
    assert node_version_supported((25, 0, 0)) is True
    assert node_version_supported((24, 10, 9)) is False
    assert node_version_supported((22, 11, 0)) is False
    assert node_version_supported(None) is False

    assert is_valid_qq_uin("2000123456") is True
    assert is_valid_qq_uin("38492017") is True
    assert is_valid_qq_uin("123456") is False
    assert is_valid_qq_uin("654321") is False
    assert is_valid_qq_uin("11111111") is False
    assert is_valid_qq_uin("1234") is False
    assert is_valid_qq_uin("abc12345") is False


def test_config_engine_mode_and_napuketto_masking(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    assert cm.app.onebot.engine_mode == "anchor"  # backward-compatible default

    cfg = cm.app.model_copy(deep=True)
    cfg.onebot.engine_mode = "napuketto"
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cfg.plugins.napuketto.token = "super-secret-napuketto-token"
    cm.save_app(cfg)

    reloaded = ConfigManager(tmp_path)
    assert reloaded.app.onebot.engine_mode == "napuketto"
    masked = reloaded.masked_app_dict()
    npk_m = masked["plugins"]["napuketto"]
    assert npk_m["has_token"] is True
    assert npk_m["token"] == mask_secret("super-secret-napuketto-token")
    assert "super-secret" not in npk_m["token"]
    assert npk_m["qq_uin"] == mask_account("2000123456")
    assert "2000123456" not in json.dumps(masked)

    # Unknown engine_mode normalizes safely to anchor
    bad = cm.app.model_dump()
    bad["onebot"]["engine_mode"] = "unknown_mode"
    assert ConfigManager(tmp_path).app.model_validate(bad).onebot.engine_mode == "anchor"


def test_napuketto_render_toml_and_ensure_config(tmp_path: Path):
    cm = ConfigManager(tmp_path)
    svc = NapukettoService(cm)

    with pytest.raises(RuntimeError, match="Bot QQ"):
        svc.render_toml()

    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.qq_uin = "123456"  # placeholder rejected
    cm.save_app(cfg)
    with pytest.raises(RuntimeError, match="Bot QQ"):
        svc.render_toml()

    cfg.plugins.napuketto.qq_uin = "2000123456"
    cfg.plugins.napuketto.http_port = 39200
    cfg.plugins.napuketto.ws_port = 39201
    cfg.plugins.napuketto.token = "tok_local_99"
    cm.save_app(cfg)

    npk_root = _make_fake_napuketto(tmp_path / "napuketto")
    toml_path = svc.ensure_config(npk_root, validate=False)
    assert toml_path.is_file()
    body = toml_path.read_text(encoding="utf-8")
    assert 'qq = "2000123456"' in body
    assert 'token = "tok_local_99"' in body
    assert "port = 39200" in body
    assert "port = 39201" in body
    assert 'messagePostFormat = "array"' in body
    assert svc.read_token() == "tok_local_99"


def test_napuketto_detect_qr_and_online_states(tmp_path: Path, monkeypatch):
    npk_root = _make_fake_napuketto(tmp_path / "napuketto", version="1.0.1")
    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.onebot.engine_mode = "napuketto"
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cfg.plugins.napuketto.http_port = 39300
    cfg.plugins.napuketto.ws_port = 39301
    cm.save_app(cfg)

    svc = NapukettoService(cm)
    svc._qq_running_pids = lambda: []  # type: ignore[method-assign]
    svc.resolve_node = lambda root=None: ("/fake/node", "v24.16.0", True)  # type: ignore[method-assign]
    monkeypatch.setattr("app.adapters.napuketto._port_open", lambda *a, **kw: False)
    monkeypatch.setattr("app.adapters.napuketto._pid_alive", lambda pid: pid == 4242)

    # Case 1: installed, node ok, stopped
    info = svc.detect()
    assert info["installed"] is True
    assert info["backend"] == "napuketto"
    assert info["version"] == "1.0.1"
    assert info["node_ok"] is True
    assert info["qq_uin_valid"] is True
    assert info["qq_uin_masked"] == mask_account("2000123456")
    assert "2000123456" not in json.dumps(info)
    assert info["login_phase"] == "stopped"

    # Case 2: process running + fresh QR PNG in <data_root>/<uin>/cache/qr/qrcode.png
    droot = svc.data_root(npk_root)
    uin_dir = droot / "2000123456"
    qr_file = uin_dir / "cache" / "qr" / "qrcode.png"
    qr_file.parent.mkdir(parents=True, exist_ok=True)
    qr_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200)
    (uin_dir / "runtime.json").write_text(
        json.dumps({"uin": "2000123456", "pid": 4242, "status": "running", "kind": "single-boot", "startedAt": "2026-12-26T00:00:00Z"}),
        encoding="utf-8",
    )
    info_qr = svc.detect()
    assert info_qr["serve_alive"] is True
    assert info_qr["qr_available"] is True
    assert info_qr["login_phase"] == "waiting_qr"

    # Case 3: stale QR PNG -> qr_expired
    old_ts = time.time() - 300
    os.utime(qr_file, (old_ts, old_ts))
    info_exp = svc.detect()
    assert info_exp["qr_available"] is False
    assert info_exp["qr_stale"] is True
    assert info_exp["login_phase"] == "qr_expired"

    # Case 4: HTTP health online -> login_phase == online & masked self UID
    svc._onebot_http_health = lambda hp, wp, tok="": {  # type: ignore[method-assign]
        "ok": True,
        "backend": "napuketto",
        "app_name": "napuketto",
        "version": "1.0.1",
        "online": True,
        "httpPort": hp,
        "wsPort": wp,
        "self": {"user_id": 2000123456, "nickname": "TestBot"},
    }
    info_on = svc.detect()
    assert info_on["engine_online"] is True
    assert info_on["login_phase"] == "online"
    assert info_on["engine"]["self"]["nickname"] == "TestBot"
    assert info_on["engine"]["self"]["user_id_masked"] == mask_account("2000123456")
    assert "2000123456" not in json.dumps(info_on)


def test_napuketto_doctor_masks_raw_uin(tmp_path: Path, monkeypatch):
    npk_root = _make_fake_napuketto(tmp_path / "napuketto")
    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cm.save_app(cfg)

    svc = NapukettoService(cm)
    svc.resolve_node = lambda root=None: ("/fake/node", "v24.16.0", True)  # type: ignore[method-assign]

    fake_json = json.dumps({
        "status": "pass",
        "summary": {"pass": 2, "warn": 0, "fail": 0},
        "checks": [
            {"group": "runtime", "id": "node-version", "status": "pass", "message": "Node.js 24.16.0 OK"},
            {"group": "listeners", "id": "port-bind", "status": "pass", "message": "2000123456 TCP 3001 OK"},
        ],
    })
    monkeypatch.setattr(
        "app.adapters.napuketto.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=fake_json, stderr=""),
    )
    doc = svc.doctor()
    assert doc["ok"] is True
    assert doc["status"] == "pass"
    assert len(doc["checks"]) == 2
    assert "2000123456" not in json.dumps(doc)
    assert mask_account("2000123456") in doc["checks"][1]["message"]


@pytest.mark.asyncio
async def test_3mode_qq_engine_api_and_masked_put(tmp_path: Path):
    npk_root = _make_fake_napuketto(tmp_path / "napuketto")
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        # Configure Napuketto in memory
        cfg = rt.config.app.model_copy(deep=True)
        cfg.onebot.engine_mode = "napuketto"
        cfg.plugins.napuketto.install_dir = str(npk_root)
        cfg.plugins.napuketto.qq_uin = "2000123456"
        cfg.plugins.napuketto.token = "secret_npk_tok_1234"
        rt.config.save_app(cfg)

        assert rt.active_qq_engine_mode() == "napuketto"
        assert rt.active_qq_engine() is rt.napuketto

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            # 1) PUT /api/config/app preserves masked Napuketto token & qq_uin
            got_cfg = (await client.get("/api/config/app")).json()
            assert got_cfg["plugins"]["napuketto"]["qq_uin"] == mask_account("2000123456")
            assert got_cfg["plugins"]["napuketto"]["token"] == mask_secret("secret_npk_tok_1234")
            put_res = await client.put("/api/config/app", json=got_cfg)
            assert put_res.status_code == 200
            assert rt.config.app.plugins.napuketto.qq_uin == "2000123456"
            assert rt.config.app.plugins.napuketto.token == "secret_npk_tok_1234"

            # 2) GET /api/qq/engine for external mode
            ext = await client.get("/api/qq/engine", params={"mode": "external"})
            assert ext.status_code == 200
            ext_j = ext.json()
            assert ext_j["backend"] == "external"
            assert ext_j["managed"] is False

            # 3) External launch rejected cleanly with 400
            ext_launch = await client.post("/api/qq/engine/launch", json={"confirm": True, "mode": "external"})
            assert ext_launch.status_code == 400

            # 4) Napuketto launch without confirm -> 409
            no_conf = await client.post("/api/qq/engine/launch", json={"confirm": False, "mode": "napuketto"})
            assert no_conf.status_code == 409

            # 5) Mock Napuketto QR image endpoint
            qr_file = rt.napuketto.data_root(npk_root) / "2000123456" / "cache" / "qr" / "qrcode.png"
            qr_file.parent.mkdir(parents=True, exist_ok=True)
            qr_bytes = b"\x89PNG\r\n\x1a\n" + b"Q" * 160
            qr_file.write_bytes(qr_bytes)
            qr_resp = await client.get("/api/qq/engine/qr", params={"mode": "napuketto"})
            assert qr_resp.status_code == 200
            assert qr_resp.content == qr_bytes
            assert qr_resp.headers.get("cache-control") == "no-store"

            # 6) Mock Napuketto launch (waiting QR)
            async def fake_launch(*, stop_desktop_qq: bool = False):
                return {
                    "ok": True,
                    "backend": "napuketto",
                    "pid": 8888,
                    "port": 3001,
                    "http_port": 3000,
                    "qr_needed": True,
                    "qr_url": "https://xui.ptlogin2.qq.com/qr_demo",
                    "health": {"ok": False, "self": {}},
                }

            rt.napuketto.launch_async = fake_launch  # type: ignore[method-assign]
            launched = await client.post("/api/qq/engine/launch", json={"confirm": True, "mode": "napuketto"})
            assert launched.status_code == 200
            lj = launched.json()
            assert lj["backend"] == "napuketto"
            assert lj["qr_needed"] is True
            assert rt._qq_engine_launched_by_us == "napuketto"

            # 7) External doctor returns structured checks
            ext_doc = await client.get("/api/qq/engine/doctor", params={"mode": "external"})
            assert ext_doc.status_code == 200
            assert ext_doc.json()["mode"] == "external"
            assert isinstance(ext_doc.json()["checks"], list)

            # 8) Switching to external mode makes active_qq_engine() -> None
            ext_conn = await client.post("/api/qq/engine/connect", json={"mode": "external"})
            assert ext_conn.status_code == 200
            assert rt.active_qq_engine_mode() == "external"
            assert rt.active_qq_engine() is None
    finally:
        await rt.stop(stop_anchor=False)


@pytest.mark.asyncio
async def test_qq_adapter_meme_gif_uses_base64_for_napuketto_and_external(tmp_path: Path):
    rt = SoulFlowRuntime(tmp_path)
    sent_payloads: list[dict] = []

    async def fake_request(action: str, params: dict):
        sent_payloads.append({"action": action, "params": params})
        return {"message_id": "998877"}

    rt.qq_adapter.online = True
    rt.qq_adapter.request = fake_request  # type: ignore[method-assign]
    gif_bytes = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"

    # In napuketto mode: GIF goes as base64:// directly (no Anchor file://D:/ hack)
    rt.config.app.onebot.engine_mode = "napuketto"
    r1 = await rt.qq_adapter.send_meme("qq:group:1001", gif_bytes, mime="image/gif")
    assert r1.ok is True
    assert sent_payloads[-1]["params"]["message"][0]["data"]["file"].startswith("base64://")

    # In external mode: GIF also goes as base64://
    rt.config.app.onebot.engine_mode = "external"
    r2 = await rt.qq_adapter.send_meme("qq:group:1001", gif_bytes, mime="image/gif")
    assert r2.ok is True
    assert sent_payloads[-1]["params"]["message"][0]["data"]["file"].startswith("base64://")

    # Local media path allowlist trusts napuketto_dir
    npk_img = tmp_path / "napuketto" / "data" / "2000123456" / "cache" / "pic.png"
    npk_img.parent.mkdir(parents=True, exist_ok=True)
    npk_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    assert rt.qq_adapter._is_allowed_local_media_path(npk_img, {".png"}, 1024 * 1024) is True


def test_build_beta_anchor_free_public_modes(tmp_path: Path):
    from scripts.build_beta import build_beta

    # Build synthetic runtime + exe + napuketto fixtures
    fake_exe = tmp_path / "soulflow-desktop.exe"
    fake_exe.write_bytes(b"MZ" + b"\x00" * 32)
    future = time.time() + 3600
    os.utime(fake_exe, (future, future))

    fake_runtime = tmp_path / "runtime"
    (fake_runtime / "python").mkdir(parents=True)
    (fake_runtime / "python" / "python.exe").write_bytes(b"MZ")
    (fake_runtime / "runtime_version.txt").write_text("3.12.10\n", encoding="utf-8")

    # 1) External mode (default public mode): 0 anchor, 0 napuketto
    out_ext = tmp_path / "out_ext"
    rep_ext = build_beta(
        version="1.2.12",
        out_dir=out_ext,
        runtime_src=fake_runtime,
        engine="external",
        exe=fake_exe,
    )
    assert rep_ext["engine"] == "external"
    assert rep_ext["bundled_anchor"] is False
    assert rep_ext["bundled_napuketto"] is False
    stage_ext = Path(rep_ext["stage_dir"])
    assert not (stage_ext / "user_data" / "anchor").exists()
    app_ext = yaml.safe_load((stage_ext / "user_data" / "config" / "app.yaml").read_text(encoding="utf-8"))
    assert app_ext["onebot"]["engine_mode"] == "external"
    assert "纯协议解耦公开版" in (stage_ext / "README_BETA.txt").read_text(encoding="utf-8")

    # 2) Napuketto mode with clean @napuketto/cli + portable node.exe (excludes runtime data/logs/toml)
    fake_npk = _make_fake_napuketto(tmp_path / "src_npk")
    (fake_npk / "napuketto.toml").write_text('qq = "2000123456"\n', encoding="utf-8")
    (fake_npk / "data").mkdir()
    (fake_npk / "data" / "secret.db").write_bytes(b"secret")
    fake_node = tmp_path / "node_bin" / "node.exe"
    fake_node.parent.mkdir()
    fake_node.write_bytes(b"MZ")
    (fake_node.parent / "LICENSE").write_text("MIT\n", encoding="utf-8")

    out_npk = tmp_path / "out_npk"
    rep_npk = build_beta(
        version="1.2.12",
        out_dir=out_npk,
        runtime_src=fake_runtime,
        engine="napuketto",
        napuketto_src=fake_npk,
        node_exe=fake_node,
        exe=fake_exe,
    )
    assert rep_npk["engine"] == "napuketto"
    assert rep_npk["bundled_anchor"] is False
    assert rep_npk["bundled_napuketto"] is True
    assert rep_npk["bundled_node"] is True
    stage_npk = Path(rep_npk["stage_dir"])
    assert not (stage_npk / "user_data" / "anchor").exists()
    assert (stage_npk / "user_data" / "napuketto" / "node_modules" / "@napuketto" / "cli" / "dist" / "index.mjs").is_file()
    assert not (stage_npk / "user_data" / "napuketto" / "napuketto.toml").exists()
    assert not (stage_npk / "user_data" / "napuketto" / "data" / "secret.db").exists()
    assert (stage_npk / "runtime" / "node" / "node.exe").is_file()
    app_npk = yaml.safe_load((stage_npk / "user_data" / "config" / "app.yaml").read_text(encoding="utf-8"))
    assert app_npk["onebot"]["engine_mode"] == "napuketto"


def test_qq_channel_adapter_health_reads_online_flag(tmp_path: Path):
    """QQOneBotAdapter exposes `.online` (not `.connected`); channel hub health must report running when online."""
    from types import SimpleNamespace
    from app.channels.qq import QQOneBotChannelAdapter

    cfg = ConfigManager(tmp_path)
    cfg.app.onebot.enabled = True
    cfg.app.onebot.engine_mode = "anchor"
    cfg.app.onebot.connection_mode = "forward"
    cfg.app.onebot.account_id = "2000123456"

    fake_qq = SimpleNamespace(online=True, self_nickname="测试机器人", last_error="stale err")
    ch = QQOneBotChannelAdapter(cfg, fake_qq)
    h = ch.health()
    assert h["status"] == "running"
    assert h["online"] is True
    assert h["account_name"] == "测试机器人"
    assert h["last_error"] == ""
    assert "已连接" in h["detail"]

    fake_qq.online = False
    h2 = ch.health()
    assert h2["status"] == "degraded"
    assert h2["online"] is False
    assert h2["last_error"] == "stale err"
    assert "重连中" in h2["detail"]


def test_napuketto_stop_reports_real_failure_and_process_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """L2: NapukettoService.stop() must surface CLI errors / still-alive processes instead of always returning ok=True."""
    import subprocess
    from app.adapters.napuketto import NapukettoService

    cfg = ConfigManager(tmp_path)
    npk_root = _make_fake_napuketto(tmp_path / "npk")
    cfg.app.plugins.napuketto.install_dir = str(npk_root)
    cfg.app.plugins.napuketto.qq_uin = "2000123456"
    svc = NapukettoService(cfg)
    monkeypatch.setattr(svc, "resolve_node", lambda _root=None: ("node", "v24.11.0", True))

    # 1) CLI exits non-zero and process stays alive -> ok=False, stopped=False
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "permission denied"),
    )
    monkeypatch.setattr(
        svc,
        "_read_runtime_processes",
        lambda _droot, _uin: {"serve_pid": 4321, "serve_alive": True, "qq_pid": 0, "qq_alive": False},
    )
    bad = svc.stop()
    assert bad["ok"] is False
    assert bad["stopped"] is False
    assert bad["returncode"] == 1
    assert "permission denied" in bad["error"]

    # 2) CLI exits 0 and no process remains alive -> ok=True, stopped=True
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "stopped", ""),
    )
    monkeypatch.setattr(
        svc,
        "_read_runtime_processes",
        lambda _droot, _uin: {"serve_pid": 0, "serve_alive": False, "qq_pid": 0, "qq_alive": False},
    )
    good = svc.stop()
    assert good["ok"] is True
    assert good["stopped"] is True
    assert good["returncode"] == 0


def test_napuketto_find_qr_png_isolated_by_configured_uin(tmp_path: Path):
    """L3: When qq_uin is configured, _find_qr_png() must NOT fall back to another account's QR."""
    from app.adapters.napuketto import NapukettoService

    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.napuketto.qq_uin = "2000111111"
    svc = NapukettoService(cfg)

    droot = tmp_path / "npk_data"
    other_qr = droot / "2000999999" / "cache" / "qr" / "qrcode.png"
    other_qr.parent.mkdir(parents=True, exist_ok=True)
    other_qr.write_bytes(b"\x89PNG\r\n\x1a\n" + b"X" * 200)

    # Configured UIN has no QR -> MUST return None (never leak other account's QR)
    assert svc._find_qr_png(droot, "2000111111") is None
    # Unconfigured (empty) UIN may still discover latest QR
    assert svc._find_qr_png(droot, "") == other_qr

    # Once configured UIN has a valid QR (>100B), return exact match
    own_qr = droot / "2000111111" / "cache" / "qr" / "qrcode.png"
    own_qr.parent.mkdir(parents=True, exist_ok=True)
    own_qr.write_bytes(b"\x89PNG\r\n\x1a\n" + b"Y" * 200)
    assert svc._find_qr_png(droot, "2000111111") == own_qr


def test_app_example_yaml_parses_and_uses_napuketto(tmp_path: Path):
    """L4: config/app.example.yaml must be valid YAML and include engine_mode=napuketto + plugins.napuketto."""
    repo_root = Path(__file__).resolve().parents[1]
    sample = repo_root / "config" / "app.example.yaml"
    assert sample.is_file()
    parsed = yaml.safe_load(sample.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    assert parsed["persona"]["file"] == "config/persona.md"
    assert parsed["onebot"]["engine_mode"] == "napuketto"
    assert "napuketto" in parsed["plugins"]


def test_export_public_repo_passes_audit_and_honors_version(tmp_path: Path):
    """M1: scripts/export_public_repo.py must pass its own leak/secret audit on the live tree and honor --version."""
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "scripts" / "export_public_repo.py"
    if not script_path.is_file():
        pytest.skip("export_public_repo.py is private-repo only")

    from scripts.export_public_repo import export_public_repo

    out_dir = tmp_path / "pub_export"
    res = export_public_repo(out_dir, version="1.2.99")
    assert res["version"] == "1.2.99"
    assert res["audit"]["name_hit_count"] == 0
    assert res["audit"]["secret_hit_count"] == 0
    assert res["audit"]["large_files"] == []
    assert 'version = "1.2.99"' in (out_dir / "pyproject.toml").read_text(encoding="utf-8")
    assert "v1.2.99.zip" in (out_dir / "README.md").read_text(encoding="utf-8")
