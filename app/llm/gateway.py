from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
import httpx
from app.config import ProviderConfig, ReasoningCompatibility, normalize_proxy_url

_REAL_ASYNC_CLIENT = httpx.AsyncClient


class LLMError(RuntimeError):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class LLMToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""
    args_parse_error: str = ""


# 中继在 length 截断时可能把思考过程原样塞进 content，CoT 会一路漏到聊天里。
# 只在「被截断」的前提下判定，避免误杀正常回复。
_TRUNCATED_COT_RE = re.compile(
    r"我们需要回答|我们需要(?:先)?(?:想|思考)|让我(?:先)?想想|我需要先|"
    r"用户(?:想|问|说|要)的(?:是|内容)|先(?:分析|看)一下(?:用户|对方)|思考[:：]|"
    r"^\s*(?:We need to|Let me (?:think|reason)|The user (?:is asking|wants)|I should)",
    re.IGNORECASE | re.MULTILINE,
)


def looks_like_cot_leak(text: str) -> bool:
    """Return True when text opens like raw chain-of-thought rather than a user-facing reply."""
    head = str(text or "").strip()[:600]
    return bool(head) and bool(_TRUNCATED_COT_RE.search(head))


@dataclass
class LLMResponse:
    content: str = ""
    reasoning_content: str | None = None
    finish_reason: str = ""
    cot_guard_tripped: bool = False
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    raw_message: dict[str, Any] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    latency_ms: int = 0


def _sanitize_error_message(status: int | None, body: Any, secret: str = "") -> str:
    err = body.get("error") if isinstance(body, dict) else {}
    msg = str(err.get("message", ""))[:1024] if isinstance(err, dict) else ""
    if secret:
        msg = msg.replace(secret, "***")
    low = msg.lower()
    if "reasoning_content" in low and any(k in low for k in ("thinking", "passed back", "missing", "must")):
        reason = "思考模式要求回传完整 reasoning_content"
    elif "context" in low and ("length" in low or "token" in low):
        reason = "请求超出模型上下文限制"
    elif "invalid" in low and ("api" in low or "key" in low or "auth" in low):
        reason = "服务拒绝了认证信息"
    elif "insufficient" in low and ("quota" in low or "balance" in low):
        reason = "服务额度或余额不足"
    elif "rate" in low and "limit" in low:
        reason = "服务请求频率受限"
    elif status == 401 or status == 403:
        reason = "鉴权失败或无权限"
    elif status == 429:
        reason = "模型服务限流，请稍后重试"
    elif status and status >= 500:
        reason = "模型服务端异常"
    else:
        reason = msg[:200] if msg else "未知模型错误"
    prefix = f"模型服务返回 HTTP {status}" if status is not None else "模型请求失败"
    return f"{prefix}：{reason}"


def encode_reasoning_messages(
    messages: list[dict[str, Any]],
    compat: ReasoningCompatibility | None,
) -> list[dict[str, Any]]:
    """Reasoning-field compatibility helper: preserve DeepSeek reasoning fields on tool turns."""
    if not compat:
        return messages
    target = compat.request_field or "reasoning_content"
    out: list[dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            out.append(m)
            continue
        copy = dict(m)
        val = copy.get("reasoning_content")
        if not isinstance(val, str):
            val = copy.get(target) if isinstance(copy.get(target), str) else None
        if val is None and compat.fill_missing and copy.get("tool_calls"):
            val = ""
        if val is not None:
            copy[target] = val
            if target != "reasoning_content":
                copy.pop("reasoning_content", None)
        out.append(copy)
    return out


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Tolerant parser for LLM JSON responses (handles code fences & partial/truncated hy4 outputs)."""
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = cleaned.find("{")
    if start >= 0:
        end = cleaned.rfind("}")
        candidate = cleaned[start : end + 1] if end > start else cleaned[start:]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            # Repair common flash-model hiccup: extra '}' right before ,"action" or missing final '}'
            repaired = re.sub(r'"\s*\}\s*,\s*"action"\s*:', '", "action":', candidate)
            if not repaired.rstrip().endswith("}"):
                repaired = repaired.rstrip().rstrip(",") + "}"
            for trial in (repaired, repaired + "}"):
                try:
                    parsed = json.loads(trial)
                    if isinstance(parsed, dict) and (
                        '"speech_plan"' not in cleaned or "speech_plan" in parsed
                    ):
                        return parsed
                except Exception:
                    pass
    # Fallback regex extraction for truncated/malformed JSON
    out: dict[str, Any] = {}
    m_sum = re.search(r'"summary"\s*:\s*"((?:\\.|[^"\\])*)"?', cleaned)
    if m_sum:
        out["summary"] = m_sum.group(1).replace('\\"', '"').replace("\\n", " ")
    m_tho = re.search(r'"thought"\s*:\s*"((?:\\.|[^"\\])*)"?', cleaned)
    if m_tho:
        out["thought"] = m_tho.group(1).replace('\\"', '"').replace("\\n", " ")
    m_bool = re.search(r'"should_(?:wake_brain|speak)"\s*:\s*(true|false)', cleaned, re.IGNORECASE)
    if m_bool:
        val = m_bool.group(1).lower() == "true"
        out["should_wake_brain"] = val
    m_act = re.search(r'"action"\s*:\s*"(speak|silent)"', cleaned, re.IGNORECASE)
    if m_act:
        out["action"] = m_act.group(1).lower()
    m_bubs = re.search(r'"bubbles"\s*:\s*\[([^\]]*)\]', cleaned, re.DOTALL)
    if m_bubs:
        try:
            b_arr = json.loads("[" + m_bubs.group(1) + "]")
            if isinstance(b_arr, list):
                clean_b = [str(x).strip() for x in b_arr if str(x).strip()]
                if clean_b:
                    sp: dict[str, Any] = {"bubbles": clean_b, "privacy_checked": True}
                    m_rep = re.search(r'"reply_to_msg_id"\s*:\s*"([^"\\]{4,40})"', cleaned)
                    if m_rep:
                        sp["reply_to_msg_id"] = m_rep.group(1)
                    out["speech_plan"] = sp
        except Exception:
            pass
    m_int = re.search(r'"intent"\s*:\s*"((?:\\.|[^"\\])*)"?', cleaned)
    if m_int and "speech_plan" not in out:
        out["speech_plan"] = {"intent": m_int.group(1).replace('\\"', '"'), "privacy_checked": True}
    return out or None


def extract_json_array(text: str) -> list[str] | None:
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    start, end = cleaned.find("["), cleaned.rfind("]")
    if 0 <= start < end:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return None


def _strip_reasoning_from_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "assistant" and "reasoning_content" in m:
            copy = dict(m)
            copy.pop("reasoning_content", None)
            out.append(copy)
        else:
            out.append(m)
    return out


def _flatten_image_parts_in_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Downgrade multimodal list content containing image_url parts into plain text for text-only models."""
    out: list[dict[str, Any]] = []
    changed = False
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("content"), list):
            out.append(m)
            continue
        has_img = any(
            isinstance(p, dict) and str(p.get("type") or "") in ("image_url", "input_image")
            for p in m["content"]
        )
        if not has_img:
            out.append(m)
            continue
        txt_parts: list[str] = []
        img_count = 0
        for p in m["content"]:
            if not isinstance(p, dict):
                continue
            ptype = str(p.get("type") or "")
            if ptype == "text":
                t = str(p.get("text") or "")
                if t:
                    txt_parts.append(t)
            elif ptype in ("image_url", "input_image"):
                img_count += 1
        note = f"[已省略 {img_count} 张附带图片：当前模型为纯文本模式，请依据文字上下文或历史视觉存根理解]"
        txt_parts.append(note)
        copy = dict(m)
        copy["content"] = "\n".join(txt_parts)
        out.append(copy)
        changed = True
    return out, changed


def _map_openai_effort(effort: str) -> str | None:
    low = str(effort or "").strip().lower()
    if low in ("", "none"):
        return None
    if low in ("minimal", "low"):
        return "low"
    if low == "medium":
        return "medium"
    if low in ("high", "max", "xhigh", "ultra"):
        return "high"
    return None


def _prepare_chat_payload(
    provider: ProviderConfig,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    if provider.reasoning_compatibility is not None:
        encoded_msgs = encode_reasoning_messages(messages, provider.reasoning_compatibility)
    elif provider.is_strict_no_reasoning_back_host():
        encoded_msgs = _strip_reasoning_from_messages(messages)
    else:
        encoded_msgs = messages
    if not provider.effective_supports_vision():
        encoded_msgs, _ = _flatten_image_parts_in_messages(encoded_msgs)

    payload: dict[str, Any] = {
        **(provider.parameters or {}),
        "model": provider.model,
        "stream": False,
        "messages": encoded_msgs,
    }

    # 1. Reasoning effort dialect adaptation
    effort_mode = provider.effective_reasoning_effort_mode()
    eff_val = reasoning_effort if reasoning_effort is not None else payload.get("reasoning_effort")
    eff_str = str(eff_val).strip().lower() if eff_val is not None else ""
    if effort_mode == "omit":
        payload.pop("reasoning_effort", None)
    elif effort_mode == "qwen":
        payload.pop("reasoning_effort", None)
        if eff_str:
            payload["enable_thinking"] = eff_str != "none"
    elif effort_mode == "openai":
        payload.pop("reasoning_effort", None)
        mapped = _map_openai_effort(eff_str)
        if mapped:
            payload["reasoning_effort"] = mapped
    else:  # raw
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort

    # 2. Sampling parameters (temperature / top_p)
    sampling_mode = provider.effective_sampling_params_mode()
    if sampling_mode == "omit":
        payload.pop("temperature", None)
        payload.pop("top_p", None)
    else:
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p
        # Anthropic / Claude compatible endpoints often reject sending both temperature and top_p together
        if provider.is_claude_model() and "temperature" in payload and "top_p" in payload:
            payload.pop("top_p", None)

    # 3. Token limit field name (max_tokens vs max_completion_tokens)
    tok_field = provider.effective_max_tokens_field()
    if tok_field == "max_completion_tokens":
        effective_mt = max_tokens if max_tokens is not None else payload.pop("max_tokens", None)
        payload.pop("max_tokens", None)
        if effective_mt is not None:
            payload["max_completion_tokens"] = effective_mt
    else:
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if response_format:
        payload["response_format"] = response_format
    return payload


def _build_400_compat_retry_payload(payload: dict[str, Any], raw_err_msg: str) -> dict[str, Any] | None:
    """One-shot self-healing fallback when an unknown gateway rejects optional dialect fields with HTTP 400."""
    low = str(raw_err_msg or "").lower()
    if not low:
        return None
    next_payload = dict(payload)
    mutated = False

    if "reasoning_effort" in low and "reasoning_effort" in next_payload:
        next_payload.pop("reasoning_effort", None)
        mutated = True
    if "enable_thinking" in low and "enable_thinking" in next_payload:
        next_payload.pop("enable_thinking", None)
        mutated = True
    if "max_completion_tokens" in low and "max_tokens" in next_payload:
        next_payload["max_completion_tokens"] = next_payload.pop("max_tokens")
        mutated = True
    if ("temperature" in low or "top_p" in low) and ("temperature" in next_payload or "top_p" in next_payload):
        if any(k in low for k in ("both", "either", "cannot specify", "not both")) and "top_p" in next_payload:
            next_payload.pop("top_p", None)
            mutated = True
        else:
            if "temperature" in low and "temperature" in next_payload:
                next_payload.pop("temperature", None)
                mutated = True
            if "top_p" in low and "top_p" in next_payload:
                next_payload.pop("top_p", None)
                mutated = True
    if (
        "reasoning_content" in low
        and not any(k in low for k in ("missing", "passed back", "must", "required"))
        and isinstance(next_payload.get("messages"), list)
    ):
        stripped = _strip_reasoning_from_messages(next_payload["messages"])
        if stripped != next_payload["messages"]:
            next_payload["messages"] = stripped
            mutated = True
    if (
        any(k in low for k in ("image_url", "vision", "multimodal", "does not support image", "not support image"))
        and isinstance(next_payload.get("messages"), list)
    ):
        flattened, img_changed = _flatten_image_parts_in_messages(next_payload["messages"])
        if img_changed:
            next_payload["messages"] = flattened
            mutated = True

    return next_payload if mutated else None


class LLMGateway:
    """OpenAI-compatible async gateway with connection pooling, timeout/proxy support and secret-safe errors."""

    def __init__(self) -> None:
        self._clients: dict[tuple[str, float, int], httpx.AsyncClient] = {}

    def _borrow_client(self, client_kwargs: dict[str, Any]) -> tuple[httpx.AsyncClient, bool]:
        """Reuse persistent AsyncClient per (proxy, timeout, loop) unless AsyncClient is monkeypatched."""
        if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            return httpx.AsyncClient(**client_kwargs), True
        loop_id = id(asyncio.get_running_loop())
        key = (
            str(client_kwargs.get("proxy") or ""),
            float(client_kwargs.get("timeout") or 60.0),
            loop_id,
        )
        # Drop clients tied to closed loops or already closed before checking/creating
        stale = [k for k, c in self._clients.items() if getattr(c, "is_closed", False) or k[2] != loop_id]
        for k in stale:
            self._clients.pop(k, None)
        client = self._clients.get(key)
        if client is None or getattr(client, "is_closed", False):
            client = httpx.AsyncClient(**client_kwargs)
            self._clients[key] = client
        return client, False

    async def close(self) -> None:
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            try:
                if not getattr(client, "is_closed", False):
                    await client.aclose()
            except Exception:
                pass

    async def list_models(
        self,
        base_url: str,
        api_key: str = "",
        proxy_url: str = "",
        timeout_seconds: float = 15.0,
    ) -> list[str]:
        clean_base = (base_url or "").strip().rstrip("/")
        if not clean_base:
            raise LLMError("请先填写 API Base URL", status=400)
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        client_kwargs: dict[str, Any] = {
            "timeout": float(timeout_seconds or 15.0),
            # 系统代理环境变量（尤其是 no_proxy 里的 [::1]）会让 httpx 在构造期就抛
            # InvalidURL；这里只认显式配置的代理，绝不读取环境变量。
            "trust_env": False,
        }
        clean_proxy = normalize_proxy_url(proxy_url)
        if clean_proxy:
            client_kwargs["proxy"] = clean_proxy

        candidates = [clean_base + "/models"]
        if not clean_base.endswith("/v1"):
            candidates.append(clean_base + "/v1/models")

        last_err: Exception | None = None
        try:
            client, should_close = self._borrow_client(client_kwargs)
        except Exception as exc:
            raise LLMError(f"HTTP 客户端初始化失败（检查代理设置）：{str(exc)[:160]}", status=400) from exc

        async def _probe_models(c: httpx.AsyncClient) -> list[str]:
            nonlocal last_err
            for url in candidates:
                try:
                    resp = await c.get(url, headers=headers)
                except httpx.TimeoutException:
                    last_err = LLMError("拉取模型列表超时", status=504)
                    continue
                except httpx.HTTPError as exc:
                    err_txt = str(exc).replace(api_key, "***") if api_key else str(exc)
                    last_err = LLMError(f"网络请求失败：{err_txt[:160]}", status=502)
                    continue
                try:
                    body = resp.json()
                except Exception:
                    body = {}
                if resp.status_code >= 400:
                    last_err = LLMError(_sanitize_error_message(resp.status_code, body, api_key), status=resp.status_code)
                    continue
                raw_list = body.get("data") if isinstance(body, dict) else None
                if not isinstance(raw_list, list) and isinstance(body, dict):
                    raw_list = body.get("models")
                if not isinstance(raw_list, list):
                    last_err = LLMError("接口未返回标准模型列表", status=502)
                    continue
                ids: list[str] = []
                seen: set[str] = set()
                for item in raw_list:
                    mid = str(item.get("id") or item.get("name") or "") if isinstance(item, dict) else str(item or "")
                    mid = mid.strip()
                    if mid and mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
                return sorted(ids)
            if last_err:
                raise last_err
            return []

        if should_close:
            async with client:
                return await _probe_models(client)
        return await _probe_models(client)

    async def chat_completion(
        self,
        provider: ProviderConfig,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        if not provider.base_url or not provider.model:
            raise LLMError(f"模型配置不完整: {provider.id}", status=400)
        if not provider.api_key:
            raise LLMError(f"模型 {provider.name or provider.id} 未配置 API Key", status=400)

        url = provider.base_url.rstrip("/") + "/chat/completions"
        payload = _prepare_chat_payload(
            provider,
            messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            response_format=response_format,
            reasoning_effort=reasoning_effort,
        )

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {provider.api_key}",
        }
        client_kwargs: dict[str, Any] = {
            "timeout": float(provider.timeout_seconds or 60.0),
            # 见 list_models 里的说明：只认显式代理，忽略系统代理环境变量。
            "trust_env": False,
        }
        clean_proxy = normalize_proxy_url(provider.proxy_url)
        if clean_proxy:
            client_kwargs["proxy"] = clean_proxy

        t0 = time.perf_counter()
        try:
            client, should_close = self._borrow_client(client_kwargs)
        except Exception as exc:
            raise LLMError(
                f"模型 [{provider.id}] 的 HTTP 客户端初始化失败（多为代理地址格式不对）：{str(exc)[:160]}",
                status=400,
            ) from exc

        async def _send_chat(c: httpx.AsyncClient, body_payload: dict[str, Any]) -> Any:
            try:
                return await c.post(url, headers=headers, json=body_payload)
            except httpx.TimeoutException as exc:
                raise LLMError("模型请求超时", status=504) from exc
            except httpx.HTTPError as exc:
                err_txt = str(exc).replace(provider.api_key, "***")
                raise LLMError(f"模型网络请求失败：{err_txt[:180]}", status=502) from exc

        async def _send_with_compat_retry(c: httpx.AsyncClient) -> tuple[Any, Any]:
            r = await _send_chat(c, payload)
            try:
                b = r.json()
            except Exception:
                b = {}
            if r.status_code == 400:
                err_obj = b.get("error") if isinstance(b, dict) else {}
                raw_err = str(err_obj.get("message", "") if isinstance(err_obj, dict) else b)[:1024]
                retry_payload = _build_400_compat_retry_payload(payload, raw_err)
                if retry_payload is not None:
                    r2 = await _send_chat(c, retry_payload)
                    try:
                        b2 = r2.json()
                    except Exception:
                        b2 = {}
                    return r2, b2
            return r, b

        if should_close:
            async with client:
                resp, body = await _send_with_compat_retry(client)
        else:
            resp, body = await _send_with_compat_retry(client)

        latency_ms = int((time.perf_counter() - t0) * 1000)

        if resp.status_code >= 400:
            raise LLMError(_sanitize_error_message(resp.status_code, body, provider.api_key), status=resp.status_code)

        choices = body.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise LLMError("模型未返回 choices", status=502)

        msg = choices[0].get("message") or {}
        finish_reason = str(choices[0].get("finish_reason") or "")
        content = msg.get("content") or ""
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))

        r_field = (
            provider.reasoning_compatibility.response_field
            if provider.reasoning_compatibility and provider.reasoning_compatibility.response_field
            else "reasoning_content"
        )
        reasoning = msg.get(r_field) if isinstance(msg.get(r_field), str) else None
        if reasoning is None and isinstance(msg.get("reasoning"), str):
            reasoning = msg.get("reasoning")

        # 截断防泄：本地中继在 finish_reason=length 时会把 reasoning_content 复制进 content，
        # 直接进聊天就是"把内心思考念出来"。截断 + 与思考完全同文/开口即 CoT 的一律置空。
        content = str(content)
        cot_guard_tripped = False
        if finish_reason == "length" and content.strip():
            if reasoning and content.strip() == reasoning.strip():
                content = ""
                cot_guard_tripped = True
            elif looks_like_cot_leak(content):
                content = ""
                cot_guard_tripped = True

        parsed_tools: list[LLMToolCall] = []
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            raw_args = str(fn.get("arguments") or "")
            parse_err = ""
            if not raw_args.strip():
                args_obj = {}
            else:
                try:
                    args_obj = json.loads(raw_args)
                    if not isinstance(args_obj, dict):
                        args_obj = {}
                        parse_err = "arguments 必须是 JSON 对象"
                except Exception as exc:
                    args_obj = {}
                    parse_err = f"{type(exc).__name__}: {str(exc)[:100]}"
            parsed_tools.append(
                LLMToolCall(
                    id=str(tc.get("id") or f"call_{len(parsed_tools)}"),
                    name=str(fn.get("name") or ""),
                    arguments=args_obj,
                    raw_arguments=raw_args,
                    args_parse_error=parse_err,
                )
            )

        usage = body.get("usage") or {}
        pt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached_tokens = int(
            (pt_details or {}).get("cached_tokens")
            or usage.get("prompt_cache_hit_tokens")
            or 0
        )
        return LLMResponse(
            content=content,
            reasoning_content=reasoning,
            finish_reason=finish_reason,
            cot_guard_tripped=cot_guard_tripped,
            tool_calls=parsed_tools,
            raw_message=msg,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            cached_tokens=cached_tokens,
            latency_ms=latency_ms,
        )
