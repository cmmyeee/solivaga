from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.adapters.anchor import AnchorService
from app.config import ConfigManager
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def test_code_and_data_dir_separation(tmp_path: Path, monkeypatch) -> None:
    code_dir = tmp_path / "versions" / "v1.0.0"
    data_dir = tmp_path / "user_data"
    (code_dir / "web" / "assets").mkdir(parents=True)
    (code_dir / "web" / "index.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    (code_dir / "web" / "assets" / "demo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (code_dir / "scripts").mkdir(parents=True)
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "persona.md").write_text("你是 SoulBot。", encoding="utf-8")
    (data_dir / "anchor").mkdir(parents=True)
    (data_dir / "anchor" / "standalone.cjs").write_text("// stub", encoding="utf-8")

    monkeypatch.setenv("SOULFLOW_CODE_DIR", str(code_dir))
    monkeypatch.setenv("SOULFLOW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SOULFLOW_HOST", "127.0.0.1")
    monkeypatch.setenv("SOULFLOW_PORT", "9315")
    monkeypatch.setenv("SOULFLOW_DESKTOP", "1")
    monkeypatch.setenv("SOULFLOW_APP_VERSION", "1.0.0")
    monkeypatch.delenv("ANCHOR_HOME", raising=False)

    cfg = ConfigManager()
    assert cfg.root_dir == data_dir.resolve()
    assert cfg.code_dir == code_dir.resolve()
    assert cfg.data_dir == (data_dir / "data").resolve()
    assert cfg.web_dir == (code_dir / "web").resolve()
    assert cfg.anchor_dir == (data_dir / "anchor").resolve()

    host, port, cors = cfg.effective_server_bind()
    assert host == "127.0.0.1"
    assert port == 9315
    assert "http://127.0.0.1:9315" in cors
    assert "http://localhost:9315" in cors

    anchor = AnchorService(cfg)
    assert anchor._install_root() == (data_dir / "anchor").resolve()

    rt = SoulFlowRuntime()
    app = create_app(rt)
    called: list[str] = []
    app.state.request_shutdown = lambda: called.append("yes")

    with TestClient(app, base_url="http://127.0.0.1:9315") as client:
        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert "window.__SF_TOKEN__" in r_idx.text

        tok = app.state.console_token
        r_info = client.get("/api/desktop/info", headers={"X-SF-Token": tok})
        assert r_info.status_code == 200
        info = r_info.json()
        assert info["desktop"] is True
        assert info["version"] == "1.0.0"
        assert info["port"] == 9315
        assert Path(info["code_dir"]) == code_dir.resolve()
        assert Path(info["data_dir"]) == data_dir.resolve()

        r_br = client.get("/api/branding", headers={"X-SF-Token": tok})
        assert r_br.status_code == 200
        assert any(a["name"] == "demo.png" for a in r_br.json()["local_assets"])

        r_shut = client.post(
            "/api/desktop/shutdown",
            headers={"X-SF-Token": tok, "Origin": "http://127.0.0.1:9315"},
            json={"stop_anchor": False},
        )
        assert r_shut.status_code == 200
        assert app.state.stop_anchor_on_exit is False


def test_local_media_guard_with_separated_data_and_anchor(tmp_path: Path, monkeypatch) -> None:
    code_dir = tmp_path / "code"
    data_dir = tmp_path / "user_data"
    (code_dir / "app").mkdir(parents=True)
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "data" / "memes").mkdir(parents=True)
    (data_dir / "anchor" / "media").mkdir(parents=True)

    ok_meme = data_dir / "data" / "memes" / "ok.png"
    ok_meme.write_bytes(b"png-bytes")
    ok_anchor = data_dir / "anchor" / "media" / "pic.jpg"
    ok_anchor.write_bytes(b"jpg-bytes")
    bad_cfg = data_dir / "config" / "secret.png"
    bad_cfg.write_bytes(b"secret")
    bad_code = code_dir / "app" / "leak.png"
    bad_code.write_bytes(b"code")

    monkeypatch.setenv("SOULFLOW_CODE_DIR", str(code_dir))
    monkeypatch.setenv("SOULFLOW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("ANCHOR_HOME", str(data_dir / "anchor"))

    rt = SoulFlowRuntime()
    adapter = rt.qq_adapter
    exts = {".png", ".jpg"}
    assert adapter._is_allowed_local_media_path(ok_meme, exts, 1024 * 1024) is True
    assert adapter._is_allowed_local_media_path(ok_anchor, exts, 1024 * 1024) is True
    assert adapter._is_allowed_local_media_path(bad_cfg, exts, 1024 * 1024) is False
    assert adapter._is_allowed_local_media_path(bad_code, exts, 1024 * 1024) is False


def test_desktop_entry_backup_db_closes_handles(tmp_path: Path) -> None:
    import sqlite3
    from app.desktop_entry import main as desktop_main

    src = tmp_path / "brain.sqlite"
    dst = tmp_path / "backups" / "brain_backup.sqlite"
    conn = sqlite3.connect(str(src))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        conn.execute("INSERT INTO items (val) VALUES ('hello-solivaga')")
        conn.commit()
    finally:
        conn.close()

    assert desktop_main(["--backup-db", str(src), str(dst)]) == 0
    assert dst.is_file()
    c2 = sqlite3.connect(str(dst))
    try:
        assert c2.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c2.execute("SELECT val FROM items").fetchone()[0] == "hello-solivaga"
    finally:
        c2.close()


def test_desktop_hardening_invariants(tmp_path: Path, monkeypatch) -> None:
    import logging
    import sys

    from app.desktop_entry import _configure_logging

    # 1. effective_server_bind excludes unused tauri.localhost origins
    monkeypatch.setenv("SOULFLOW_PORT", "9322")
    cfg = ConfigManager(tmp_path)
    _, port, cors = cfg.effective_server_bind()
    assert port == 9322
    assert "http://127.0.0.1:9322" in cors
    assert not any("tauri.localhost" in o for o in cors)

    # 2. _configure_logging writes real lines to sidecar.log
    log_dir = tmp_path / "logs"
    _configure_logging(log_dir)
    logging.getLogger("soulflow.desktop").info("audit-log-sentinel-ok")
    for h in logging.getLogger().handlers:
        try:
            h.flush()
            h.close()
        except Exception:
            pass
    logging.getLogger().handlers.clear()
    log_txt = (log_dir / "sidecar.log").read_text(encoding="utf-8")
    assert "audit-log-sentinel-ok" in log_txt

    # 3. AnchorService._sync_autologin_config writes uin and keeps login.qr fallback
    anc = tmp_path / "anchor"
    anc.mkdir()
    anc_cfg_path = anc / "config.json"
    anc_cfg_path.write_text(json.dumps({"httpPort": 3000, "wsPort": 3001}), encoding="utf-8")
    cfg.app.onebot.account_id = "123456789"
    svc = AnchorService(cfg)
    uin = svc._sync_autologin_config(anc)
    assert uin == "123456789"
    saved_anc = json.loads(anc_cfg_path.read_text(encoding="utf-8"))
    assert saved_anc["uin"] == "123456789"
    assert saved_anc["login"]["qr"] is True



