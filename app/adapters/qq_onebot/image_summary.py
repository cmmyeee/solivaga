"""Bounded background batcher for inbound image first-pass summaries.

Only the background first-pass path uses this queue. The planner's direct image
attachment and the synchronous `vision_read` path stay untouched.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import inspect
import time
from typing import Any, Awaitable, Callable


class ImageSummaryBatcher:
    """Queue image summaries per stream and flush small batches on size or age."""

    def __init__(
        self,
        *,
        summarize_one: Callable[[dict[str, Any]], Awaitable[str]] | None,
        summarize_batch: Callable[[list[dict[str, Any]]], Awaitable[dict[str, str]]] | None,
        on_summary: Callable[[dict[str, Any], str], Any] | None,
        summary_lookup: Callable[[str], str] | None,
        max_batch_size: int = 4,
        max_wait_sec: float = 1.5,
        max_batch_bytes: int = 12 * 1024 * 1024,
        max_pending: int = 64,
        failure_cooldown_sec: float = 300.0,
    ) -> None:
        self._summarize_one = summarize_one
        self._summarize_batch = summarize_batch
        self._on_summary = on_summary
        self._summary_lookup = summary_lookup or (lambda _iid: "")
        self.max_batch_size = max(1, int(max_batch_size))
        self.max_wait_sec = max(0.01, float(max_wait_sec))
        self.max_batch_bytes = max(1024, int(max_batch_bytes))
        self.max_pending = max(1, int(max_pending))
        self.failure_cooldown_sec = max(1.0, float(failure_cooldown_sec))
        self._queues: dict[str, OrderedDict[str, dict[str, Any]]] = {}
        self._pending: set[str] = set()
        self._failed_until: dict[str, float] = {}
        self._wakeup = asyncio.Event()
        self._worker_task: asyncio.Task[Any] | None = None
        self._stats: dict[str, int] = {
            "enqueued": 0,
            "batch_requests": 0,
            "batch_images": 0,
            "single_requests": 0,
            "fallback_requests": 0,
            "summaries_written": 0,
            "failed": 0,
            "skipped_cached": 0,
            "skipped_pending": 0,
            "skipped_cooldown": 0,
            "dropped_full": 0,
            "worker_errors": 0,
        }

    def stats(self) -> dict[str, int]:
        self._prune_failed_until(time.monotonic())
        return {**self._stats, "pending": len(self._pending), "queued_streams": len(self._queues)}

    def _prune_failed_until(self, now: float) -> None:
        for iid in [key for key, until in self._failed_until.items() if until <= now]:
            self._failed_until.pop(iid, None)

    def enqueue(
        self,
        image_id: str,
        raw_bytes: bytes,
        mime: str = "image/jpeg",
        *,
        stream_id: str = "",
        qq_summary: str = "",
    ) -> bool:
        iid = str(image_id or "").strip()
        if not iid or not raw_bytes:
            return False
        now = time.monotonic()
        self._prune_failed_until(now)
        if iid in self._pending:
            self._stats["skipped_pending"] += 1
            return False
        if self._lookup(iid):
            self._stats["skipped_cached"] += 1
            return False
        if now < self._failed_until.get(iid, 0.0):
            self._stats["skipped_cooldown"] += 1
            return False
        if len(self._pending) >= self.max_pending:
            self._stats["dropped_full"] += 1
            return False
        stream = str(stream_id or "").strip()
        job: dict[str, Any] = {
            "image_id": iid,
            "raw": raw_bytes,
            "mime": str(mime or "image/jpeg"),
            "stream_id": stream,
            "qq_summary": str(qq_summary or "").strip()[:120],
            "size": len(raw_bytes),
            "enqueued_at": now,
        }
        self._queues.setdefault(stream, OrderedDict())[iid] = job
        self._pending.add(iid)
        self._stats["enqueued"] += 1
        if self._worker_task is None or self._worker_task.done():
            try:
                self._worker_task = asyncio.create_task(self._worker(), name="qq-image-summary-batch")
            except RuntimeError:
                self._queues[stream].pop(iid, None)
                if not self._queues[stream]:
                    self._queues.pop(stream, None)
                self._pending.discard(iid)
                self._stats["enqueued"] -= 1
                self._stats["worker_errors"] += 1
                return False
        self._wakeup.set()
        return True

    def _lookup(self, image_id: str) -> str:
        try:
            return str(self._summary_lookup(image_id) or "").strip()
        except Exception:
            return ""

    def _next_wait(self) -> float | None:
        now = time.monotonic()
        delays: list[float] = []
        for queue in self._queues.values():
            if not queue:
                continue
            oldest = next(iter(queue.values()))
            delays.append(max(0.0, self.max_wait_sec - (now - float(oldest.get("enqueued_at") or now))))
        return min(delays) if delays else None

    def _pop_ready_batch(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        for stream_id, queue in list(self._queues.items()):
            if not queue:
                self._queues.pop(stream_id, None)
                continue
            oldest = next(iter(queue.values()))
            total_bytes = sum(int(job.get("size") or 0) for job in queue.values())
            if not (
                len(queue) >= self.max_batch_size
                or total_bytes >= self.max_batch_bytes
                or now - float(oldest.get("enqueued_at") or now) >= self.max_wait_sec
            ):
                continue
            batch: list[dict[str, Any]] = []
            batch_bytes = 0
            while queue and len(batch) < self.max_batch_size:
                iid, job = queue.popitem(last=False)
                self._pending.discard(iid)
                if self._lookup(iid):
                    self._stats["skipped_cached"] += 1
                    continue
                batch.append(job)
                batch_bytes += int(job.get("size") or 0)
                if batch_bytes >= self.max_batch_bytes:
                    break
            if not queue:
                self._queues.pop(stream_id, None)
            if batch:
                return batch
        return []

    async def _store(self, job: dict[str, Any], text: str) -> bool:
        if self._on_summary is not None:
            try:
                out = self._on_summary(job, text)
                if inspect.isawaitable(out):
                    await out
            except Exception:
                return False
        return bool(self._lookup(str(job.get("image_id") or "")))

    async def _process_batch(self, batch: list[dict[str, Any]]) -> None:
        results: dict[str, str] = {}
        if self._summarize_batch is not None:
            self._stats["batch_requests"] += 1
            self._stats["batch_images"] += len(batch)
            try:
                raw_results = await self._summarize_batch([dict(job) for job in batch])
            except Exception:
                raw_results = {}
            if isinstance(raw_results, dict):
                for iid, value in raw_results.items():
                    text = str(value or "").strip()
                    if text:
                        results[str(iid)] = text
        for job in batch:
            iid = str(job.get("image_id") or "")
            text = results.get(iid, "")
            if not text:
                if self._summarize_one is None:
                    self._stats["failed"] += 1
                    self._failed_until[iid] = time.monotonic() + self.failure_cooldown_sec
                    continue
                if self._summarize_batch is None:
                    self._stats["single_requests"] += 1
                else:
                    self._stats["fallback_requests"] += 1
                try:
                    text = str(await self._summarize_one(job) or "").strip()
                except Exception:
                    text = ""
            if text and await self._store(job, text):
                self._stats["summaries_written"] += 1
                self._failed_until.pop(iid, None)
            else:
                self._stats["failed"] += 1
                self._failed_until[iid] = time.monotonic() + self.failure_cooldown_sec

    async def _worker(self) -> None:
        try:
            while True:
                self._wakeup.clear()
                batch = self._pop_ready_batch()
                if batch:
                    try:
                        await self._process_batch(batch)
                    except Exception:
                        self._stats["worker_errors"] += 1
                    continue
                timeout = self._next_wait()
                if timeout is None:
                    await self._wakeup.wait()
                else:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception:
            self._stats["worker_errors"] += 1
        finally:
            self._worker_task = None

    async def close(self) -> None:
        task = self._worker_task
        self._worker_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._queues.clear()
        self._pending.clear()
        self._wakeup.clear()
