from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException

if TYPE_CHECKING:
    from app.server.deps import RouterContext


def register_guard_routes(ctx: RouterContext) -> None:
    app: FastAPI = ctx.app
    runtime = ctx.runtime

    @app.get("/api/guard/status")
    async def guard_status() -> dict[str, Any]:
        return {
            "guard": runtime.config.app.guard.model_dump(),
            "risk_breaker": runtime.breaker.status_dict(),
            "onebot": runtime.qq_adapter.status_dict(),
            "pending_profile_approvals": [
                {k: v for k, v in item.items() if k != "target_uid"} | {"approval_id": aid}
                for aid, item in runtime.pending_profile_approvals.items()
            ],
        }

    @app.post("/api/guard/approvals/{approval_id}/approve")
    async def approve_profile(approval_id: str) -> dict[str, Any]:
        ok = runtime.approve_profile_lookup(approval_id)
        if not ok:
            raise HTTPException(status_code=404, detail="未找到待审批请求")
        return {"ok": True}

    @app.post("/api/guard/approvals/{approval_id}/reject")
    async def reject_profile(approval_id: str) -> dict[str, Any]:
        if not runtime.reject_profile_lookup(approval_id):
            raise HTTPException(status_code=404, detail="未找到待审批请求")
        return {"ok": True}
