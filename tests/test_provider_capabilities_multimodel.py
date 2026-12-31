from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from app.config import AppConfig, ConfigManager, ModelsConfig, ProviderCapabilities, ProviderConfig, RolesConfig
from app.llm.gateway import LLMError, LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.db.sqlite import Database


class _FakeResp:
    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> dict[str, Any]:
        return self._body


def _ok_body(text: str = "ok") -> dict[str, Any]:
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": text}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _install_mock_client(monkeypatch: pytest.MonkeyPatch, responder) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url: str, *, headers: Any = None, json: Any = None) -> _FakeResp:
            payload = dict(json or {})
            sent.append(payload)
            return responder(len(sent), payload)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return sent


async def test_official_deepseek_chat_omits_effort_and_flattens_images(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _install_mock_client(monkeypatch, lambda _n, _p: _FakeResp(200, _ok_body("收到")))
    prov = ProviderConfig(
        id="ds-official",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-test",
        model="deepseek-chat",
    )
    assert prov.effective_reasoning_effort_mode() == "omit"
    assert prov.effective_supports_vision() is False

    gw = LLMGateway()
    res = await gw.chat_completion(
        prov,
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看这张图"},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                ],
            }
        ],
        temperature=0.7,
        max_tokens=128,
        reasoning_effort="none",
    )
    assert res.content == "收到"
    assert "reasoning_effort" not in sent[0]
    assert sent[0]["max_tokens"] == 128
    assert isinstance(sent[0]["messages"][0]["content"], str)
    assert "已省略 1 张附带图片" in sent[0]["messages"][0]["content"]


async def test_openai_o3_maps_effort_uses_max_completion_tokens_and_omits_sampling(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _install_mock_client(monkeypatch, lambda _n, _p: _FakeResp(200, _ok_body("ok")))
    prov = ProviderConfig(
        id="oa-o3",
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
        model="o3-mini",
        parameters={"temperature": 0.8, "top_p": 0.95},
    )
    gw = LLMGateway()
    await gw.chat_completion(
        prov,
        [
            {"role": "assistant", "content": "", "reasoning_content": "secret", "tool_calls": [{"id": "1"}]},
            {"role": "user", "content": "hi"},
        ],
        temperature=0.0,
        top_p=0.9,
        max_tokens=256,
        reasoning_effort="max",
    )
    p = sent[0]
    assert p["reasoning_effort"] == "high"
    assert "max_tokens" not in p
    assert p["max_completion_tokens"] == 256
    assert "temperature" not in p
    assert "top_p" not in p
    assert "reasoning_content" not in p["messages"][0]

    # reasoning_effort="none" must be omitted for OpenAI o-series
    await gw.chat_completion(prov, [{"role": "user", "content": "ok"}], max_tokens=64, reasoning_effort="none")
    assert "reasoning_effort" not in sent[1]


async def test_qwen_dialect_translates_effort_to_enable_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _install_mock_client(monkeypatch, lambda _n, _p: _FakeResp(200, _ok_body("ok")))
    prov = ProviderConfig(
        id="qwen-think",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-test",
        model="qwen3-32b",
        capabilities=ProviderCapabilities(reasoning_effort_mode="qwen"),
    )
    gw = LLMGateway()
    await gw.chat_completion(prov, [{"role": "user", "content": "hi"}], reasoning_effort="high")
    await gw.chat_completion(prov, [{"role": "user", "content": "hi"}], reasoning_effort="none")
    assert "reasoning_effort" not in sent[0]
    assert sent[0]["enable_thinking"] is True
    assert "reasoning_effort" not in sent[1]
    assert sent[1]["enable_thinking"] is False


async def test_claude_drops_top_p_when_temperature_also_present(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _install_mock_client(monkeypatch, lambda _n, _p: _FakeResp(200, _ok_body("ok")))
    prov = ProviderConfig(
        id="or-claude",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-test",
        model="anthropic/claude-sonnet-4",
    )
    gw = LLMGateway()
    await gw.chat_completion(prov, [{"role": "user", "content": "hi"}], temperature=0.7, top_p=0.95, reasoning_effort="low")
    assert "reasoning_effort" not in sent[0]
    assert sent[0]["temperature"] == 0.7
    assert "top_p" not in sent[0]


async def test_unknown_gateway_400_self_heals_once_on_unsupported_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    def _responder(call_no: int, payload: dict[str, Any]) -> _FakeResp:
        if call_no == 1 and "reasoning_effort" in payload:
            return _FakeResp(400, {"error": {"message": "Unknown parameter: 'reasoning_effort'"}})
        return _FakeResp(200, _ok_body("recovered"))

    sent = _install_mock_client(monkeypatch, _responder)
    prov = ProviderConfig(
        id="custom",
        base_url="http://127.0.0.1:8000/v1",
        api_key="sk-test",
        model="my-custom-model",
    )
    gw = LLMGateway()
    res = await gw.chat_completion(prov, [{"role": "user", "content": "hi"}], reasoning_effort="low")
    assert res.content == "recovered"
    assert len(sent) == 2
    assert sent[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in sent[1]


async def test_unknown_gateway_400_does_not_retry_context_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _install_mock_client(
        monkeypatch,
        lambda _n, _p: _FakeResp(400, {"error": {"message": "This model's maximum context length is 32768 tokens"}}),
    )
    prov = ProviderConfig(
        id="custom",
        base_url="http://127.0.0.1:8000/v1",
        api_key="sk-test",
        model="my-custom-model",
    )
    gw = LLMGateway()
    with pytest.raises(LLMError):
        await gw.chat_completion(prov, [{"role": "user", "content": "hi"}])
    assert len(sent) == 1


async def test_vision_router_does_not_fallback_to_text_only_planner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        cm = ConfigManager(tmp_path)
        cm.models = ModelsConfig(
            providers=[
                ProviderConfig(id="pl", base_url="https://api.deepseek.com/v1", api_key="k", model="deepseek-chat"),
                ProviderConfig(id="vis", base_url="https://api.openai.com/v1", api_key="k", model="gpt-4o-mini"),
            ],
            roles=RolesConfig(planner="pl", vision="vis"),
        )
        gw = LLMGateway()
        called_models: list[str] = []

        def _responder(_n: int, payload: dict[str, Any]) -> _FakeResp:
            called_models.append(str(payload.get("model") or ""))
            return _FakeResp(502, {"error": {"message": "upstream down"}})

        _install_mock_client(monkeypatch, _responder)
        router = BrainModelRouter(cm, gw, UsageTracker(db))
        assert router.supports_vision("planner") is False
        assert router.supports_vision("vision") is True

        with pytest.raises(LLMError):
            await router.complete("vision", [{"role": "user", "content": "describe"}])
        assert called_models == ["gpt-4o-mini"]
    finally:
        await db.close()


def test_beta_template_has_safe_first_boot_defaults() -> None:
    repo = Path(__file__).resolve().parent.parent
    app_cfg = AppConfig(**yaml.safe_load((repo / "desktop/beta_template/config/app.yaml").read_text(encoding="utf-8")))
    mod_cfg = ModelsConfig(**yaml.safe_load((repo / "desktop/beta_template/config/models.yaml").read_text(encoding="utf-8")))
    assert app_cfg.autonomy.enabled is False
    assert app_cfg.guard.quiet_hours_enabled is False
    assert app_cfg.plugins.napuketto.auto_start is True
    assert app_cfg.plugins.vision.multimodal_tool_output is False
    assert any(p.id == "main-deepseek" for p in mod_cfg.providers)
