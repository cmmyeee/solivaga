from __future__ import annotations

from typing import Any, Awaitable, Callable

import httpx  # noqa: F401  (compatibility seam: tests patch bili_mod.httpx.AsyncClient)

from app.config import ConfigManager
from app.bilibili.policy import can_use_tool
from app.bilibili.session import (
    BilibiliSession,
    is_bilibili_risk_error as _is_bili_risk_error,
    sign_wbi_params,
)
from app.bilibili.read_service import (
    _normalize_space_nickname,
    build_bilibili_read_service,
    extract_bvid_or_aid,
)
from .registry import ToolRegistry, ToolSpec

__all__ = [
    "register_bilibili_tools",
    "extract_bvid_or_aid",
    "_normalize_space_nickname",
    "sign_wbi_params",
    "_is_bili_risk_error",
    "httpx",
]


def register_bilibili_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    auth_manager: Any = None,
    session: BilibiliSession | None = None,
    router: Any = None,
    on_watch_complete: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> Callable[[], Awaitable[None]]:
    service = build_bilibili_read_service(
        config=config, auth_manager=auth_manager, session=session,
        router=router, on_watch_complete=on_watch_complete,
    )
    handlers = service["handlers"]
    handle_bili_trending = handlers["handle_bili_trending"]
    handle_bili_search = handlers["handle_bili_search"]
    handle_bili_search_users = handlers["handle_bili_search_users"]
    handle_bili_user_space = handlers["handle_bili_user_space"]
    handle_bili_open = handlers["handle_bili_open"]
    handle_bili_comments = handlers["handle_bili_comments"]
    handle_bili_subtitles = handlers["handle_bili_subtitles"]
    handle_bili_watch_async = handlers["handle_bili_watch_async"]
    handle_bili_following = handlers["handle_bili_following"]

    def _enabled() -> bool:
        return config.app.plugins.bilibili.enabled

    def _tool_ctx_filter(tool_name: str):
        return lambda c: can_use_tool(tool_name, c)

    registry.register(ToolSpec("bili_trending", "刷 B 站热门视频。", {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 12}}}, handle_bili_trending, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_trending"), deferred=True, autonomy_core=True, read_only=True))
    registry.register(ToolSpec("bili_following", "刷 B 站关注 UP 最新投稿。", {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 12}}}, handle_bili_following, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_following"), deferred=True, autonomy_core=True, read_only=True))
    registry.register(ToolSpec("bili_search", "搜 B 站视频。", {"type": "object", "properties": {"query": {"type": "string"}, "page": {"type": "integer"}}, "required": ["query"]}, handle_bili_search, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_search"), deferred=True, autonomy_core=True, read_only=True, public_safe=True))
    registry.register(ToolSpec("bili_open", "读 BV/av/b23.tv 视频标题、简介、AI总结和热评。", {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]}, handle_bili_open, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_open"), deferred=True, autonomy_core=True, read_only=True, public_safe=True))
    registry.register(ToolSpec("bili_watch_async", "后台异步看 B 站长视频（抓字幕/大纲/热评不阻塞聊天）。", {"type": "object", "properties": {"target": {"type": "string"}, "question": {"type": "string"}}, "required": ["target"]}, handle_bili_watch_async, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_watch_async"), deferred=True))
    registry.register(ToolSpec("bili_comments", "读 B 站视频热评。", {"type": "object", "properties": {"target": {"type": "string"}, "page": {"type": "integer"}}, "required": ["target"]}, handle_bili_comments, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_comments"), deferred=True, read_only=True))
    registry.register(ToolSpec("bili_subtitles", "读 B 站视频字幕。", {"type": "object", "properties": {"target": {"type": "string"}, "part": {"type": "integer"}}, "required": ["target"]}, handle_bili_subtitles, category="bilibili", is_enabled=_enabled, context_filter=_tool_ctx_filter("bili_subtitles"), deferred=True, read_only=True))
    registry.register(ToolSpec(
        "bili_search_users",
        "按昵称或关键词搜索 B 站 UP 主（返回 mid/粉丝/投稿数，不猜同名）。",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 10}},
            "required": ["query"],
        },
        handle_bili_search_users,
        category="bilibili",
        is_enabled=_enabled,
        context_filter=_tool_ctx_filter("bili_search_users"),
        deferred=True,
        autonomy_core=True,
        read_only=True,
        public_safe=True,
        timeout_sec=20.0,
        short_label="搜B站UP主",
    ))
    registry.register(ToolSpec(
        "bili_user_space",
        "看 B 站 UP 主主页概览、投稿视频、最近动态或合集/系列；支持 mid、空间链接、b23.tv 短链或昵称；videos 可传 keyword/tid，collections 可传 season_id/series_id 钻取。",
        {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "tab": {"type": "string", "enum": ["overview", "videos", "dynamics", "collections"]},
                "page": {"type": "integer", "minimum": 1, "maximum": 20},
                "order": {"type": "string", "enum": ["pubdate", "click"]},
                "offset": {"type": "string", "maxLength": 256},
                "keyword": {"type": "string", "maxLength": 64},
                "tid": {"type": "integer", "minimum": 0},
                "season_id": {"type": "integer", "minimum": 1},
                "series_id": {"type": "integer", "minimum": 1},
            },
            "required": ["target"],
        },
        handle_bili_user_space,
        category="bilibili",
        is_enabled=_enabled,
        context_filter=_tool_ctx_filter("bili_user_space"),
        deferred=True,
        autonomy_core=True,
        read_only=True,
        public_safe=True,
        timeout_sec=20.0,
        short_label="看B站UP主页",
    ))

    return service["stop"]
