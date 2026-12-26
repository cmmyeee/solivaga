from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.utils.fs import atomic_write_json, atomic_write_text


def test_atomic_write_text_creates_parent_and_replaces(tmp_path: Path):
    target = tmp_path / "nested" / "state.yaml"
    atomic_write_text(target, "first\n")
    assert target.read_text(encoding="utf-8") == "first\n"
    atomic_write_text(target, "second\n")
    assert target.read_text(encoding="utf-8") == "second\n"
    assert [p.name for p in target.parent.iterdir()] == ["state.yaml"]


def test_atomic_write_json_is_utf8_and_readable(tmp_path: Path):
    target = tmp_path / "state.json"
    payload = {"name": "小鲸", "values": [1, 2], "enabled": True}
    atomic_write_json(target, payload)
    raw = target.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert "小鲸" in raw
    assert json.loads(raw) == payload


def test_failed_replace_keeps_old_content_and_cleans_temp(tmp_path: Path, monkeypatch):
    target = tmp_path / "important.yaml"
    atomic_write_text(target, "original\n")

    def _boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("app.utils.fs.os.replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        atomic_write_text(target, "would-be-new\n")
    assert target.read_text(encoding="utf-8") == "original\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["important.yaml"]

