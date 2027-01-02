from __future__ import annotations

import importlib.util

from app.config import HeartFlowConfig, OneBotConfig, VisionPluginConfig


def test_retired_modules_and_legacy_controls_are_gone():
    for mod in (
        "app.brain.turn_router",
        "app.brain.analyst",
        "app.sensory.compressor",
        "app.brain.style_guide",
        "app.adapters.qq_attach",
        "app.brain.growth_proposals",
        "app.brain.reflection",
        "app.brain.self_model",
        "app.brain.self_model_snapshots",
        "app.brain.persona_store",
        "app.brain.self_safety",
        "app.memory.self_note_store",
        "app.skills",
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
