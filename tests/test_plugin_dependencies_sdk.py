"""Plugin SDK: manifest dependency declaration, auto-install into <plugin>/lib, requires_sdk."""
from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from app.plugins import loader as plugin_loader
from app.plugins.loader import (
    PLUGIN_SDK_VERSION,
    ExternalPluginManager,
    _sdk_satisfied,
    parse_requirement_spec,
)
from app.plugins.registry import ToolRegistry


def _manager(tmp_path: Path) -> ExternalPluginManager:
    return ExternalPluginManager(
        plugins_dir=tmp_path / "plugins",
        data_dir=tmp_path / "ext_data",
        tools=ToolRegistry(),
    )


def _write_pkg(plugins_dir: Path, plugin_id: str, source: str, manifest_extra: dict | None = None) -> Path:
    pkg = plugins_dir / plugin_id
    pkg.mkdir(parents=True, exist_ok=True)
    manifest = {"id": plugin_id, "name": plugin_id, "version": "0.1.0", "author": "QA", "description": "dep test"}
    manifest.update(manifest_extra or {})
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (pkg / "plugin.py").write_text(textwrap.dedent(source).strip() + "\n", encoding="utf-8")
    return pkg


def _fake_pip_installer(calls: list[dict]):
    def fake(deps, target_dir, *, timeout=240.0):
        calls.append({"deps": list(deps), "target": Path(target_dir)})
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "fake_dep_mod.py").write_text("VALUE = 41\n", encoding="utf-8")
        info = target / "fakepkg-1.0.dist-info"
        info.mkdir(exist_ok=True)
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: fakepkg\nVersion: 1.0\n", encoding="utf-8"
        )
        return True, ""

    return fake


def test_parse_requirement_spec_accepts_plain_and_rejects_unsafe():
    ok = parse_requirement_spec("feedparser")
    assert ok is not None and ok[0] == "feedparser" and ok[1] == "feedparser"
    ok = parse_requirement_spec(" httpx [ http2 ] >= 0.28, < 1 ")
    assert ok is not None
    assert ok[0] == "httpx[http2]>=0.28,<1"
    assert ok[1] == "httpx" and ok[2] == ["http2"]
    for bad in (
        "git+https://example.com/pkg.git",
        "https://example.com/pkg.whl",
        "pkg @ https://example.com/pkg.whl",
        "-r requirements.txt",
        "../local-package",
        "pkg; python_version >= '3.11'",
        "pkg>=1 --index-url http://evil",
        "",
        "pkg==",
    ):
        assert parse_requirement_spec(bad) is None, bad


def test_sdk_constraint_check():
    assert _sdk_satisfied("") is True
    assert _sdk_satisfied(">=2.1") is True
    assert _sdk_satisfied(">=2.1,<3") is True
    assert _sdk_satisfied(">=3.0") is False
    assert _sdk_satisfied("<2.0") is False
    assert _sdk_satisfied("not-a-constraint") is False


async def test_manifest_dependencies_auto_install_into_plugin_lib(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(plugin_loader, "_pip_install_requirements", _fake_pip_installer(calls))
    manager = _manager(tmp_path)
    pkg = _write_pkg(
        manager.plugins_dir,
        "dep_demo",
        """
        import fake_dep_mod

        def setup(api):
            api.register_route("value", lambda payload, query, method: {"value": fake_dep_mod.VALUE})
        """,
        {"dependencies": ["fakepkg>=1.0"]},
    )
    lib_dir = str((pkg / "lib").resolve())
    try:
        await manager.scan_and_load_all()
        rec = manager._records["dep_demo"]
        assert rec.status == "loaded", rec.last_error
        assert rec.dependencies == ["fakepkg>=1.0"]
        assert rec.missing_dependencies == []
        assert rec.deps_error == ""
        assert len(calls) == 1 and calls[0]["deps"] == ["fakepkg>=1.0"]
        assert calls[0]["target"] == pkg / "lib"
        listed = {p["id"]: p for p in manager.list_plugins()}["dep_demo"]
        assert listed["dependencies"] == ["fakepkg>=1.0"]
        assert listed["missing_dependencies"] == []
        assert listed["deps_error"] == ""
        assert listed["sdk_version"] == PLUGIN_SDK_VERSION
    finally:
        if lib_dir in sys.path:
            sys.path.remove(lib_dir)
        sys.modules.pop("fake_dep_mod", None)


async def test_dependencies_missing_without_auto_install_reports_actionable_error(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        plugin_loader,
        "_pip_install_requirements",
        lambda deps, target_dir, **kw: (calls.append((deps, target_dir)) or (False, "boom")),
    )
    manager = _manager(tmp_path)
    manager.auto_install_deps = False
    _write_pkg(
        manager.plugins_dir,
        "dep_missing",
        """
        import definitely_missing_dep_mod

        def setup(api):
            pass
        """,
        {"dependencies": ["definitely-missing-dep>=1"]},
    )
    await manager.scan_and_load_all()
    rec = manager._records["dep_missing"]
    assert rec.status == "error"
    assert rec.missing_dependencies == ["definitely-missing-dep>=1"]
    assert "dependencies_missing" in rec.deps_error
    assert "deps:" in rec.last_error
    assert calls == []


async def test_dependency_install_failure_is_reported_not_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(
        plugin_loader,
        "_pip_install_requirements",
        lambda deps, target_dir, **kw: (False, "pip_exit_1: no network"),
    )
    manager = _manager(tmp_path)
    _write_pkg(
        manager.plugins_dir,
        "dep_fail",
        "def setup(api):\n    pass",
        {"dependencies": ["some-pkg>=1"]},
    )
    await manager.scan_and_load_all()
    rec = manager._records["dep_fail"]
    # 插件自身不 import 该依赖：仍可加载，但记录保留失败原因
    assert rec.status == "loaded"
    assert rec.missing_dependencies == ["some-pkg>=1"]
    assert "no network" in rec.deps_error


async def test_manifest_requires_sdk_blocks_incompatible_plugin(tmp_path):
    manager = _manager(tmp_path)
    _write_pkg(manager.plugins_dir, "needs_future", "def setup(api):\n    pass", {"requires_sdk": ">=99.0"})
    _write_pkg(manager.plugins_dir, "sdk_ok", "def setup(api):\n    pass", {"requires_sdk": ">=2.1,<3"})
    await manager.scan_and_load_all()
    assert manager._records["needs_future"].status == "error"
    assert "requires_sdk" in manager._records["needs_future"].last_error
    assert manager._records["sdk_ok"].status == "loaded"


async def test_invalid_dependency_spec_is_rejected_without_install(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        plugin_loader,
        "_pip_install_requirements",
        lambda deps, target_dir, **kw: (calls.append(deps) or (True, "")),
    )
    manager = _manager(tmp_path)
    _write_pkg(
        manager.plugins_dir,
        "dep_bad",
        "def setup(api):\n    pass",
        {"dependencies": ["https://evil.example/pkg.whl"]},
    )
    await manager.scan_and_load_all()
    rec = manager._records["dep_bad"]
    assert rec.dependencies == []
    assert "invalid_dependency_spec" in rec.deps_error
    assert calls == []
