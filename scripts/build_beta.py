from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BETA_TEMPLATE = REPO_ROOT / "desktop" / "beta_template"
DEFAULT_EXE = REPO_ROOT / "desktop" / "src-tauri" / "target" / "release" / "soulflow-desktop.exe"
DEFAULT_RUNTIME_SRC = REPO_ROOT / "runtime"
DEFAULT_ANCHOR_SRC = REPO_ROOT / "anchor"
DEFAULT_OUT_DIR = REPO_ROOT / "dist"
DEFAULT_VERSION = "1.2.12"
DEFAULT_CHANGELOG = "v1.2.12：新增 3 模式解耦 QQ 协议引擎（Napuketto MIT 开源托管 / 外部自备 OneBot v11 / 本机兼容 Anchor）、WebUI 三态切换与一键环境体检 (Doctor)，公开分发包彻底去除闭源 Anchor 依赖；包含 v1.2.11 低频工具折叠、MemeVault 1h 缓存色板与 7200s 长热窗口优化。"

EXCLUDE_CODE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git", "node_modules"}
EXCLUDE_CODE_SUFFIXES = {".pyc", ".pyo", ".tmp", ".log"}
EXCLUDE_RUNTIME_DIRS = {"__pycache__", ".agents"}
EXCLUDE_RUNTIME_SUFFIXES = {".pyc", ".pyo", ".pdb"}

ANCHOR_EXCLUDE_NAMES = {
    "config.json",
    "扫码.png",
    "serve.pid",
    "anchor.lock",
    "short-ids.json",
    "forward-ids.json",
    "guild1.db",
    "beacon_report.log",
    "regress.mjs",
    "self-test.mjs",
    "appid.json",
}
ANCHOR_EXCLUDE_DIRS = {"media", "__pycache__"}

# Text-only cleanup for the copied Anchor engine (never modify the live source).
ANCHOR_TEXT_REPLACEMENTS = {
}

# Personal identifiers / private paths / obvious key shapes. ASCII names use boundaries so
# base64 hashes inside third-party packages do not generate nonsense matches.
NAME_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9]{8,})(?![A-Za-z0-9])"
    + ("|" + os.environ["SOLIVAGA_EXTRA_REDACT_RE"] if os.environ.get("SOLIVAGA_EXTRA_REDACT_RE") else ""),
    re.IGNORECASE,
)
SECRETISH_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|sessdata|bili_jct|refresh[_-]?token)"
    r"\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{16,}"
)
BINARY_SUFFIXES = {
    ".exe", ".dll", ".node", ".pyd", ".pyc", ".pyo", ".wasm", ".png", ".jpg", ".jpeg",
    ".gif", ".ico", ".webp", ".mp3", ".wav", ".ogg", ".mp4", ".zip", ".db", ".sqlite",
    ".sqlite3", ".woff", ".woff2", ".ttf", ".otf", ".7z", ".gz",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_code_slot(slot_dir: Path, version: str, *, built_at: str, changelog: str = "", lite: bool = False) -> list[str]:
    copied = 0
    skipped: list[str] = []
    for top in ("app", "web"):
        src_root = REPO_ROOT / top
        for dirpath, dirnames, filenames in os.walk(src_root):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_CODE_DIRS)
            for fn in filenames:
                src = Path(dirpath) / fn
                if src.suffix.lower() in EXCLUDE_CODE_SUFFIXES:
                    continue
                rel = src.relative_to(REPO_ROOT)
                # Personal brand images are not referenced by code; never ship them.
                if rel.parts[:2] == ("web", "assets"):
                    skipped.append(rel.as_posix())
                    continue
                if lite and rel.as_posix() == "app/plugins/memewiki_assets/memes.db":
                    skipped.append(rel.as_posix())
                    continue
                if NAME_RE.search(rel.as_posix()):
                    skipped.append(rel.as_posix())
                    continue
                dst = slot_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied += 1
    for rel_s in (
        "plugins/example_hello.py.template",
        "plugins/README_PLUGINS.md",
    ):
        src = REPO_ROOT / rel_s
        if not src.is_file():
            raise FileNotFoundError(src)
        dst = slot_dir / rel_s
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied += 1

    meta = {
        "version": version,
        "min_runtime": "1.0.0",
        "changelog": (changelog or DEFAULT_CHANGELOG).strip(),
        "built_at": built_at,
    }
    (slot_dir / "version.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return skipped


def _ignore_runtime_factory(*, lite: bool = False):
    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        out = {n for n in names if n in EXCLUDE_RUNTIME_DIRS or Path(n).suffix.lower() in EXCLUDE_RUNTIME_SUFFIXES}
        if lite and Path(dirpath).name.lower() == "imageio_ffmpeg" and "binaries" in names:
            out.add("binaries")
        return out
    return _ignore


def _copy_runtime(src_runtime: Path, dst_runtime: Path, *, lite: bool = False) -> None:
    src_py = src_runtime / "python"
    if not (src_py / "python.exe").is_file():
        raise FileNotFoundError(f"runtime python not found: {src_py / 'python.exe'}")
    shutil.copytree(src_py, dst_runtime / "python", ignore=_ignore_runtime_factory(lite=lite))
    rv = src_runtime / "runtime_version.txt"
    if rv.is_file():
        shutil.copy2(rv, dst_runtime / "runtime_version.txt")


def _anchor_ignore_factory(src_anchor: Path):
    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        rel = Path(dirpath).resolve().relative_to(src_anchor.resolve())
        out: set[str] = set()
        for n in names:
            if n in ANCHOR_EXCLUDE_DIRS:
                out.add(n)
            elif rel == Path(".") and (n in ANCHOR_EXCLUDE_NAMES or n.startswith("anchor.log")):
                out.add(n)
        return out
    return _ignore


def _copy_anchor(src_anchor: Path, dst_anchor: Path) -> None:
    if not (src_anchor / "serve.mjs").is_file():
        raise FileNotFoundError(f"anchor engine not found: {src_anchor / 'serve.mjs'}")
    shutil.copytree(src_anchor, dst_anchor, ignore=_anchor_ignore_factory(src_anchor))
    # Apply the same text-only cleanup the previous sanitized bundle used for the one
    # retained upstream attribution comment.
    for p in dst_anchor.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in {".cjs", ".mjs", ".js", ".json", ".md", ".txt", ".ps1", ".bat"}:
            continue
        try:
            old = p.read_text(encoding="utf-8")
        except Exception:
            continue
        new = old
        for a, b in ANCHOR_TEXT_REPLACEMENTS.items():
            new = new.replace(a, b)
        if new != old:
            p.write_text(new, encoding="utf-8")
    tpl_anchor = BETA_TEMPLATE / "anchor"
    for p in tpl_anchor.iterdir():
        if p.is_file():
            shutil.copy2(p, dst_anchor / p.name)


def _text_files(root: Path):
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if p.suffix.lower() in BINARY_SUFFIXES:
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        yield p, text


def _scan(root: Path) -> dict:
    name_hits: list[str] = []
    secret_hits: list[str] = []
    text_count = 0
    for p, text in _text_files(root):
        text_count += 1
        rel = p.relative_to(root).as_posix()
        if NAME_RE.search(rel):
            name_hits.append(f"PATH:{rel}")
        for i, line in enumerate(text.splitlines(), 1):
            if NAME_RE.search(line):
                name_hits.append(f"{rel}:{i}: {line.strip()[:160]}")
            if SECRETISH_RE.search(line):
                secret_hits.append(f"{rel}:{i}: {line.strip()[:160]}")
    path_count = sum(1 for _ in root.rglob("*"))
    return {
        "text_files": text_count,
        "paths": path_count,
        "name_hits": name_hits[:200],
        "name_hit_count": len(name_hits),
        "secret_like_hits": secret_hits[:200],
        "secret_like_count": len(secret_hits),
    }


NAPUKETTO_EXCLUDE_DIRS = {"data", ".napuketto", "cache", "logs", "test_data", "__pycache__", ".git"}
NAPUKETTO_EXCLUDE_SUFFIXES = {".log", ".png", ".db", ".sqlite", ".sqlite3", ".pid", ".lock", ".toml"}


def _napuketto_ignore_factory(src_napuketto: Path):
    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        rel = Path(dirpath).resolve().relative_to(src_napuketto.resolve())
        out: set[str] = set()
        for n in names:
            if rel == Path(".") and n in NAPUKETTO_EXCLUDE_DIRS:
                out.add(n)
            elif Path(n).suffix.lower() in NAPUKETTO_EXCLUDE_SUFFIXES and rel == Path("."):
                out.add(n)
        return out
    return _ignore


def _copy_napuketto(src_napuketto: Path, dst_napuketto: Path) -> None:
    cli_entry = src_napuketto / "node_modules" / "@napuketto" / "cli" / "dist" / "index.mjs"
    if not cli_entry.is_file():
        raise FileNotFoundError(f"napuketto CLI not found: {cli_entry}")
    shutil.copytree(src_napuketto, dst_napuketto, ignore=_napuketto_ignore_factory(src_napuketto))
    (dst_napuketto / "data").mkdir(parents=True, exist_ok=True)


def _copy_portable_node(node_exe: Path, dst_node_dir: Path) -> None:
    if not node_exe.is_file():
        raise FileNotFoundError(f"node executable not found: {node_exe}")
    dst_node_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(node_exe, dst_node_dir / node_exe.name)
    for extra in ("LICENSE", "LICENSE.txt"):
        lic = node_exe.parent / extra
        if lic.is_file():
            shutil.copy2(lic, dst_node_dir / lic.name)


def _write_template_config(user_data: Path, *, engine: str = "external") -> str:
    cfg_src = BETA_TEMPLATE / "config"
    if not (cfg_src / "app.yaml").is_file():
        raise FileNotFoundError(cfg_src / "app.yaml")
    dst_cfg = user_data / "config"
    shutil.copytree(cfg_src, dst_cfg)
    app_yaml = dst_cfg / "app.yaml"
    txt = app_yaml.read_text(encoding="utf-8")
    txt = re.sub(
        r'(?m)^(\s*engine_mode:\s*)"?(?:napuketto|external|anchor)"?\s*$',
        rf'\1"{engine}"',
        txt,
    )
    app_yaml.write_text(txt, encoding="utf-8")
    for d in ("data", "data/memory", "logs", "backups", "plugins"):
        (user_data / d).mkdir(parents=True, exist_ok=True)
    for fname in ("example_hello.py.template", "README_PLUGINS.md"):
        src_p = REPO_ROOT / "plugins" / fname
        if src_p.is_file():
            shutil.copy2(src_p, user_data / "plugins" / fname)
    readme = (BETA_TEMPLATE / "README_BETA.txt").read_text(encoding="utf-8")
    return readme


def _zip_tree(src_dir: Path, zip_path: Path) -> tuple[int, int]:
    count = 0
    total = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
        for p in sorted(src_dir.rglob("*")):
            arc = f"{src_dir.name}/{p.relative_to(src_dir).as_posix()}"
            if p.is_dir():
                zf.writestr(arc + "/", b"")
            else:
                zf.write(p, arc)
                count += 1
                total += p.stat().st_size
    return count, total


def build_beta(
    *,
    version: str = DEFAULT_VERSION,
    out_dir: Path = DEFAULT_OUT_DIR,
    runtime_src: Path = DEFAULT_RUNTIME_SRC,
    engine: str = "external",
    napuketto_src: Path | None = None,
    node_exe: Path | None = None,
    anchor_src: Path = DEFAULT_ANCHOR_SRC,
    exe: Path = DEFAULT_EXE,
    changelog: str = "",
    prefix: str = "soulflow-beta",
    lite: bool = False,
    build_timeout_s: float = 0,
) -> dict:
    version = str(version).strip().lstrip("v")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("version must be X.Y.Z")
    engine = str(engine or "external").strip().lower()
    if engine not in ("napuketto", "external", "anchor"):
        raise ValueError("engine must be one of: napuketto, external, anchor")
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", str(prefix or "soulflow-beta").strip()).strip("-") or "soulflow-beta"
    if not exe.is_file():
        raise FileNotFoundError(exe)
    # Refuse to reuse an exe older than the modified Rust sources, Tauri config, or splash HTML.
    rust_inputs = [
        *(REPO_ROOT / "desktop" / "src-tauri" / "src").rglob("*.rs"),
        *(REPO_ROOT / "desktop" / "dist").rglob("*"),
        REPO_ROOT / "desktop" / "src-tauri" / "tauri.conf.json",
    ]
    newest_rs = max((p.stat().st_mtime for p in rust_inputs if p.is_file()), default=0)
    if exe.stat().st_mtime + 1 < newest_rs:
        raise RuntimeError("release exe is older than desktop Rust/splash sources; run cargo build --release first")

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stage_name = f"{prefix}-v{version}"
    stage = out_dir / stage_name
    if stage.exists():
        shutil.rmtree(stage)

    user_data = stage / "user_data"
    slot = stage / "versions" / f"v{version}"
    slot.mkdir(parents=True, exist_ok=True)
    (stage / "versions").mkdir(parents=True, exist_ok=True)
    user_data.mkdir(parents=True, exist_ok=True)

    built_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    shutil.copy2(exe, stage / "SoulFlow.exe")
    skipped = _copy_code_slot(slot, version, built_at=built_at, changelog=changelog, lite=lite)
    _copy_runtime(runtime_src, stage / "runtime", lite=lite)

    # Public builds default to Anchor-free modes (`external` or `napuketto`).
    # Proprietary Anchor binaries are NEVER copied unless `--engine anchor` is explicitly requested.
    bundled_napuketto = False
    bundled_node = False
    if engine == "anchor":
        _copy_anchor(anchor_src, user_data / "anchor")
    elif engine == "napuketto":
        if napuketto_src is not None:
            _copy_napuketto(napuketto_src, user_data / "napuketto")
            try:
                from app.adapters.napuketto import NapukettoService
                NapukettoService.ensure_kernel_reply_patch(user_data / "napuketto")
            except Exception:
                pass
            bundled_napuketto = True
        else:
            (user_data / "napuketto" / "data").mkdir(parents=True, exist_ok=True)
        if node_exe is not None:
            _copy_portable_node(node_exe, stage / "runtime" / "node")
            bundled_node = True

    engine_notes = {
        "external": (
            "本发行包为「纯协议解耦公开版（External OneBot v11）」，不包含任何第三方 QQ 协议端二进制。"
            "可在控制台「03 通道与扩展 → QQ 与风控」自由连接任意自备 OneBot v11 协议端（Napuketto / NapCat / Lagrange / LLOneBot），"
            "或按需在 user_data\\napuketto 中安装开源 MIT 协议端 @napuketto/cli。"
        ),
        "napuketto": (
            "本发行包默认启用开源 MIT 协议端「Napuketto」模式（不含闭源 Anchor）"
            + ("，已内置 @napuketto/cli" if bundled_napuketto else "，请先在 user_data\\napuketto 安装 @napuketto/cli")
            + (" 与便携 Node.js 24。" if bundled_node else "（需本机安装 Node.js >= 24.11）。")
        ),
        "anchor": "本内部包显式启用了本机旧版兼容引擎 Anchor（仅供内部测试，请勿公开再分发）。",
    }
    readme = (
        _write_template_config(user_data, engine=engine)
        .replace("{{VERSION}}", version)
        .replace("{{ENGINE_NOTE}}", engine_notes[engine])
    )
    readme_name = "README.txt" if ("public" in prefix.lower() or "lite" in prefix.lower()) else "README_BETA.txt"
    (stage / readme_name).write_text(readme, encoding="utf-8")
    (stage / "versions" / "current.json").write_text(
        json.dumps({"active": version, "previous": None, "updated_at": int(time.time())}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    scan = _scan(stage)
    if scan["name_hit_count"] or scan["secret_like_count"]:
        sample = "\n".join(scan["name_hits"][:20] + scan["secret_like_hits"][:20])
        raise RuntimeError(f"beta residual scan failed (names={scan['name_hit_count']}, secrets={scan['secret_like_count']})\n{sample}")

    zip_path = out_dir / f"{prefix}-v{version}.zip"
    if zip_path.exists():
        zip_path.unlink()
    files_in_zip, bytes_in_zip = _zip_tree(stage, zip_path)
    sha = _sha256_file(zip_path)
    (Path(str(zip_path) + ".sha256")).write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    report = {
        "version": version,
        "prefix": prefix,
        "lite": lite,
        "engine": engine,
        "bundled_napuketto": bundled_napuketto,
        "bundled_node": bundled_node,
        "bundled_anchor": engine == "anchor",
        "stage_dir": str(stage),
        "zip": str(zip_path),
        "zip_sha256": sha,
        "zip_bytes": zip_path.stat().st_size,
        "files_in_zip": files_in_zip,
        "uncompressed_bytes": bytes_in_zip,
        "skipped_paths": skipped,
        "scan": scan,
        "built_at": built_at,
    }
    (out_dir / f"{prefix}-v{version}.manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a clean, de-personalized SoulFlow desktop package")
    ap.add_argument("--version", default=DEFAULT_VERSION)
    ap.add_argument("--prefix", default="soulflow-public")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    ap.add_argument("--runtime-src", default=str(DEFAULT_RUNTIME_SRC))
    ap.add_argument(
        "--engine",
        choices=("napuketto", "external", "anchor"),
        default="",
        help="QQ engine mode for the bundle (default: napuketto when --napuketto-src is given, else external; never bundles Anchor unless explicitly 'anchor')",
    )
    ap.add_argument("--napuketto-src", default="", help="Optional path to clean @napuketto/cli install dir")
    ap.add_argument("--node-exe", default="", help="Optional path to portable Node >= 24.11 executable")
    ap.add_argument("--anchor-src", default=str(DEFAULT_ANCHOR_SRC))
    ap.add_argument("--exe", default=str(DEFAULT_EXE))
    ap.add_argument("--changelog", default="")
    ap.add_argument("--lite", action="store_true", help="Omit bundled ffmpeg binary and memes.db for a ~40MB lightweight package")
    args = ap.parse_args()
    npk_src = Path(args.napuketto_src) if str(args.napuketto_src or "").strip() else None
    node_p = Path(args.node_exe) if str(args.node_exe or "").strip() else None
    chosen_engine = args.engine or ("napuketto" if npk_src is not None else "external")
    report = build_beta(
        version=args.version,
        out_dir=Path(args.out_dir),
        runtime_src=Path(args.runtime_src),
        engine=chosen_engine,
        napuketto_src=npk_src,
        node_exe=node_p,
        anchor_src=Path(args.anchor_src),
        exe=Path(args.exe),
        changelog=args.changelog,
        prefix=args.prefix,
        lite=bool(args.lite),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
