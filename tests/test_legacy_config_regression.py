from __future__ import annotations

import yaml

from app.config import AppConfig, AutonomyConfig, ConfigManager, VisionPluginConfig


def test_retired_config_fields_are_removed_from_models():
    assert "first_pass_max_tokens" not in VisionPluginConfig.model_fields
    assert "self_evolution_prob" not in AutonomyConfig.model_fields


def test_legacy_app_yaml_with_retired_keys_still_loads_silently(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "plugins": {
            "vision": {
                "detail_max_tokens": 1800,
                "first_pass_max_tokens": 2800,
            },
        },
        "autonomy": {
            "proactive_min_idle_sec": 1234,
            "self_evolution_prob": 0.35,
        },
    }
    (config_dir / "app.yaml").write_text(
        yaml.safe_dump(legacy, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    cfg = ConfigManager(tmp_path)
    assert isinstance(cfg.app, AppConfig)
    assert cfg.app.plugins.vision.detail_max_tokens == 1800
    assert cfg.app.autonomy.proactive_min_idle_sec == 1234
    assert not hasattr(cfg.app.plugins.vision, "first_pass_max_tokens")
    assert not hasattr(cfg.app.autonomy, "self_evolution_prob")

    cfg.save_app(cfg.app)
    cfg.reload()
    saved = (config_dir / "app.yaml").read_text(encoding="utf-8")
    assert "first_pass_max_tokens" not in saved
    assert "self_evolution_prob" not in saved
    assert cfg.app.plugins.vision.detail_max_tokens == 1800


def test_retired_v1_memory_prompt_helpers_are_gone():
    import app.brain.prompt_builder as prompt_builder
    import app.brain.prompt_context as prompt_context
    import app.brain.prompt_static as prompt_static

    assert not hasattr(prompt_static, "v1_memory_enabled")
    assert not hasattr(prompt_builder.PromptBuilder, "_v1_memory_enabled")
    assert not hasattr(prompt_context, "v1_memory_enabled")
