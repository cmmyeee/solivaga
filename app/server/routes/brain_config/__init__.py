from __future__ import annotations

from app.server.deps import RouterContext
from .stream_vision_guard import register_stream_vision_guard_routes
from .config_models import register_config_models_routes
from .brain_views import register_brain_views_routes
from .self_views import register_self_views_routes


def register_brain_config_routes(ctx: RouterContext) -> None:
    register_stream_vision_guard_routes(ctx)
    register_config_models_routes(ctx)
    register_brain_views_routes(ctx)
    register_self_views_routes(ctx)
