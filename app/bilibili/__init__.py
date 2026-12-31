"""Unified Bilibili domain helpers (the compatibility auth manager lives in app.plugins)."""
from __future__ import annotations

from .policy import (
    CAPABILITY_SURFACES,
    TOOL_CAPABILITIES,
    can_use_capability,
    can_use_tool,
    channel_write_allowed,
    channel_write_capability,
    explore_read_allowed,
    resolve_surface,
    tool_capability,
)
from .session import (
    SPACE_WBI_FINGERPRINT,
    BilibiliSession,
    get_mixin_key,
    is_bilibili_risk_error,
    origin_from_referer,
    sign_wbi_params,
)

__all__ = [
    "BilibiliSession",
    "CAPABILITY_SURFACES",
    "SPACE_WBI_FINGERPRINT",
    "TOOL_CAPABILITIES",
    "can_use_capability",
    "can_use_tool",
    "channel_write_allowed",
    "channel_write_capability",
    "explore_read_allowed",
    "get_mixin_key",
    "is_bilibili_risk_error",
    "origin_from_referer",
    "resolve_surface",
    "sign_wbi_params",
    "tool_capability",
]
