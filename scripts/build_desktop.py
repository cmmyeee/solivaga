from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_VERSION = "1.0.0"

RUNTIME_DEPS = [
    "fastapi>=0.115.0",
    "uvicorn[standard]>=0.32.0",
    "httpx>=0.28.0",
    "websockets>=13.1",
    "pydantic>=2.10.0",
    "aiosqlite>=0.20.0",
    "pyyaml>=6.0.2",
    "numpy>=2.1.0",
    "mss>=10.0.0",
    "pillow>=11.0.0",
    "qrcode>=7.4",
    "imageio-ffmpeg>=0.5.1",
]

EXCLUDE_CODE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".git", "node_modules"}
EXCLUDE_PYTHON_LIB_DIRS = {"test", "tests", "idlelib", "turtledemo", "tkinter", "ensurepip", "__pycache__"}


def _run(cmd: list[str], *, cwd: Path | None = None) -> None:
    print(f"[build_desktop] RUN: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}")


def _find_uv_managed_python312() -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("未找到 uv，请先安装 uv 或提供 --python-base")
    proc = subprocess.run(
        [uv, "python", "find", "--managed-python", "3.12"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        _run([uv, "python", "install", "3.12"])
        proc = subprocess.run(
            [uv, "python", "find", "--managed-python", "3.12"],
            capture_output=True,
            text=True,
            check=True,
        )
    py_exe = Path(proc.stdout.strip().splitlines()[-1].strip()).resolve()
    if not py_exe.is_file():
        raise RuntimeError(f"找不到 uv 托管 Python 3.12: {py_exe}")
    return py_exe.parent


def _copy_portable_python(src_dir: Path, dst_dir: Path) -> None:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        p = Path(cur_dir)
        ignored: set[str] = set()
        for name in names:
            if name in ("__pycache__", "tcl", "Tools", "include", "libs"):
                ignored.add(name)
            elif p.name == "Lib" and name in EXCLUDE_PYTHON_LIB_DIRS:
                ignored.add(name)
            elif name.endswith((".pyc", ".pyo", ".pdb")):
                ignored.add(name)
        return ignored

    print(f"[build_desktop] Copying standalone Python {src_dir} -> {dst_dir}", flush=True)
    shutil.copytree(src_dir, dst_dir, ignore=_ignore)


def _install_runtime_deps(python_exe: Path) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("未找到 uv，无法向独立 Python 安装依赖")
    ext_marker = python_exe.parent / "Lib" / "EXTERNALLY-MANAGED"
    if ext_marker.exists():
        ext_marker.unlink(missing_ok=True)
    _run([uv, "pip", "install", "--system", "--break-system-packages", "--python", str(python_exe), *RUNTIME_DEPS])
    # Prune __pycache__ in site-packages to keep runtime tidy
    sp = python_exe.parent / "Lib" / "site-packages"
    if sp.is_dir():
        for pc in sp.rglob("__pycache__"):
            if pc.is_dir():
                shutil.rmtree(pc, ignore_errors=True)
    _run(
        [
            str(python_exe),
            "-c",
            (
                "import fastapi, uvicorn, httpx, websockets, pydantic, aiosqlite, "
                "yaml, numpy, mss, PIL, qrcode, imageio_ffmpeg; print('PORTABLE_PYTHON_OK')"
            ),
        ]
    )


def _stamp_code_slot(repo_root: Path, app_root: Path, version: str, *, force_current: bool) -> None:
    clean_ver = version.strip().lstrip("v")
    slot = app_root / "versions" / f"v{clean_ver}"
    if slot.exists():
        shutil.rmtree(slot)
    slot.mkdir(parents=True, exist_ok=True)

    def _ignore(_cur: str, names: list[str]) -> set[str]:
        return {n for n in names if n in EXCLUDE_CODE_DIRS or n.endswith((".pyc", ".pyo"))}

    shutil.copytree(repo_root / "app", slot / "app", ignore=_ignore)
    shutil.copytree(repo_root / "web", slot / "web", ignore=_ignore)
    (slot / "plugins").mkdir(parents=True, exist_ok=True)
    tpl = repo_root / "plugins" / "example_hello.py.template"
    if tpl.is_file():
        shutil.copy2(tpl, slot / "plugins" / tpl.name)
    meta = {
        "version": clean_ver,
        "min_runtime": RUNTIME_VERSION,
        "changelog": "SoulFlow Desktop v1.0.0 初始版本（Tauri v2 + 独立 Python Sidecar + 双槽热更新）",
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    (slot / "version.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    cur_json = app_root / "versions" / "current.json"
    if force_current or not cur_json.exists():
        cur_json.write_text(
            json.dumps(
                {"active": clean_ver, "previous": None, "updated_at": int(time.time())},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


def _write_tools_and_readme(repo_root: Path, app_root: Path, version: str) -> None:
    tools_dir = app_root / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    readme = app_root / "README_DESKTOP.txt"
    readme.write_text(
        f"Solivaga 桌面版 v{version}（Tauri v2 + 独立 Python Sidecar + 双槽热更新）\n"
        "=====================================================================\n\n"
        "1. 日常启动\n"
        "   - 直接双击 SoulFlow.exe 即可（单实例防多开、无黑框终端、自动拉起后端与 QQ 锚引擎）。\n"
        "   - 点窗口右上角「×」会最小化到右下角系统托盘，后台持续运行。\n"
        "   - 右键右下角托盘图标可：打开控制台 / 暂停或恢复发言 / 热更新 / 回滚 / 打开数据目录 / 彻底退出。\n\n"
        "2. 目录结构（代码与数据彻底隔离）\n"
        "   - SoulFlow.exe       : Tauri v2 轻量桌面外壳\n"
        "   - runtime\\python\\    : 独立便携 Python 3.12 运行环境（不依赖系统 Python）\n"
        "   - versions\\vX.Y.Z\\   : 只读版本代码槽位（热更新时自动切换，失败自动回滚）\n"
        "   - user_data\\         : 全部配置、记忆库、表情包、壁纸、日志与 QQ 协议端（升级永不覆盖）\n\n"
        "3. 后续如何升级（约 1 MB，1 秒完成）\n"
        "   - 在源仓库运行 scripts\\build_update_pack.py 生成 soulflow-update-vX.Y.Z.zip；\n"
        "   - 在托盘右键或控制台左下角「桌面版 → 更新」选择该 .zip 包即可热更新（自动在线备份 brain.sqlite，且 QQ 不断线）。\n",
        encoding="utf-8",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Assemble standalone SoulFlow Desktop App (Plan B: Tauri v2)")
    parser.add_argument("--out", default=str(REPO_ROOT / "dist" / "SolivagaApp"), help="Target application directory")
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--skip-cargo", action="store_true", help="Reuse already compiled soulflow-desktop.exe")
    parser.add_argument("--skip-python", action="store_true", help="Reuse existing runtime/python in target")
    parser.add_argument("--force-slot", action="store_true", help="Overwrite versions/current.json")
    args = parser.parse_args()

    app_root = Path(args.out).resolve()
    app_root.mkdir(parents=True, exist_ok=True)

    tauri_dir = REPO_ROOT / "desktop" / "src-tauri"
    if not args.skip_cargo:
        _run(["cargo", "build", "--release"], cwd=tauri_dir)

    built_exe = tauri_dir / "target" / "release" / "soulflow-desktop.exe"
    if not built_exe.is_file():
        raise RuntimeError(f"未找到编译产物: {built_exe}")
    shutil.copy2(built_exe, app_root / "SoulFlow.exe")
    print(f"[build_desktop] Installed {app_root / 'SoulFlow.exe'} ({built_exe.stat().st_size:,} bytes)", flush=True)

    py_dst = app_root / "runtime" / "python"
    if not args.skip_python or not (py_dst / "python.exe").is_file():
        py_src = _find_uv_managed_python312()
        _copy_portable_python(py_src, py_dst)
        _install_runtime_deps(py_dst / "python.exe")
    (app_root / "runtime").mkdir(parents=True, exist_ok=True)
    (app_root / "runtime" / "runtime_version.txt").write_text(f"{RUNTIME_VERSION}\n", encoding="utf-8")

    _stamp_code_slot(REPO_ROOT, app_root, args.version, force_current=args.force_slot)
    _write_tools_and_readme(REPO_ROOT, app_root, args.version)

    (app_root / "user_data").mkdir(parents=True, exist_ok=True)
    print(f"[build_desktop] DONE -> {app_root}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
