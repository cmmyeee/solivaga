"""Central Bilibili capability policy shared by tools and channel adapters."""
from __future__ import annotations

from typing import Any

# capability -> surfaces where that capability is allowed
CAPABILITY_SURFACES: dict[str, frozenset[str]] = {
    # Public read-only queries usable from any user-facing surface.
    "public_read": frozenset({"group", "autonomy", "web", "private", "public_square"}),
    # Follow feed / comments / subtitles: only the agent's own/private surfaces.
    "explore_read": frozenset({"autonomy", "web", "private"}),
    # Local background watch task; never exposed on public_square.
    "watch_async": frozenset({"group", "autonomy", "web", "private"}),
    # Bilibili outbound write operations belong to channel streams, never tools.
    "channel_comment_write": frozenset({"bilibili_comment"}),
    "channel_dm_write": frozenset({"bilibili_private"}),
}

TOOL_CAPABILITIES: dict[str, str] = {
    "bili_search": "public_read",
    "bili_open": "public_read",
    "bili_search_users": "public_read",
    "bili_user_space": "public_read",
    "bili_trending": "explore_read",
    "bili_following": "explore_read",
    "bili_comments": "explore_read",
    "bili_subtitles": "explore_read",
    "bili_watch_async": "watch_async",
}

_CHANNEL_WRITE_CAPABILITIES: dict[str, str] = {
    "bilibili:comment:": "channel_comment_write",
    "bilibili:private:": "channel_dm_write",
}


def resolve_surface(ctx: Any) -> str:
    stream_id = str(getattr(ctx, "stream_id", "") or "")
    if stream_id == "autonomy:self":
        return "autonomy"
    chat_type = str(getattr(ctx, "chat_type", "") or "").strip().lower()
    platform = str(getattr(ctx, "platform", "") or "").strip().lower()
    trust_tier = str(getattr(ctx, "trust_tier", "") or "").strip().lower()
    if chat_type == "public_thread" or trust_tier == "public_square":
        return "public_square"
    if platform == "web" or chat_type == "web":
        return "web"
    if chat_type == "private":
        return "private"
    return "group"


def can_use_capability(capability: str, ctx: Any) -> bool:
    allowed = CAPABILITY_SURFACES.get(str(capability or "").strip())
    return bool(allowed) and resolve_surface(ctx) in allowed


def tool_capability(tool_name: str) -> str:
    return TOOL_CAPABILITIES.get(str(tool_name or "").strip(), "")


def can_use_tool(tool_name: str, ctx: Any) -> bool:
    capability = tool_capability(tool_name)
    return bool(capability) and can_use_capability(capability, ctx)


def explore_read_allowed(ctx: Any) -> bool:
    return can_use_capability("explore_read", ctx)


def channel_write_capability(stream_id: str) -> str:
    sid = str(stream_id or "")
    for prefix, capability in _CHANNEL_WRITE_CAPABILITIES.items():
        if sid.startswith(prefix):
            return capability
    return ""


def channel_write_allowed(stream_id: str) -> bool:
    capability = channel_write_capability(stream_id)
    return bool(capability) and capability in CAPABILITY_SURFACES
