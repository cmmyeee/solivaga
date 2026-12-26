from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator
import uvicorn
from fastapi import FastAPI

from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def build_application() -> FastAPI:
    runtime = SoulFlowRuntime()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = create_app(runtime)
    app.router.lifespan_context = lifespan
    return app


app = build_application()


if __name__ == "__main__":
    rt = SoulFlowRuntime()
    srv = rt.config.app.server
    uvicorn.run("app.main:app", host=srv.host, port=srv.port, reload=False, log_level="info")
