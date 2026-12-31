from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from app.config import ConfigManager
from app.plugins import memewiki as memewiki_module
from app.plugins.memewiki import MemeWikiService


_SCHEMA = (
    "CREATE TABLE memes (title TEXT PRIMARY KEY, slug TEXT, tags TEXT, usage TEXT, "
    "origin TEXT, other TEXT, summary TEXT, aliases TEXT)",
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
)


def _make_db(path: Path, rows: list[tuple[str, ...]], built_at: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        for statement in _SCHEMA:
            conn.execute(statement)
        conn.executemany(
            "INSERT INTO memes (title,slug,tags,usage,origin,other,summary,aliases) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        if built_at:
            conn.execute("INSERT INTO meta (key,value) VALUES ('built_at',?)", (built_at,))
        conn.commit()


async def test_memewiki_update_merges_official_rows_backs_up_and_keeps_local_only(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    _make_db(
        service.db_path,
        [
            ("共享词", "shared", "旧标签", "旧用法", "旧出处", "", "旧摘要", ""),
            ("本地独有", "local", "标签", "用法", "出处", "", "本地新增", ""),
        ],
        built_at="2026-01-01 00:00:00",
    )
    official_path = tmp_path / "official.db"
    _make_db(
        official_path,
        [
            ("共享词", "shared", "新标签", "新用法", "新出处", "", "新摘要", ""),
            ("官方新词", "new", "标签", "用法", "出处", "", "官方新增", ""),
        ],
        built_at="2026-12-31 00:00:00",
    )
    official_bytes = official_path.read_bytes()

    async def _fake_download() -> bytes:
        return official_bytes

    monkeypatch.setattr(service, "_download_official_db", _fake_download)
    result = await service.pull_official_update()
    assert result["ok"] is True, result
    assert result["added"] == 1 and result["updated"] == 1 and result["local_only"] == 1
    assert result["total"] == 3 and result["built_at"] == "2026-12-31 00:00:00"
    assert service.lookup("共享词")["summary"] == "新摘要"
    assert service.lookup("官方新词")["summary"] == "官方新增"
    assert service.lookup("本地独有")["summary"] == "本地新增"
    backup = service.data_dir / str(result["backup"])
    assert backup.is_file()
    with sqlite3.connect(backup) as conn:
        old = conn.execute("SELECT summary FROM memes WHERE title='共享词'").fetchone()
    assert old and old[0] == "旧摘要"
    status = service.status_dict()
    assert status["total"] == 3 and status["official_repo"] == "thawline/dsh-memewiki"
    assert status["built_at"] == "2026-12-31 00:00:00"


async def test_memewiki_update_rejects_invalid_archive_without_touching_local_db(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    _make_db(service.db_path, [("本地词", "local", "", "", "", "", "本地摘要", "")])

    async def _fake_download() -> bytes:
        return b"not a sqlite database"

    monkeypatch.setattr(service, "_download_official_db", _fake_download)
    result = await service.pull_official_update()
    assert result["ok"] is False and "校验失败" in result["error"]
    assert service.lookup("本地词") is not None
    assert not list(service.data_dir.glob("memes.db.bak-*"))


async def test_memewiki_download_falls_back_to_github_contents_api(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    calls: list[tuple[str, dict]] = []

    async def _fake_fetch(url, **kwargs):
        calls.append((url, kwargs))
        if "raw.githubusercontent.com" in url:
            return {"ok": False, "error": "timeout"}
        return {"ok": True, "body": b"SQLite format 3\x00payload"}

    monkeypatch.setattr(memewiki_module.safe_http, "fetch", _fake_fetch)
    body = await service._download_official_db()
    assert body.startswith(b"SQLite format 3\x00")
    assert len(calls) == 2 and "api.github.com" in calls[1][0]
    assert calls[1][1]["headers"]["Accept"] == "application/vnd.github.raw+json"
    assert calls[0][1]["max_bytes"] == 64 * 1024 * 1024


async def test_memewiki_update_runs_blocking_apply_off_event_loop(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    main_thread = threading.get_ident()
    seen: dict[str, object] = {}

    async def _fake_download() -> bytes:
        return b"payload"

    def _fake_apply(raw: bytes) -> dict[str, object]:
        seen["raw"] = raw
        seen["thread"] = threading.get_ident()
        return {"ok": True, "total": 1}

    monkeypatch.setattr(service, "_download_official_db", _fake_download)
    monkeypatch.setattr(service, "_apply_official_update", _fake_apply)
    result = await service.pull_official_update()
    assert result["ok"] is True and seen["raw"] == b"payload"
    assert seen["thread"] != main_thread


async def test_memewiki_download_reuses_surf_proxy(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.surf.proxy_url = "http://127.0.0.1:7890"
    service = MemeWikiService(cfg, tmp_path / "memewiki_data")
    captured: dict[str, object] = {}

    def _fake_client(**kwargs):
        captured.update(kwargs)
        return object()

    async def _fake_fetch(_url, **kwargs):
        kwargs["client_factory"](timeout=1.0)
        return {"ok": True, "body": b"payload"}

    monkeypatch.setattr(memewiki_module, "async_client", _fake_client)
    monkeypatch.setattr(memewiki_module.safe_http, "fetch", _fake_fetch)
    body = await service._download_official_db()
    assert body == b"payload"
    assert captured["proxy_url"] == "http://127.0.0.1:7890"
