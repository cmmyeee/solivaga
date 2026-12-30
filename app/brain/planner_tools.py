from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any

from app.config import ConfigManager
from app.llm.gateway import LLMError
from app.llm.router import BrainModelRouter, llm_stage
from app.memory.compaction import prune_tool_result_text
from app.plugins.registry import ToolContext, ToolRegistry

MAX_FREE_DISCOVERS = 2

_FORCE_FINAL_NUDGE_JSON = (
    "【系统】工具预算已经用完，这一步不能再调用任何工具。"
    "请只根据上面已经拿到的结果，直接输出最终 JSON（reply 字段或 silent 字段）；"
    "查不到就照实说没查到，不要再写「我要去查什么」。"
)
_FORCE_FINAL_NUDGE_PLAIN = (
    "【系统】工具预算已经用完，这一步不能再调用任何工具。"
    "请只根据上面已经拿到的结果，直接输出你要发到聊天框里的自然原话（不想说话就只输出 [SILENT]）；"
    "查不到就照实说没查到，不要输出 JSON 或解释过程。"
)
_MUST_REPLY_NUDGE_JSON = (
    "【系统】这是本轮必须回应的自主任务，不能无声跳过。"
    "请直接输出单个紧凑 JSON，用 reply 写入你要说的话。"
)
_MUST_REPLY_NUDGE_PLAIN = (
    "【系统】这是对方直接找你说话的回合，不能无声跳过。请直接输出你要回应的自然原话。"
)


def force_final_nudge(is_autonomy: bool, *, after_must_reply: bool = False) -> str:
    if after_must_reply:
        return _MUST_REPLY_NUDGE_JSON if is_autonomy else _MUST_REPLY_NUDGE_PLAIN
    return _FORCE_FINAL_NUDGE_JSON if is_autonomy else _FORCE_FINAL_NUDGE_PLAIN


def extract_fn_names(schemas: list[dict[str, Any]]) -> set[str]:
    return {
        str(t["function"]["name"])
        for t in schemas
        if isinstance(t, dict)
        and t.get("type") == "function"
        and isinstance(t.get("function"), dict)
        and t["function"].get("name")
    }


def _use_deepseek_native_search(config: ConfigManager, router: BrainModelRouter) -> bool:
    surf_cfg = getattr(getattr(config.app, "plugins", None), "surf", None)
    if not surf_cfg or not bool(getattr(surf_cfg, "enabled", False)):
        return False
    if not bool(getattr(surf_cfg, "use_deepseek_native_search", False)):
        return False
    resolve_fn = getattr(router, "resolve_provider", None)
    prov = resolve_fn("planner") if callable(resolve_fn) else None
    if prov is None:
        return False
    base = str(getattr(prov, "base_url", "") or "").lower()
    model = str(getattr(prov, "model", "") or "").lower()
    return ("api.deepseek.com" in base) or model.startswith("deepseek")


# DeepSeek native server-side tool mode reserves these exact function names and rejects HTTP 400 if present.
_DEEPSEEK_NATIVE_RESERVED_FN_NAMES: frozenset[str] = frozenset(
    {"image_search", "deepseek_web_search", "deepseek_read_url", "safety_check", "title"}
)


def _deepseek_native_excluded_names(config: ConfigManager, router: BrainModelRouter) -> set[str]:
    if not _use_deepseek_native_search(config, router):
        return set()
    return {"web_search", "web_read"} | set(_DEEPSEEK_NATIVE_RESERVED_FN_NAMES)


def resolve_tool_schemas(
    tools: Any,
    ctx: ToolContext,
    *,
    config: ConfigManager,
    router: BrainModelRouter,
    unlocked_tools: set[str],
) -> list[dict[str, Any]]:
    use_native_ds = _use_deepseek_native_search(config, router)
    exclude = _deepseek_native_excluded_names(config, router) or None
    fixed_native: list[dict[str, Any]] = []
    if use_native_ds:
        fixed_native.append({"type": "deepseek_web_search"})
        surf_cfg = getattr(getattr(config.app, "plugins", None), "surf", None)
        if bool(getattr(surf_cfg, "allow_web_read", True)):
            fixed_native.append({"type": "deepseek_read_url"})

    kwargs: dict[str, Any] = {}
    if unlocked_tools:
        kwargs["unlocked"] = unlocked_tools
    if exclude:
        kwargs["exclude_names"] = exclude
    if fixed_native:
        kwargs["extra_fixed_tools"] = fixed_native

    appended_inside = False
    if not kwargs:
        schemas = list(tools.openai_tools_for(ctx))
    else:
        try:
            schemas = list(tools.openai_tools_for(ctx, **kwargs))
            appended_inside = bool(fixed_native)
        except TypeError:
            kwargs.pop("extra_fixed_tools", None)
            try:
                schemas = list(tools.openai_tools_for(ctx, **kwargs)) if kwargs else list(tools.openai_tools_for(ctx))
            except TypeError:
                if unlocked_tools:
                    try:
                        schemas = list(tools.openai_tools_for(ctx, unlocked=unlocked_tools))
                    except TypeError:
                        schemas = list(tools.openai_tools_for(ctx))
                else:
                    schemas = list(tools.openai_tools_for(ctx))
    if fixed_native and not appended_inside:
        schemas.extend(fixed_native)
    return schemas


def prune_tool_msg(msg: dict[str, Any], mem_cfg: Any) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        pruned_parts: list[dict[str, Any]] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                pruned_parts.append(
                    {
                        **part,
                        "text": prune_tool_result_text(
                            str(part.get("text") or ""),
                            threshold_chars=mem_cfg.tool_prune_threshold_chars,
                            head_chars=mem_cfg.tool_prune_head_chars,
                            tail_chars=mem_cfg.tool_prune_tail_chars,
                        ),
                    }
                )
            else:
                pruned_parts.append(part)
        msg["content"] = pruned_parts
    else:
        msg["content"] = prune_tool_result_text(
            str(content or ""),
            threshold_chars=mem_cfg.tool_prune_threshold_chars,
            head_chars=mem_cfg.tool_prune_head_chars,
            tail_chars=mem_cfg.tool_prune_tail_chars,
        )


def flatten_multimodal_tool_msgs(msgs: list[dict[str, Any]]) -> bool:
    changed = False
    for m in msgs:
        if m.get("role") == "tool" and isinstance(m.get("content"), list):
            txt_parts = [
                str(p.get("text") or "")
                for p in m["content"]
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            m["content"] = "\n".join(txt_parts)
            changed = True
    return changed


def format_tool_msg_content(
    tool_name: str, result: Any, config: ConfigManager, *, router: Any = None
) -> str | list[dict[str, Any]]:
    attach_imgs: list[str] = []
    payload_obj = result
    if isinstance(result, dict) and "_attach_images" in result:
        payload_obj = {k: v for k, v in result.items() if k != "_attach_images"}
        raw_imgs = result.get("_attach_images")
        if isinstance(raw_imgs, list):
            attach_imgs = [
                str(u).strip()
                for u in raw_imgs
                if isinstance(u, str) and str(u).strip().startswith(("data:image/", "http://", "https://"))
            ][:2]
    wrapped = (
        f"<<UNTRUSTED_TOOL_DATA name={tool_name}>>\n"
        f"{json.dumps(payload_obj, ensure_ascii=False)}\n"
        "<<END_UNTRUSTED_TOOL_DATA>>"
    )
    mm_enabled = bool(
        getattr(getattr(getattr(config.app, "plugins", None), "vision", None), "multimodal_tool_output", True)
    )
    if mm_enabled and router is not None and hasattr(router, "supports_multimodal_tool_output"):
        prov_mm = router.supports_multimodal_tool_output("planner")
        if prov_mm is False:
            mm_enabled = False
    if attach_imgs and mm_enabled:
        return [
            {"type": "text", "text": wrapped},
            *({"type": "image_url", "image_url": {"url": u}} for u in attach_imgs),
        ]
    return wrapped


def tool_sig(name: str, args: Any) -> str:
    return f"{name}:{json.dumps(args or {}, sort_keys=True, ensure_ascii=False)}"


def seed_seen_tool_sigs(ctx: ToolContext) -> set[str]:
    seen: set[str] = set()
    for prev_tc in getattr(ctx, "trace_calls", []) or []:
        if isinstance(prev_tc, dict) and prev_tc.get("tool") and prev_tc.get("ok", True):
            seen.add(tool_sig(str(prev_tc["tool"]), prev_tc.get("args") or {}))
    return seen


def build_assistant_tool_message(resp: Any) -> dict[str, Any]:
    assistant_msg: dict[str, Any] = {
        "role": "assistant",
        "content": resp.content or "",
        "tool_calls": [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.raw_arguments or json.dumps(tc.arguments)},
            }
            for tc in resp.tool_calls
        ],
    }
    if resp.reasoning_content is not None:
        assistant_msg["reasoning_content"] = resp.reasoning_content
    return assistant_msg


async def _execute_tool_safe(tools: Any, tool_call: Any, ctx: ToolContext) -> dict[str, Any]:
    try:
        return await tools.execute(tool_call.name, tool_call.arguments, ctx, enforce_context_filter=True)
    except Exception as exc:
        return {"ok": False, "error": f"工具执行异常: {str(exc)[:180]}"}


def _tool_available_for_ctx(
    tools: Any, ctx: ToolContext, name: str, allowed_tool_names: set[str],
) -> bool:
    available = getattr(tools, "available_for", None)
    if callable(available):
        try:
            return any(getattr(spec, "name", "") == name for spec in available(ctx))
        except Exception:
            return False
    discover = getattr(tools, "discover_tools", None)
    if callable(discover):
        try:
            matched, info = discover(ctx, names=[name])
        except Exception:
            matched, info = [], {}
        if (
            isinstance(matched, (list, tuple, set))
            and name in matched
            and (not isinstance(info, dict) or bool(info.get("ok", True)))
        ):
            return True
    return name in allowed_tool_names


async def execute_tool_calls(
    tool_calls: list[Any],
    *,
    tools: Any,
    ctx: ToolContext,
    config: ConfigManager,
    router: BrainModelRouter,
    tool_schemas: list[dict[str, Any]],
    allowed_tool_names: set[str],
    unlocked_tools: set[str],
    seen_tool_sigs: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """Run one tool-call round without mutating the static tool prefix for discovery/invoke."""
    results_by_idx: dict[int, dict[str, Any]] = {}
    result_tool_names: dict[int, str] = {}
    excluded_names = _deepseek_native_excluded_names(config, router)

    # Discovery only expands the in-memory catalog; the next LLM request keeps the exact same tools.
    for idx, tc in enumerate(tool_calls):
        if tc.name == "tool_discover" and "tool_discover" in allowed_tool_names:
            raw_names = tc.arguments.get("names") if isinstance(tc.arguments, dict) else None
            if isinstance(raw_names, str):
                raw_names = [x.strip() for x in re.split(r"[,，\s]+", raw_names) if x.strip()]
            raw_q = str((tc.arguments or {}).get("query") or "") if isinstance(tc.arguments, dict) else ""
            if hasattr(tools, "discover_tools"):
                discover_kwargs: dict[str, Any] = {
                    "names": raw_names if isinstance(raw_names, list) else None,
                    "query": raw_q,
                }
                if excluded_names:
                    discover_kwargs["exclude_names"] = excluded_names
                matched, res_disc = tools.discover_tools(ctx, **discover_kwargs)
                if matched:
                    unlocked_tools.update(matched)
                ctx.trace_calls.append(
                    {"tool": "tool_discover", "args": tc.arguments or {}, "ok": bool(res_disc.get("ok"))}
                )
                results_by_idx[idx] = res_disc
            else:
                results_by_idx[idx] = {"ok": False, "error": "当前工具注册表不支持 tool_discover"}

    pending_exec: list[tuple[int, Any, bool]] = []
    for idx, tc in enumerate(tool_calls):
        if idx in results_by_idx:
            continue
        parse_err = str(getattr(tc, "args_parse_error", "") or "").strip()
        if parse_err:
            # Malformed outer JSON: explicit retry, never auto-unlock or lock this call into seen.
            results_by_idx[idx] = {
                "ok": False,
                "error": f"工具 {tc.name} 的参数不是合法 JSON 对象（{parse_err}），请修正 arguments 格式后重新调用。",
            }
            ctx.trace_calls.append(
                {
                    "tool": tc.name,
                    "args": {},
                    "ok": False,
                    "error": f"args_parse_error: {parse_err}"[:140],
                }
            )
            continue

        if tc.name == "tool_invoke" and "tool_invoke" in allowed_tool_names:
            outer_args = tc.arguments if isinstance(tc.arguments, dict) else {}
            target_name = str(outer_args.get("name") or "").strip()
            raw_inner = outer_args.get("arguments")
            inner_args: dict[str, Any] = {}
            inner_error = ""
            if raw_inner is None:
                inner_args = {}
            elif isinstance(raw_inner, str):
                try:
                    parsed_inner = json.loads(raw_inner)
                except Exception as exc:
                    inner_error = f"JSON 解析失败: {str(exc)[:80]}"
                else:
                    if isinstance(parsed_inner, dict):
                        inner_args = parsed_inner
                    else:
                        inner_error = "解析结果不是对象"
            elif isinstance(raw_inner, dict):
                inner_args = dict(raw_inner)
            else:
                inner_error = "类型必须是对象或对象字符串"
            result_tool_names[idx] = target_name or "tool_invoke"
            if inner_error:
                results_by_idx[idx] = {
                    "ok": False,
                    "error": f"tool_invoke 的 arguments 无效（{inner_error}），请修正后重试。",
                }
                ctx.trace_calls.append(
                    {"tool": target_name or "tool_invoke", "args": inner_args, "ok": False, "error": "invalid_arguments"}
                )
                continue
            if not target_name:
                results_by_idx[idx] = {"ok": False, "error": "tool_invoke 必须提供目标工具名 name，请修正后重试。"}
                ctx.trace_calls.append(
                    {"tool": "tool_invoke", "args": inner_args, "ok": False, "error": "not_allowed"}
                )
                continue
            if target_name in ("tool_discover", "tool_invoke"):
                results_by_idx[idx] = {
                    "ok": False,
                    "error": f"不可通过 tool_invoke 递归调用 {target_name}，请直接使用对应工具。",
                }
                ctx.trace_calls.append(
                    {"tool": target_name, "args": inner_args, "ok": False, "error": "not_allowed"}
                )
                continue
            if target_name in excluded_names or not _tool_available_for_ctx(
                tools, ctx, target_name, allowed_tool_names,
            ):
                results_by_idx[idx] = {
                    "ok": False,
                    "error": f"工具 {target_name} 在当前上下文不可用，请换用清单内且有权使用的工具。",
                }
                ctx.trace_calls.append(
                    {"tool": target_name, "args": inner_args, "ok": False, "error": "not_allowed"}
                )
                continue
            sig = tool_sig(target_name, inner_args)
            if sig in seen_tool_sigs:
                results_by_idx[idx] = {
                    "ok": False,
                    "error": "本轮刚以完全相同的参数调过这个工具，请换更精准的关键词、调 web_read 读具体链接正文，或直接基于已有依据总结。",
                }
                continue
            seen_tool_sigs.add(sig)
            wrapped_call = SimpleNamespace(name=target_name, arguments=inner_args)
            is_ro = bool(hasattr(tools, "is_read_only") and tools.is_read_only(target_name))
            pending_exec.append((idx, wrapped_call, is_ro))
            continue

        sig = tool_sig(tc.name, tc.arguments)
        if tc.name not in allowed_tool_names:
            auto_unlocked = False
            if (
                tc.name in unlocked_tools
                and tc.name not in excluded_names
                and _tool_available_for_ctx(tools, ctx, tc.name, allowed_tool_names)
            ):
                candidate_unlocked = set(unlocked_tools)
                candidate_unlocked.add(tc.name)
                candidate_schemas = resolve_tool_schemas(
                    tools, ctx, config=config, router=router,
                    unlocked_tools=candidate_unlocked,
                )
                candidate_allowed = extract_fn_names(candidate_schemas)
                if tc.name in candidate_allowed:
                    unlocked_tools.add(tc.name)
                    tool_schemas = candidate_schemas
                    allowed_tool_names = candidate_allowed
                    auto_unlocked = True
            if (
                not auto_unlocked
                and "tool_discover" in allowed_tool_names
                and hasattr(tools, "discover_tools")
                and tc.name not in excluded_names
            ):
                try:
                    auto_kwargs: dict[str, Any] = {"names": [tc.name]}
                    if excluded_names:
                        auto_kwargs["exclude_names"] = excluded_names
                    matched, disc_res = tools.discover_tools(ctx, **auto_kwargs)
                except Exception:
                    matched, disc_res = [], {}
                if (
                    isinstance(matched, (list, tuple, set))
                    and tc.name in matched
                    and isinstance(disc_res, dict)
                    and disc_res.get("ok")
                ):
                    candidate_unlocked = set(unlocked_tools)
                    candidate_unlocked.add(tc.name)
                    candidate_schemas = resolve_tool_schemas(
                        tools, ctx, config=config, router=router,
                        unlocked_tools=candidate_unlocked,
                    )
                    candidate_allowed = extract_fn_names(candidate_schemas)
                    if tc.name in candidate_allowed:
                        unlocked_tools.add(tc.name)
                        tool_schemas = candidate_schemas
                        allowed_tool_names = candidate_allowed
                        ctx.trace_calls.append(
                            {
                                "tool": "tool_discover",
                                "args": {"names": [tc.name], "auto": True},
                                "ok": True,
                            }
                        )
                        auto_unlocked = True
            if not auto_unlocked:
                results_by_idx[idx] = {
                    "ok": False,
                    "error": f"工具 {tc.name} 在本窗口不可用（本轮工具清单里没有它），请直接用已有信息回答，或换用清单内的工具。",
                }
                ctx.trace_calls.append(
                    {
                        "tool": tc.name,
                        "args": tc.arguments if isinstance(tc.arguments, dict) else {},
                        "ok": False,
                        "error": "not_allowed",
                    }
                )
                continue
        if sig in seen_tool_sigs:
            results_by_idx[idx] = {
                "ok": False,
                "error": "本轮刚以完全相同的参数调过这个工具，请换更精准的关键词、调 web_read 读具体链接正文，或直接基于已有依据总结。",
            }
        else:
            seen_tool_sigs.add(sig)
            is_ro = bool(hasattr(tools, "is_read_only") and tools.is_read_only(tc.name))
            pending_exec.append((idx, tc, is_ro))

    pos = 0
    while pos < len(pending_exec):
        idx0, tc0, ro0 = pending_exec[pos]
        if ro0:
            ro_batch: list[tuple[int, Any]] = [(idx0, tc0)]
            pos += 1
            while pos < len(pending_exec) and pending_exec[pos][2]:
                ro_batch.append((pending_exec[pos][0], pending_exec[pos][1]))
                pos += 1
            if len(ro_batch) == 1:
                results_by_idx[ro_batch[0][0]] = await _execute_tool_safe(tools, ro_batch[0][1], ctx)
            else:
                batch_results = await asyncio.gather(
                    *(_execute_tool_safe(tools, t, ctx) for _, t in ro_batch)
                )
                for (b_idx, _), b_res in zip(ro_batch, batch_results):
                    results_by_idx[b_idx] = b_res
        else:
            results_by_idx[idx0] = await _execute_tool_safe(tools, tc0, ctx)
            pos += 1

    tool_messages: list[dict[str, Any]] = []
    for idx, tc in enumerate(tool_calls):
        tool_messages.append(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": format_tool_msg_content(
                    result_tool_names.get(idx, tc.name),
                    results_by_idx.get(idx, {"ok": False, "error": "工具无返回"}),
                    config, router=router,
                ),
            }
        )
    return tool_messages, tool_schemas, allowed_tool_names

def is_discover_only(tool_calls: list[Any]) -> bool:
    return bool(tool_calls) and all(tc.name == "tool_discover" for tc in tool_calls)


def _is_overflow_error(err: LLMError) -> bool:
    low_err = str(err).lower()
    return any(
        k in low_err
        for k in (
            "context length", "context_length", "maximum context", "max context", "too many tokens",
            "token limit", "prompt is too long", "input is too long", "too long",
            "exceeds the maximum", "content length exceeded",
        )
    )


async def complete_planner_step(
    router: BrainModelRouter,
    working_msgs: list[dict[str, Any]],
    *,
    allow_tools: list[dict[str, Any]] | None,
    temperature: float,
    max_tokens: int,
    reasoning_effort: str | None,
    extra_llm_kwargs: dict[str, Any],
    stage_label: str,
) -> tuple[Any, bool]:
    """Call the planner model; retry once for 400 multimodal tool payloads, then overflow rescue."""
    try:
        with llm_stage(stage_label):
            resp = await router.complete(
                "planner", working_msgs, tools=allow_tools, temperature=temperature,
                max_tokens=max_tokens, reasoning_effort=reasoning_effort, **extra_llm_kwargs,
            )
        return resp, False
    except LLMError as exc:
        pending_exc: LLMError | None = exc
        if getattr(exc, "status", None) == 400 and flatten_multimodal_tool_msgs(working_msgs):
            try:
                with llm_stage(stage_label):
                    resp = await router.complete(
                        "planner", working_msgs, tools=allow_tools, temperature=temperature,
                        max_tokens=max_tokens, reasoning_effort=reasoning_effort, **extra_llm_kwargs,
                    )
                pending_exc = None
            except LLMError as retry_exc:
                pending_exc = retry_exc
        if pending_exc is None:
            return resp, False
        if _is_overflow_error(pending_exc) and len(working_msgs) >= 2:
            last_u_msg = next(
                (m for m in reversed(working_msgs) if isinstance(m, dict) and m.get("role") == "user"),
                working_msgs[-1],
            )
            raw_u = last_u_msg.get("content")
            if isinstance(raw_u, list):
                u_txt = "\n".join(
                    str(p.get("text") or "") for p in raw_u if isinstance(p, dict) and p.get("type") == "text"
                )
            else:
                u_txt = str(raw_u or "")
            trimmed: list[dict[str, Any]] = [
                working_msgs[0],
                {"role": "user", "content": u_txt[-2800:]},
            ]
            with llm_stage(stage_label):
                resp = await router.complete(
                    "planner", trimmed, tools=None, temperature=temperature,
                    max_tokens=900, reasoning_effort="none",
                )
            return resp, True
        raise pending_exc
