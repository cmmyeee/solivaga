from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from PIL import Image, ImageSequence

from .hashing import DEFAULT_HASH_DISTANCE, FrameDeduper, KeptFrame

_SOURCE_IMAGE_EXTS = frozenset({".gif", ".webp"})


class FrameExtractError(RuntimeError):
    """抽帧失败（缺 ffmpeg / 解码失败 / 视频为空）。"""


def find_ffmpeg(configured: str = "") -> str | None:
    """按 配置 > 环境变量 > PATH > imageio-ffmpeg 的顺序找 ffmpeg。"""
    candidates: list[str] = []
    if configured:
        candidates.append(str(configured))
    env_path = os.environ.get("FFMPEG_PATH", "").strip()
    if env_path:
        candidates.append(env_path)
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    try:
        import imageio_ffmpeg  # type: ignore

        candidates.append(str(imageio_ffmpeg.get_ffmpeg_exe()))
    except Exception:
        pass
    for item in candidates:
        candidate = Path(item)
        if candidate.is_file():
            return str(candidate)
    return None


def _run_ffmpeg(args: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise FrameExtractError(f"ffmpeg 超时（>{timeout:.0f}s）") from exc
    except OSError as exc:
        raise FrameExtractError(f"无法启动 ffmpeg: {exc}") from exc


def extract_raw_video_frames(
    video_path: Path,
    raw_dir: Path,
    *,
    interval: float,
    duration: float | None,
    ffmpeg_path: str,
    max_raw_frames: int = 300,
    timeout: float = 300.0,
) -> list[tuple[Path, float]]:
    """用 ffmpeg 的 fps 滤镜按固定间隔解码成 PNG，返回 [(帧文件, 时间戳)]。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.glob("raw_*.png"):
        old.unlink(missing_ok=True)
    fps = max(0.1, min(5.0, 1.0 / max(0.05, interval)))
    pattern = str(raw_dir / "raw_%04d.png")
    args = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
    ]
    if duration and duration > 0:
        args += ["-t", f"{float(duration):.3f}"]
    args += [
        "-vf",
        f"fps={fps:.6f}",
        "-frames:v",
        str(max(1, int(max_raw_frames))),
        pattern,
    ]
    proc = _run_ffmpeg(args, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        raise FrameExtractError("ffmpeg 抽帧失败: " + " | ".join(tail))
    files = sorted(raw_dir.glob("raw_*.png"))
    if not files:
        raise FrameExtractError("ffmpeg 没有解出任何帧（视频可能为空或编码不支持）")
    return [(path, idx / fps) for idx, path in enumerate(files)]


def extract_raw_animated_frames(
    image_path: Path,
    raw_dir: Path,
    *,
    interval: float,
    duration: float | None,
    max_raw_frames: int = 300,
) -> list[tuple[Path, float]]:
    """GIF / 动态 WebP 逐帧解码，按累计时间间隔采样（B 站动态表情包常是 WebP）。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.glob("anim_*.png"):
        old.unlink(missing_ok=True)
    out: list[tuple[Path, float]] = []
    with Image.open(image_path) as im:
        if not getattr(im, "is_animated", False):
            target = raw_dir / "anim_0001.png"
            im.convert("RGBA").save(target, format="PNG")
            return [(target, 0.0)]
        elapsed = 0.0
        next_sample = 0.0
        sampled = 0
        total = 0
        for frame in ImageSequence.Iterator(im):
            total += 1
            if duration and elapsed > float(duration):
                break
            if total > 20000:
                break
            if elapsed + 1e-6 >= next_sample:
                target = raw_dir / f"anim_{sampled + 1:04d}.png"
                frame.convert("RGBA").save(target, format="PNG")
                out.append((target, elapsed))
                next_sample = elapsed + max(0.05, interval)
                sampled += 1
                if sampled >= max_raw_frames:
                    break
            ms = frame.info.get("duration") or im.info.get("duration") or 100
            try:
                elapsed += max(0.02, float(ms) / 1000.0)
            except Exception:
                elapsed += 0.1
    if not out:
        raise FrameExtractError("动图没有解出任何帧")
    return out


def select_frames(
    raw_frames: list[tuple[Path, float]],
    out_dir: Path,
    *,
    min_hash_distance: int = DEFAULT_HASH_DISTANCE,
    min_std: float = 6.0,
    min_edge_ratio: float = 0.004,
    min_laplacian_var: float = 12.0,
    max_frames: int = 40,
) -> tuple[list[KeptFrame], dict[str, Any]]:
    """对原始帧跑 dHash 去重 + 纯色/过渡帧过滤，把保留帧写到 out_dir。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("frame_*.png"):
        old.unlink(missing_ok=True)
    deduper = FrameDeduper(
        min_hash_distance=min_hash_distance,
        min_std=min_std,
        min_edge_ratio=min_edge_ratio,
        min_laplacian_var=min_laplacian_var,
        max_frames=max_frames,
    )
    staged: list[KeptFrame] = []
    for idx, (path, ts) in enumerate(raw_frames, start=1):
        try:
            with Image.open(path) as im:
                im.load()
                staged_path = out_dir / f"frame_{idx:04d}.png"
                im.convert("RGBA").save(staged_path, format="PNG")
                reason = deduper.consider(im, index=idx, timestamp=ts, path=staged_path)
        except Exception:
            staged_path = out_dir / f"frame_{idx:04d}.png"
            staged_path.unlink(missing_ok=True)
            continue
        if reason is None:
            staged.append(deduper.kept[-1])
        else:
            staged_path.unlink(missing_ok=True)

    report = deduper.report()
    report["raw_frames"] = len(raw_frames)
    if not staged:
        # 全是纯色/过渡：宁可留信息量最高的一帧，也不返回空结果
        best: KeptFrame | None = None
        for idx, (path, ts) in enumerate(raw_frames, start=1):
            with Image.open(path) as im:
                im.load()
                from .hashing import dhash, frame_stats

                stats = frame_stats(im)
                score = stats.edge_ratio * 100.0 + stats.std * 0.5 + stats.laplacian_var * 0.01
                if best is None or score > best.score:
                    best = KeptFrame(
                        index=idx,
                        timestamp=ts,
                        path=path,
                        dhash=dhash(im),
                        stats=stats,
                        score=score,
                    )
        if best is None:
            raise FrameExtractError("没有任何可用帧")
        target = out_dir / "frame_0001.png"
        shutil.copy2(best.path, target)
        staged = [KeptFrame(best.index, best.timestamp, target, best.dhash, best.stats, best.score)]
        report["fallback_kept_best"] = True
    return staged, report


def finalize_frames(kept: list[KeptFrame], out_dir: Path) -> list[KeptFrame]:
    """把保留帧重命名为 frame_序号_t时间.png，返回更新后的清单。"""
    finalized: list[KeptFrame] = []
    for order, item in enumerate(sorted(kept, key=lambda f: f.timestamp), start=1):
        target = out_dir / f"frame_{order:03d}_t{item.timestamp:05.2f}s.png"
        if item.path != target:
            if item.path.exists():
                os.replace(item.path, target)
        finalized.append(
            KeptFrame(
                index=order,
                timestamp=item.timestamp,
                path=target,
                dhash=item.dhash,
                stats=item.stats,
                score=item.score,
            )
        )
    for stale in out_dir.glob("frame_[0-9][0-9][0-9][0-9].png"):
        stale.unlink(missing_ok=True)
    return finalized


def extract_frames(
    source: Path,
    out_dir: Path,
    *,
    interval: float = 0.4,
    duration: float | None = None,
    max_frames: int = 40,
    ffmpeg_path: str = "",
    min_hash_distance: int = DEFAULT_HASH_DISTANCE,
    timeout: float = 300.0,
) -> tuple[list[KeptFrame], dict[str, Any]]:
    """统一入口：视频走 ffmpeg，GIF/WebP 走动图解码，再统一去重。"""
    source = Path(source)
    if not source.is_file() or source.stat().st_size <= 0:
        raise FrameExtractError(f"源文件不存在或为空: {source}")
    out_dir = Path(out_dir)
    raw_dir = out_dir / "_raw"
    try:
        if source.suffix.lower() in _SOURCE_IMAGE_EXTS:
            raw = extract_raw_animated_frames(
                source, raw_dir, interval=interval, duration=duration, max_raw_frames=max(60, max_frames * 6)
            )
        else:
            ffmpeg = find_ffmpeg(ffmpeg_path)
            if not ffmpeg:
                raise FrameExtractError(
                    "未找到 ffmpeg，无法解码视频。请安装 ffmpeg 并加入 PATH，"
                    "或在 config 里填 plugins.memes.ingest.ffmpeg_path，"
                    "或 pip install imageio-ffmpeg。"
                )
            raw = extract_raw_video_frames(
                source,
                raw_dir,
                interval=interval,
                duration=duration,
                ffmpeg_path=ffmpeg,
                max_raw_frames=max(60, max_frames * 6),
                timeout=timeout,
            )
        kept, report = select_frames(
            raw,
            out_dir,
            min_hash_distance=min_hash_distance,
            max_frames=max_frames,
        )
        finalized = finalize_frames(kept, out_dir)
        report["kept"] = len(finalized)
        return finalized, report
    finally:
        shutil.rmtree(raw_dir, ignore_errors=True)
