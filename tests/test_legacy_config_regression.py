from __future__ import annotations

import yaml

from app.config import (
    AppConfig,
    AutonomyConfig,
    BilibiliChannelConfig,
    ConfigManager,
    HeartFlowConfig,
    MemoryConfig,
    MemeWikiPluginConfig,
    OneBotConfig,
    PluginsConfig,
    VisionPluginConfig,
)


def test_retired_config_fields_are_removed_from_models():
    assert "first_pass_max_tokens" not in VisionPluginConfig.model_fields
    assert "self_evolution_prob" not in AutonomyConfig.model_fields
    assert "enabled" not in HeartFlowConfig.model_fields
    assert "archive_scan_interval_sec" not in MemoryConfig.model_fields
    assert "hot_hours" not in MemoryConfig.model_fields
    assert "max_hot_recall" not in MemoryConfig.model_fields
    assert "max_pointer_recall" not in MemoryConfig.model_fields
    assert "max_core_highlights" not in MemoryConfig.model_fields
    assert "anchor" not in PluginsConfig.model_fields
    assert "stream_vision" not in PluginsConfig.model_fields
    assert "dialogue_demos_enabled" not in HeartFlowConfig.model_fields
    assert "submit_nickname" not in MemeWikiPluginConfig.model_fields
    assert "feedback_contact" not in MemeWikiPluginConfig.model_fields
    assert "push_highlights_to_day_stream" not in BilibiliChannelConfig.model_fields
    assert OneBotConfig.model_fields["engine_mode"].default == "napuketto"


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
        "heartflow": {
            "enabled": False,
            "fast_debounce_ms": 1900,
        },
        "memory": {
            "archive_scan_interval_sec": 60,
            "consolidate_interval_sec": 777,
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
    assert cfg.app.heartflow.fast_debounce_ms == 1900
    assert cfg.app.memory.consolidate_interval_sec == 777
    assert not hasattr(cfg.app.heartflow, "enabled")
    assert not hasattr(cfg.app.memory, "archive_scan_interval_sec")

    cfg.save_app(cfg.app)
    cfg.reload()
    saved = (config_dir / "app.yaml").read_text(encoding="utf-8")
    assert "first_pass_max_tokens" not in saved
    assert "self_evolution_prob" not in saved
    assert "archive_scan_interval_sec" not in saved
    saved_data = yaml.safe_load(saved)
    assert "enabled" not in saved_data.get("heartflow", {})
    assert "archive_scan_interval_sec" not in saved_data.get("memory", {})
    assert cfg.app.plugins.vision.detail_max_tokens == 1800
    assert cfg.app.heartflow.fast_debounce_ms == 1900
    assert cfg.app.memory.consolidate_interval_sec == 777


def test_retired_v1_memory_prompt_helpers_are_gone():
    import app.brain.prompt_builder as prompt_builder
    import app.brain.prompt_context as prompt_context
    import app.brain.prompt_static as prompt_static

    assert not hasattr(prompt_static, "v1_memory_enabled")
    assert not hasattr(prompt_builder.PromptBuilder, "_v1_memory_enabled")
    assert not hasattr(prompt_context, "v1_memory_enabled")


def test_removed_subsystem_config_keys_load_silently_and_drop_on_save(tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "onebot": {
            "engine_mode": "anchor",
            "enabled": True,
            "ws_url": "ws://127.0.0.1:3001",
        },
        "plugins": {
            "anchor": {"install_dir": "", "auto_start": True},
            "stream_vision": {"enabled": True, "fps": 2.0},
            "memewiki": {
                "enabled": True,
                "submit_nickname": "旧昵称",
                "feedback_contact": "old@example.invalid",
            },
        },
        "heartflow": {"dialogue_demos_enabled": True, "fast_debounce_ms": 1900},
        "memory": {
            "hot_hours": 12,
            "max_hot_recall": 3,
            "max_pointer_recall": 4,
            "max_core_highlights": 2,
            "consolidate_interval_sec": 777,
        },
        "channels": {"bilibili": {"push_highlights_to_day_stream": True}},
    }
    (config_dir / "app.yaml").write_text(
        yaml.safe_dump(legacy, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    cfg = ConfigManager(tmp_path)
    assert cfg.app.onebot.engine_mode == "napuketto"
    assert cfg.app.onebot.enabled is True
    assert cfg.app.plugins.memewiki.enabled is True
    assert cfg.app.heartflow.fast_debounce_ms == 1900
    assert cfg.app.memory.consolidate_interval_sec == 777
    for model, name in (
        (cfg.app.plugins, "anchor"),
        (cfg.app.plugins, "stream_vision"),
        (cfg.app.heartflow, "dialogue_demos_enabled"),
        (cfg.app.memory, "hot_hours"),
        (cfg.app.memory, "max_hot_recall"),
        (cfg.app.memory, "max_pointer_recall"),
        (cfg.app.memory, "max_core_highlights"),
        (cfg.app.channels.bilibili, "push_highlights_to_day_stream"),
        (cfg.app.plugins.memewiki, "submit_nickname"),
        (cfg.app.plugins.memewiki, "feedback_contact"),
    ):
        assert not hasattr(model, name), name

    cfg.save_app(cfg.app)
    cfg.reload()
    saved = yaml.safe_load((config_dir / "app.yaml").read_text(encoding="utf-8"))
    assert saved["onebot"]["engine_mode"] == "napuketto"
    assert "anchor" not in saved["plugins"]
    assert "stream_vision" not in saved["plugins"]
    assert "submit_nickname" not in saved["plugins"]["memewiki"]
    assert "feedback_contact" not in saved["plugins"]["memewiki"]
    assert "dialogue_demos_enabled" not in saved["heartflow"]
    for key in ("hot_hours", "max_hot_recall", "max_pointer_recall", "max_core_highlights"):
        assert key not in saved["memory"]
    assert "push_highlights_to_day_stream" not in saved["channels"]["bilibili"]
