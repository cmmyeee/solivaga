from __future__ import annotations

from app.server.deps import RouterContext
from .health_desktop import register_health_desktop_routes
from .chat_streams import register_chat_streams_routes
from .memory_persons import register_memory_persons_routes
from .brain_config import register_brain_config_routes
from .plugins_media import register_plugins_routes, register_media_routes
from .channels_qq import register_channels_qq_routes, register_channels_hub_routes
from .growth_skills_mcp import register_growth_skills_mcp_routes


def register_all_routes(ctx: RouterContext) -> None:
    """注册顺序必须与拆分前逐条一致（Phase 5 路由等价测试会校验）。"""
    register_health_desktop_routes(ctx)
    register_chat_streams_routes(ctx)
    register_memory_persons_routes(ctx)
    register_brain_config_routes(ctx)
    register_plugins_routes(ctx)
    register_channels_qq_routes(ctx)
    register_media_routes(ctx)
    register_channels_hub_routes(ctx)
    register_growth_skills_mcp_routes(ctx)
