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


def test_build_beta_base_cache_reuses_static_zip_without_duplicates(tmp_path: Path):
    import zipfile
    from scripts.build_beta import build_beta

    fake_exe = tmp_path / "soulflow-desktop.exe"
    fake_exe.write_bytes(b"MZ" + b"\x00" * 32)
    future = time.time() + 3600
    os.utime(fake_exe, (future, future))

    fake_runtime = tmp_path / "runtime"
    (fake_runtime / "python").mkdir(parents=True)
    (fake_runtime / "python" / "python.exe").write_bytes(b"MZ")
    (fake_runtime / "runtime_version.txt").write_text("3.12.10\n", encoding="utf-8")

    fake_npk = _make_fake_napuketto(tmp_path / "src_npk")
    fake_node = tmp_path / "node_bin" / "node.exe"
    fake_node.parent.mkdir()
    fake_node.write_bytes(b"MZ")

    out_dir = tmp_path / "out_cached"
    cache_dir = tmp_path / "base_cache"
    rep1 = build_beta(
        version="1.2.23", prefix="soulflow-public", out_dir=out_dir, runtime_src=fake_runtime,
        engine="napuketto", napuketto_src=fake_npk, node_exe=fake_node, exe=fake_exe,
        use_base_cache=True, cache_dir=cache_dir, keep_stage=False,
    )
    rep2 = build_beta(
        version="1.2.24", prefix="soulflow-public", out_dir=out_dir, runtime_src=fake_runtime,
        engine="napuketto", napuketto_src=fake_npk, node_exe=fake_node, exe=fake_exe,
        use_base_cache=True, cache_dir=cache_dir, keep_stage=False,
    )
    assert rep1["base_cache_hit"] is False
    assert rep2["base_cache_hit"] is True
    assert rep1["base_cache_key"] == rep2["base_cache_key"]
    assert rep2["stage_dir"] == ""
    with zipfile.ZipFile(rep2["zip"], "r") as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == len(set(names)), "zip must not contain duplicate entries"
        assert "soulflow-public/SoulFlow.exe" in names
        assert "soulflow-public/runtime/node/node.exe" in names
        assert "soulflow-public/versions/v1.2.24/version.json" in names
        assert "soulflow-public/versions/v1.2.23/version.json" not in names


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


def test_napuketto_launch_auto_falls_back_to_qr_only_on_quick_login_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When quickLoginWithUin fails with 快速登录未获确认, launch() must auto-retry with NAPUKETTO_QR_ONLY=1."""
    import subprocess
    from app.adapters.napuketto import NapukettoService

    cfg = ConfigManager(tmp_path)
    npk_root = _make_fake_napuketto(tmp_path / "npk")
    cfg.app.plugins.napuketto.install_dir = str(npk_root)
    cfg.app.plugins.napuketto.qq_uin = "2000123456"
    svc = NapukettoService(cfg)

    monkeypatch.setattr(svc, "resolve_node", lambda _root=None: ("node", "v24.16.0", True))
    monkeypatch.setattr(svc, "ensure_config", lambda _root=None, validate=False: npk_root / "data" / "napuketto.toml")
    monkeypatch.setattr(svc, "stop", lambda: {"ok": True, "stopped": True})
    monkeypatch.setattr(svc, "_onebot_http_health", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        svc,
        "_read_runtime_processes",
        lambda _droot, _uin: {"serve_pid": 0, "serve_alive": False, "qq_pid": 0, "qq_alive": False},
    )
    monkeypatch.setattr("app.adapters.napuketto.time.sleep", lambda _s: None)

    seen_envs: list[dict[str, str]] = []
    droot = svc.data_root(npk_root)

    class _FakeProc:
        def __init__(self, pid: int, rc: int | None):
            self.pid = pid
            self._rc = rc

        def poll(self) -> int | None:
            return self._rc

    def fake_popen(cmd, **kw):
        env = dict(kw.get("env") or {})
        seen_envs.append(env)
        stdout_fh = kw.get("stdout")
        if len(seen_envs) == 1:
            # First run (normal quick-login): simulate bootstrap rejection & rc=1
            if stdout_fh is not None:
                stdout_fh.write(b"[self-host] bootstrap \xe5\xa4\xb1\xe8\xb4\xa5: \xe5\xbf\xab\xe9\x80\x9f\xe7\x99\xbb\xe5\xbd\x95\xe6\x9c\xaa\xe8\x8e\xb7\xe7\xa1\xae\xe8\xae\xa4\n")
                stdout_fh.flush()
            return _FakeProc(1001, 1)
        # Second run (auto fallback with NAPUKETTO_QR_ONLY=1): write fresh QR png
        qr_file = droot / "2000123456" / "cache" / "qr" / "qrcode.png"
        qr_file.parent.mkdir(parents=True, exist_ok=True)
        qr_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"Z" * 200)
        return _FakeProc(1002, None)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    res = svc.launch()
    assert len(seen_envs) == 2
    assert "NAPUKETTO_QR_ONLY" not in seen_envs[0]
    assert seen_envs[1].get("NAPUKETTO_QR_ONLY") == "1"
    assert res["ok"] is True
    assert res["qr_needed"] is True
    assert res["qr_fallback_used"] is True
    assert res["pid"] == 1002

    # Explicit qr_only=True passes NAPUKETTO_QR_ONLY=1 on the very first attempt
    seen_envs.clear()

    def fake_popen_qr(cmd, **kw):
        env = dict(kw.get("env") or {})
        seen_envs.append(env)
        qr_file = droot / "2000123456" / "cache" / "qr" / "qrcode.png"
        qr_file.parent.mkdir(parents=True, exist_ok=True)
        qr_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"W" * 200)
        os.utime(qr_file, (time.time() + 10, time.time() + 10))
        return _FakeProc(1003, None)

    monkeypatch.setattr(subprocess, "Popen", fake_popen_qr)
    res2 = svc.launch(qr_only=True)
    assert len(seen_envs) == 1
    assert seen_envs[0].get("NAPUKETTO_QR_ONLY") == "1"
    assert res2["ok"] is True and res2["qr_needed"] is True


def _write_fake_releases(root: Path, *, plat: str, arch: str) -> None:
    rel_file = root / "node_modules" / "@napuketto" / "loader" / "releases.json"
    rel_file.parent.mkdir(parents=True, exist_ok=True)
    rel_file.write_text(
        json.dumps({
            "schema": 2,
            "known": [
                {"version": "9.9.33-51802", "platform": plat, "arch": arch, "url": "https://example.invalid/old.exe", "sha256": "0" * 64, "appid": 0, "source": "official"},
                {"version": "9.9.38-55723", "platform": plat, "arch": arch, "url": "https://example.invalid/new.exe", "sha256": "1" * 64, "appid": 0, "source": "official"},
            ],
        }),
        encoding="utf-8",
    )


def _write_fake_managed_qq(droot: Path, version: str, *, plat: str, arch: str) -> Path:
    target = droot / "qq-files" / f"{plat}-{arch}" / version
    app_dir = target / "versions" / version / "resources" / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "wrapper.node").write_bytes(b"FAKEWRAPPER")
    (app_dir / "major.node").write_bytes(b"FAKEMAJOR")
    (target / "runtime-inventory.sha256").write_text("deadbeef", encoding="utf-8")
    return target


def test_napuketto_qq_artifact_outdated_warning_and_managed_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Outdated local QQ must warn in detect()/doctor(), while use_managed_qq=True isolates via NAPUKETTO_QQ_FILES."""
    import subprocess
    from app.adapters.napuketto import NapukettoService, _qq_platform_arch, parse_qq_version

    assert parse_qq_version("9.9.25-40000") < parse_qq_version("9.9.33-51802") < parse_qq_version("9.9.38-55723")
    plat, arch = _qq_platform_arch()

    npk_root = _make_fake_napuketto(tmp_path / "npk")
    _write_fake_releases(npk_root, plat=plat, arch=arch)

    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cm.save_app(cfg)

    svc = NapukettoService(cm)
    svc.resolve_node = lambda _root=None: ("/fake/node", "v24.16.0", True)  # type: ignore[method-assign]
    svc._qq_running_pids = lambda: []  # type: ignore[method-assign]
    monkeypatch.setattr("app.adapters.napuketto._port_open", lambda *a, **kw: False)
    monkeypatch.setattr(
        NapukettoService,
        "_probe_local_qq_install",
        classmethod(lambda cls, explicit="": {
            "found": True,
            "version": "9.9.25-40000",
            "install_dir": r"C:\OldQQ",
            "wrapper_path": r"C:\OldQQ\versions\9.9.25-40000\resources\app\wrapper.node",
        }),
    )

    # 1) Old local QQ -> detect() flags outdated + doctor() appends qq-version-compat warn
    info = svc.detect()
    assert info["qq_artifact"]["status"] == "outdated"
    assert info["qq_artifact"]["active_version"] == "9.9.25-40000"
    assert info["qq_artifact"]["min_known_version"] == "9.9.33-51802"
    assert info["qq_artifact"]["recommended_version"] == "9.9.38-55723"
    assert any("低于兼容要求" in s for s in info["issues"])

    fake_doc_json = json.dumps({
        "status": "pass",
        "summary": {"pass": 1, "warn": 0, "fail": 0},
        "checks": [{"group": "runtime", "id": "node-version", "status": "pass", "message": "Node OK"}],
    })
    doc_envs: list[dict[str, str]] = []

    def fake_run(cmd, **kw):
        doc_envs.append(dict(kw.get("env") or {}))
        return SimpleNamespace(returncode=0, stdout=fake_doc_json, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    doc = svc.doctor()
    assert doc["status"] == "warn"
    assert any(c["id"] == "qq-version-compat" and c["status"] == "warn" for c in doc["checks"])
    assert "NAPUKETTO_QQ_FILES" not in doc_envs[-1]

    # 2) Outdated local QQ -> launch() transparently auto-downloads managed cache & injects NAPUKETTO_QQ_FILES
    droot = svc.data_root(npk_root)
    monkeypatch.setattr(svc, "ensure_config", lambda _root=None, validate=False: npk_root / "data" / "napuketto.toml")
    auto_dl_called: list[bool] = []

    def fake_sync_update(r, dr, ne, ent, *, enable_after=True):
        auto_dl_called.append(True)
        md = _write_fake_managed_qq(dr, "9.9.38-55723", plat=plat, arch=arch)
        return {"ready": True, "version": "9.9.38-55723", "dir": str(md)}

    monkeypatch.setattr(svc, "_run_qq_update_sync", fake_sync_update)
    seen_launch_envs: list[dict[str, str]] = []
    monkeypatch.setattr(svc, "stop", lambda: {"ok": True, "stopped": True})
    monkeypatch.setattr(svc, "_onebot_http_health", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        svc,
        "_read_runtime_processes",
        lambda _dr, _u: {"serve_pid": 0, "serve_alive": False, "qq_pid": 0, "qq_alive": False},
    )
    monkeypatch.setattr("app.adapters.napuketto.time.sleep", lambda _s: None)

    class _Proc:
        pid = 5555
        def poll(self):
            return None

    def fake_popen(cmd, **kw):
        seen_launch_envs.append(dict(kw.get("env") or {}))
        qr_file = droot / "2000123456" / "cache" / "qr" / "qrcode.png"
        qr_file.parent.mkdir(parents=True, exist_ok=True)
        qr_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"M" * 200)
        os.utime(qr_file, (time.time() + 10, time.time() + 10))
        return _Proc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    lres = svc.launch(qr_only=True)
    assert lres["ok"] is True
    assert auto_dl_called == [True], "launch() must auto-download compatible QQ artifact when local QQ is outdated"
    managed_dir = droot / "qq-files" / f"{plat}-{arch}" / "9.9.38-55723"
    assert seen_launch_envs[-1].get("NAPUKETTO_QQ_FILES") == str(managed_dir)
    # Also verify cached managed artifact is auto-preferred even without explicit use_managed_qq flag
    info_m = svc.detect()
    assert info_m["qq_artifact"]["status"] == "ok"
    assert info_m["qq_artifact"]["source"] == "managed"
    assert info_m["qq_artifact"]["active_version"] == "9.9.38-55723"
    assert info_m["qq_artifact"]["managed_ready"] is True

    doc_m = svc.doctor()
    assert doc_m["status"] == "pass"
    assert doc_envs[-1].get("NAPUKETTO_QQ_FILES") == str(managed_dir)


async def test_napuketto_qq_update_background_job_and_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """POST /api/qq/engine/qq-update runs `napuketto qq update` in background and auto-enables use_managed_qq."""
    import io
    import subprocess
    from app.adapters.napuketto import _qq_platform_arch

    plat, arch = _qq_platform_arch()
    npk_root = _make_fake_napuketto(tmp_path / "napuketto")
    _write_fake_releases(npk_root, plat=plat, arch=arch)

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        cfg = rt.config.app.model_copy(deep=True)
        cfg.onebot.engine_mode = "napuketto"
        cfg.plugins.napuketto.install_dir = str(npk_root)
        cfg.plugins.napuketto.qq_uin = "2000123456"
        cfg.plugins.napuketto.use_managed_qq = False
        rt.config.save_app(cfg)

        rt.napuketto.resolve_node = lambda _root=None: ("/fake/node", "v24.16.0", True)  # type: ignore[method-assign]
        droot = rt.napuketto.data_root(npk_root)
        seen_cmds: list[list[str]] = []

        class _FakeUpdateProc:
            def __init__(self):
                self.stdout = io.StringIO("下载 QQ 官方安装包 9.9.38-55723…\nQQ 原生文件就绪：缓存版本 9.9.38-55723\n")
                self._rc = 0

            def wait(self, timeout=None):
                _write_fake_managed_qq(droot, "9.9.38-55723", plat=plat, arch=arch)
                return self._rc

            def poll(self):
                return self._rc

            def kill(self):
                pass

        def fake_popen(cmd, **kw):
            seen_cmds.append(list(cmd))
            return _FakeUpdateProc()

        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            # Non-napuketto mode rejected
            bad = await client.post("/api/qq/engine/qq-update", json={"mode": "external"})
            assert bad.status_code == 400

            resp = await client.post("/api/qq/engine/qq-update", json={"mode": "napuketto", "enable_after": True})
            assert resp.status_code == 200
            assert resp.json()["ok"] is True

            # Wait briefly for daemon thread to finish
            for _ in range(40):
                st = rt.napuketto.qq_update_status()
                if not st["running"]:
                    break
                time.sleep(0.05)

            final = rt.napuketto.qq_update_status()
            assert final["status"] == "done"
            assert final["version"] == "9.9.38-55723"
            assert final["auto_enabled"] is True
            assert rt.config.app.plugins.napuketto.use_managed_qq is True
            assert seen_cmds and seen_cmds[-1][-2:] == ["qq", "update"]
    finally:
        await rt.stop(stop_anchor=False)


def test_napuketto_native_media_patch_and_kernel_reply_patch(tmp_path: Path):
    """Fix #2 + #3b: nativeMediaPatch defaults to true in napuketto.toml, and kernel replyToCanonical patch is idempotent."""
    cm = ConfigManager(tmp_path)
    cfg = cm.app.model_copy(deep=True)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cm.save_app(cfg)
    svc = NapukettoService(cm)
    assert "nativeMediaPatch = true" in svc.render_toml()

    cfg.plugins.napuketto.native_media_patch = False
    cm.save_app(cfg)
    assert "nativeMediaPatch = false" in svc.render_toml()

    # Kernel v1.0.1 replyToCanonical synthetic sourceMsgIdInRecords patch
    npk_root = _make_fake_napuketto(tmp_path / "npk")
    kernel_js = npk_root / "node_modules" / "@napuketto" / "kernel" / "dist" / "index.mjs"
    kernel_js.parent.mkdir(parents=True, exist_ok=True)
    kernel_js.write_text(
        "function replyToCanonical(reply, records) {\n"
        "\tconst rawSeq = validReplyId(reply.replayMsgSeq);\n"
        "\tconst directId = validReplyId(reply.replayMsgId) ?? validReplyId(reply.sourceMsgIdInRecords);\n"
        "\tconst hitRecord = directId === void 0 ? findReplyRecord(records, rawSeq) : void 0;\n"
        "\tconst messageId = directId ?? validReplyId(hitRecord?.msgId);\n"
        "\treturn { type: 'reply', messageId: messageId ?? '', msgSeq: rawSeq };\n"
        "}\n",
        encoding="utf-8",
    )
    assert NapukettoService.ensure_kernel_reply_patch(npk_root) is True
    patched = kernel_js.read_text(encoding="utf-8")
    assert "solivaga-reply-seq-fix" in patched
    assert "replayId ?? (rawSeq !== void 0 ? void 0" in patched
    # Idempotent second call returns False
    assert NapukettoService.ensure_kernel_reply_patch(npk_root) is False


async def test_napuketto_ephemeral_msg_id_isolation_and_inbound_quote_image(tmp_path: Path):
    """Fix #1, #2(file://), #3a(get_msg quote+image), #5(retcode=102 reply strip), #6(group_essence + poke gid=0)."""
    from app.brain.focus_images import resolve_focus_images
    from app.brain.quote_resolver import _fallback_resolve_quotes

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        cfg = rt.config.app.model_copy(deep=True)
        cfg.onebot.enabled = True
        cfg.onebot.engine_mode = "napuketto"
        cfg.onebot.account_id = "2000123456"
        cfg.onebot.group_enabled = True
        cfg.onebot.allowed_groups = ["90001"]
        cfg.onebot.allowed_private_users = ["88001"]
        rt.config.save_app(cfg)

        adapter = rt.qq_adapter
        adapter.online = True

        # Prepare a local image inside allowed napuketto cache dir
        img_file = tmp_path / "napuketto" / "data" / "2000123456" / "cache" / "quoted.png"
        img_file.parent.mkdir(parents=True, exist_ok=True)
        from PIL import Image
        import io
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (20, 120, 220)).save(buf, format="PNG")
        img_file.write_bytes(buf.getvalue())

        # Prevent HeartFlow LLM calls during ingress test
        captured_events = []
        orig_on_event = adapter.on_event

        async def record_and_ingest(ev):
            captured_events.append(ev)
            await rt.streams.ingest_message(ev)

        adapter.on_event = record_and_ingest

        async def fake_request(action: str, params: dict, **_kw):
            if action == "get_msg" and int(params.get("message_id") or 0) == 57:
                return {
                    "message_id": 57,
                    "message_seq": 1004,
                    "time": 1798290356,
                    "sender": {"user_id": 88001, "nickname": "群友甲"},
                    "message": [
                        {"type": "image", "data": {"file": f"file:///{img_file.as_posix()}"}},
                    ],
                }
            raise AssertionError(f"unexpected action {action} {params}")

        adapter.request = fake_request  # type: ignore[method-assign]

        # Session 1: message_id=1 arrives -> namespaced ob_n<tag>_1
        tag1 = adapter._ob_session_tag
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88001,
            "message_id": 1,
            "time": 1798290350,
            "sender": {"user_id": 88001, "nickname": "群友甲"},
            "message": [{"type": "text", "data": {"text": "第一轮消息"}}],
        })
        assert captured_events[-1].msg_id == f"ob_{tag1}_1"

        # Session 1: bare reply to message_id=57 triggers get_msg + caches quoted image from file:// data.file
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88001,
            "message_id": 63,
            "time": 1798290375,
            "sender": {"user_id": 88001, "nickname": "群友甲"},
            "message": [
                {"type": "reply", "data": {"id": "57"}},
                {"type": "at", "data": {"qq": "2000123456"}},
                {"type": "text", "data": {"text": " 看这张图"}},
            ],
        })
        ev_quote = captured_events[-1]
        assert ev_quote.msg_id == f"ob_{tag1}_63"
        assert f"[引用:ob_{tag1}_57 (群友甲)" in ev_quote.content_text
        rq = (ev_quote.raw_meta or {}).get("resolved_quote") or {}
        assert rq.get("msg_id") == f"ob_{tag1}_57"
        assert "[图片#img_" in str(rq.get("content_text") or "")

        # Verify quote_resolver + focus_images resolve the quoted image even though ob_<tag1>_57 wasn't in raw_messages
        recent = await rt.streams.recent_messages("qq:group:90001", limit=10)
        qmap: dict = {}
        await _fallback_resolve_quotes([f"ob_{tag1}_57"], recent, qmap, rt.db, "qq:group:90001")
        assert f"ob_{tag1}_57" in qmap
        fi = resolve_focus_images(recent, len(recent) - 1, qmap)
        assert fi.ids, "focus_images must attach the quoted image resolved via get_msg"

        # Session 2 (simulating Napuketto restart -> cursor resets to 1!): MUST NOT collide with Session 1's msg_id=1
        adapter._ob_session_tag = "nffffff"
        assert adapter.extract_onebot_wire_id(f"ob_{tag1}_63") is None  # stale session ID rejected!
        assert adapter.extract_onebot_wire_id("ob_nffffff_63") == "63"  # active session ID accepted!
        await adapter.handle_raw_event_for_test({
            "post_type": "message",
            "message_type": "group",
            "group_id": 90001,
            "user_id": 88001,
            "message_id": 1,
            "time": 1798290400,
            "sender": {"user_id": 88001, "nickname": "群友甲"},
            "message": [{"type": "text", "data": {"text": "重启后的第1条"}}],
        })
        rows_after = await rt.streams.recent_messages("qq:group:90001", limit=10)
        texts = [str(r["content_text"]) for r in rows_after]
        assert "第一轮消息" in texts and "重启后的第1条" in texts

        # Fix #6: group_essence notice + private poke with group_id=0
        await adapter.handle_raw_event_for_test({
            "post_type": "notice",
            "notice_type": "group_essence",
            "sub_type": "add",
            "group_id": 90001,
            "sender_id": 88001,
            "message_id": 1,
            "time": 1798290410,
        })
        assert "设为群精华" in captured_events[-1].content_text

        await adapter.handle_raw_event_for_test({
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 0,
            "user_id": 88001,
            "target_id": 2000123456,
            "time": 1798290415,
        })
        assert captured_events[-1].stream_id == "qq:private:88001"
        assert captured_events[-1].is_poke is True

        # Fix #5: send_message and send_meme retry without reply on Napuketto retcode=102
        sent_calls: list[list[dict]] = []

        async def flaky_send(action: str, params: dict, **_kw):
            segs = list(params.get("message") or [])
            sent_calls.append(segs)
            if segs and segs[0].get("type") == "reply":
                raise RuntimeError("OneBot 操作失败 (retcode=102): 消息 63 不存在或已被撤回")
            return {"message_id": 77}

        adapter.request = flaky_send  # type: ignore[method-assign]
        adapter._last_send_ts = 0.0
        r_msg = await adapter.send_message("qq:group:90001", "你好", reply_to_msg_id="ob_nffffff_63")
        assert r_msg.ok is True and r_msg.message_id == "ob_nffffff_77"
        assert len(sent_calls) == 2 and sent_calls[0][0]["type"] == "reply" and sent_calls[1][0]["type"] == "text"

        sent_calls.clear()
        adapter._last_send_ts = 0.0
        r_meme = await adapter.send_meme("qq:group:90001", buf.getvalue(), mime="image/png", reply_to_msg_id="ob_nffffff_63")
        assert r_meme.ok is True and r_meme.message_id == "ob_nffffff_77"
        assert len(sent_calls) == 2 and sent_calls[0][0]["type"] == "reply" and sent_calls[1][0]["type"] == "image"

        # Stale cross-session reply ID is skipped immediately (no failed first attempt)
        sent_calls.clear()
        adapter._last_send_ts = 0.0
        r_stale = await adapter.send_message("qq:group:90001", "跨重启消息", reply_to_msg_id=f"ob_{tag1}_63")
        assert r_stale.ok is True and len(sent_calls) == 1 and sent_calls[0][0]["type"] == "text"

        adapter.on_event = orig_on_event
    finally:
        await rt.stop(stop_anchor=False)


async def test_onebot_history_normalizes_newest_first_napuketto_order(tmp_path: Path):
    """Fix #4: qq_read_history must normalize Napuketto's newest-first array to oldest->newest."""
    from app.guard.content_firewall import ContentFirewall
    from app.plugins.qq_tools import register_qq_tools
    from app.plugins.registry import ToolContext, ToolRegistry

    cm = ConfigManager(tmp_path)
    reg = ToolRegistry()

    class _FakeBot:
        online = True

        def friend_name(self, uid: str) -> str:
            return ""

        async def request(self, action: str, params: dict):
            assert action == "get_friend_msg_history"
            # Napuketto returns newest-first (seq 1011 -> 1009)
            return {
                "messages": [
                    {"message_id": 68, "message_seq": 1011, "time": 1798290419, "sender": {"user_id": 88001, "nickname": "A"}, "message": [{"type": "text", "data": {"text": "最新一条"}}]},
                    {"message_id": 65, "message_seq": 1010, "time": 1798290381, "sender": {"user_id": 88001, "nickname": "A"}, "message": [{"type": "text", "data": {"text": "中间一条"}}]},
                    {"message_id": 60, "message_seq": 1009, "time": 1798290370, "sender": {"user_id": 88001, "nickname": "A"}, "message": [{"type": "text", "data": {"text": "最旧一条"}}]},
                ]
            }

    register_qq_tools(
        reg,
        config=cm,
        firewall=ContentFirewall(cm),
        get_onebot=lambda: _FakeBot(),
        recent_mentions={},
        pending_approvals={},
    )
    ctx = ToolContext(stream_id="qq:private:88001", platform="qq", chat_type="private", sender_uid="88001", person_id="p1", is_owner=True)
    res = await reg.execute("qq_read_history", {"count": 10}, ctx)
    assert res["ok"] is True
    assert res["oldest_seq"] == "1009"
    assert [m["text"] for m in res["messages"]] == ["最旧一条", "中间一条", "最新一条"]


async def test_napuketto_unified_reconcile_on_startup_and_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Unified lifecycle: stale napuketto.toml (nativeMediaPatch=false) auto-reloads on startup, and stop() shuts it down."""
    npk_root = _make_fake_napuketto(tmp_path / "napuketto")
    rt = SoulFlowRuntime(tmp_path)
    cfg = rt.config.app.model_copy(deep=True)
    cfg.onebot.enabled = True
    cfg.onebot.engine_mode = "napuketto"
    cfg.plugins.napuketto.install_dir = str(npk_root)
    cfg.plugins.napuketto.qq_uin = "2000123456"
    cfg.plugins.napuketto.auto_start = False  # even if legacy app.yaml had auto_start=false, drift must still reconcile!
    rt.config.save_app(cfg)

    rt.napuketto.resolve_node = lambda _root=None: ("/fake/node", "v24.16.0", True)  # type: ignore[method-assign]
    droot = rt.napuketto.data_root(npk_root)
    droot.mkdir(parents=True, exist_ok=True)
    # Write stale v1.2.17 toml with nativeMediaPatch = false
    stale_toml = rt.napuketto.render_toml(npk_root).replace("nativeMediaPatch = true", "nativeMediaPatch = false")
    (droot / "napuketto.toml").write_text(stale_toml, encoding="utf-8")

    drifted, reason = rt.napuketto.needs_reconcile()
    assert drifted is True and "配置" in reason

    # Simulate already-running stale Napuketto -> _autostart_qq_engine_if_needed auto-reloads & adopts ownership
    launch_calls: list[dict] = []
    stop_calls: list[bool] = []

    async def fake_detect():
        return {"installed": True, "node_ok": True, "qq_uin_valid": True, "engine_online": True, "serve_alive": True}

    async def fake_launch(*, stop_desktop_qq=False, qr_only=False):
        launch_calls.append({"stop_desktop_qq": stop_desktop_qq, "qr_only": qr_only})
        (droot / "napuketto.toml").write_text(rt.napuketto.render_toml(npk_root), encoding="utf-8")
        return {"ok": True, "qr_needed": False, "pid": 9999}

    async def fake_stop():
        stop_calls.append(True)
        return {"ok": True, "stopped": True}

    rt.napuketto.detect_async = fake_detect  # type: ignore[method-assign]
    rt.napuketto.launch_async = fake_launch  # type: ignore[method-assign]
    rt.napuketto.stop_async = fake_stop  # type: ignore[method-assign]

    await rt._autostart_qq_engine_if_needed("napuketto")
    assert len(launch_calls) == 1, "stale running Napuketto must be auto-reloaded on startup"
    assert rt._qq_engine_launched_by_us == "napuketto"
    assert rt.napuketto.needs_reconcile()[0] is False

    # Even if onebot.enabled is later turned off, unified runtime.stop() still stops owned Napuketto cleanly
    rt.config.app.onebot.enabled = False
    await rt.stop()
    assert len(stop_calls) == 1
