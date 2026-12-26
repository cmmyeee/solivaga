from __future__ import annotations

from dataclasses import dataclass, field
import io
from pathlib import Path
import re
from typing import Iterable
from urllib.parse import urlparse

from PIL import Image

# 只处理这四种图片格式；其余一律跳过（不执行、不解压、不渲染）
IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})
_IMAGE_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "GIF", "WEBP"})

# 明确拉黑的危险 / 非图片载体：命中扩展名直接拒绝，连文件头都不读
BLOCKED_EXTS: frozenset[str] = frozenset(
    {
        ".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".js", ".jse",
        ".dll", ".sys", ".lnk", ".apk", ".dmg", ".iso", ".jar",
        ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".zst", ".cab",
        ".mp4", ".flv", ".mkv", ".avi", ".mov", ".webm", ".m4s",
    }
)

# meme 库单文件 6MB 上限（MemeVault.save_meme_bytes 的硬约束）
VAULT_MAX_IMAGE_BYTES = 6 * 1024 * 1024
DEFAULT_MAX_IMAGE_BYTES = VAULT_MAX_IMAGE_BYTES
DEFAULT_MAX_VIDEO_BYTES = 200 * 1024 * 1024

_BILIBILI_HOST_SUFFIXES = (".hdslb.com", ".bilibili.com")
_VIDEO_HOST_SUFFIXES = (
    ".bilivideo.com", ".bilivideo.cn", ".akamaized.net", ".hdslb.com", ".bilibili.com",
)
_PAN_HOSTS = frozenset({"pan.baidu.com", "yun.baidu.com"})


class SafetyError(ValueError):
    """输入触发了安全约束（格式 / 体积 / 路径 / 域名）。"""


def host_allowed(url: str, kind: str = "cover") -> bool:
    """只放行 B 站 CDN / 百度网盘白名单域名，杜绝被素材链接带去任意地址。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if kind == "pan":
        return host in _PAN_HOSTS
    suffixes = _VIDEO_HOST_SUFFIXES if kind == "video" else _BILIBILI_HOST_SUFFIXES
    return host in {"bilibili.com", "hdslb.com"} or any(host.endswith(s) for s in suffixes)


def ensure_within(root: Path, target: Path) -> Path:
    """把写入路径钉死在缓存目录内，防止 ``../`` 越界覆盖原库。"""
    root_r = Path(root).resolve()
    target_r = Path(target).resolve()
    if target_r != root_r and root_r not in target_r.parents:
        raise SafetyError(f"目标路径越界，已拒绝写入: {target_r}")
    return target_r


def is_safe_filename(name: str) -> bool:
    return bool(name) and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name) and name not in {".", ".."}


def safe_stem(name: str, fallback: str = "pack") -> str:
    """把 BV 号 / 文件夹名压成安全的缓存目录名。"""
    stem = re.sub(r"[^A-Za-z0-9_.\-\u4e00-\u9fff]+", "_", str(name or "").strip())
    stem = stem.strip("._-")[:64]
    return stem or fallback


def sniff_image(raw: bytes) -> str:
    """用 Pillow 真正解码一次，确认是图片并返回规范格式名（JPEG/PNG/GIF/WEBP）。"""
    if not raw:
        raise SafetyError("图片内容为空")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            im.verify()
    except SafetyError:
        raise
    except Exception as exc:
        raise SafetyError(f"不是可解析的图片: {type(exc).__name__}") from exc
    if fmt not in _IMAGE_FORMATS:
        raise SafetyError(f"不支持的图片格式: {fmt or 'unknown'}")
    return fmt


def sniff_image_file(path: Path) -> str:
    try:
        with Image.open(path) as im:
            fmt = (im.format or "").upper()
            im.verify()
    except Exception as exc:
        raise SafetyError(f"不是可解析的图片: {type(exc).__name__}") from exc
    if fmt not in _IMAGE_FORMATS:
        raise SafetyError(f"不支持的图片格式: {fmt or 'unknown'}")
    return fmt


@dataclass
class SkippedFile:
    path: str
    reason: str


@dataclass
class ScanResult:
    accepted: list[Path] = field(default_factory=list)
    skipped: list[SkippedFile] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "accepted": [str(p) for p in self.accepted],
            "skipped": [{"path": s.path, "reason": s.reason} for s in self.skipped],
        }


def scan_image_folder(
    folder: Path,
    *,
    recursive: bool = True,
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
    max_files: int = 2000,
) -> ScanResult:
    """扫描本地文件夹：白名单扩展名 + 体积上限 + 图片头校验，其余记录原因跳过。"""
    root = Path(folder)
    if not root.exists() or not root.is_dir():
        raise SafetyError(f"文件夹不存在或不是目录: {root}")

    iterator: Iterable[Path] = root.rglob("*") if recursive else root.glob("*")
    result = ScanResult()
    seen = 0
    for path in sorted(iterator):
        if not path.is_file():
            continue
        seen += 1
        if seen > max_files:
            result.skipped.append(SkippedFile(str(path), f"超过单次扫描上限 {max_files} 个文件"))
            break
        ext = path.suffix.lower()
        if ext in BLOCKED_EXTS:
            result.skipped.append(SkippedFile(str(path), "危险/非图片格式，已跳过"))
            continue
        if ext not in IMAGE_EXTS:
            result.skipped.append(SkippedFile(str(path), f"扩展名 {ext or '(无)'} 不在 jpg/png/gif/webp 白名单"))
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            result.skipped.append(SkippedFile(str(path), f"读取文件大小失败: {exc}"))
            continue
        if size <= 0:
            result.skipped.append(SkippedFile(str(path), "空文件"))
            continue
        if size > max_image_bytes:
            result.skipped.append(SkippedFile(str(path), f"体积 {size / 1048576:.1f}MB 超过上限 {max_image_bytes / 1048576:.0f}MB"))
            continue
        try:
            sniff_image_file(path)
        except SafetyError as exc:
            result.skipped.append(SkippedFile(str(path), str(exc)))
            continue
        result.accepted.append(path)
    return result


def read_image_limited(path: Path, max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES) -> bytes:
    size = path.stat().st_size
    if size > max_image_bytes:
        raise SafetyError(f"图片体积 {size / 1048576:.1f}MB 超过上限 {max_image_bytes / 1048576:.0f}MB")
    return path.read_bytes()
