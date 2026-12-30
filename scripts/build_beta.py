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
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BETA_TEMPLATE = REPO_ROOT / "desktop" / "beta_template"
DEFAULT_EXE = REPO_ROOT / "desktop" / "src-tauri" / "target" / "release" / "soulflow-desktop.exe"
DEFAULT_RUNTIME_SRC = REPO_ROOT / "runtime"
DEFAULT_ANCHOR_SRC = REPO_ROOT / "anchor"
DEFAULT_OUT_DIR = REPO_ROOT / "dist"
DEFAULT_VERSION = "1.2.25"
DEFAULT_CHANGELOG = "v1.2.25：Memory V3（可选本地 23MB INT8 fastembed / OpenAI Embedding API 双轨向量 + FTS5 标准 RRF 融合 + 单脑统一记忆池 + M0..M4 写入仲裁与历史去重清理）、QQ 多群名片隔离与展示、Napuketto 启动与 [图片不可用] 修复，以及跨模块与自我进化接口全量对齐。"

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
    # V3 optional embeddings: fastembed/onnxruntime must be installed in the portable
    # runtime by the release environment. Model weights are downloaded on demand to
    # user_data/models/fastembed and must never be bundled into the code slot/zip.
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


_SITE_PKG_BENIGN_RE = re.compile(
    r"(?:OrtDeviceVendorId\.|=\s*0x19E5\b|Technologies Co\.,\s*Ltd\."
    r"|HUGGINGFACE_HEADER_X_XET_ACCESS_TOKEN|your-replicate-api-key|substituted_api_key\s*=\s*substituted_api_key\.replace)"
)


def _scan(root: Path) -> dict:
    name_hits: list[str] = []
    secret_hits: list[str] = []
    text_count = 0
    for p, text in _text_files(root):
        text_count += 1
        rel = p.relative_to(root).as_posix()
        in_site_pkg = rel.startswith("runtime/python/Lib/site-packages/")
        if NAME_RE.search(rel):
            name_hits.append(f"PATH:{rel}")
        for i, line in enumerate(text.splitlines(), 1):
            if in_site_pkg and _SITE_PKG_BENIGN_RE.search(line):
                continue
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


def _zip_tree(
    src_dir: Path,
    zip_path: Path,
    *,
    root_name: str | None = None,
    mode: str = "w",
    compresslevel: int = 6,
) -> tuple[int, int]:
    count = 0
    total = 0
    top = root_name or src_dir.name
    existing_names: set[str] = set()
    if mode == "a" and zip_path.is_file():
        with zipfile.ZipFile(zip_path, "r") as prev_zf:
            existing_names = set(prev_zf.namelist())
    with zipfile.ZipFile(
        zip_path,
        mode,
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=compresslevel,
        allowZip64=True,
    ) as zf:
        for p in sorted(src_dir.rglob("*")):
            arc = f"{top}/{p.relative_to(src_dir).as_posix()}"
            if p.is_dir():
                dir_arc = arc + "/"
                if dir_arc not in existing_names:
                    zf.writestr(dir_arc, b"")
                    existing_names.add(dir_arc)
            else:
                if arc in existing_names:
                    continue
                zf.write(p, arc)
                existing_names.add(arc)
                count += 1
                total += p.stat().st_size
    return count, total


def _tree_fingerprint(root: Path, *, exclude_dirs: set[str] = frozenset(), top_only_exclude: bool = False) -> dict[str, object]:
    """Fast metadata-only directory fingerprint (count, bytes, newest mtime_ns) for cache invalidation."""
    if not root.is_dir():
        return {"exists": False}
    root_s = str(root)
    count = 0
    total_bytes = 0
    newest_ns = 0
    stack = [root_s]
    while stack:
        cur = stack.pop()
        is_top = cur == root_s
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name in exclude_dirs and (not top_only_exclude or is_top):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            count += 1
                            total_bytes += st.st_size
                            if st.st_mtime_ns > newest_ns:
                                newest_ns = st.st_mtime_ns
                    except OSError:
                        continue
        except OSError:
            continue
    return {"exists": True, "files": count, "bytes": total_bytes, "newest_ns": newest_ns}


def _file_fingerprint(path: Path | None) -> dict[str, object]:
    if path is None or not path.is_file():
        return {"exists": False}
    st = path.stat()
    return {"exists": True, "name": path.name, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _base_cache_key(
    *,
    prefix: str,
    engine: str,
    lite: bool,
    exe: Path,
    runtime_src: Path,
    napuketto_src: Path | None,
    node_exe: Path | None,
) -> str:
    rv_file = runtime_src / "runtime_version.txt"
    rv_txt = rv_file.read_text(encoding="utf-8", errors="ignore").strip() if rv_file.is_file() else ""
    patch_src = REPO_ROOT / "app" / "adapters" / "napuketto.py"
    payload = {
        "schema": 1,
        "prefix": prefix,
        "engine": engine,
        "lite": bool(lite),
        "exe": _file_fingerprint(exe),
        "runtime_version": rv_txt,
        "runtime_python": _tree_fingerprint(runtime_src / "python", exclude_dirs=EXCLUDE_RUNTIME_DIRS),
        "napuketto": (
            _tree_fingerprint(napuketto_src, exclude_dirs=NAPUKETTO_EXCLUDE_DIRS, top_only_exclude=True)
            if napuketto_src is not None
            else {"exists": False}
        ),
        "node": _file_fingerprint(node_exe),
        "napuketto_patcher": _file_fingerprint(patch_src) if napuketto_src is not None else {"exists": False},
        "name_re": NAME_RE.pattern,
        "secret_re": SECRETISH_RE.pattern,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _ensure_base_cache(
    *,
    cache_dir: Path,
    cache_key: str,
    zip_root: str,
    exe: Path,
    runtime_src: Path,
    engine: str,
    napuketto_src: Path | None,
    node_exe: Path | None,
    lite: bool,
) -> tuple[Path, dict[str, Any], bool]:
    """Return `(base_zip_path, base_meta, cache_hit)`. Rebuilds only when heavy static inputs change."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    variant = f"{zip_root}-{'lite' if lite else 'full'}-{engine}-{cache_key}"
    base_zip = cache_dir / f"{variant}.base.zip"
    meta_path = cache_dir / f"{variant}.base.json"
    if base_zip.is_file() and meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("cache_key") == cache_key and meta.get("zip_root") == zip_root:
                return base_zip, meta, True
        except Exception:
            pass

    stage = cache_dir / f"_build_{variant}"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(exe, stage / "SoulFlow.exe")
        _copy_runtime(runtime_src, stage / "runtime", lite=lite)
        bundled_napuketto = False
        bundled_node = False
        if engine == "napuketto":
            if napuketto_src is not None:
                _copy_napuketto(napuketto_src, stage / "user_data" / "napuketto")
                try:
                    from app.adapters.napuketto import NapukettoService
                    NapukettoService.ensure_kernel_reply_patch(stage / "user_data" / "napuketto")
                except Exception:
                    pass
                bundled_napuketto = True
            else:
                (stage / "user_data" / "napuketto" / "data").mkdir(parents=True, exist_ok=True)
            if node_exe is not None:
                _copy_portable_node(node_exe, stage / "runtime" / "node")
                bundled_node = True
        else:
            for d in ("data", "data/memory", "logs", "backups"):
                (stage / "user_data" / d).mkdir(parents=True, exist_ok=True)
        if engine == "napuketto":
            for d in ("data", "data/memory", "logs", "backups"):
                (stage / "user_data" / d).mkdir(parents=True, exist_ok=True)

        base_scan = _scan(stage)
        if base_scan["name_hit_count"] or base_scan["secret_like_count"]:
            sample = "\n".join(base_scan["name_hits"][:20] + base_scan["secret_like_hits"][:20])
            raise RuntimeError(
                f"base cache residual scan failed (names={base_scan['name_hit_count']}, secrets={base_scan['secret_like_count']})\n{sample}"
            )
        tmp_zip = cache_dir / f".{variant}.base.zip.tmp"
        if tmp_zip.exists():
            tmp_zip.unlink()
        files_in_base, bytes_in_base = _zip_tree(stage, tmp_zip, root_name=zip_root, mode="w", compresslevel=6)
        tmp_zip.replace(base_zip)
        meta = {
            "cache_key": cache_key,
            "zip_root": zip_root,
            "files": files_in_base,
            "uncompressed_bytes": bytes_in_base,
            "bundled_napuketto": bundled_napuketto,
            "bundled_node": bundled_node,
            "scan": base_scan,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return base_zip, meta, False
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _engine_notes(engine: str, *, bundled_napuketto: bool, bundled_node: bool) -> dict[str, str]:
    return {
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


def _check_exe_fresh(exe: Path) -> None:
    if not exe.is_file():
        raise FileNotFoundError(exe)
    # Refuse to reuse an exe older than the modified Rust sources, Tauri config, or splash HTML.
    rust_inputs = [
        *(REPO_ROOT / "desktop" / "src-tauri" / "src").rglob("*.rs"),
        *(REPO_ROOT / "desktop" / "dist").rglob("*"),
        *(REPO_ROOT / "desktop" / "src-tauri" / "icons").rglob("*"),
        REPO_ROOT / "desktop" / "src-tauri" / "tauri.conf.json",
        REPO_ROOT / "desktop" / "src-tauri" / "Cargo.toml",
        REPO_ROOT / "desktop" / "src-tauri" / "Cargo.lock",
        REPO_ROOT / "desktop" / "src-tauri" / "build.rs",
        REPO_ROOT / "desktop" / "src-tauri" / "capabilities" / "default.json",
    ]
    newest_rs = max((p.stat().st_mtime for p in rust_inputs if p.is_file()), default=0)
    if exe.stat().st_mtime + 1 < newest_rs:
        raise RuntimeError("release exe is older than desktop Rust/splash sources; run cargo build --release first")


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
    use_base_cache: bool = False,
    cache_dir: Path | None = None,
    keep_stage: bool = True,
) -> dict:
    t0 = time.perf_counter()
    version = str(version).strip().lstrip("v")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("version must be X.Y.Z")
    engine = str(engine or "external").strip().lower()
    if engine not in ("napuketto", "external", "anchor"):
        raise ValueError("engine must be one of: napuketto, external, anchor")
    prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", str(prefix or "soulflow-beta").strip()).strip("-") or "soulflow-beta"
    _check_exe_fresh(exe)

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    built_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    readme_name = "README.txt" if ("public" in prefix.lower() or "lite" in prefix.lower()) else "README_BETA.txt"
    zip_path = out_dir / f"{prefix}-v{version}.zip"

    # Fast incremental path: reuse pre-scanned, pre-compressed base archive (exe + Python + Node + Napuketto)
    # and append only the ~174 versioned overlay files. Never used for internal Anchor bundles.
    if use_base_cache and engine != "anchor":
        eff_cache = (cache_dir or (out_dir / ".base_cache")).resolve()
        zip_root = prefix
        key = _base_cache_key(
            prefix=prefix,
            engine=engine,
            lite=lite,
            exe=exe,
            runtime_src=runtime_src,
            napuketto_src=napuketto_src,
            node_exe=node_exe,
        )
        base_zip, base_meta, cache_hit = _ensure_base_cache(
            cache_dir=eff_cache,
            cache_key=key,
            zip_root=zip_root,
            exe=exe,
            runtime_src=runtime_src,
            engine=engine,
            napuketto_src=napuketto_src,
            node_exe=node_exe,
            lite=lite,
        )
        bundled_napuketto = bool(base_meta.get("bundled_napuketto", False))
        bundled_node = bool(base_meta.get("bundled_node", False))

        overlay_stage = out_dir / f"{prefix}-v{version}-overlay"
        if overlay_stage.exists():
            shutil.rmtree(overlay_stage)
        overlay_stage.mkdir(parents=True, exist_ok=True)
        try:
            user_data = overlay_stage / "user_data"
            slot = overlay_stage / "versions" / f"v{version}"
            slot.mkdir(parents=True, exist_ok=True)
            user_data.mkdir(parents=True, exist_ok=True)
            skipped = _copy_code_slot(slot, version, built_at=built_at, changelog=changelog, lite=lite)
            notes = _engine_notes(engine, bundled_napuketto=bundled_napuketto, bundled_node=bundled_node)
            readme = (
                _write_template_config(user_data, engine=engine)
                .replace("{{VERSION}}", version)
                .replace("{{ENGINE_NOTE}}", notes[engine])
            )
            (overlay_stage / readme_name).write_text(readme, encoding="utf-8")
            (overlay_stage / "versions" / "current.json").write_text(
                json.dumps({"active": version, "previous": None, "updated_at": int(time.time())}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            overlay_scan = _scan(overlay_stage)
            if overlay_scan["name_hit_count"] or overlay_scan["secret_like_count"]:
                sample = "\n".join(overlay_scan["name_hits"][:20] + overlay_scan["secret_like_hits"][:20])
                raise RuntimeError(
                    f"overlay residual scan failed (names={overlay_scan['name_hit_count']}, secrets={overlay_scan['secret_like_count']})\n{sample}"
                )
            tmp_zip = out_dir / f".{prefix}-v{version}.zip.tmp"
            if tmp_zip.exists():
                tmp_zip.unlink()
            shutil.copy2(base_zip, tmp_zip)
            ov_files, ov_bytes = _zip_tree(overlay_stage, tmp_zip, root_name=zip_root, mode="a", compresslevel=5)
            tmp_zip.replace(zip_path)
        finally:
            if not keep_stage:
                shutil.rmtree(overlay_stage, ignore_errors=True)

        sha = _sha256_file(zip_path)
        (Path(str(zip_path) + ".sha256")).write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
        base_scan = base_meta.get("scan") or {}
        combined_scan = {
            "text_files": int(base_scan.get("text_files") or 0) + int(overlay_scan["text_files"]),
            "paths": int(base_scan.get("paths") or 0) + int(overlay_scan["paths"]),
            "name_hits": [],
            "name_hit_count": 0,
            "secret_like_hits": [],
            "secret_like_count": 0,
        }
        report = {
            "version": version,
            "prefix": prefix,
            "lite": lite,
            "engine": engine,
            "bundled_napuketto": bundled_napuketto,
            "bundled_node": bundled_node,
            "bundled_anchor": False,
            "base_cache_hit": cache_hit,
            "base_cache_key": key,
            "zip_root": zip_root,
            "stage_dir": str(overlay_stage) if keep_stage else "",
            "zip": str(zip_path),
            "zip_sha256": sha,
            "zip_bytes": zip_path.stat().st_size,
            "files_in_zip": int(base_meta["files"]) + ov_files,
            "uncompressed_bytes": int(base_meta["uncompressed_bytes"]) + ov_bytes,
            "skipped_paths": skipped,
            "scan": combined_scan,
            "elapsed_sec": round(time.perf_counter() - t0, 2),
            "built_at": built_at,
        }
        (out_dir / f"{prefix}-v{version}.manifest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return report

    stage_name = f"{prefix}-v{version}"
    stage = out_dir / stage_name
    if stage.exists():
        shutil.rmtree(stage)

    user_data = stage / "user_data"
    slot = stage / "versions" / f"v{version}"
    slot.mkdir(parents=True, exist_ok=True)
    (stage / "versions").mkdir(parents=True, exist_ok=True)
    user_data.mkdir(parents=True, exist_ok=True)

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

    engine_notes = _engine_notes(engine, bundled_napuketto=bundled_napuketto, bundled_node=bundled_node)
    readme = (
        _write_template_config(user_data, engine=engine)
        .replace("{{VERSION}}", version)
        .replace("{{ENGINE_NOTE}}", engine_notes[engine])
    )
    (stage / readme_name).write_text(readme, encoding="utf-8")
    (stage / "versions" / "current.json").write_text(
        json.dumps({"active": version, "previous": None, "updated_at": int(time.time())}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    scan = _scan(stage)
    if scan["name_hit_count"] or scan["secret_like_count"]:
        sample = "\n".join(scan["name_hits"][:20] + scan["secret_like_hits"][:20])
        raise RuntimeError(f"beta residual scan failed (names={scan['name_hit_count']}, secrets={scan['secret_like_count']})\n{sample}")

    tmp_zip = zip_path.with_suffix(".zip.tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()
    files_in_zip, bytes_in_zip = _zip_tree(stage, tmp_zip)
    tmp_zip.replace(zip_path)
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
        "base_cache_hit": False,
        "stage_dir": str(stage) if keep_stage else "",
        "zip": str(zip_path),
        "zip_sha256": sha,
        "zip_bytes": zip_path.stat().st_size,
        "files_in_zip": files_in_zip,
        "uncompressed_bytes": bytes_in_zip,
        "skipped_paths": skipped,
        "scan": scan,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "built_at": built_at,
    }
    if not keep_stage:
        shutil.rmtree(stage, ignore_errors=True)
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
    ap.add_argument("--use-base-cache", action="store_true", help="Reuse cached pre-scanned runtime/node/napuketto base zip (10x-30x faster incremental builds)")
    ap.add_argument("--cache-dir", default="", help="Optional base cache directory (default: <out-dir>/.base_cache)")
    ap.add_argument("--no-keep-stage", action="store_true", help="Delete unpacked stage/overlay directory after zipping to save disk space")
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
        use_base_cache=bool(args.use_base_cache),
        cache_dir=Path(args.cache_dir) if str(args.cache_dir or "").strip() else None,
        keep_stage=not bool(args.no_keep_stage),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
