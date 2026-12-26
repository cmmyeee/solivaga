from __future__ import annotations

import ctypes
import sys
from typing import Callable
import numpy as np
from PIL import Image


GRID_W = 32
GRID_H = 18

_dpi_initialized = False


def ensure_dpi_aware() -> None:
    global _dpi_initialized
    if _dpi_initialized or sys.platform != "win32":
        return
    try:
        # PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
    _dpi_initialized = True


def get_foreground_window_title() -> str:
    if sys.platform != "win32":
        return ""
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
        return str(buf.value or "")
    except Exception:
        return ""


def capture_screen_mss() -> tuple[Image.Image, int, int]:
    """Captures primary monitor via mss and downscales <= 720p for fast block differencing."""
    ensure_dpi_aware()
    import mss

    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        w, h = img.size
        if h > 720:
            scale = 720.0 / float(h)
            img = img.resize((max(32, int(w * scale)), 720), Image.Resampling.NEAREST)
        return img, w, h


def image_to_grid(image: Image.Image) -> np.ndarray:
    """Downscale RGB image to 18x32 luminance grid (0..255 float32)."""
    gray = image.convert("L").resize((GRID_W, GRID_H), Image.Resampling.BILINEAR)
    return np.asarray(gray, dtype=np.float32)


def compute_edge_density(grid: np.ndarray) -> float:
    """Share (%) of blocks having strong contrast (>14) with right or bottom neighbour."""
    dx = np.abs(grid[:, 1:] - grid[:, :-1]) > 14.0
    dy = np.abs(grid[1:, :] - grid[:-1, :]) > 14.0
    active = np.zeros_like(grid, dtype=bool)
    active[:, :-1] |= dx
    active[:-1, :] |= dy
    return round(float(active.mean() * 100.0), 1)


def describe_motion_region(diff_grid: np.ndarray, threshold: float = 10.0) -> str:
    mask = diff_grid >= threshold
    if not np.any(mask):
        return "none"
    ys, xs = np.where(mask)
    cy = float(ys.mean()) / GRID_H
    cx = float(xs.mean()) / GRID_W
    v_pos = "top" if cy < 0.35 else ("bottom" if cy > 0.65 else "mid")
    h_pos = "left" if cx < 0.35 else ("right" if cx > 0.65 else "center")
    if v_pos == "mid" and h_pos == "center":
        return "center"
    return f"{v_pos}-{h_pos}"


def grid_to_compact_svg(grid: np.ndarray, diff_grid: np.ndarray | None = None, max_chars: int = 2400) -> str:
    """Generates a tiny <=2400-char SVG representation highlighting bright/changed blocks."""
    cw, ch = 20, 20
    header = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {GRID_W * cw} {GRID_H * ch}">'
    parts = [header]
    # Emit coarse changed or high-contrast blocks until budget is near limit
    budget = max_chars - 16
    used = len(header)
    for y in range(GRID_H):
        for x in range(GRID_W):
            delta = float(diff_grid[y, x]) if diff_grid is not None else 0.0
            lum = int(grid[y, x])
            if diff_grid is not None and delta < 10.0 and (x + y) % 4 != 0:
                continue
            color = "#f97316" if delta >= 18.0 else f"rgb({lum},{lum},{lum})"
            rect = f'<rect x="{x*cw}" y="{y*ch}" width="{cw}" height="{ch}" fill="{color}"/>'
            if used + len(rect) > budget:
                break
            parts.append(rect)
            used += len(rect)
        if used >= budget:
            break
    parts.append("</svg>")
    return "".join(parts)


CaptureFn = Callable[[], tuple[Image.Image, int, int]]
TitleFn = Callable[[], str]
