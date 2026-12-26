from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import zipfile

REPO_ROOT = Path(__file__).resolve().parent.parent

EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".git", "node_modules"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".tmp", ".log"}


def _iter_slot_files(repo_root: Path, *, include_memewiki_db: bool = False):
    for top in ("app", "web"):
        base = repo_root / top
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if any(part in EXCLUDE_DIRS for part in p.parts):
                continue
            if p.suffix.lower() in EXCLUDE_SUFFIXES:
                continue
            rel = p.relative_to(repo_root)
            if not include_memewiki_db and rel.as_posix() == "app/plugins/memewiki_assets/memes.db":
                continue
            yield p, rel

    for rel in (
        Path("plugins/example_hello.py.template"),
        Path("plugins/README_PLUGINS.md"),
    ):
        p = repo_root / rel
        if p.is_file():
            yield p, rel


def build_update_pack(
    *,
    repo_root: Path,
    version: str,
    output_zip: Path,
    min_runtime: str = "1.0.0",
    changelog: str = "",
    package_url: str = "",
    manifest_out: Path | None = None,
    include_memewiki_db: bool = False,
) -> dict[str, object]:
    clean_ver = version.strip().lstrip("v")
    if not clean_ver:
        raise ValueError("version 不能为空")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "version": clean_ver,
        "min_runtime": min_runtime.strip().lstrip("v") or "1.0.0",
        "changelog": changelog.strip(),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    count = 0
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("version.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        count += 1
        for abs_path, rel_path in _iter_slot_files(repo_root, include_memewiki_db=include_memewiki_db):
            zf.write(abs_path, rel_path.as_posix())
            count += 1

    h = hashlib.sha256()
    with output_zip.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    digest = h.hexdigest()

    sha_file = Path(f"{output_zip}.sha256")
    sha_file.write_text(f"{digest}  {output_zip.name}\n", encoding="utf-8")

    manifest = {
        "version": clean_ver,
        "min_runtime": meta["min_runtime"],
        "package_url": package_url or output_zip.name,
        "sha256": digest,
        "changelog": meta["changelog"],
        "built_at": meta["built_at"],
    }
    if manifest_out is not None:
        manifest_out.parent.mkdir(parents=True, exist_ok=True)
        manifest_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "zip": str(output_zip),
        "sha256_file": str(sha_file),
        "sha256": digest,
        "files": count,
        "bytes": output_zip.stat().st_size,
        "version": clean_ver,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a ~1 MB SoulFlow hot-update ZIP package")
    parser.add_argument("--version", required=True, help="Release version, e.g. 1.0.1")
    parser.add_argument("--output", required=True, help="Output .zip file path")
    parser.add_argument("--min-runtime", default="1.0.0")
    parser.add_argument("--changelog", default="")
    parser.add_argument("--package-url", default="")
    parser.add_argument("--manifest-out", default="")
    parser.add_argument("--include-memewiki-db", action="store_true")
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    args = parser.parse_args()

    res = build_update_pack(
        repo_root=Path(args.repo_root).resolve(),
        version=args.version,
        output_zip=Path(args.output).resolve(),
        min_runtime=args.min_runtime,
        changelog=args.changelog,
        package_url=args.package_url,
        manifest_out=Path(args.manifest_out).resolve() if args.manifest_out else None,
        include_memewiki_db=bool(args.include_memewiki_db),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
