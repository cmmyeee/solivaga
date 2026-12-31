from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from types import SimpleNamespace

import httpx

from app.adapters.web_chat import WebChatAdapter
from app.brain.heartflow import HeartFlowEngine
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


async def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not reached before timeout")


def _client(rt: SoulFlowRuntime):
    app = create_app(rt)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:9300",
        headers={"X-SF-Token": app.state.console_token},
    )


async def test_web_owner_chat_calls_one_turn_with_focus_and_no_debounce(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    calls: list[tuple[str, dict]] = []

    async def fake_process(stream_id: str, **kwargs):
        calls.append((stream_id, kwargs))
        return {"decision": "silent"}

    monkeypatch.setattr(rt.heartflow, "process_stream_turn", fake_process)
    try:
        async with _client(rt) as client:
            state = (await client.get("/api/brain/state")).json()
            assert state["heartflow"]["enabled"] is True

            first = await client.post(
                "/api/streams/web:main/intervene",
                json={"mode": "owner_chat", "text": "Batch1 单回合验证"},
            )
            assert first.status_code == 200, first.text
            assert len(calls) == 1
            stream_id, kwargs = calls[0]
            assert stream_id == WebChatAdapter.STREAM_ID
            assert kwargs["focus_msg_id"].startswith("web_")
            raw = await rt.db.fetchone(
                "SELECT msg_id FROM raw_messages WHERE stream_id = ? AND content_text = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (WebChatAdapter.STREAM_ID, "Batch1 单回合验证"),
            )
            assert raw is not None and kwargs["focus_msg_id"] == raw["msg_id"]
            assert WebChatAdapter.STREAM_ID not in rt.heartflow._debounce_tasks
            assert WebChatAdapter.STREAM_ID not in rt.heartflow._pending_direct_meta

            await asyncio.sleep(0.12)
            assert len(calls) == 1

            second = await client.post(
                "/api/streams/web:main/intervene",
                json={"mode": "owner_chat", "text": "Batch1 第二回合验证"},
            )
            assert second.status_code == 200, second.text
            await asyncio.sleep(0.12)
            assert len(calls) == 2
            assert WebChatAdapter.STREAM_ID not in rt.heartflow._debounce_tasks

            await rt.heartflow.stop()
            stopped = (await client.get("/api/brain/state")).json()
            assert stopped["heartflow"]["enabled"] is False
    finally:
        await rt.stop()


async def test_web_owner_chat_concurrent_requests_serialize_without_extra_turns(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    events: list[tuple[str, float]] = []
    active = 0
    max_active = 0

    async def fake_prepare(stream_id: str, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        events.append(("start", time.monotonic()))
        try:
            await asyncio.sleep(0.05)
        finally:
            events.append(("end", time.monotonic()))
            active -= 1
        return {"decision": "skipped", "reason": "batch1_contract"}

    monkeypatch.setattr(rt.heartflow, "_prepare_turn_context", fake_prepare)
    monkeypatch.setattr(rt.guard, "can_send", lambda *a, **k: SimpleNamespace(allowed=True, reason=""))
    try:
        async with _client(rt) as client:
            responses = await asyncio.gather(
                client.post(
                    "/api/streams/web:main/intervene",
                    json={"mode": "owner_chat", "text": "Batch1 并发一"},
                ),
                client.post(
                    "/api/streams/web:main/intervene",
                    json={"mode": "owner_chat", "text": "Batch1 并发二"},
                ),
            )
            assert [r.status_code for r in responses] == [200, 200]
            assert [e[0] for e in events] == ["start", "end", "start", "end"]
            assert max_active == 1
            await asyncio.sleep(0.12)
            assert WebChatAdapter.STREAM_ID not in rt.heartflow._debounce_tasks
    finally:
        await rt.stop()


async def test_schedule_turn_false_persists_and_cancels_pending_debounce(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        hf = rt.heartflow
        sid = WebChatAdapter.STREAM_ID
        pending = asyncio.create_task(asyncio.sleep(60))
        hf._debounce_tasks[sid] = pending
        hf._pending_direct_meta[sid] = {"msg_id": "old_web_msg", "trigger": "web_chat"}

        ev = WebChatAdapter.make_incoming_event("Batch1 持久化验证")
        await hf.on_incoming_event(ev, schedule_turn=False)
        await asyncio.sleep(0)

        assert pending.cancelled()
        assert sid not in hf._debounce_tasks
        assert sid not in hf._pending_direct_meta
        row = await rt.db.fetchone(
            "SELECT content_text FROM raw_messages WHERE msg_id = ?", (ev.msg_id,)
        )
        assert row is not None and row["content_text"] == "Batch1 持久化验证"
    finally:
        await rt.stop()


def test_heartflow_callback_notifies_only_on_new_long_term_memories():
    calls: list[int] = []
    logs: list[tuple[str, str]] = []
    dummy = SimpleNamespace(
        on_memories_written=lambda: calls.append(1),
        _log=lambda level, message: logs.append((level, message)),
    )

    HeartFlowEngine._notify_memories_written(dummy, {"memories": 2})
    HeartFlowEngine._notify_memories_written(dummy, {"hot_added": 1})
    HeartFlowEngine._notify_memories_written(dummy, {"memories": 0, "diaries_written": 3})
    HeartFlowEngine._notify_memories_written(dummy, {"memories": "bad"})
    HeartFlowEngine._notify_memories_written(dummy, None)
    assert calls == [1, 1]

    def _boom() -> None:
        raise RuntimeError("callback failed")

    dummy.on_memories_written = _boom
    HeartFlowEngine._notify_memories_written(dummy, {"memories": 1})
    assert logs and logs[-1][0] == "debug"


def test_runtime_wires_embedding_wake_and_memory_callback(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    assert rt.heartflow.on_memories_written == rt.request_embedding_maintenance
    assert rt._embedding_wake is not None


async def test_embedding_loop_wakes_once_and_does_not_busy_loop(tmp_path, monkeypatch):
    import app.runtime as runtime_module

    monkeypatch.setattr(runtime_module, "EMBEDDING_INITIAL_DELAY_SEC", 0.0)
    monkeypatch.setattr(runtime_module, "EMBEDDING_WAIT_TIMEOUT_SEC", 10.0)
    monkeypatch.setattr(runtime_module, "EMBEDDING_WAKE_COOLDOWN_SEC", 0.01)

    class Index:
        def __init__(self) -> None:
            self.calls = 0
            self.ran = asyncio.Event()

        async def backfill_missing(self, batch_size: int, max_items: int) -> int:
            self.calls += 1
            self.ran.set()
            return 0

        async def refresh(self) -> None:
            return None

    class Provider:
        is_ready = True

        def maybe_unload_idle(self) -> bool:
            return False

    rt = SoulFlowRuntime(tmp_path)
    rt.embedding_provider = Provider()
    idx = Index()
    rt.vector_index = idx
    task = asyncio.create_task(rt._embedding_maintenance_loop())
    try:
        await asyncio.wait_for(idx.ran.wait(), timeout=1.0)
        assert idx.calls == 1
        await asyncio.sleep(0.04)
        assert idx.calls == 1, "idle wait must not spin without a wakeup"

        rt.request_embedding_maintenance()
        rt.request_embedding_maintenance()
        await _wait_until(lambda: idx.calls >= 2)
        await asyncio.sleep(0.04)
        assert idx.calls == 2, "burst wakeups should collapse into one maintenance pass"
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_embedding_warmup_disable_prevents_loop_and_request(tmp_path, monkeypatch):
    rt = SoulFlowRuntime(tmp_path)
    if rt.embedding_provider is None:
        rt.embedding_provider = SimpleNamespace(is_ready=True)
    monkeypatch.setenv("SOULFLOW_DISABLE_EMBEDDING_WARMUP", "1")
    await rt.start()
    try:
        assert rt._embedding_task is None
        rt.request_embedding_maintenance()
        assert not rt._embedding_wake.is_set()
    finally:
        await rt.stop()

    rt2 = SoulFlowRuntime(tmp_path / "no_provider")
    rt2.embedding_provider = None
    rt2.request_embedding_maintenance()
    assert not rt2._embedding_wake.is_set()
