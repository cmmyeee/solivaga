from __future__ import annotations

from httpx import ASGITransport, AsyncClient
from pathlib import Path

from app.brain.prompt_builder import PromptBuilder
from app.brain.prompt_overrides import (
    DEFAULT_AUTONOMY_SYSTEM,
    DEFAULT_COMPACTION_DIARY,
    DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS,
    DEFAULT_PLANNER_FORMAT,
    DEFAULT_PLANNER_RULES,
    PROMPT_SPECS,
    safe_render,
)
from app.config import ConfigManager, ProviderConfig, RolesConfig
from app.llm.gateway import LLMResponse
from app.llm.router import BrainModelRouter, llm_flow_scope, llm_stage
from app.llm.usage import UsageTracker
from app.memory.recall import RecallBundle
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, SelfState, SpeechPlan
from app.server.api import create_app


def test_safe_render_preserves_json_braces():
    tpl = '请用 {self_name} 身份输出 {"diary":"正文"}，目标={focus}'
    rendered = safe_render(tpl, self_name="SoulBot", focus="看清数字")
    assert 'SoulBot' in rendered
    assert '{"diary":"正文"}' in rendered
    assert '目标=看清数字' in rendered


def test_prompt_defaults_stay_concise():
    """Guard against prompt bloat: keep the five large LLM prompts compact."""
    assert len(DEFAULT_PLANNER_RULES) <= 650
    assert len(DEFAULT_PLANNER_FORMAT) <= 800
    assert len(DEFAULT_AUTONOMY_SYSTEM) <= 850
    assert len(DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS) <= 1250
    assert len(DEFAULT_COMPACTION_DIARY) <= 380
    assert sum(map(len, (
        DEFAULT_PLANNER_RULES,
        DEFAULT_PLANNER_FORMAT,
        DEFAULT_AUTONOMY_SYSTEM,
        DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS,
        DEFAULT_COMPACTION_DIARY,
    ))) <= 3700
    # Retired verbose scaffolding must not creep back into the default prompts.
    assert "结构示意" not in DEFAULT_PLANNER_FORMAT
    assert "像在手机上随手回消息" not in DEFAULT_PLANNER_RULES


async def test_prompt_override_hot_affects_planner_and_resets(tmp_path):
    cfg = ConfigManager(tmp_path)
    pb = PromptBuilder(cfg)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")

    default_sys = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[],
        trigger_type="at_mention",
    )[0]["content"]
    assert "说话方式" in default_sys

    # Hot override planner_rules -> immediate effect without restart
    cfg.prompts.set("planner_rules", "自定义主脑标尺：见好就收，不把旧梗强套新话题。")
    overridden_sys = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[],
        trigger_type="at_mention",
    )[0]["content"]
    assert "自定义主脑标尺：见好就收" in overridden_sys
    assert cfg.prompts.is_overridden("planner_rules") is True

    # Reset restores exact built-in byte-for-byte
    cfg.prompts.reset("planner_rules")
    restored_sys = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[],
        trigger_type="at_mention",
    )[0]["content"]
    assert restored_sys == default_sys

async def test_prompts_and_llm_flows_api_end_to_end(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    rt.config.models.providers = [
        ProviderConfig(id="p1", name="Main", base_url="http://mock/v1", api_key="sk-test", model="deepseek-flash")
    ]
    rt.config.models.roles = RolesConfig(planner="p1", consolidator="p1", vision="p1")
    await rt.start()
    try:
        # Retired patrol/router/analyst modules are gone from runtime and config (old YAML keys are ignored).
        for gone_attr in ("compressor", "analyst", "turn_router"):
            assert not hasattr(rt.heartflow, gone_attr)
        for gone_field in ("analyst_enabled", "semantic_router_enabled", "fast_lane_enabled", "expression_patterns_enabled"):
            assert gone_field not in type(rt.config.app.heartflow).model_fields
        for gone_stage in ("_periodic_task", "run_periodic_check_once"):
            assert not hasattr(rt.heartflow, gone_stage)

        # Record one live planner stage; API must expose the complete current flow.
        async def fake_chat_completion(provider, messages, **kwargs):
            return LLMResponse(
                content='{"ok": true}',
                reasoning_content="内部推演步骤",
                prompt_tokens=1000,
                completion_tokens=40,
                total_tokens=1040,
                cached_tokens=800,
                latency_ms=123,
                finish_reason="stop",
            )

        rt.gateway.chat_completion = fake_chat_completion  # type: ignore[method-assign]

        with llm_flow_scope("tr_demo_001", stream_id="qq:group:900000001", stream_name="测试群", trigger_type="at_mention"):
            with llm_stage("planner"):
                await rt.router.complete(
                    "planner",
                    [
                        {"role": "system", "content": "planner sys"},
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "看看这张图"},
                                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
                            ],
                        },
                    ],
                    tools=[{"type": "function", "function": {"name": "vision_read", "parameters": {}}}],
                    reasoning_effort="high",
                )

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            # 1) List all editable prompts
            r_list = await client.get("/api/config/prompts")
            assert r_list.status_code == 200
            p_body = r_list.json()
            retired_keys = {"sensor_periodic", "turn_router", "analyst_system"}
            assert len(p_body["items"]) == len(PROMPT_SPECS)
            assert not (retired_keys & {it["key"] for it in p_body["items"]})
            assert p_body["overridden_count"] == 0
            assert [it["stage"][0] for it in p_body["items"]] == ["①", "①", "①", "②", "③", "③", "④", "⑤", "⑥", "⑦"]

            # 2) Edit a prompt via PUT and verify hot persistence
            assert (await client.put("/api/config/prompts/turn_router", json={"content": "旧阶段不应可编辑"})).status_code == 404
            r_put = await client.put("/api/config/prompts/planner_rules", json={"content": "自定义主脑标尺：直接说人话。"})
            assert r_put.status_code == 200
            assert r_put.json()["item"]["overridden"] is True
            assert rt.config.get_prompt("planner_rules") == "自定义主脑标尺：直接说人话。"

            # 3) Reset single prompt via DELETE
            r_del = await client.delete("/api/config/prompts/planner_rules")
            assert r_del.status_code == 200
            assert r_del.json()["item"]["overridden"] is False

            # 4) Inspect full LLM flows grouped by turn_id
            r_flow = await client.get("/api/brain/llm_flows")
            assert r_flow.status_code == 200
            f_body = r_flow.json()
            assert [n["id"] for n in f_body["pipeline"]] == [
                "planner", "vision_first_pass", "vision_read", "consolidator",
                "compaction_diary", "autonomy", "constitution_gate",
            ]
            assert [n["step"][0] for n in f_body["pipeline"]] == list("①②③④⑤⑥⑦")
            assert len(f_body["turns"]) == 1
            turn = f_body["turns"][0]
            assert turn["turn_id"] == "tr_demo_001"
            assert turn["stages"] == ["planner"]
            assert "***" in turn["stream_id"] and "900000001" not in turn["stream_id"]
            assert len(turn["steps"]) == 1 and f_body["total_buffered"] == 1
            assert all(c["stage"] not in retired_keys for c in f_body["calls"])
            planner_step = turn["steps"][0]
            assert planner_step["params"]["tool_names"] == ["vision_read"]
            assert planner_step["metrics"]["cache_hit_pct"] == 80.0
            assert planner_step["response"]["reasoning_content"] == "内部推演步骤"
            # Base64 image stripped to compact descriptor
            user_msg = planner_step["messages"][1]
            assert "base64" not in user_msg["content"]
            assert user_msg["images"][0]["mime"] == "image/jpeg"

            # 5) Stage filter works
            r_only_planner = await client.get("/api/brain/llm_flows?stage=planner")
            assert r_only_planner.status_code == 200
            assert len(r_only_planner.json()["calls"]) == 1
            assert r_only_planner.json()["calls"][0]["stage"] == "planner"

            # 6) Clear buffer
            r_clr = await client.post("/api/brain/llm_flows/clear")
            assert r_clr.status_code == 200 and r_clr.json()["cleared"] == 1
            assert (await client.get("/api/brain/llm_flows")).json()["turns"] == []
    finally:
        await rt.stop()


async def test_llm_flow_keeps_reasoning_for_every_tool_round(tmp_path):
    """Each tool-loop request must retain earlier assistant reasoning in its history."""
    rt = SoulFlowRuntime(tmp_path)
    rt.config.models.providers = [
        ProviderConfig(id="p1", name="Main", base_url="http://mock/v1", api_key="sk-test", model="deepseek-flash")
    ]
    rt.config.models.roles = RolesConfig(planner="p1", consolidator="p1", vision="p1")
    await rt.start()
    try:
        call_no = 0

        async def fake_chat_completion(_provider, _messages, **_kwargs):
            nonlocal call_no
            call_no += 1
            return LLMResponse(
                content="" if call_no == 1 else "最终答复",
                reasoning_content=f"第{call_no}轮思考",
                prompt_tokens=100,
                completion_tokens=20,
                total_tokens=120,
                latency_ms=10,
                finish_reason="stop",
            )

        rt.gateway.chat_completion = fake_chat_completion  # type: ignore[method-assign]
        base_messages = [
            {"role": "system", "content": "planner sys"},
            {"role": "user", "content": "请查一下再回答"},
        ]
        with llm_flow_scope("tr_reasoning_rounds", stream_id="web:main", stream_name="网页", trigger_type="web_chat"):
            with llm_stage("planner"):
                await rt.router.complete("planner", base_messages)
                await rt.router.complete(
                    "planner",
                    [
                        *base_messages,
                        {
                            "role": "assistant",
                            "content": "",
                            "reasoning_content": "第一轮思考",
                            "tool_calls": [{
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "dummy_lookup", "arguments": "{\"q\": 1}"},
                            }],
                        },
                        {"role": "tool", "tool_call_id": "call_1", "content": "工具结果"},
                    ],
                )

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            r_flow = await client.get("/api/brain/llm_flows")
            assert r_flow.status_code == 200
            turns = r_flow.json()["turns"]
            assert len(turns) == 1
            steps = turns[0]["steps"]
            assert [s["response"]["reasoning_content"] for s in steps] == ["第1轮思考", "第2轮思考"]
            history = [m for m in steps[1]["messages"] if m.get("role") == "assistant"]
            assert history and history[0]["reasoning_content"] == "第一轮思考"
            assert history[0]["tool_calls"][0]["name"] == "dummy_lookup"
    finally:
        await rt.stop()


def test_web_flow_renders_historical_assistant_reasoning():
    source = (Path(__file__).resolve().parents[1] / "web" / "js" / "pages" / "prompts.js").read_text(
        encoding="utf-8"
    )
    assert "msg.reasoning_content" in source
    assert "该轮历史思考链" in source


async def test_prompt_studio_direct_format_and_flow_offload_telemetry(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    rt.config.models.providers = [
        ProviderConfig(id="p1", name="Main", base_url="http://mock/v1", api_key="sk-test", model="deepseek-flash")
    ]
    rt.config.models.roles = RolesConfig(planner="p1", consolidator="p1", vision="p1")
    await rt.start()
    try:
        async def fake_chat_completion(provider, messages, **kwargs):
            return LLMResponse(content='嗯')

        rt.gateway.chat_completion = fake_chat_completion  # type: ignore[method-assign]

        with llm_flow_scope("tr_offload_1", stream_id="qq:group:10001", stream_name="测试群", trigger_type="at_mention"):
            with llm_stage("planner"):
                await rt.router.complete(
                    "planner",
                    [
                        {"role": "system", "content": "直接输出你这一轮要发到聊天框里的自然原话"},
                        {"role": "user", "content": "<<EXTERNAL_DATA>>\nB站视频\n<<END_EXTERNAL_DATA>>\n连续发了 4 个动画表情"},
                    ],
                    tools=[{"type": "function", "function": {"name": "bili_open", "description": "读视频", "parameters": {"type": "object"}}}],
                )

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as client:
            # Prompt Studio reflects the direct slim planner_format
            r_p = await client.get("/api/config/prompts")
            assert r_p.status_code == 200
            pf_item = next(it for it in r_p.json()["items"] if it["key"] == "planner_format")
            assert "[SILENT]" in pf_item["default_text"] and "[to:#12]" in pf_item["default_text"]
            assert "[mem:1]" in pf_item["default_text"] and "used_memory_ids" not in pf_item["default_text"]
            assert "三槽要点" not in pf_item["content"]
            assert pf_item["overridden"] is False

            # Live LLM flows report tool_schema_chars and offload_tags (both step & turn level)
            r_f = await client.get("/api/brain/llm_flows")
            assert r_f.status_code == 200
            turns = r_f.json()["turns"]
            assert len(turns) == 1
            turn = turns[0]
            step = turn["steps"][0]
            assert step["params"]["tool_schema_chars"] > 40
            assert set(step["params"]["offload_tags"]) >= {"本地预解析", "表情折叠"}
            assert set(turn["offload_tags"]) >= {"本地预解析", "表情折叠", "单脑直出"}
            assert "跳过语义路由" not in turn["offload_tags"]
    finally:
        await rt.stop()
