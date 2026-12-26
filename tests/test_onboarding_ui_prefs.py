from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def _make_client(tmp_path: Path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "app.yaml").write_text(
        "persona:\n  name: SoulBot\n  owner_name: 主人\n",
        encoding="utf-8",
    )
    (tmp_path / "config" / "models.yaml").write_text("providers: []\nroles: {}\n", encoding="utf-8")
    (tmp_path / "config" / "persona.md").write_text("# SoulBot\n测试人设\n", encoding="utf-8")
    runtime = SoulFlowRuntime(root_dir=tmp_path)
    app = create_app(runtime)
    client = TestClient(app, base_url="http://127.0.0.1:9300")
    token = (tmp_path / "data" / ".console_token").read_text(encoding="utf-8").strip()
    headers = {"X-SF-Token": token, "Origin": "http://127.0.0.1:9300"}
    return runtime, client, headers


def test_ui_prefs_defaults_persistence_and_zero_collateral(tmp_path: Path):
    _, client, headers = _make_client(tmp_path)
    app_yaml = tmp_path / "config" / "app.yaml"
    models_yaml = tmp_path / "config" / "models.yaml"
    persona_md = tmp_path / "config" / "persona.md"
    before_contents = {
        "app": app_yaml.read_text(encoding="utf-8"),
        "models": models_yaml.read_text(encoding="utf-8"),
        "persona": persona_md.read_text(encoding="utf-8"),
    }

    with client:
        # 1. GET before any file exists returns defaults and does NOT create ui_prefs.json
        r0 = client.get("/api/ui/prefs", headers=headers)
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["ok"] is True
        assert d0["onboarding_dismissed"] is False
        assert d0["onboarding_version"] == 0
        assert d0["onboarding_last_step"] == 0
        assert not (tmp_path / "ui_prefs.json").exists()

        # 2. PUT persists atomically into user_data/ui_prefs.json
        r1 = client.put(
            "/api/ui/prefs",
            headers=headers,
            json={"onboarding_dismissed": True, "onboarding_version": 1, "onboarding_last_step": 5},
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1 == {
            "ok": True,
            "onboarding_dismissed": True,
            "onboarding_version": 1,
            "onboarding_last_step": 5,
        }
        assert (tmp_path / "ui_prefs.json").is_file()

        # 3. Unknown future keys survive round-trip (upgrade/rollback compatibility)
        raw = json.loads((tmp_path / "ui_prefs.json").read_text(encoding="utf-8"))
        raw["future_flag"] = "keep_me"
        (tmp_path / "ui_prefs.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

        r2 = client.put("/api/ui/prefs", headers=headers, json={"onboarding_last_step": 3})
        assert r2.status_code == 200
        assert r2.json()["onboarding_dismissed"] is True
        assert r2.json()["onboarding_last_step"] == 3
        saved = json.loads((tmp_path / "ui_prefs.json").read_text(encoding="utf-8"))
        assert saved["future_flag"] == "keep_me"

        # 4. Zero collateral mutation of user config files
        assert app_yaml.read_text(encoding="utf-8") == before_contents["app"]
        assert models_yaml.read_text(encoding="utf-8") == before_contents["models"]
        assert persona_md.read_text(encoding="utf-8") == before_contents["persona"]


def test_ui_prefs_corrupt_json_graceful_fallback(tmp_path: Path):
    _, client, headers = _make_client(tmp_path)
    (tmp_path / "ui_prefs.json").write_text("{broken json!!!", encoding="utf-8")

    with client:
        r = client.get("/api/ui/prefs", headers=headers)
        assert r.status_code == 200
        assert r.json() == {
            "ok": True,
            "onboarding_dismissed": False,
            "onboarding_version": 0,
            "onboarding_last_step": 0,
        }

        # Re-saving repairs cleanly without crashing
        r2 = client.put("/api/ui/prefs", headers=headers, json={"onboarding_dismissed": True, "onboarding_version": 1})
        assert r2.status_code == 200
        assert r2.json()["onboarding_dismissed"] is True
