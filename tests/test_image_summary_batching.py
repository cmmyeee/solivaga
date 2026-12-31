from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.adapters.qq_onebot.image_summary import ImageSummaryBatcher
from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker
from app.llm.gateway import LLMResponse
from app.runtime import SoulFlowRuntime
from app.sensory.image_cache import ImageCache


def _png(color: tuple[int, int, int] = (30, 120, 210), size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


async def _wait_for(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for batcher")
        await asyncio.sleep(0.01)


async def test_image_summary_batcher_batches_by_size_and_flushes_remaining_on_age():
    batches: list[list[str]] = []
    singles: list[str] = []
    summaries: dict[str, str] = {}

    async def _batch(jobs):
        batches.append([job["image_id"] for job in jobs])
        return {job["image_id"]: f"sum:{job['image_id']}" for job in jobs}

    async def _one(job):
        singles.append(job["image_id"])
        return f"sum:{job['image_id']}"

    batcher = ImageSummaryBatcher(
        summarize_one=_one,
        summarize_batch=_batch,
        on_summary=lambda job, text: summaries.__setitem__(job["image_id"], text),
        summary_lookup=lambda iid: summaries.get(iid, ""),
        max_batch_size=2,
        max_wait_sec=0.05,
    )
    try:
        assert batcher.enqueue("a", b"aa", "image/png", stream_id="s1") is True
        assert batcher.enqueue("b", b"bb", "image/png", stream_id="s1") is True
        assert batcher.enqueue("c", b"cc", "image/png", stream_id="s1") is True
        await _wait_for(lambda: len(summaries) == 3)
        assert batches == [["a", "b"], ["c"]]
        assert singles == []
        stats = batcher.stats()
        assert stats["batch_requests"] == 2 and stats["batch_images"] == 3
        assert stats["single_requests"] == 0 and stats["summaries_written"] == 3
    finally:
        await batcher.close()


async def test_image_summary_batcher_falls_back_per_image_and_caches_failures():
    singles: list[str] = []
    summaries: dict[str, str] = {}
    mode = {"batch": "partial"}

    async def _batch(jobs):
        if mode["batch"] == "raise":
            raise RuntimeError("batch failed")
        return {"a": "sum:a"}

    async def _one(job):
        singles.append(job["image_id"])
        if job["image_id"] == "bad":
            raise RuntimeError("single failed")
        return f"sum:{job['image_id']}"

    batcher = ImageSummaryBatcher(
        summarize_one=_one,
        summarize_batch=_batch,
        on_summary=lambda job, text: summaries.__setitem__(job["image_id"], text),
        summary_lookup=lambda iid: summaries.get(iid, ""),
        max_batch_size=2,
        max_wait_sec=0.05,
        failure_cooldown_sec=60.0,
    )
    try:
        batcher.enqueue("a", b"aa", stream_id="s1")
        batcher.enqueue("b", b"bb", stream_id="s1")
        await _wait_for(lambda: summaries.get("b") == "sum:b")
        assert summaries["a"] == "sum:a" and summaries["b"] == "sum:b"
        assert singles == ["b"]
        assert batcher.stats()["fallback_requests"] == 1

        mode["batch"] = "raise"
        batcher.enqueue("bad", b"bad", stream_id="s1")
        await _wait_for(lambda: "bad" in singles)
        await _wait_for(lambda: batcher.stats()["failed"] >= 1)
        before = batcher.stats()
        assert batcher.enqueue("bad", b"bad", stream_id="s1") is False
        after = batcher.stats()
        assert after["skipped_cooldown"] == before["skipped_cooldown"] + 1
    finally:
        await batcher.close()


def test_image_cache_metrics_and_summary_request_hook(tmp_path: Path):
    cache = ImageCache(tmp_path / "images")
    rec = cache.save(_png(), "image/png", stream_id="qq:group:1", summary="蓝色方块")
    assert rec is not None
    iid = rec.image_id
    assert cache.summary_for(iid) == "蓝色方块"
    assert cache.summary_for("img_missing") == ""
    assert cache.prepare_for_model(iid, max_edge=64) is not None
    assert cache.prepare_for_model(iid, max_edge=64) is not None
    status = cache.status()
    assert status["summary_hit_rate"] == 50.0
    assert status["prepared_hit_rate"] == 50.0
    assert status["metrics"]["summary_hits"] == 1 and status["metrics"]["prepared_hits"] == 1
    calls: list[tuple[str, str]] = []
    cache.set_summary_requester(lambda image_id, stream_id: calls.append((image_id, stream_id)) or True)
    assert cache.request_summary(iid, "qq:group:1") is True
    assert calls == [(iid, "qq:group:1")]
    assert cache.status()["metrics"]["summary_requests"] == 1


async def test_qq_adapter_does_not_eagerly_summarize_ordinary_image(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    cache = ImageCache(tmp_path / "images")
    calls: list[dict[str, Any]] = []

    async def _describe(raw, mime, summary=""):
        calls.append({"raw": raw, "mime": mime, "summary": summary})
        return "不应在入站时触发的摘要"

    async def _on_event(_event):
        return None

    adapter = QQOneBotAdapter(
        cfg, ContentFirewall(cfg), RiskBreaker(), on_event=_on_event,
        vision_describe=_describe, image_cache=cache,
    )

    async def _fetch(_img):
        return _png(), "image/png", ""

    monkeypatch.setattr(adapter, "_fetch_image_bytes", _fetch)
    result = await adapter._inspect_image_and_maybe_steal(
        {"media_kind": "image"}, is_group=True, is_at_bot=False,
        stream_id="qq:group:1", chat_type="group", msg_id="m_plain",
    )
    assert result.startswith("[图片#img_")
    assert calls == []
    assert "image_summary" in adapter.status_dict()
    await adapter.stop()


async def test_runtime_batch_vision_uses_stable_system_prefix_and_json_mapping(tmp_path: Path):
    class _Router:
        def __init__(self) -> None:
            self.calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

        def is_ready(self, role: str) -> bool:
            return role == "vision"

        async def complete(self, role, messages, **kwargs):
            self.calls.append((role, messages, kwargs))
            count = sum(1 for part in messages[1]["content"] if part.get("type") == "image_url")
            return LLMResponse(content=json.dumps({str(i): f"图{i}总结" for i in range(1, count + 1)}))

    rt = SoulFlowRuntime.__new__(SoulFlowRuntime)
    rt.config = ConfigManager(tmp_path)
    rt.router = _Router()
    jobs = [
        {"image_id": "img_a", "raw": _png((200, 20, 20)), "mime": "image/png", "qq_summary": ""},
        {"image_id": "img_b", "raw": _png((20, 200, 20)), "mime": "image/png", "qq_summary": ""},
    ]
    first = await rt._describe_chat_images_batch(jobs)
    second = await rt._describe_chat_images_batch(jobs)
    assert first == {"img_a": "图1总结", "img_b": "图2总结"} == second
    assert len(rt.router.calls) == 2
    role, messages, _kwargs = rt.router.calls[0]
    assert role == "vision"
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].startswith("你是聊天图片的首轮速记员")
    assert messages[0] == rt.router.calls[1][1][0]
    assert sum(1 for part in messages[1]["content"] if part.get("type") == "image_url") == 2
    assert SoulFlowRuntime._parse_vision_batch_json("```json\n{\"1\":\"甲\",\"2\":\"乙\"}\n```", 2) == {
        "1": "甲", "2": "乙",
    }
    assert SoulFlowRuntime._parse_vision_batch_json("not json", 2) == {}


async def test_qq_adapter_eagerly_summarizes_tall_screenshot(tmp_path: Path, monkeypatch):
    cfg = ConfigManager(tmp_path)
    cache = ImageCache(tmp_path / "images")
    calls: list[dict[str, Any]] = []

    async def _describe(raw, mime, summary=""):
        calls.append({"raw": raw, "mime": mime, "summary": summary})
        return "长截图本地 OCR 速记"

    async def _on_event(_event):
        return None

    adapter = QQOneBotAdapter(
        cfg, ContentFirewall(cfg), RiskBreaker(), on_event=_on_event,
        vision_describe=_describe, image_cache=cache,
    )
    tall = _png((30, 120, 210), (32, 1600))

    async def _fetch(_img):
        return tall, "image/png", ""

    monkeypatch.setattr(adapter, "_fetch_image_bytes", _fetch)
    result = await adapter._inspect_image_and_maybe_steal(
        {"media_kind": "image"}, is_group=True, is_at_bot=False,
        stream_id="qq:group:1", chat_type="group", msg_id="m_tall",
    )
    assert result.startswith("[图片#img_")
    await _wait_for(lambda: len(calls) == 1)
    assert calls[0]["raw"] == tall
    assert any("长截图" in str(rec.summary) or "local" in str(rec.summary) for rec in cache._items.values())
    await adapter.stop()


async def test_image_summary_batcher_prunes_expired_failure_keys():
    batcher = ImageSummaryBatcher(
        summarize_one=None, summarize_batch=None, on_summary=None,
        summary_lookup=lambda _iid: "", max_wait_sec=1.0,
    )
    try:
        batcher._failed_until["img_old"] = 0.0
        batcher.stats()
        assert "img_old" not in batcher._failed_until
    finally:
        await batcher.close()
