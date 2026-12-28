from __future__ import annotations

import asyncio
import json
from typing import Any
from fastapi import WebSocket


class WSHub:
    """Broadcasts live brain state, stream messages, thought traces, and risk alerts to browser tabs."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._client_locks: dict[WebSocket, asyncio.Lock] = {}

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)
        self._client_locks[ws] = asyncio.Lock()

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)
        self._client_locks.pop(ws, None)

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        if not self._clients:
            return
        msg = json.dumps({"type": event_type, "data": payload}, ensure_ascii=False)
        clients = list(self._clients)

        async def _send_one(client: WebSocket) -> WebSocket | None:
            if client not in self._clients:
                return None
            lock = self._client_locks.get(client)
            if lock is None:
                return None
            try:
                async with lock:
                    await asyncio.wait_for(client.send_text(msg), timeout=2.0)
                return None
            except Exception:
                return client

        results = await asyncio.gather(*(_send_one(c) for c in clients), return_exceptions=True)
        for c, res in zip(clients, results):
            if res is not None or isinstance(res, BaseException):
                self._clients.discard(c)
                self._client_locks.pop(c, None)
