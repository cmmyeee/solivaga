from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from scripts import build_beta, build_update_pack, release_metadata

try:
    from scripts import export_public_repo
except ImportError:
    export_public_repo = None  # type: ignore[assignment]


def _private_name_payload() -> str:
    return "author: " + "ye" + "ee\n"


def _secret_payload() -> str:
    return "api_" + "key = " + '"' + "abcdefghijklmnopqrstuv" + '"' + "\n"


def test_release_version_and_metadata_have_one_source():
    assert build_beta.DEFAULT_VERSION == release_metadata.DEFAULT_VERSION
    if export_public_repo is not None:
        assert export_public_repo.VERSION == release_metadata.DEFAULT_VERSION
    assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", release_metadata.DEFAULT_VERSION)

    assert release_metadata.normalize_version("v1.2.3") == "1.2.3"
    assert release_metadata.normalize_version("", fallback="1.2.3") == "1.2.3"
    with pytest.raises(ValueError):
        release_metadata.normalize_version("")
    with pytest.raises(ValueError, match="X.Y.Z"):
        release_metadata.normalize_version("1.2", strict_semver=True)

    meta = release_metadata.build_version_meta(
        "v1.2.3", min_runtime="v1.0.0", changelog="  notes  ", built_at="2026-01-01T00:00:00+00:00",
    )
    assert meta == {
        "version": "1.2.3",
        "min_runtime": "1.0.0",
        "changelog": "notes",
        "built_at": "2026-01-01T00:00:00+00:00",
    }
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", release_metadata.utc_now_iso())


def test_write_version_file_and_sha256(tmp_path: Path):
    slot = tmp_path / "slot"
    written = release_metadata.write_version_file(
        slot, "v2.0.0", min_runtime="1.0.0", changelog="hello", built_at="2026-01-02T03:04:05+00:00",
    )
    assert json.loads((slot / "version.json").read_text(encoding="utf-8")) == written
    assert written["version"] == "2.0.0"
    assert written["changelog"] == "hello"

    sample = tmp_path / "sample.bin"
    sample.write_bytes(b"abc" * 1000)
    assert release_metadata.sha256_file(sample) == hashlib.sha256(sample.read_bytes()).hexdigest()


def test_iter_slot_files_shared_policy_and_optional_plugins(tmp_path: Path):
    for rel in (
        "app/a.py",
        "app/SoulBot_notes.py",
        "app/__pycache__/skip.pyc",
        "app/plugins/memewiki_assets/memes.db",
        "web/app.js",
        "web/assets/personal.jpg",
        "plugins/example_hello.py.template",
        "plugins/README_PLUGINS.md",
        "plugins/netease_music/plugin.py",
        "plugins/netease_music/manifest.json",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    no_db = {rel.as_posix() for _p, rel in release_metadata.iter_slot_files(tmp_path)}
    assert "app/a.py" in no_db and "web/app.js" in no_db
    assert "app/__pycache__/skip.pyc" not in no_db
    assert "app/plugins/memewiki_assets/memes.db" not in no_db
    assert release_metadata.is_private_slot_path(Path("web/assets/personal.jpg")) is True
    assert release_metadata.is_private_slot_path(Path("app/SoulBot_notes.py")) is True
    assert release_metadata.is_private_slot_path(Path("app/a.py")) is False
    assert {"plugins/README_PLUGINS.md", "plugins/netease_music/plugin.py"} <= no_db
    with_db = {rel.as_posix() for _p, rel in release_metadata.iter_slot_files(tmp_path, include_memewiki_db=True)}
    assert "app/plugins/memewiki_assets/memes.db" in with_db

    skipped: list[str] = []

    def skip(_path, rel):
        if rel.parts[:2] == ("web", "assets"):
            skipped.append(rel.as_posix())
            return True
        return False

    filtered = {rel.as_posix() for _p, rel in release_metadata.iter_slot_files(tmp_path, skip=skip)}
    assert "web/assets/personal.jpg" not in filtered and skipped == ["web/assets/personal.jpg"]
    with pytest.raises(FileNotFoundError):
        list(release_metadata.iter_slot_files(tmp_path / "missing", require_plugin_payload=True))

    update_rels = {rel.as_posix() for _p, rel in build_update_pack._iter_slot_files(tmp_path)}
    assert "web/assets/personal.jpg" not in update_rels
    assert "app/SoulBot_notes.py" not in update_rels
    assert {"app/a.py", "web/app.js", "plugins/netease_music/plugin.py"} <= update_rels


def test_build_update_pack_uses_shared_version_metadata(tmp_path: Path):
    repo = tmp_path / "repo"
    for rel in ("app/x.py", "web/index.html"):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    out_zip = tmp_path / "update.zip"
    result = build_update_pack.build_update_pack(
        repo_root=repo, version="v9.9.9", output_zip=out_zip,
        min_runtime="v1.0.0", changelog="  notes  ",
    )
    assert result["version"] == "9.9.9"
    import zipfile

    with zipfile.ZipFile(out_zip) as zf:
        meta = json.loads(zf.read("version.json").decode("utf-8"))
        assert meta["version"] == "9.9.9" and meta["min_runtime"] == "1.0.0" and meta["changelog"] == "notes"
        assert "app/x.py" in zf.namelist() and "web/index.html" in zf.namelist()
    assert result["scan"]["name_hit_count"] == 0 and result["scan"]["secret_like_count"] == 0


def test_build_update_pack_excludes_private_assets_and_name_hits(tmp_path: Path):
    repo = tmp_path / "repo"
    files = {
        "app/safe.py": "x = 1\n",
        "app/SoulBot_private.py": "y = 2\n",
        "web/index.html": "<html></html>\n",
        "web/assets/SoulBot-avatar.jpg": "jpg",
        "web/assets/plain.jpg": "jpg",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    out_zip = tmp_path / "update.zip"
    result = build_update_pack.build_update_pack(repo_root=repo, version="1.0.0", output_zip=out_zip)
    assert result["scan"]["name_hit_count"] == 0 and result["scan"]["secret_like_count"] == 0
    import zipfile

    with zipfile.ZipFile(out_zip) as zf:
        names = set(zf.namelist())
    assert "app/safe.py" in names and "web/index.html" in names
    assert "app/SoulBot_private.py" not in names
    assert not any(name.startswith("web/assets/") for name in names)


@pytest.mark.parametrize(
    ("content", "hit_key"),
    [
        (_private_name_payload(), "name_hit_count"),
        (_secret_payload(), "secret_like_count"),
    ],
)
def test_build_update_pack_residual_scan_fails_closed(tmp_path: Path, content: str, hit_key: str):
    repo = tmp_path / "repo"
    path = repo / "app" / "bad.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    out_zip = tmp_path / "update.zip"
    sha_file = Path(f"{out_zip}.sha256")
    out_zip.write_bytes(b"stale")
    sha_file.write_text("stale\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="residual scan failed") as exc:
        build_update_pack.build_update_pack(repo_root=repo, version="1.0.0", output_zip=out_zip)
    assert hit_key in str(exc.value) or "names=" in str(exc.value)
    assert not out_zip.exists() and not sha_file.exists()


def test_build_beta_uses_shared_scan_policy_and_compat_names():
    assert build_beta.NAME_RE is release_metadata.NAME_RE
    assert build_beta.SECRETISH_RE is release_metadata.SECRETISH_RE
    assert build_beta.BINARY_SUFFIXES is release_metadata.BINARY_SUFFIXES
    assert build_beta._SITE_PKG_BENIGN_RE is release_metadata._SITE_PKG_BENIGN_RE
    assert build_beta._scan is release_metadata.scan_tree
    assert build_beta._text_files is release_metadata.iter_text_files


def test_scrubbed_release_metadata_imports_cleanly_without_name_error(tmp_path: Path, monkeypatch):
    import importlib.util

    if export_public_repo is None:
        pytest.skip("export_public_repo.py is private-repo only")
    src = Path(release_metadata.__file__)
    dst = tmp_path / "release_metadata.py"
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    export_public_repo._scrub_name_regex(dst)

    monkeypatch.setenv("SOLIVAGA_EXTRA_REDACT_RE", "CustomTokenName")
    spec = importlib.util.spec_from_file_location("scrubbed_release_metadata_test", dst)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.NAME_RE.search("sk-" + "12345678") is not None
    assert mod.NAME_RE.search("CustomTokenName") is not None
    assert mod.NAME_RE.search("ye" + "ee") is None
