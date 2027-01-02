from __future__ import annotations

import asyncio
import gc
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx
import numpy as np

from app.db.sqlite import Database

logger = logging.getLogger(__name__)

BGE_ZH_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
LOCAL_BGE_MODEL_ID = "custom/bge-small-zh-v1.5-int8"
LOCAL_BGE_UPSTREAM = "Xenova/bge-small-zh-v1.5"


def recommended_cos_floor(model_id: str) -> float:
    """Return a model-calibrated minimum cosine floor for vector recall.

    ``gemini-embedding-*`` scores unrelated Chinese pairs around 0.59-0.67 while
    relevant matches sit at 0.74-0.85+. Returning 0.68 filters out distractors
    while leaving local BGE and other models (0.0 -> caller default) unchanged.
    """
    clean = str(model_id or "").strip().lower()
    if clean.startswith("models/"):
        clean = clean[len("models/") :]
    if clean.startswith("gemini-embedding"):
        return 0.68
    return 0.0


def _l2_normalize(values: np.ndarray) -> np.ndarray:
    arr = np.nan_to_num(np.asarray(values, dtype=np.float32), copy=True)
    if arr.ndim == 1:
        norm = float(np.linalg.norm(arr))
        return arr / norm if norm > 1e-12 else np.zeros_like(arr)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    np.divide(arr, norms, out=arr, where=norms > 1e-12)
    return arr


def pack_vec_f16(v: np.ndarray) -> bytes:
    """Store one normalized vector compactly; values outside f16 range are not expected."""
    arr = _l2_normalize(np.asarray(v, dtype=np.float32).reshape(-1))
    return np.asarray(arr, dtype=np.float16).tobytes()


def unpack_vec_f16(b: bytes, dim: int) -> np.ndarray:
    """Decode float16 bytes into a re-normalized float32 vector."""
    d = max(0, int(dim or 0))
    if d == 0:
        return np.zeros(0, dtype=np.float32)
    raw = bytes(b or b"")
    if len(raw) != d * 2:
        raise ValueError(f"embedding blob length {len(raw)} != {d * 2}")
    arr = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    return _l2_normalize(arr)


def build_embedding_doc_text(summary: str, entities: list[str] | None, keywords_aliases: str) -> str:
    """Single source of truth for the document text embedded at write and backfill time."""
    parts = [str(summary or "").strip()]
    ents = [str(e).strip() for e in (entities or []) if str(e).strip()][:8]
    kw = str(keywords_aliases or "").strip()[:120]
    if ents:
        parts.append(" ".join(ents))
    if kw:
        parts.append(kw)
    return " | ".join(p for p in parts if p).strip()


@runtime_checkable
class EmbeddingProvider(Protocol):
    model_id: str
    dim: int

    async def embed_documents(self, texts: list[str]) -> np.ndarray | None: ...

    async def embed_query(self, query: str) -> np.ndarray | None: ...


class LocalFastEmbedProvider:
    """Lazy local ONNX provider using fastembed's official INT8 BGE small zh model."""

    def __init__(
        self,
        *,
        cache_dir: str | Path,
        model_name: str = LOCAL_BGE_UPSTREAM,
        threads: int = 2,
        idle_unload_sec: int = 600,
        cooldown_sec: int = 300,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.requested_model = str(model_name or LOCAL_BGE_UPSTREAM).strip()
        self._custom = self.requested_model in {LOCAL_BGE_UPSTREAM, "BAAI/bge-small-zh-v1.5", LOCAL_BGE_MODEL_ID}
        self.model_id = LOCAL_BGE_MODEL_ID if self._custom else self.requested_model
        self.dim = 512 if self._custom else 0
        self.threads = max(1, min(4, int(threads or 2)))
        self.idle_unload_sec = max(0, int(idle_unload_sec or 0))
        self.cooldown_sec = max(1, int(cooldown_sec or 300))
        self._model: Any = None
        self._has_local_weights = False
        self._lock = threading.RLock()
        self._last_used = 0.0
        self._cooldown_until = 0.0
        self._warned = False

    def _local_cache_present(self) -> bool:
        """Fast local-disk check: true when quantized/standard ONNX weights are already cached."""
        try:
            if not self.cache_dir.is_dir():
                return False
            for p in self.cache_dir.rglob("*.onnx"):
                if p.is_file() and p.stat().st_size > 1_000_000:
                    return True
        except Exception:
            return False
        return False

    @property
    def is_ready(self) -> bool:
        """True when loaded in memory or weights are already cached on disk (local reload, no download)."""
        if self._model is not None:
            return True
        if time.monotonic() < self._cooldown_until:
            return False
        if self._has_local_weights:
            return True
        if self._local_cache_present():
            self._has_local_weights = True
            return True
        return False

    async def warmup(self) -> bool:
        return bool(await asyncio.to_thread(self._ensure_model))

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        now = time.monotonic()
        if now < self._cooldown_until:
            return None
        try:
            os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from fastembed import TextEmbedding
            from fastembed.common.model_description import ModelSource, PoolingType

            if self._custom:
                registered = {str(getattr(m, "model", "")).lower() for m in TextEmbedding._list_supported_models()}
                if LOCAL_BGE_MODEL_ID.lower() not in registered:
                    TextEmbedding.add_custom_model(
                        model=LOCAL_BGE_MODEL_ID,
                        sources=ModelSource(hf=LOCAL_BGE_UPSTREAM),
                        model_file="onnx/model_quantized.onnx",
                        pooling=PoolingType.CLS,
                        normalization=True,
                        dim=512,
                        size_in_gb=0.025,
                    )
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._model = TextEmbedding(
                model_name=self.model_id,
                cache_dir=str(self.cache_dir),
                threads=self.threads,
            )
            self._has_local_weights = True
            self._warned = False
            self._last_used = time.monotonic()
            return self._model
        except Exception as exc:
            self._cooldown_until = time.monotonic() + self.cooldown_sec
            if not self._warned:
                logger.warning("本地 embedding 不可用，%ss 内降级 FTS：%s", self.cooldown_sec, type(exc).__name__)
                self._warned = True
            return None

    def _load_model_sync(self) -> Any:
        return self._ensure_model()

    def _embed_sync(self, texts: list[str]) -> np.ndarray | None:
        with self._lock:
            model = self._ensure_model()
            if model is None:
                return None
            try:
                raw = list(model.embed(texts))
                arr = _l2_normalize(np.asarray(raw, dtype=np.float32))
                if arr.ndim != 2 or arr.shape[0] != len(texts) or arr.shape[1] <= 0:
                    raise ValueError("invalid embedding shape")
                self.dim = int(arr.shape[1])
                self._last_used = time.monotonic()
                return arr
            except Exception as exc:
                self._cooldown_until = time.monotonic() + self.cooldown_sec
                if not self._warned:
                    logger.warning("本地 embedding 推理失败，降级 FTS：%s", type(exc).__name__)
                    self._warned = True
                return None

    async def embed_documents(self, texts: list[str]) -> np.ndarray | None:
        clean = [str(t or "") for t in (texts or [])]
        if not clean:
            return np.zeros((0, max(0, int(self.dim))), dtype=np.float32)
        return await asyncio.to_thread(self._embed_sync, clean)

    async def embed_query(self, query: str) -> np.ndarray | None:
        q = str(query or "").strip()
        if not q:
            return None
        prefix = BGE_ZH_QUERY_PREFIX if self._custom else ""
        arr = await asyncio.to_thread(self._embed_sync, [prefix + q])
        return arr[0] if arr is not None and len(arr) else None

    def maybe_unload_idle(self, now_mono: float | None = None) -> bool:
        if self._model is None:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        if self.idle_unload_sec <= 0 or (now - self._last_used) < self.idle_unload_sec:
            return False
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._model is None:
                return False
            self._model = None
            gc.collect()
            return True
        finally:
            self._lock.release()


class OpenAIEmbeddingProvider:
    """OpenAI-compatible /embeddings provider; any network/API failure degrades to None."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "",
        timeout_sec: float = 15.0,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.api_key = str(api_key or "").strip()
        self.model_id = str(model or "").strip() or "embedding"
        self.dim = 0
        self.timeout_sec = max(1.0, float(timeout_sec or 15.0))
        self._warned = False
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def is_ready(self) -> bool:
        return True

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            self._client = httpx.AsyncClient(timeout=self.timeout_sec)
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        self._client_loop = None
        if client is not None and not client.is_closed:
            try:
                await client.aclose()
            except Exception:
                pass

    async def _embed(self, texts: list[str]) -> np.ndarray | None:
        if not self.base_url or not texts:
            return None
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            client = self._get_client()
            resp = await client.post(
                f"{self.base_url}/embeddings",
                headers=headers,
                json={"model": self.model_id, "input": texts},
            )
            resp.raise_for_status()
            payload = resp.json()
            items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(items, list) or len(items) != len(texts):
                raise ValueError("invalid embeddings response")
            ordered = sorted(items, key=lambda x: int(x.get("index", 0)))
            arr = _l2_normalize(np.asarray([x.get("embedding") for x in ordered], dtype=np.float32))
            if arr.ndim != 2 or arr.shape[0] != len(texts) or arr.shape[1] <= 0:
                raise ValueError("invalid embedding shape")
            self.dim = int(arr.shape[1])
            self._warned = False
            return arr
        except Exception as exc:
            if not self._warned:
                logger.warning("Embedding API 不可用，降级 FTS：%s", type(exc).__name__)
                self._warned = True
            return None

    async def embed_documents(self, texts: list[str]) -> np.ndarray | None:
        clean = [str(t or "") for t in (texts or [])]
        if not clean:
            return np.zeros((0, max(0, int(self.dim))), dtype=np.float32)
        return await self._embed(clean)

    async def embed_query(self, query: str) -> np.ndarray | None:
        q = str(query or "").strip()
        if not q:
            return None
        try:
            arr = await asyncio.wait_for(self._embed([q]), timeout=min(3.0, self.timeout_sec))
        except Exception:
            arr = None
        return arr[0] if arr is not None and len(arr) else None


class MemoryVectorIndex:
    """SQLite BLOB + in-process numpy cache for cosine search."""

    def __init__(self, db: Database, provider: EmbeddingProvider | None) -> None:
        self.db = db
        self.provider = provider
        self._lock = asyncio.Lock()
        self._loaded_model_id = ""
        self._loaded = False
        self._ids: list[str] = []
        self._id_to_row: dict[str, int] = {}
        self._matrix = np.zeros((0, 0), dtype=np.float32)
        self._total_active = 0

    @property
    def model_id(self) -> str:
        return str(getattr(self.provider, "model_id", "") or "")

    def _invalidate_cache(self) -> None:
        self._loaded = False
        self._loaded_model_id = ""
        self._ids = []
        self._id_to_row = {}
        self._matrix = np.zeros((0, 0), dtype=np.float32)

    async def ensure_loaded(self) -> bool:
        provider = self.provider
        if provider is None:
            return False
        model_id = str(getattr(provider, "model_id", "") or "")
        if not model_id:
            return False
        async with self._lock:
            if self._loaded and self._loaded_model_id == model_id:
                return True
            try:
                counts = await self.db.fetchone(
                    "SELECT COUNT(*) AS c FROM memories WHERE status = 'active' AND legacy = 0"
                )
                self._total_active = int((counts or {}).get("c") or 0)
                rows = await self.db.fetchall(
                    "SELECT e.memory_id, e.dim, e.vec FROM memory_embeddings e "
                    "JOIN memories m ON m.memory_id = e.memory_id "
                    "WHERE e.model_id = ? AND m.status = 'active' AND m.legacy = 0 "
                    "ORDER BY m.event_ts DESC, e.memory_id ASC",
                    (model_id,),
                )
            except Exception:
                self._invalidate_cache()
                return False
            ids: list[str] = []
            vecs: list[np.ndarray] = []
            dim = 0
            for r in rows or []:
                try:
                    v = unpack_vec_f16(r.get("vec") or b"", int(r.get("dim") or 0))
                except Exception:
                    continue
                if dim == 0:
                    dim = int(v.shape[0])
                if v.shape[0] != dim:
                    continue
                ids.append(str(r["memory_id"]))
                vecs.append(v)
            self._ids = ids
            self._id_to_row = {mid: i for i, mid in enumerate(ids)}
            self._matrix = (
                np.stack(vecs).astype(np.float32) if vecs else np.zeros((0, dim), dtype=np.float32)
            )
            self._loaded_model_id = model_id
            self._loaded = True
            return True

    async def refresh(self) -> bool:
        """Force a DB reload so external commits and active counts are reflected."""
        async with self._lock:
            self._loaded = False
            self._loaded_model_id = ""
        return await self.ensure_loaded()

    async def _store_vectors(self, memory_ids: list[str], matrix: np.ndarray, *, now_ms: int | None = None) -> int:
        if not memory_ids or matrix is None or len(memory_ids) != len(matrix):
            return 0
        provider = self.provider
        if provider is None:
            return 0
        model_id = self.model_id
        now = int(now_ms or time.time() * 1000)
        stored = 0
        while True:
            await self.ensure_loaded()
            async with self._lock:
                active_rows = await self.db.fetchall(
                    "SELECT memory_id FROM memories WHERE status = 'active' AND legacy = 0 "
                    "AND memory_id IN (" + ",".join("?" for _ in memory_ids) + ")",
                    tuple(memory_ids),
                )
                active_ids = {str(r["memory_id"]) for r in (active_rows or [])}
                keep_idx = [i for i, mid in enumerate(memory_ids) if mid in active_ids]
                if not keep_idx:
                    return stored
                async with self.db.transaction():
                    for i in keep_idx:
                        mid = memory_ids[i]
                        vec = _l2_normalize(matrix[i])
                        await self.db.execute(
                            "INSERT INTO memory_embeddings (memory_id, model_id, dim, vec, updated_at) "
                            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(memory_id) DO UPDATE SET "
                            "model_id = excluded.model_id, dim = excluded.dim, vec = excluded.vec, updated_at = excluded.updated_at",
                            (mid, model_id, int(vec.shape[0]), pack_vec_f16(vec), now),
                        )
                        stored += 1
                        if self._loaded and self._loaded_model_id == model_id:
                            row_idx = self._id_to_row.get(mid)
                            if row_idx is None:
                                self._ids.append(mid)
                                self._id_to_row[mid] = len(self._ids) - 1
                                if self._matrix.shape[0] == 0:
                                    self._matrix = vec.reshape(1, -1).astype(np.float32)
                                elif self._matrix.shape[1] == vec.shape[0]:
                                    self._matrix = np.vstack([self._matrix, vec.reshape(1, -1)]).astype(np.float32)
                                else:
                                    self._invalidate_cache()
                            else:
                                if self._matrix.shape[1] == vec.shape[0]:
                                    self._matrix[row_idx] = vec
                                else:
                                    self._invalidate_cache()
            break
        return stored

    async def upsert(self, memory_id: str, doc_text: str, *, now_ms: int | None = None) -> bool:
        provider = self.provider
        mid = str(memory_id or "").strip()
        text = str(doc_text or "").strip()
        if provider is None or not mid or not text:
            return False
        if getattr(provider, "is_ready", True) is False:
            # Never turn a memory write into a synchronous model download. The
            # background backfill loop fills this row once the provider is ready.
            return False
        arr = await provider.embed_documents([text])
        if arr is None or len(arr) != 1:
            return False
        n = await self._store_vectors([mid], np.asarray(arr, dtype=np.float32), now_ms=now_ms)
        return n > 0

    async def remove(self, memory_id: str) -> None:
        mid = str(memory_id or "").strip()
        if not mid:
            return
        async with self._lock:
            try:
                await self.db.execute("DELETE FROM memory_embeddings WHERE memory_id = ?", (mid,))
            except Exception:
                logger.debug("vector row removal failed", exc_info=True)
            row_idx = self._id_to_row.pop(mid, None)
            if row_idx is not None and row_idx < len(self._ids):
                self._ids.pop(row_idx)
                self._id_to_row = {m: i for i, m in enumerate(self._ids)}
                if len(self._ids) == 0:
                    self._matrix = np.zeros((0, self._matrix.shape[1] if self._matrix.ndim == 2 else 0), np.float32)
                else:
                    self._matrix = np.delete(self._matrix, row_idx, axis=0)

    async def _search_vector(self, qvec: np.ndarray | None, *, top_k: int, min_cos: float, exclude_ids: set[str] | None) -> list[tuple[str, float]]:
        if qvec is None:
            return []
        q = _l2_normalize(np.asarray(qvec, dtype=np.float32).reshape(-1))
        if q.size == 0:
            return []
        if not await self.ensure_loaded():
            return []
        async with self._lock:
            if not self._ids or self._matrix.shape[0] == 0 or self._matrix.shape[1] != q.size:
                return []
            scores = self._matrix @ q
            excluded = exclude_ids or set()
            ranked = [
                (self._ids[i], float(scores[i]))
                for i in range(len(self._ids))
                if self._ids[i] not in excluded and float(scores[i]) >= float(min_cos)
            ]
        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked[: max(1, int(top_k))]

    async def _scores_for_vector(self, qvec: np.ndarray | None) -> tuple[dict[str, float], bool]:
        if qvec is None:
            return {}, False
        q = _l2_normalize(np.asarray(qvec, dtype=np.float32).reshape(-1))
        if q.size == 0 or not await self.ensure_loaded():
            return {}, False
        async with self._lock:
            if not self._ids or self._matrix.shape[0] == 0 or self._matrix.shape[1] != q.size:
                return {}, False
            scores = self._matrix @ q
            return {self._ids[i]: float(scores[i]) for i in range(len(self._ids))}, True

    async def score_query(self, query: str) -> tuple[dict[str, float], bool]:
        """Return all cosine scores plus an explicit availability flag.

        An empty dict alone cannot distinguish "working but no hit" from "model/API
        unavailable"; callers need the flag to decide whether OR/trigram FTS may run
        without semantic gating.
        """
        if self.provider is None or not str(query or "").strip():
            return {}, False
        if getattr(self.provider, "is_ready", True) is False:
            return {}, False
        qvec = await self.provider.embed_query(str(query))
        return await self._scores_for_vector(qvec)

    async def document_scores(self, doc_text: str) -> tuple[dict[str, float], bool]:
        """Same as score_query but document-to-document (no query instruction prefix)."""
        text = str(doc_text or "").strip()
        if self.provider is None or not text:
            return {}, False
        if getattr(self.provider, "is_ready", True) is False:
            return {}, False
        arr = await self.provider.embed_documents([text])
        if arr is None or len(arr) != 1:
            return {}, False
        return await self._scores_for_vector(np.asarray(arr[0], dtype=np.float32))

    async def search(self, query: str, *, top_k: int = 20, min_cos: float = 0.0, exclude_ids: set[str] | None = None) -> list[tuple[str, float]]:
        scores, available = await self.score_query(str(query))
        if not available:
            return []
        excluded = exclude_ids or set()
        ranked = [
            (mid, score)
            for mid, score in scores.items()
            if mid not in excluded and float(score) >= float(min_cos)
        ]
        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked[: max(1, int(top_k))]

    async def search_by_document(self, doc_text: str, *, top_k: int = 5, min_cos: float = 0.70, exclude_ids: set[str] | None = None) -> list[tuple[str, float]]:
        scores, available = await self.document_scores(str(doc_text))
        if not available:
            return []
        excluded = exclude_ids or set()
        ranked = [
            (mid, score)
            for mid, score in scores.items()
            if mid not in excluded and float(score) >= float(min_cos)
        ]
        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked[: max(1, int(top_k))]

    async def backfill_missing(self, batch_size: int = 32, max_items: int = 200) -> int:
        provider = self.provider
        if provider is None:
            return 0
        model_id = self.model_id
        if not model_id:
            return 0
        bsz = max(1, int(batch_size or 32))
        cap = max(0, int(max_items or 200))
        if cap <= 0:
            return 0
        try:
            rows = await self.db.fetchall(
                "SELECT m.memory_id, m.summary, m.entities_json, m.keywords_aliases "
                "FROM memories m LEFT JOIN memory_embeddings e "
                "ON e.memory_id = m.memory_id AND e.model_id = ? "
                "WHERE m.status = 'active' AND m.legacy = 0 AND e.memory_id IS NULL "
                "ORDER BY m.event_ts DESC, m.memory_id ASC LIMIT ?",
                (model_id, cap),
            )
        except Exception:
            return 0
        import json

        work: list[tuple[str, str]] = []
        for r in rows or []:
            try:
                ents = json.loads(r.get("entities_json") or "[]")
                if not isinstance(ents, list):
                    ents = []
            except Exception:
                ents = []
            doc = build_embedding_doc_text(str(r.get("summary") or ""), ents, str(r.get("keywords_aliases") or ""))
            if doc:
                work.append((str(r["memory_id"]), doc))
        done = 0
        for start in range(0, len(work), bsz):
            batch = work[start : start + bsz]
            arr = await provider.embed_documents([doc for _, doc in batch])
            if arr is None:
                break
            if len(arr) != len(batch):
                break
            n = await self._store_vectors([mid for mid, _ in batch], np.asarray(arr, dtype=np.float32))
            done += n
            if n == 0:
                break
        if self._loaded:
            self._loaded = False
        return done

    def status_snapshot(self) -> dict[str, Any]:
        provider = self.provider
        loaded = bool(self._loaded and self._loaded_model_id == self.model_id and provider is not None)
        cached = len(self._ids) if loaded else 0
        total = int(self._total_active) if loaded else 0
        kind = type(provider).__name__ if provider is not None else "none"
        return {
            "provider": kind,
            "model_id": self.model_id,
            "loaded": loaded,
            "cached_vectors": cached,
            "total_active": total,
            "missing_vectors": max(0, total - cached),
        }


def build_embedding_provider(mem_cfg: Any, data_dir: str | Path) -> EmbeddingProvider | None:
    """Build the configured provider without importing fastembed or touching the network."""
    kind = str(getattr(mem_cfg, "embedding_provider", "off") or "off").strip().lower()
    if kind == "local":
        return LocalFastEmbedProvider(
            cache_dir=Path(data_dir) / "models" / "fastembed",
            model_name=str(getattr(mem_cfg, "embedding_model", LOCAL_BGE_UPSTREAM) or LOCAL_BGE_UPSTREAM),
            threads=int(getattr(mem_cfg, "embedding_threads", 2) or 2),
            idle_unload_sec=int(getattr(mem_cfg, "embedding_idle_unload_sec", 600) or 600),
        )
    if kind == "api":
        base = str(getattr(mem_cfg, "embedding_api_base_url", "") or "").strip()
        if not base:
            return None
        model = str(getattr(mem_cfg, "embedding_api_model", "") or "").strip()
        if not model:
            model = str(getattr(mem_cfg, "embedding_model", "") or "embedding")
        return OpenAIEmbeddingProvider(
            base_url=base,
            api_key=str(getattr(mem_cfg, "embedding_api_key", "") or ""),
            model=model,
        )
    return None
