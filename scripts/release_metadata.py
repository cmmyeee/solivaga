"""Single source of truth for release version metadata and code-slot file policy."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import os
import re
import sys
from typing import Any

DEFAULT_VERSION = "1.2.34"
DEFAULT_MIN_RUNTIME = "1.0.0"
CODE_TOP_DIRS = ("app", "web")
CODE_EXCLUDE_DIRS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git", "node_modules",
})
CODE_EXCLUDE_SUFFIXES = frozenset({".pyc", ".pyo", ".tmp", ".log"})
PLUGIN_PAYLOAD_FILES = (
    Path("plugins/example_hello.py.template"),
    Path("plugins/README_PLUGINS.md"),
)
MEMEWIKI_DB_REL = "app/plugins/memewiki_assets/memes.db"

# Personal identifiers / private paths / obvious key shapes shared by both public
# beta builds and local hot-update packs. ASCII names use boundaries so base64 hashes
# inside third-party packages do not generate nonsense matches.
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
_SITE_PKG_BENIGN_RE = re.compile(
    r"(?:OrtDeviceVendorId\.|=\s*0x19E5\b|Technologies Co\.,\s*Ltd\."
    r"|HUGGINGFACE_HEADER_X_XET_ACCESS_TOKEN|your-replicate-api-key|substituted_api_key\s*=\s*substituted_api_key\.replace)"
)

SkipFile = Callable[[Path, Path], bool]


def normalize_version(
    version: str | None,
    *,
    fallback: str | None = None,
    strict_semver: bool = False,
) -> str:
    raw = version if str(version or "").strip() else fallback
    clean = str(raw or "").strip().lstrip("v")
    if not clean:
        raise ValueError("version 不能为空")
    if strict_semver and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", clean):
        raise ValueError("version must be X.Y.Z")
    return clean


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_version_meta(
    version: str,
    *,
    min_runtime: str = DEFAULT_MIN_RUNTIME,
    changelog: str = "",
    built_at: str = "",
) -> dict[str, str]:
    clean_runtime = str(min_runtime or DEFAULT_MIN_RUNTIME).strip().lstrip("v") or DEFAULT_MIN_RUNTIME
    return {
        "version": normalize_version(version),
        "min_runtime": clean_runtime,
        "changelog": str(changelog or "").strip(),
        "built_at": built_at or utc_now_iso(),
    }


def write_json(path: Path, payload: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_version_file(
    slot_dir: Path,
    version: str,
    *,
    min_runtime: str = DEFAULT_MIN_RUNTIME,
    changelog: str = "",
    built_at: str = "",
) -> dict[str, str]:
    meta = build_version_meta(version, min_runtime=min_runtime, changelog=changelog, built_at=built_at)
    write_json(Path(slot_dir) / "version.json", meta)
    return meta


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_private_slot_path(rel: Path) -> bool:
    """Whether a repo-relative slot path is a private brand asset or private name."""
    rel = Path(rel)
    if rel.parts[:2] == ("web", "assets"):
        return True
    return bool(NAME_RE.search(rel.as_posix()))


def iter_text_files(root: Path) -> Iterator[tuple[Path, str]]:
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        yield path, text


def scan_text_payloads(
    payloads: Iterable[tuple[str, str]],
    *,
    path_count: int = 0,
) -> dict[str, Any]:
    name_hits: list[str] = []
    secret_hits: list[str] = []
    text_count = 0
    for rel, text in payloads:
        text_count += 1
        in_site_pkg = rel.startswith("runtime/python/Lib/site-packages/")
        if NAME_RE.search(rel):
            name_hits.append(f"PATH:{rel}")
        for index, line in enumerate(text.splitlines(), 1):
            if in_site_pkg and _SITE_PKG_BENIGN_RE.search(line):
                continue
            if NAME_RE.search(line):
                name_hits.append(f"{rel}:{index}: {line.strip()[:160]}")
            if SECRETISH_RE.search(line):
                secret_hits.append(f"{rel}:{index}: {line.strip()[:160]}")
    return {
        "text_files": text_count,
        "paths": int(path_count),
        "name_hits": name_hits[:200],
        "name_hit_count": len(name_hits),
        "secret_like_hits": secret_hits[:200],
        "secret_like_count": len(secret_hits),
    }


def scan_tree(root: Path) -> dict[str, Any]:
    root = Path(root)
    payloads = ((path.relative_to(root).as_posix(), text) for path, text in iter_text_files(root))
    return scan_text_payloads(payloads, path_count=sum(1 for _ in root.rglob("*")))


def scan_slot_files(
    files: Iterable[tuple[Path, Path]],
    *,
    extra_texts: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    payloads: list[tuple[str, str]] = []
    for path, rel in files:
        if path.suffix.lower() in BINARY_SUFFIXES:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        payloads.append((rel.as_posix(), text))
    for rel, text in (extra_texts or {}).items():
        payloads.append((rel, text))
    return scan_text_payloads(payloads, path_count=len(payloads))


def _bundled_plugin_relpaths(repo_root: Path) -> list[Path]:
    root = str(Path(repo_root))
    if root not in sys.path:
        sys.path.insert(0, root)
    from app.plugins.bundled_seed import bundled_plugin_relpaths

    return bundled_plugin_relpaths(Path(repo_root))


def iter_code_files(
    repo_root: Path,
    *,
    include_memewiki_db: bool = True,
    skip: SkipFile | None = None,
) -> Iterator[tuple[Path, Path]]:
    root = Path(repo_root)
    for top in CODE_TOP_DIRS:
        base = root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if any(part in CODE_EXCLUDE_DIRS for part in rel.parts):
                continue
            if path.suffix.lower() in CODE_EXCLUDE_SUFFIXES:
                continue
            if not include_memewiki_db and rel.as_posix() == MEMEWIKI_DB_REL:
                continue
            if skip is not None and skip(path, rel):
                continue
            yield path, rel


def iter_slot_files(
    repo_root: Path,
    *,
    include_memewiki_db: bool = False,
    skip: SkipFile | None = None,
    require_plugin_payload: bool = False,
) -> Iterator[tuple[Path, Path]]:
    root = Path(repo_root)
    yield from iter_code_files(root, include_memewiki_db=include_memewiki_db, skip=skip)
    for rel in PLUGIN_PAYLOAD_FILES:
        path = root / rel
        if path.is_file():
            yield path, rel
        elif require_plugin_payload:
            raise FileNotFoundError(path)
    for rel in _bundled_plugin_relpaths(root):
        path = root / rel
        if path.is_file():
            yield path, rel
