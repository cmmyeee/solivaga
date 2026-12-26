from __future__ import annotations

import time
from typing import Any
from app.db.sqlite import Database


class UsageTracker:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def record(
        self,
        role: str,
        provider_id: str,
        model_name: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        latency_ms: int,
        ok: bool = True,
        cached_tokens: int = 0,
    ) -> None:
        now = int(time.time() * 1000)
        await self.db.execute(
            """
            INSERT INTO llm_usage (
                role, provider_id, model_name, prompt_tokens,
                completion_tokens, total_tokens, cached_tokens, latency_ms, ok, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                role,
                provider_id,
                model_name,
                int(prompt_tokens or 0),
                int(completion_tokens or 0),
                int(total_tokens or 0),
                int(cached_tokens or 0),
                int(latency_ms or 0),
                1 if ok else 0,
                now,
            ),
        )

    async def summary(self, hours: int = 24) -> list[dict[str, Any]]:
        since = int(time.time() * 1000) - hours * 3600 * 1000
        return await self.db.fetchall(
            """
            SELECT
                role,
                provider_id,
                model_name,
                COUNT(*) AS calls,
                SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS ok_calls,
                SUM(prompt_tokens) AS prompt_tokens,
                SUM(completion_tokens) AS completion_tokens,
                SUM(total_tokens) AS total_tokens,
                SUM(cached_tokens) AS cached_tokens,
                CAST(AVG(latency_ms) AS INTEGER) AS avg_latency_ms
            FROM llm_usage
            WHERE created_at >= ?
            GROUP BY role, provider_id, model_name
            ORDER BY total_tokens DESC
            """,
            (since,),
        )
