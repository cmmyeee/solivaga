from __future__ import annotations

from app.server.deps import RouterContext
from .memory import register_memory_routes
from .persons import register_persons_routes


def register_memory_persons_routes(ctx: RouterContext) -> None:
    register_memory_routes(ctx)
    register_persons_routes(ctx)
