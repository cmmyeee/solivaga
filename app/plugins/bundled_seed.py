"""First-run seeding and build allow-list for bundled sample plugins."""

from __future__ import annotations

from pathlib import Path
import shutil

BUNDLED_PLUGIN_IDS = ("netease_music", "media_link_share")
_SKIP_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache"}


def bundled_plugin_relpaths(code_dir: Path) -> list[Path]:
    """Return every shipped sample-plugin file as a repo-relative path."""
    code = Path(code_dir)
    out: list[Path] = []
    for pid in BUNDLED_PLUGIN_IDS:
        base = code / "plugins" / pid
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if any(part in _SKIP_PARTS for part in path.relative_to(code).parts):
                continue
            if path.suffix.lower() in {".pyc", ".pyo"}:
                continue
            out.append(path.relative_to(code))
    return out


def seed_bundled_plugins(code_dir: Path, plugins_dir: Path) -> list[str]:
    """Copy sample plugins only when their target directory does not exist.

    Existing user directories are never merged into or overwritten, even when only a
    single file is present. Both sample plugins remain disabled until explicitly enabled.
    """
    code = Path(code_dir)
    dest_root = Path(plugins_dir)
    copied: list[str] = []
    for pid in BUNDLED_PLUGIN_IDS:
        src = code / "plugins" / pid
        dst = dest_root / pid
        if not src.is_dir() or dst.exists():
            continue
        dest_root.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            src, dst,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        copied.append(pid)
    return copied
