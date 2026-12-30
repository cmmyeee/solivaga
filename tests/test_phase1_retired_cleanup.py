from __future__ import annotations

import importlib.util

from app.config import HeartFlowConfig, OneBotConfig, VisionPluginConfig
from app.runtime import SoulFlowRuntime


def test_retired_modules_and_legacy_controls_are_gone():
    for mod in (
        "app.brain.turn_router",
        "app.brain.analyst",
        "app.sensory.compressor",
        "app.brain.style_guide",
        "app.adapters.qq_attach",
    ):
        assert importlib.util.find_spec(mod) is None
    for field in ("analyst_enabled", "semantic_router_enabled", "expression_patterns_enabled", "fast_lane_enabled"):
        assert field not in HeartFlowConfig.model_fields
    assert HeartFlowConfig().max_planner_tool_steps == 4
    hf = HeartFlowConfig()
    assert hf.repeater_enabled is True
    assert hf.repeater_probability == 0.30
    assert hf.repeater_cooldown_sec == 120
    assert HeartFlowConfig(repeater_probability=9).repeater_probability == 1.0
    vision = VisionPluginConfig()
    assert vision.detail_max_tokens == 2048
    assert VisionPluginConfig(detail_max_tokens=9999).detail_max_tokens == 2048
    assert VisionPluginConfig(detail_max_tokens=100).detail_max_tokens == 1200
    assert OneBotConfig(connection_mode="attach").connection_mode == "forward"
    assert OneBotConfig(connection_mode="reverse").connection_mode == "reverse"
    assert OneBotConfig(connection_mode="forward").connection_mode == "forward"


async def test_self_evolve_autonomy_path_runs_inside_flow_scope(tmp_path):
    """Regression: local llm_flow_scope import once left self_evolve with UnboundLocalError."""
    rt = SoulFlowRuntime(tmp_path / "rt_self_evolve_scope")
    await rt.start()
    try:
        async def _review_once(**_kwargs):
            return {"reviewed": 0, "thought": "没有需要复盘的草稿"}

        rt.heartflow.reflection.review_once = _review_once  # type: ignore[method-assign]
        res = await rt.heartflow.run_autonomy_tick_once(force=True, mode="self_evolve")
        assert res["mode"] == "self_evolve"
        assert res["reviewed"] == 0
        flows = rt.router.list_flow_records(limit=20)
        # The scope must be active even when the review makes no LLM call; no stale residue either.
        assert all(rec.get("stage") != "turn_router" for rec in flows)
    finally:
        await rt.stop()
