from __future__ import annotations

import argparse
import json
from pathlib import Path
import zipfile

try:
    from scripts.release_metadata import (
        build_version_meta,
        is_private_slot_path,
        iter_slot_files as _shared_iter_slot_files,
        normalize_version,
        scan_slot_files,
        sha256_file,
    )
except ModuleNotFoundError:  # direct `python scripts/build_update_pack.py`
    from release_metadata import (
        build_version_meta,
        is_private_slot_path,
        iter_slot_files as _shared_iter_slot_files,
        normalize_version,
        scan_slot_files,
        sha256_file,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent


def _iter_slot_files(repo_root: Path, *, include_memewiki_db: bool = False):
    yield from _shared_iter_slot_files(
        repo_root,
        include_memewiki_db=include_memewiki_db,
        skip=lambda _path, rel: is_private_slot_path(rel),
    )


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
    clean_ver = normalize_version(version)

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    meta = build_version_meta(clean_ver, min_runtime=min_runtime, changelog=changelog)
    meta_text = json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
    files = list(_iter_slot_files(repo_root, include_memewiki_db=include_memewiki_db))
    scan = scan_slot_files(files, extra_texts={"version.json": meta_text})
    if scan["name_hit_count"] or scan["secret_like_count"]:
        # Fail closed: never leave an artifact that could be mistaken for a vetted build.
        for stale in (output_zip, Path(f"{output_zip}.sha256")):
            stale.unlink(missing_ok=True)
        raise RuntimeError(
            "update pack residual scan failed "
            f"(names={scan['name_hit_count']}, secrets={scan['secret_like_count']})"
        )

    count = 1 + len(files)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("version.json", meta_text)
        for abs_path, rel_path in files:
            zf.write(abs_path, rel_path.as_posix())

    digest = sha256_file(output_zip)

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
        "scan": {
            "text_files": scan["text_files"],
            "name_hit_count": scan["name_hit_count"],
            "secret_like_count": scan["secret_like_count"],
        },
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
