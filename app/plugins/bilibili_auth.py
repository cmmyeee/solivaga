"""Compatibility facade for the Bilibili auth manager moved to app.bilibili.auth."""
from __future__ import annotations

from app.bilibili.auth import (
    BilibiliAuthManager,
    _build_qr,
    _parse_cookie_string,
    _render_qr_png_data_url,
    _render_qr_svg,
)

__all__ = [
    "BilibiliAuthManager",
    "_build_qr",
    "_parse_cookie_string",
    "_render_qr_png_data_url",
    "_render_qr_svg",
]
