from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import json
import time
from typing import Any, Callable, Iterator
import uuid

from app.config import ConfigManager, ProviderConfig
from app.schemas import RoleName
from .gateway import LLMError, LLMGateway, LLMResponse
from .usage import UsageTracker

_FLOW_CTX: ContextVar[dict[str, str] | None] = ContextVar("sf_llm_flow_ctx", default=None)
_STAGE_CTX: ContextVar[str] = ContextVar("sf_llm_stage_ctx", default="")

_MAX_FLOW_MSG_CHARS = 24_000
_MAX_FLOW_RESP_CHARS = 12_000


@contextmanager
def llm_flow_scope(
    turn_id: str,
    *,
    stream_id: str = "",
    stream_name: str = "",
    trigger_type: str = "",
) -> Iterator[None]:
    """Binds a turn/task scope via contextvars so every nested router.complete() links into one visual flow."""
    prev = dict(_FLOW_CTX.get() or {})
    merged = {
        "turn_id": str(turn_id or prev.get("turn_id") or ""),
        "stream_id": str(stream_id or prev.get("stream_id") or ""),
        "stream_name": str(stream_name or prev.get("stream_name") or ""),
        "trigger_type": str(trigger_type or prev.get("trigger_type") or ""),
    }
    tok = _FLOW_CTX.set(merged)
    try:
        yield
    finally:
        _FLOW_CTX.reset(tok)


@contextmanager
def llm_flow_reset() -> Iterator[None]:
    """Detaches background tasks from any inherited chat turn flow scope."""
    tok_flow = _FLOW_CTX.set({})
    tok_stage = _STAGE_CTX.set("")
    try:
        yield
    finally:
        _STAGE_CTX.reset(tok_stage)
        _FLOW_CTX.reset(tok_flow)


@contextmanager
def llm_stage(stage: str) -> Iterator[None]:
    """Tags the current LLM stage (e.g. planner / vision_read / consolidator)."""
    tok = _STAGE_CTX.set(str(stage or "").strip())
    try:
        yield
    finally:
        _STAGE_CTX.reset(tok)


def _infer_stage(role: str, messages: list[dict[str, Any]]) -> str:
    explicit = _STAGE_CTX.get()
    if explicit:
        return explicit
    sys_txt = ""
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str):
                sys_txt = c[:300]
            break
    if "宪法审校员" in sys_txt:
        return "constitution_gate"
    if "经历日记" in sys_txt:
        return "compaction_diary"
    if "记忆与反思整理" in sys_txt or "原子事件" in sys_txt:
        return "consolidator"
    if "在线上闲逛学习" in sys_txt:
        return "autonomy"
    return str(role or "llm")


def _sanitize_messages_for_flow(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Capture a bounded prompt snapshot, keeping historical assistant reasoning and compacting images."""
    out: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        item: dict[str, Any] = {"role": str(m.get("role") or "")}
        if m.get("tool_call_id"):
            item["tool_call_id"] = str(m.get("tool_call_id"))
        # Earlier assistant tool rounds carry their own reasoning. Preserve it in
        # the flow request history so every round is inspectable, not only the
        # final response card.
        reasoning = m.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning.strip():
            reasoning_full = reasoning
            reasoning = reasoning[:_MAX_FLOW_MSG_CHARS]
            if len(reasoning_full) > _MAX_FLOW_MSG_CHARS:
                reasoning += f"\n…（截断，原始长度 {len(reasoning_full)} 字）"
            item["reasoning_content"] = reasoning
        if m.get("tool_calls"):
            tcs = []
            for tc in m.get("tool_calls") or []:
                if isinstance(tc, dict):
                    fn = tc.get("function") or {}
                    tcs.append({"name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or "")[:1200]})
            if tcs:
                item["tool_calls"] = tcs
        content = m.get("content")
        if isinstance(content, list):
            parts_txt: list[str] = []
            images: list[dict[str, Any]] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "")
                if ptype == "text":
                    parts_txt.append(str(part.get("text") or ""))
                elif ptype in ("image_url", "input_image"):
                    url = ""
                    if isinstance(part.get("image_url"), dict):
                        url = str(part["image_url"].get("url") or "")
                    elif isinstance(part.get("image_url"), str):
                        url = part["image_url"]
                    mime = "image"
                    approx_kb = 0
                    if url.startswith("data:") and ";base64," in url:
                        head, b64 = url.split(";base64,", 1)
                        mime = head[5:] or "image"
                        approx_kb = max(1, int(len(b64) * 3 / 4 / 1024))
                    images.append({"mime": mime, "approx_kb": approx_kb})
            joined = "\n".join(parts_txt)
            if len(joined) > _MAX_FLOW_MSG_CHARS:
                joined = joined[:_MAX_FLOW_MSG_CHARS] + f"\n…（已截断，原始长度 {len(joined)} 字）"
            item["content"] = joined
            if images:
                item["images"] = images
        else:
            txt = str(content or "")
            if len(txt) > _MAX_FLOW_MSG_CHARS:
                txt = txt[:_MAX_FLOW_MSG_CHARS] + f"\n…（已截断，原始长度 {len(txt)} 字）"
            item["content"] = txt
        out.append(item)
    return out


class BrainModelRouter:
    """Routes calls by cognitive region (sensor, consolidator, planner, vision, embedding)."""

    def __init__(self, config: ConfigManager, gateway: LLMGateway, usage: UsageTracker) -> None:
        self.config = config
        self.gateway = gateway
        self.usage = usage
        self._flow_records: deque[dict[str, Any]] = deque(maxlen=100)
        self.on_llm_call: Callable[[dict[str, Any]], Any] | None = None

    def list_flow_records(
        self,
        *,
        limit: int = 80,
        stage: str = "",
        turn_id: str = "",
    ) -> list[dict[str, Any]]:
        items = list(self._flow_records)
        if stage:
            st = stage.strip().lower()
            items = [x for x in items if str(x.get("stage") or "").lower() == st]
        if turn_id:
            tid = turn_id.strip()
            items = [x for x in items if str(x.get("turn_id") or "") == tid]
        return items[-max(1, min(100, int(limit))) :]

    def clear_flow_records(self) -> int:
        n = len(self._flow_records)
        self._flow_records.clear()
        return n

    def _record_flow(
        self,
        *,
        role: str,
        provider: ProviderConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float | None,
        top_p: float | None = None,
        max_tokens: int | None,
        reasoning_effort: str | None,
        res: LLMResponse | None = None,
        error: str = "",
        fallback_used: bool = False,
    ) -> None:
        ctx = dict(_FLOW_CTX.get() or {})
        call_id = f"llm_{uuid.uuid4().hex[:10]}"
        stage = _infer_stage(role, messages)
        turn_id = ctx.get("turn_id") or f"bg_{call_id}"
        tool_names = [
            str((t.get("function") or {}).get("name") or t.get("type") or "")
            for t in (tools or [])
            if isinstance(t, dict)
        ]
        tool_schema_chars = 0
        if tools:
            try:
                tool_schema_chars = len(json.dumps(tools, ensure_ascii=False))
            except Exception:
                tool_schema_chars = 0
        sanitized_msgs = _sanitize_messages_for_flow(messages)
        offload_tags: list[str] = []
        if stage == "planner":
            sys_txt = " ".join(str(m.get("content") or "") for m in sanitized_msgs if m.get("role") == "system")
            usr_txt = " ".join(str(m.get("content") or "") for m in sanitized_msgs if m.get("role") == "user")
            if "本地已自动预解析的链接/转发内容" in usr_txt or "<<EXTERNAL_DATA>>" in usr_txt:
                offload_tags.append("本地预解析")
            if "连续发了 " in usr_txt and "个动画表情" in usr_txt:
                offload_tags.append("表情折叠")
        p_tok = int(getattr(res, "prompt_tokens", 0) or 0) if res is not None else 0
        c_tok = int(getattr(res, "completion_tokens", 0) or 0) if res is not None else 0
        cached_tok = int(getattr(res, "cached_tokens", 0) or 0) if res is not None else 0
        hit_pct = round(cached_tok / p_tok * 100.0, 1) if p_tok > 0 else 0.0

        resp_obj: dict[str, Any] = {}
        if res is not None:
            raw_c = str(res.content or "")
            raw_r = str(getattr(res, "reasoning_content", "") or "")
            resp_obj = {
                "content": raw_c[:_MAX_FLOW_RESP_CHARS] + ("…（截断）" if len(raw_c) > _MAX_FLOW_RESP_CHARS else ""),
                "reasoning_content": raw_r[:_MAX_FLOW_RESP_CHARS] + ("…（截断）" if len(raw_r) > _MAX_FLOW_RESP_CHARS else ""),
                "finish_reason": str(getattr(res, "finish_reason", "") or ""),
                "tool_calls": [
                    {"name": tc.name, "arguments": (tc.raw_arguments or str(tc.arguments))[:1200]}
                    for tc in (res.tool_calls or [])
                ],
            }

        entry: dict[str, Any] = {
            "call_id": call_id,
            "ts": int(time.time() * 1000),
            "turn_id": turn_id,
            "stream_id": ctx.get("stream_id", ""),
            "stream_name": ctx.get("stream_name", ""),
            "trigger_type": ctx.get("trigger_type", ""),
            "stage": stage,
            "role": str(role),
            "provider_id": provider.id,
            "provider_name": provider.name or provider.id,
            "model_name": provider.model,
            "fallback_used": bool(fallback_used),
            "params": {
                "temperature": temperature,
                "top_p": top_p,
                "max_tokens": max_tokens,
                "reasoning_effort": reasoning_effort,
                "tool_count": len(tool_names),
                "tool_schema_chars": tool_schema_chars,
                "tool_names": tool_names,
                "offload_tags": offload_tags,
            },
            "metrics": {
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "cached_tokens": cached_tok,
                "cache_hit_pct": hit_pct,
                "latency_ms": int(getattr(res, "latency_ms", 0) or 0) if res is not None else 0,
                "ok": res is not None and not error,
                "error": error[:300],
            },
            "messages": sanitized_msgs,
            "response": resp_obj,
        }
        self._flow_records.append(entry)
        if callable(self.on_llm_call):
            try:
                self.on_llm_call(
                    {
                        "call_id": call_id,
                        "ts": entry["ts"],
                        "turn_id": turn_id,
                        "stage": stage,
                        "role": str(role),
                        "model_name": provider.model,
                        "latency_ms": entry["metrics"]["latency_ms"],
                        "ok": entry["metrics"]["ok"],
                    }
                )
            except Exception:
                pass

    def resolve_provider(self, role: RoleName) -> ProviderConfig | None:
        roles = self.config.models.roles
        target_id = getattr(roles, role, "") or ""
        providers = {p.id: p for p in self.config.models.providers}
        if target_id and target_id in providers:
            p = providers[target_id]
            if p.base_url and p.model:
                return p
        # Graceful fallback for sensor/consolidator if planner exists
        if role in ("sensor", "consolidator"):
            fallback_id = roles.planner
            if fallback_id and fallback_id in providers:
                return providers[fallback_id]
        return None

    def is_ready(self, role: RoleName) -> bool:
        p = self.resolve_provider(role)
        return bool(p and p.api_key and p.base_url and p.model)

    def supports_vision(self, role: RoleName) -> bool:
        p = self.resolve_provider(role)
        return bool(p and p.effective_supports_vision())

    def supports_multimodal_tool_output(self, role: RoleName) -> bool | None:
        p = self.resolve_provider(role)
        return p.effective_supports_multimodal_tool_output() if p is not None else None

    async def complete(
        self,
        role: RoleName,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        provider = self.resolve_provider(role)
        if not provider:
            raise LLMError(f"脑区 [{role}] 未配置可用模型", status=400)
        try:
            res = await self.gateway.chat_completion(
                provider,
                messages,
                tools=tools,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
                response_format=response_format,
                reasoning_effort=reasoning_effort,
            )
        except Exception as exc:
            try:
                await self.usage.record(
                    role=role,
                    provider_id=provider.id,
                    model_name=provider.model,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    latency_ms=0,
                    ok=False,
                )
            except Exception:
                pass
            self._record_flow(
                role=role,
                provider=provider,
                messages=messages,
                tools=tools,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
                reasoning_effort=reasoning_effort,
                error=f"{type(exc).__name__}: {exc}",
            )
            # 副脑区（consolidator/vision/sensor）指向独立中转临时失败时，自动降级回主脑 planner 重试一次，
            # 防止后台记忆整编或视觉存根因为本地中转抖动而整批丢失；但 vision 仅在主脑支持看图时才降级。
            if role in ("consolidator", "vision", "sensor"):
                fb = self.resolve_provider("planner")
                if (
                    fb is not None
                    and fb.id != provider.id
                    and fb.api_key
                    and fb.base_url
                    and fb.model
                    and (role != "vision" or fb.effective_supports_vision())
                ):
                    try:
                        res = await self.gateway.chat_completion(
                            fb,
                            messages,
                            tools=tools,
                            temperature=temperature,
                            top_p=top_p,
                            max_tokens=max_tokens,
                            response_format=response_format,
                            reasoning_effort=reasoning_effort,
                        )
                    except Exception as fb_exc:
                        try:
                            await self.usage.record(
                                role=role,
                                provider_id=fb.id,
                                model_name=fb.model,
                                prompt_tokens=0,
                                completion_tokens=0,
                                total_tokens=0,
                                latency_ms=0,
                                ok=False,
                            )
                        except Exception:
                            pass
                        self._record_flow(
                            role=role,
                            provider=fb,
                            messages=messages,
                            tools=tools,
                            temperature=temperature,
                            top_p=top_p,
                            max_tokens=max_tokens,
                            reasoning_effort=reasoning_effort,
                            error=f"fallback {type(fb_exc).__name__}: {fb_exc}",
                            fallback_used=True,
                        )
                    else:
                        try:
                            await self.usage.record(
                                role=role,
                                provider_id=fb.id,
                                model_name=fb.model,
                                prompt_tokens=res.prompt_tokens,
                                completion_tokens=res.completion_tokens,
                                total_tokens=res.total_tokens,
                                latency_ms=res.latency_ms,
                                ok=True,
                                cached_tokens=res.cached_tokens,
                            )
                        except Exception:
                            pass
                        self._record_flow(
                            role=role,
                            provider=fb,
                            messages=messages,
                            tools=tools,
                            temperature=temperature,
                            top_p=top_p,
                            max_tokens=max_tokens,
                            reasoning_effort=reasoning_effort,
                            res=res,
                            fallback_used=True,
                        )
                        return res
            raise
        try:
            await self.usage.record(
                role=role,
                provider_id=provider.id,
                model_name=provider.model,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                total_tokens=res.total_tokens,
                latency_ms=res.latency_ms,
                ok=True,
                cached_tokens=res.cached_tokens,
            )
        except Exception:
            pass
        self._record_flow(
            role=role,
            provider=provider,
            messages=messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            res=res,
        )
        return res
