from __future__ import annotations

from typing import Any

from app.server.deps import RouterContext


def register_self_views_routes(ctx: RouterContext) -> None:
    app = ctx.app
    runtime = ctx.runtime

    @app.get("/api/usage")
    async def get_usage(hours: int = 24) -> dict[str, Any]:
        return {"items": await runtime.usage.summary(hours=hours)}

    @app.get("/api/logs")
    async def get_logs(limit: int = 200) -> dict[str, Any]:
        # 日志不再砍到一行十几个字：前端要能看清完整报错与时序
        items = list(runtime.logs)[-max(1, min(500, limit)) :]
        items.reverse()
        return {"items": items}

    @app.post("/api/logs/clear")
    async def clear_logs() -> dict[str, Any]:
        runtime.logs.clear()
        return {"ok": True}
