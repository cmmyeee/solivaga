from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

from app.brain.planner_parser import (
    ParseEnvironment,
    _dumps_capped_trace,
    looks_structured_leak,
    parse_autonomy_json_output,
    parse_plain_chat_output,
)
from app.brain.planner_tools import (
    MAX_FREE_DISCOVERS,
    build_assistant_tool_message,
    complete_planner_step,
    execute_tool_calls,
    extract_fn_names,
    force_final_nudge,
    is_discover_only,
    prune_tool_msg,
    resolve_tool_schemas,
    seed_seen_tool_sigs,
)
from app.config import ConfigManager
from app.llm.router import BrainModelRouter, llm_stage
from app.plugins.registry import ToolContext, ToolRegistry
from app.schemas import PlannerDecision

logger = logging.getLogger(__name__)

__all__ = ["CognitivePlanner", "planner_step_effort", "looks_structured_leak", "_dumps_capped_trace"]

# Fallback target-person semantics (not an effort heuristic): direct contacts get attribution.
_DIRECT_TRIGGERS = frozenset({"at_mention", "private_dm", "web_chat"})
_VALID_EFFORTS = frozenset({"none", "low", "high", "max"})


def planner_step_effort(
    ctx: ToolContext,
    step: int,
    messages: list[dict[str, Any]] | None = None,
    *,
    config: Any = None,
) -> str | None:
    """Planner 单步思考强度：完全尊重用户配置，不再靠代码硬猜场景或暗中降档。

    - 自主探索（autonomy:self）：读取 autonomy.explore_reasoning_effort；留空返回 None（跟随 models.yaml 默认），
      后续工具续轮也不再偷偷降为 low。
    - 常规对话：读取 heartflow.planner_reasoning_effort；留空返回 None（跟随 models.yaml 主脑配置默认）。
    """
    app_cfg = getattr(config, "app", None)
    if getattr(ctx, "stream_id", "") == "autonomy:self":
        raw = str(getattr(getattr(app_cfg, "autonomy", None), "explore_reasoning_effort", "") or "").strip().lower()
        return raw if raw in _VALID_EFFORTS else None
    raw = str(getattr(getattr(app_cfg, "heartflow", None), "planner_reasoning_effort", "") or "").strip().lower()
    return raw if raw in _VALID_EFFORTS else None


def _is_json_object(raw_text: str) -> bool:
    try:
        return isinstance(json.loads(str(raw_text or "").strip()), dict)
    except (TypeError, ValueError):
        return False


def _should_try_cot_rescue(
    *, raw_content: str, rc_text: str, allow_tools: Any, cot_rescued: bool
) -> bool:
    if cot_rescued:
        return False
    if not raw_content and rc_text:
        return True
    return bool(
        allow_tools is None
        and raw_content
        and looks_structured_leak(raw_content)
        and not _is_json_object(raw_content)
    )


def _cot_rescue_prompt(is_autonomy: bool, rc_tail: str) -> str:
    if is_autonomy:
        return (
            "【系统】你刚才思考超时用光了输出额度，还没来得及吐出最终 JSON。"
            "请不要再长篇推演，直接基于以下刚中断的思路结论立刻输出单个紧凑 JSON"
            '（确定要回就输出 {"reply":["..."]}，拿不准或想收手就输出 {"silent":true}）：\n'
            f"{rc_tail}"
        )
    return (
        "【系统】你刚才思考超时用光了输出额度，还没来得及发话。"
        "请不要再推演，直接基于以下刚中断的思路立刻输出你要发出去的自然原话（不想说就只输出 [SILENT]）：\n"
        f"{rc_tail}"
    )


async def _rescue_cot(
    router: BrainModelRouter,
    working_msgs: list[dict[str, Any]],
    *,
    is_autonomy: bool,
    rc_text: str,
    raw_content: str,
    temperature: float,
    extra_llm_kwargs: dict[str, Any],
    stage_label: str,
) -> Any | None:
    rc_tail = rc_text[-500:] if rc_text else raw_content[-300:]
    rescue_note = _cot_rescue_prompt(is_autonomy, rc_tail)
    try:
        with llm_stage(stage_label):
            rescued = await router.complete(
                "planner",
                [*working_msgs, {"role": "user", "content": rescue_note}],
                tools=None,
                temperature=temperature,
                max_tokens=1024,
                reasoning_effort="none",
                **extra_llm_kwargs,
            )
        return rescued if str(rescued.content or "").strip() else None
    except Exception as exc:  # pragma: no cover - defensive path
        logger.debug("planner CoT rescue failed: %s", exc)
        return None


def _make_parse_env(ctx: ToolContext) -> tuple[bool, ParseEnvironment]:
    raw_focus_mid = str(getattr(ctx, "focus_msg_id", "") or "").strip()
    fallback_reply_id = (
        raw_focus_mid
        if raw_focus_mid and not raw_focus_mid.startswith(("poke_", "self_", "manual_"))
        else None
    )
    auto_fallback_reply_id = None if bool(getattr(ctx, "focus_is_adjacent", False)) else fallback_reply_id
    is_autonomy = str(getattr(ctx, "stream_id", "") or "") == "autonomy:self"
    fallback_target_pid = (
        (str(getattr(ctx, "person_id", "") or "").strip() or None)
        if (str(getattr(ctx, "trigger_type", "") or "") in _DIRECT_TRIGGERS or raw_focus_mid)
        else None
    )
    env = ParseEnvironment.from_context(
        ctx,
        auto_fallback_reply_id=auto_fallback_reply_id,
        fallback_target_pid=fallback_target_pid,
    )
    return is_autonomy, env


def _sampling_settings(config: ConfigManager) -> tuple[float, dict[str, Any]]:
    raw_ptemp = getattr(config.app.heartflow, "planner_temperature", 1.0)
    planner_temp = max(0.0, min(1.5, float(1.0 if raw_ptemp is None else raw_ptemp)))
    raw_top_p = getattr(config.app.heartflow, "planner_top_p", None)
    extra_llm_kwargs: dict[str, Any] = {}
    if raw_top_p is not None:
        try:
            extra_llm_kwargs["top_p"] = max(0.05, min(1.0, float(raw_top_p)))
        except (TypeError, ValueError):
            pass
    return planner_temp, extra_llm_kwargs


class CognitivePlanner:
    """Runs multi-step transient tool loop on the main planner model and emits structured PlannerDecision."""

    def __init__(self, config: ConfigManager, router: BrainModelRouter, tools: ToolRegistry) -> None:
        self.config = config
        self.router = router
        self.tools = tools

    async def decide(
        self, messages: list[dict[str, Any]], ctx: ToolContext, *,
        force_must_reply: bool = False, trace_msgs_out: list[dict[str, Any]] | None = None,
    ) -> tuple[PlannerDecision, str]:
        if not self.router.is_ready("planner"):
            return PlannerDecision(action="silent", reason="planner_model_not_configured"), "未配置 planner 主模型"

        is_autonomy, parse_env = _make_parse_env(ctx)
        working_msgs = list(messages)
        start_msg_len = len(working_msgs)
        used_overflow_fallback = False
        unlocked_tools: set[str] = set()

        def _export_exchange(final_content: str) -> None:
            if trace_msgs_out is None or used_overflow_fallback:
                return
            trace_msgs_out.clear()
            trace_msgs_out.extend(working_msgs[start_msg_len:])
            trace_msgs_out.append({"role": "assistant", "content": str(final_content or "")})

        tool_schemas = resolve_tool_schemas(
            self.tools, ctx, config=self.config, router=self.router, unlocked_tools=unlocked_tools
        )
        allowed_tool_names = extract_fn_names(tool_schemas)
        max_steps = max(1, int(self.config.app.heartflow.max_planner_tool_steps))
        if ctx.chat_type == "group":
            max_steps = min(max_steps, 5)
        raw_last = ""
        must_reply_nudged = False
        seen_tool_sigs = seed_seen_tool_sigs(ctx)
        m_cfg = self.config.app.memory
        real_steps = 0
        free_discovers = 0
        max_iters = max_steps + MAX_FREE_DISCOVERS + 1
        final_nudge_sent = False
        cot_rescued = False
        last_reasoning_content = ""
        stage_label = "autonomy" if is_autonomy else "planner"

        for _ in range(max_iters):
            allow_tools = tool_schemas if real_steps < max_steps else None
            if real_steps >= max_steps and not final_nudge_sent:
                final_nudge_sent = True
                working_msgs.append({"role": "user", "content": force_final_nudge(is_autonomy)})
            for m in working_msgs:
                if m.get("role") == "tool":
                    prune_tool_msg(m, m_cfg)
            planner_temp, extra_llm_kwargs = _sampling_settings(self.config)
            resp, used_overflow = await complete_planner_step(
                self.router, working_msgs, allow_tools=allow_tools, temperature=planner_temp,
                max_tokens=6144, reasoning_effort=planner_step_effort(ctx, real_steps, messages, config=self.config),
                extra_llm_kwargs=extra_llm_kwargs, stage_label=stage_label, )
            used_overflow_fallback = used_overflow_fallback or used_overflow
            raw_last = resp.content
            step_rc = str(getattr(resp, "reasoning_content", "") or "").strip()
            if step_rc:
                last_reasoning_content = step_rc

            if resp.tool_calls:
                working_msgs.append(build_assistant_tool_message(resp))
                tool_messages, tool_schemas, allowed_tool_names = await execute_tool_calls(
                    resp.tool_calls, tools=self.tools, ctx=ctx, config=self.config, router=self.router,
                    tool_schemas=tool_schemas, allowed_tool_names=allowed_tool_names,
                    unlocked_tools=unlocked_tools, seen_tool_sigs=seen_tool_sigs, )
                working_msgs.extend(tool_messages)
                if is_discover_only(resp.tool_calls) and free_discovers < MAX_FREE_DISCOVERS:
                    free_discovers += 1
                else:
                    real_steps += 1
                continue

            real_steps += 1
            raw_content = str(resp.content or "").strip()
            rc_text = str(getattr(resp, "reasoning_content", "") or "").strip()
            if _should_try_cot_rescue(
                raw_content=raw_content, rc_text=rc_text, allow_tools=allow_tools, cot_rescued=cot_rescued
            ):
                cot_rescued = True
                rescued = await _rescue_cot(
                    self.router,
                    working_msgs,
                    is_autonomy=is_autonomy,
                    rc_text=rc_text,
                    raw_content=raw_content,
                    temperature=planner_temp,
                    extra_llm_kwargs=extra_llm_kwargs,
                    stage_label=stage_label,
                )
                if rescued is not None:
                    resp = rescued
                    raw_last = resp.content

            reply_env = replace(parse_env, reasoning_content=step_rc or last_reasoning_content)
            parse_result = (
                parse_autonomy_json_output(resp.content, reply_env)
                if is_autonomy
                else parse_plain_chat_output(resp.content, reply_env)
            )
            if parse_result.retryable and allow_tools is not None:
                continue
            if (
                parse_result.decision.action == "silent"
                and force_must_reply
                and not must_reply_nudged
                and real_steps <= max_steps
            ):
                must_reply_nudged = True
                working_msgs.append({"role": "assistant", "content": resp.content or ""})
                working_msgs.append({"role": "user", "content": force_final_nudge(is_autonomy, after_must_reply=True)})
                continue
            _export_exchange(resp.content)
            return parse_result.decision, parse_result.trace

        return (
            PlannerDecision(action="silent", reason="planner_cot_exhausted" if cot_rescued else "max_steps_or_empty"),
            raw_last[:500],
        )
