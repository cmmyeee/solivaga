"""Safe plugin ZIP validation, atomic installation and rollback (no code execution)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, TYPE_CHECKING
import uuid
import zipfile

if TYPE_CHECKING:
    from .loader import ExternalPluginManager


# Safe ZIP install budgets. The loader re-exports these names for compatibility;
# its facade passes its current values so existing test/config overrides still work.
ZIP_MAX_MEMBERS = 200
ZIP_MAX_TOTAL_BYTES = 30 * 1024 * 1024
ZIP_MAX_FILE_BYTES = 10 * 1024 * 1024
ZIP_MAX_COMPRESSION_RATIO = 200
ZIP_MAX_PATH_LEN = 240
_ZIP_ALLOWED_EXTS = frozenset({"py", "json", "md", "txt", "png", "jpg", "jpeg", "gif", "webp"})
_ZIP_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})
_ZIP_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


async def install_zip_bytes(
    manager: "ExternalPluginManager",
    raw_bytes: bytes,
    *,
    filename: str = "",
    overwrite: bool = False,
    max_members: int = ZIP_MAX_MEMBERS,
    max_total_bytes: int = ZIP_MAX_TOTAL_BYTES,
    max_file_bytes: int = ZIP_MAX_FILE_BYTES,
    max_compression_ratio: float = ZIP_MAX_COMPRESSION_RATIO,
    max_path_len: int = ZIP_MAX_PATH_LEN,
    os_module: Any = os,
) -> dict[str, Any]:
    """Validate and atomically install a plugin archive without executing it.

    The archive is read into memory and fully vetted before any file is written.
    Installed plugins start disabled, unloaded and never run their setup during
    installation. Enabling a plugin later is an explicit arbitrary-code decision.
    """
    from .loader import PluginRecord, _RESERVED_IDS, _SAFE_ID_RE

    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        return {"ok": False, "error": "ZIP 内容为空"}
    async with manager._lock:
        try:
            zf = zipfile.ZipFile(io.BytesIO(bytes(raw_bytes)))
        except Exception:
            return {"ok": False, "error": "不是合法的 ZIP 文件"}

        files: dict[str, bytes] = {}
        seen_paths: set[str] = set()
        declared_total = 0
        try:
            with zf:
                infos = zf.infolist()
                if not infos:
                    raise ValueError("ZIP 中没有可安装文件")
                if len(infos) > max_members:
                    raise ValueError(f"ZIP 成员数超过上限 {max_members}")
                for info in infos:
                    # ZipInfo.filename normalizes Windows separators while ``orig_filename``
                    # preserves the raw archive name, which is exactly what must be vetted.
                    raw_name = str(getattr(info, "orig_filename", "") or info.filename or "")
                    if not raw_name or len(raw_name) > max_path_len:
                        raise ValueError("ZIP 成员路径为空或过长")
                    if "\\" in raw_name or "\x00" in raw_name:
                        raise ValueError("ZIP 成员路径含非法分隔符")
                    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name):
                        raise ValueError("ZIP 成员路径含控制字符")
                    if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                        raise ValueError("ZIP 不允许绝对路径或盘符路径")
                    is_dir = raw_name.endswith("/")
                    clean_name = raw_name[:-1] if is_dir else raw_name
                    parts = clean_name.split("/")
                    if not parts or any(part in ("", ".", "..") for part in parts):
                        raise ValueError("ZIP 成员路径含越界或空目录段")
                    for part in parts:
                        if not _ZIP_SAFE_SEGMENT_RE.fullmatch(part) or part.endswith("."):
                            raise ValueError("ZIP 成员路径只允许 ASCII 安全字符")
                        base = part.split(".", 1)[0].upper()
                        if base in _ZIP_WINDOWS_RESERVED or re.fullmatch(r"(?:COM|LPT)[1-9]", base):
                            raise ValueError("ZIP 成员路径含 Windows 保留设备名")
                    mode = (int(info.external_attr or 0) >> 16) & 0o170000
                    if mode == 0o120000:
                        raise ValueError("ZIP 不允许符号链接")
                    lowered = clean_name.lower()
                    if lowered in seen_paths:
                        raise ValueError("ZIP 含重复或大小写冲突路径")
                    seen_paths.add(lowered)
                    if is_dir:
                        if info.file_size:
                            raise ValueError("ZIP 目录成员包含异常数据")
                        continue
                    suffix = Path(parts[-1]).suffix.lstrip(".").lower()
                    if suffix not in _ZIP_ALLOWED_EXTS:
                        raise ValueError(f"ZIP 含不允许的文件类型: .{suffix or '?'}")
                    is_init_py = parts[-1] == "__init__.py"
                    if info.file_size < 0 or (info.file_size == 0 and not is_init_py):
                        raise ValueError("ZIP 不允许空文件")
                    if info.file_size > max_file_bytes:
                        raise ValueError("ZIP 单个文件超过解压上限")
                    if info.file_size > 0 and (
                        info.compress_size <= 0
                        or info.file_size / info.compress_size > max_compression_ratio
                    ):
                        raise ValueError("ZIP 压缩比超过上限")
                    declared_total += int(info.file_size)
                    if declared_total > max_total_bytes:
                        raise ValueError("ZIP 解压总量超过上限")
                    with zf.open(info) as fh:
                        data = fh.read(max_file_bytes + 1)
                    if len(data) != int(info.file_size) or len(data) > max_file_bytes:
                        raise ValueError("ZIP 成员实际大小与声明不一致")
                    files[clean_name] = data
            if not files:
                raise ValueError("ZIP 中没有可安装文件")
            if sum(len(v) for v in files.values()) > max_total_bytes:
                raise ValueError("ZIP 实际解压总量超过上限")

            roots = {p.split("/", 1)[0] for p in files}
            has_nested = any("/" in p for p in files)
            manifest: dict[str, Any] = {}
            if not has_nested:
                if len(files) != 1:
                    raise ValueError("平铺安装只允许一个 .py 文件")
                only_name = next(iter(files))
                if not only_name.lower().endswith(".py"):
                    raise ValueError("平铺安装只允许一个 .py 文件")
                pid = Path(only_name).stem
                is_package = False
                payload = {f"{pid}.py": files[only_name]}
            else:
                if len(roots) != 1:
                    raise ValueError("插件包必须只有一个顶级目录")
                root = next(iter(roots))
                if not all(p.startswith(root + "/") for p in files):
                    raise ValueError("插件包文件必须全部位于同一个顶级目录")
                pid = root
                is_package = True
                payload = {p[len(root) + 1:]: data for p, data in files.items()}
                if "manifest.json" not in payload or "plugin.py" not in payload:
                    raise ValueError("插件包必须包含 manifest.json 与 plugin.py")
                manifest = json.loads(payload["manifest.json"].decode("utf-8"))
                if not isinstance(manifest, dict):
                    raise ValueError("manifest.json 必须是 JSON 对象")
                declared_id = manifest.get("id")
                if declared_id is not None and str(declared_id) != pid:
                    raise ValueError("manifest 声明的 id 与插件目录不一致")
            if not _SAFE_ID_RE.match(pid) or pid.lower() in _RESERVED_IDS:
                raise ValueError("插件 ID 非法或被系统保留")
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            return {"ok": False, "error": "ZIP 校验失败"}

        plugins_dir = manager.plugins_dir
        plugins_dir.mkdir(parents=True, exist_ok=True)
        package_target = plugins_dir / pid
        file_target = plugins_dir / f"{pid}.py"
        target = package_target if is_package else file_target
        candidates = [
            p for p in (package_target, file_target)
            if p.exists() or p.is_symlink()
        ]
        if len(candidates) > 1:
            return {"ok": False, "error": "同一插件 ID 同时存在目录与单文件，拒绝覆盖"}
        existing_path = candidates[0] if candidates else None
        if existing_path is not None and existing_path.is_symlink():
            return {"ok": False, "error": "目标插件路径是符号链接，拒绝覆盖"}
        old_record = manager._records.get(pid)
        exists = existing_path is not None or old_record is not None
        if exists and not overwrite:
            return {"ok": False, "error": "插件已存在，需要显式 overwrite", "exists": True}

        staging = plugins_dir / f"_staging_{uuid.uuid4().hex}"
        backup: Path | None = None
        backup_original: Path | None = None
        old_manifest: dict[str, Any] = {}
        old_was_loaded = bool(old_record and old_record.loaded)
        old_enabled = bool(old_record and old_record.enabled)
        old_status = old_record.status if old_record is not None else ""
        if old_record is not None and old_record.is_package:
            try:
                parsed_old = json.loads((old_record.entry_path.parent / "manifest.json").read_text(encoding="utf-8"))
                old_manifest = parsed_old if isinstance(parsed_old, dict) else {}
            except Exception:
                old_manifest = {}

        def _remove_path(path: Path) -> None:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()

        installed = False
        try:
            staging.mkdir(parents=True, exist_ok=False)
            written_total = 0
            for rel, data in payload.items():
                parts = rel.split("/")
                dest = staging.joinpath(*parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                written_total += len(data)
                if written_total > max_total_bytes:
                    raise ValueError("实际写入量超过 ZIP 解压上限")

            if old_record is not None:
                await manager._unload_locked(pid)
            if existing_path is not None:
                backup = plugins_dir / f"_backup_{uuid.uuid4().hex}"
                backup_original = existing_path
                os_module.replace(existing_path, backup)
            if is_package:
                os_module.replace(staging, target)
            else:
                os_module.replace(staging / f"{pid}.py", target)
                staging.rmdir()
            installed = True
            rec = PluginRecord(
                plugin_id=pid,
                name=str(manifest.get("name") or pid),
                version=str(manifest.get("version") or "0.1.0"),
                author=str(manifest.get("author") or "community"),
                description=str(manifest.get("description") or ""),
                entry_path=(target / "plugin.py") if is_package else target,
                is_package=is_package,
                enabled=False,
                loaded=False,
                status="disabled",
            )
            manager._records[pid] = rec
            manager._write_persisted_state()
            if backup is not None:
                try:
                    _remove_path(backup)
                except Exception:
                    pass
            return {"ok": True, "plugin_id": pid, "status": "disabled", "installed": True}
        except Exception as exc:
            try:
                if installed:
                    _remove_path(target)
                if backup is not None and backup.exists() and backup_original is not None:
                    _remove_path(target)
                    os_module.replace(backup, backup_original)
                if old_record is not None:
                    manager._records[pid] = old_record
                    old_record.enabled = old_enabled
                    old_record.status = old_status
                    if old_was_loaded:
                        await manager._load_locked(old_record, old_manifest)
                else:
                    manager._records.pop(pid, None)
            except Exception:
                pass
            return {"ok": False, "error": f"安装失败：{type(exc).__name__}"}
        finally:
            try:
                if staging.exists():
                    _remove_path(staging)
            except Exception:
                pass
