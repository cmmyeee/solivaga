from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

# 视觉阈值（偏保守：宁可留下一两帧过渡，也不要把真正的表情帧全部滤掉）
DEFAULT_MIN_STD = 6.0          # 灰度标准差，低于此值近似纯色
DEFAULT_MIN_EDGE_RATIO = 0.004  # 强梯度像素占比，低于此值近似过渡/虚焦
DEFAULT_MIN_LAPLACIAN_VAR = 12.0
DEFAULT_HASH_DISTANCE = 8       # 64 位 dHash 的汉明距离阈值


def dhash(image: Image.Image, size: int = 8) -> int:
    """经典差值哈希：9x8 灰度图逐行比较相邻像素，得到 64 位整数。"""
    gray = image.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
    px = np.asarray(gray, dtype=np.int16)
    diff = px[:, 1:] > px[:, :-1]
    bits = 0
    for bit in diff.flatten():
        bits = (bits << 1) | int(bit)
    return bits


def dhash_hex(value: int) -> str:
    return f"{value:016x}"


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


@dataclass(frozen=True)
class FrameStats:
    std: float
    edge_ratio: float
    laplacian_var: float
    mean_luma: float
    unique_colors: int

    def as_dict(self) -> dict:
        return {
            "std": round(self.std, 2),
            "edge_ratio": round(self.edge_ratio, 4),
            "laplacian_var": round(self.laplacian_var, 1),
            "mean_luma": round(self.mean_luma, 1),
            "unique_colors": self.unique_colors,
        }


def frame_stats(image: Image.Image) -> FrameStats:
    """小尺寸灰度统计：判定纯色、虚焦过渡、过曝/过暗帧。"""
    gray_img = image.convert("L")
    arr = np.asarray(gray_img.resize((160, 160), Image.Resampling.BILINEAR), dtype=np.float32)
    std = float(arr.std())
    mean_luma = float(arr.mean())
    gy, gx = np.gradient(arr)
    mag = np.hypot(gx, gy)
    edge_ratio = float((mag > 18.0).mean())
    inner = arr[1:-1, 1:-1]
    lap = np.abs(
        4.0 * inner
        - arr[:-2, 1:-1]
        - arr[2:, 1:-1]
        - arr[1:-1, :-2]
        - arr[1:-1, 2:]
    )
    small_rgb = np.asarray(image.convert("RGB").resize((32, 32), Image.Resampling.NEAREST))
    unique_colors = int(len(np.unique(small_rgb.reshape(-1, 3), axis=0)))
    return FrameStats(
        std=std,
        edge_ratio=edge_ratio,
        laplacian_var=float(lap.var()),
        mean_luma=mean_luma,
        unique_colors=unique_colors,
    )


def flat_reason(
    stats: FrameStats,
    *,
    min_std: float = DEFAULT_MIN_STD,
    min_edge_ratio: float = DEFAULT_MIN_EDGE_RATIO,
    min_laplacian_var: float = DEFAULT_MIN_LAPLACIAN_VAR,
) -> str | None:
    """返回跳过原因；None 表示画面信息量足够，值得保留。"""
    if stats.unique_colors <= 3 and stats.std < min_std:
        return "pure_color"
    if stats.std < min_std:
        return "flat_frame"
    if stats.edge_ratio < min_edge_ratio:
        return "transition_blur"
    if stats.laplacian_var < min_laplacian_var:
        return "out_of_focus"
    if stats.mean_luma < 6.0 or stats.mean_luma > 250.0:
        return "black_or_white"
    return None


@dataclass
class KeptFrame:
    index: int
    timestamp: float
    path: Path
    dhash: int
    stats: FrameStats
    score: float = 0.0


@dataclass
class RejectedFrame:
    index: int
    timestamp: float
    reason: str


class FrameDeduper:
    """顺序喂帧，按 dHash 距离 + 信息量阈值决定留还是丢。"""

    def __init__(
        self,
        *,
        min_hash_distance: int = DEFAULT_HASH_DISTANCE,
        min_std: float = DEFAULT_MIN_STD,
        min_edge_ratio: float = DEFAULT_MIN_EDGE_RATIO,
        min_laplacian_var: float = DEFAULT_MIN_LAPLACIAN_VAR,
        max_frames: int = 40,
    ) -> None:
        self.min_hash_distance = max(1, int(min_hash_distance))
        self.min_std = float(min_std)
        self.min_edge_ratio = float(min_edge_ratio)
        self.min_laplacian_var = float(min_laplacian_var)
        self.max_frames = max(1, int(max_frames))
        self.kept: list[KeptFrame] = []
        self.rejected: list[RejectedFrame] = []

    def consider(self, image: Image.Image, *, index: int, timestamp: float, path: Path) -> str | None:
        """返回 None 表示保留，否则是拒绝原因。"""
        if len(self.kept) >= self.max_frames:
            reason = "max_frames_reached"
            self.rejected.append(RejectedFrame(index, timestamp, reason))
            return reason

        stats = frame_stats(image)
        reason = flat_reason(
            stats,
            min_std=self.min_std,
            min_edge_ratio=self.min_edge_ratio,
            min_laplacian_var=self.min_laplacian_var,
        )
        if reason:
            self.rejected.append(RejectedFrame(index, timestamp, reason))
            return reason

        digest = dhash(image)
        for prev in self.kept:
            if hamming(digest, prev.dhash) < self.min_hash_distance:
                reason = "duplicate"
                self.rejected.append(RejectedFrame(index, timestamp, reason))
                return reason

        score = stats.edge_ratio * 100.0 + stats.std * 0.5 + stats.laplacian_var * 0.01
        self.kept.append(
            KeptFrame(
                index=index,
                timestamp=timestamp,
                path=path,
                dhash=digest,
                stats=stats,
                score=score,
            )
        )
        return None

    def report(self) -> dict:
        reasons: dict[str, int] = {}
        for item in self.rejected:
            reasons[item.reason] = reasons.get(item.reason, 0) + 1
        return {
            "kept": len(self.kept),
            "rejected": len(self.rejected),
            "rejected_reasons": reasons,
        }
