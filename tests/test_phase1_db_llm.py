from __future__ import annotations

import yaml
from app.config import ConfigManager, ModelsConfig, ProviderConfig, RolesConfig
from app.db.sqlite import Database, to_fts_query, to_search_tokens
from app.llm.gateway import LLMGateway, encode_reasoning_messages, extract_json_object
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker


def test_config_masking_never_leaks_secrets(tmp_path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "app.yaml").write_text(
        yaml.safe_dump(
            {
                "onebot": {
                    "enabled": True,
                    "access_token": "super_secret_token_999",
                    "account_id": "1234567890",
                    "owner_ids": ["9876543210"],
                }
            }
        ),
        encoding="utf-8",
    )
    (cfg_dir / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": [
                    {
                        "id": "p1",
                        "name": "DeepSeek",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key": "sk-secret-key-abcdef",
                        "model": "deepseek-chat",
                    }
                ],
                "roles": {"planner": "p1"},
            }
        ),
        encoding="utf-8",
    )

    cm = ConfigManager(tmp_path)
    m_dict = cm.masked_models_dict()
    a_dict = cm.masked_app_dict()

    assert "sk-secret-key-abcdef" not in str(m_dict)
    assert m_dict["providers"][0]["has_api_key"] is True
    assert "super_secret_token_999" not in str(a_dict)
    assert "1234567890" not in str(a_dict)
    assert "9876543210" not in str(a_dict)


def test_reasoning_encoding_and_truncated_hy4_json():
    from app.config import ReasoningCompatibility

    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "reasoning_content": "step1", "tool_calls": [{"id": "1"}]},
    ]
    enc = encode_reasoning_messages(
        msgs,
        ReasoningCompatibility(response_field="reasoning_content", request_field="reasoning_content"),
    )
    assert enc[1]["reasoning_content"] == "step1"

    truncated = '{"summary": "群友在聊显卡升级\\n老王想换5070", "should_wake_brain": true'
    parsed = extract_json_object(truncated)
    assert parsed is not None
    assert "显卡升级" in parsed["summary"]
    assert parsed["should_wake_brain"] is True


async def test_sqlite_fts5_cjk_search_and_router(tmp_path):
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        toks = to_search_tokens("技术群聊显卡升级与5070价格")
        assert "显卡" in toks and "5070" in toks
        fts_q = to_fts_query("显卡升级")
        assert '"显卡"' in fts_q

        cm = ConfigManager(tmp_path)
        cm.models = ModelsConfig(
            providers=[
                ProviderConfig(id="ds", base_url="https://example.com/v1", api_key="k", model="deepseek-chat")
            ],
            roles=RolesConfig(planner="ds"),
        )
        router = BrainModelRouter(cm, LLMGateway(), UsageTracker(db))
        # sensor falls back to planner when unconfigured
        assert router.resolve_provider("sensor") is not None
        assert router.resolve_provider("sensor").id == "ds"
        assert router.is_ready("planner") is True
    finally:
        await db.close()


async def test_reasoning_effort_reaches_request_payload(monkeypatch):
    """思考强度（reasoning_effort）必须原样进请求体：上游会校验它，
    写错值会被 400 拒绝，所以不能在网关层被吞掉或改名。"""
    captured: dict = {}

    class _Resp:
        status_code = 200

        def json(self) -> dict:
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    class _Client:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):  # noqa: A002
            captured["url"] = url
            captured["payload"] = json
            return _Resp()

    monkeypatch.setattr("app.llm.gateway.httpx.AsyncClient", _Client)
    gw = LLMGateway()
    provider = ProviderConfig(
        id="effort",
        base_url="https://example.com/v1",
        api_key="k",
        model="m",
        parameters={"temperature": 0.9, "reasoning_effort": "high", "custom_key": 1},
    )
    await gw.chat_completion(provider, [{"role": "user", "content": "hi"}], temperature=0.72, max_tokens=32)

    payload = captured["payload"]
    assert payload["reasoning_effort"] == "high"
    assert payload["custom_key"] == 1
    assert payload["temperature"] == 0.72  # 调用方显式温度覆盖 provider 默认
    assert payload["max_tokens"] == 32


async def test_gateway_ignores_poisoned_proxy_env(monkeypatch):
    """回归：系统 no_proxy 里带 [::1] 时 httpx 会在构造期抛 InvalidURL，
    以前这会让整轮对话静默失败（消息入库但没有回复）。网关必须只认显式代理。"""
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1]")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7688")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7688")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7688")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7688")

    # 先把「毒环境」本身验证出来：裸 httpx 确实会炸
    import httpx
    import pytest as _pytest

    with _pytest.raises(httpx.InvalidURL):
        httpx.AsyncClient(timeout=1.0)

    gw = LLMGateway()
    provider = ProviderConfig(
        id="poisoned",
        base_url="http://127.0.0.1:1/v1",  # 必然连不上，但必须报成网络错误而不是构造期崩溃
        api_key="k",
        model="m",
        timeout_seconds=2.0,
    )
    with _pytest.raises(Exception) as exc_info:
        await gw.chat_completion(provider, [{"role": "user", "content": "hi"}], max_tokens=4)
    msg = str(exc_info.value)
    assert "Invalid port" not in msg and "InvalidURL" not in msg

    # 配置里写了非法代理时同样不能被它拖垮（退化为直连）
    bad_proxy = ProviderConfig(
        id="bad-proxy",
        base_url="http://127.0.0.1:1/v1",
        api_key="k",
        model="m",
        proxy_url="http://[::1]:1]",
        timeout_seconds=2.0,
    )
    with _pytest.raises(Exception) as exc_info2:
        await gw.chat_completion(bad_proxy, [{"role": "user", "content": "hi"}], max_tokens=4)
    assert "Invalid port" not in str(exc_info2.value)
