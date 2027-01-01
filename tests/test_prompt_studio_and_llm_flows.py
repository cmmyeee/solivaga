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
            # 17 项固定提示词，按 5 大分组展示（group 元数据由后端 PromptSpec 提供）
            assert len(p_body["items"]) == 18
            assert {it["key"] for it in p_body["items"]} >= {
                "voice_anchors",
                "vision_batch_system",
                "consolidator_core",
                "reflection_interact",
                "reflection_sleep_public",
                "reflection_sleep_private",
                "growth_critic",
                "bilibili_video_summary",
            }
            assert {it["group"] for it in p_body["items"]} == {"planner", "vision", "memory", "autonomy", "guard"}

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
    # 调用回合渲染器已抽到共享模块 flow_viewer.js（home / debug:flow / 快捷抽屉三处共用）。
    source = (Path(__file__).resolve().parents[1] / "web" / "js" / "flow_viewer.js").read_text(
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


async def test_all_editable_prompts_round_trip_via_api_byte_identically(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers
        ) as client:
            body = (await client.get("/api/config/prompts")).json()
            assert len(body["items"]) == 18
            keys = [it["key"] for it in body["items"]]
            assert "persona_core" in keys
            for it in body["items"]:
                key = it["key"]
                if key == "persona_core":
                    # 人设文件走 PUT /api/config/persona，不支持 DELETE 恢复默认
                    continue
                default_text = it["default_text"]
                marker = f"【测试覆盖 {key}】\n"
                put = await client.put(f"/api/config/prompts/{key}", json={"content": marker + default_text})
                assert put.status_code == 200, key
                assert put.json()["item"]["overridden"] is True, key
                assert rt.config.get_prompt(key) == (marker + default_text).strip(), key
                dele = await client.delete(f"/api/config/prompts/{key}")
                assert dele.status_code == 200, key
                assert dele.json()["item"]["overridden"] is False, key
                assert rt.config.get_prompt(key) == default_text, f"{key} 恢复后必须逐字节等于默认"
    finally:
        await rt.stop()


async def test_assembled_prompts_api_is_byte_identical_and_hot_refreshes(tmp_path):
    from app.brain.prompt_static import build_planner_system_prompt

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers
        ) as client:
            body = (await client.get("/api/config/prompts")).json()
            asm = body["assembled"]
            assert [a["id"] for a in asm["assemblies"]] == ["planner_chat", "autonomy_explore"]
            planner = asm["assemblies"][0]
            full_text, system_hash = build_planner_system_prompt(
                rt.config, self_model=rt.self_model, self_timeline=rt.self_timeline, meme_vault=rt.meme_vault
            )
            assert planner["full_text"] == full_text, "完整拼接原文必须与真实组装逐字节一致"
            assert planner["system_hash"] == system_hash
            assert planner["total_chars"] == len(full_text)
            assert [s["id"] for s in planner["segments"]] == [
                "persona_core", "self_existence", "self_model",
                "planner_rules", "voice_anchors", "voice_style", "meme_palette", "planner_format",
            ]
            auto = asm["assemblies"][1]
            assert auto["total_chars"] > 0 and "<identity>" in auto["full_text"] or "存在事实" in auto["full_text"]
            assert [s["id"] for s in auto["segments"]] == [
                "persona_core", "self_model", "self_existence", "autonomy_system",
                "voice_anchors", "voice_style",
            ]
            nudge_ids = {n["id"] for n in asm["runtime_nudges"]}
            assert {
                "force_final_nudge_plain", "force_final_nudge_json",
                "must_reply_nudge_plain", "must_reply_nudge_json",
                "cot_rescue_plain", "cot_rescue_json",
            } <= nudge_ids

            # 热改 planner_rules → 重新 GET 立即反映新内容与新 system_hash
            r_put = await client.put(
                "/api/config/prompts/planner_rules", json={"content": "自定义拼接透视标尺：把话讲清楚。"}
            )
            assert r_put.status_code == 200
            body2 = (await client.get("/api/config/prompts")).json()
            planner2 = body2["assembled"]["assemblies"][0]
            assert "自定义拼接透视标尺：把话讲清楚。" in planner2["full_text"]
            assert planner2["system_hash"] != planner["system_hash"]
            seg_rules = next(s for s in planner2["segments"] if s["id"] == "planner_rules")
            assert seg_rules["content"] == "自定义拼接透视标尺：把话讲清楚。"
    finally:
        await rt.stop()


async def test_seven_new_prompts_are_consumed_via_config_get_prompt(tmp_path):
    import inspect as _inspect
    import io
    from types import SimpleNamespace

    from PIL import Image

    from app.bilibili.read_service import build_bilibili_read_service
    from app.brain.growth_proposals import run_adversarial_critic
    from app.brain.prompt_overrides import (
        DEFAULT_BILIBILI_VIDEO_SUMMARY,
        DEFAULT_CONSOLIDATOR_CORE,
        DEFAULT_GROWTH_CRITIC,
        DEFAULT_REFLECTION_INTERACT,
        DEFAULT_REFLECTION_SLEEP_PRIVATE,
        DEFAULT_REFLECTION_SLEEP_PUBLIC,
        DEFAULT_VISION_BATCH_SYSTEM,
    )

    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        # 默认值全部注册到 PROMPT_SPECS 且逐字节一致
        assert rt.config.get_prompt("vision_batch_system") == DEFAULT_VISION_BATCH_SYSTEM
        assert rt.config.get_prompt("consolidator_core") == DEFAULT_CONSOLIDATOR_CORE
        assert rt.config.get_prompt("reflection_interact") == DEFAULT_REFLECTION_INTERACT
        assert rt.config.get_prompt("reflection_sleep_public") == DEFAULT_REFLECTION_SLEEP_PUBLIC
        assert rt.config.get_prompt("reflection_sleep_private") == DEFAULT_REFLECTION_SLEEP_PRIVATE
        assert rt.config.get_prompt("growth_critic") == DEFAULT_GROWTH_CRITIC
        assert rt.config.get_prompt("bilibili_video_summary") == DEFAULT_BILIBILI_VIDEO_SUMMARY

        # 1) runtime 批量识图
        buf = io.BytesIO()
        Image.new("RGB", (48, 48), (10, 20, 30)).save(buf, format="PNG")
        raw = buf.getvalue()
        captured: dict = {}

        async def _fake_complete(role, messages, **kwargs):
            captured["messages"] = messages
            return SimpleNamespace(content='{"1": "测试图"}', reasoning_content="")

        rt.router.is_ready = lambda role: role == "vision"
        rt.router.complete = _fake_complete
        out = await rt._describe_chat_images_batch(
            [{"image_id": "img_test_1", "raw": raw, "mime": "image/png"}]
        )
        assert out == {"img_test_1": "测试图"}
        assert captured["messages"][0]["content"] == DEFAULT_VISION_BATCH_SYSTEM
        rt.config.save_prompt("vision_batch_system", "【覆盖】批量识图系统提示词")
        captured.clear()
        await rt._describe_chat_images_batch(
            [{"image_id": "img_test_1", "raw": raw, "mime": "image/png"}]
        )
        assert captured["messages"][0]["content"] == "【覆盖】批量识图系统提示词"
        rt.config.reset_prompt("vision_batch_system")

        # 2) consolidator 整编主干
        kw = dict(
            cluster={"ancestors": []},
            msgs=[
                {
                    "msg_id": "m1", "person_id": "p1", "sender_name": "甲", "is_self": False,
                    "content_text": "今天降温了", "created_at": 1_700_000_000_000,
                }
            ],
            mode="group",
            bot_pids=set(),
            bot_names=set(),
            canon_names={},
            quote_map={},
            recent_active=[],
            existing_facts=[],
            self_name="SoulBot",
        )
        sys_prompt, _user = rt.consolidator.build_cluster_prompt(**kw)
        assert DEFAULT_CONSOLIDATOR_CORE in sys_prompt
        rt.config.save_prompt("consolidator_core", "【覆盖】整编主干字段规则")
        sys_prompt2, _user2 = rt.consolidator.build_cluster_prompt(**kw)
        assert "【覆盖】整编主干字段规则" in sys_prompt2
        assert "字段要求：" not in sys_prompt2
        rt.config.reset_prompt("consolidator_core")

        # 3) reflection x3：_prompt 读取覆盖值，三个调用点都走同一入口
        refl = rt.heartflow.reflection
        assert refl._prompt("reflection_interact", DEFAULT_REFLECTION_INTERACT) == DEFAULT_REFLECTION_INTERACT
        rt.config.save_prompt("reflection_interact", "【覆盖】互动复盘")
        assert refl._prompt("reflection_interact", DEFAULT_REFLECTION_INTERACT) == "【覆盖】互动复盘"
        rt.config.reset_prompt("reflection_interact")
        src_refl = _inspect.getsource(type(refl))
        assert '_prompt("reflection_interact"' in src_refl
        assert '_prompt("reflection_sleep_public"' in src_refl
        assert '_prompt("reflection_sleep_private"' in src_refl

        # 4) growth critic 对抗审稿官
        class _FakeRouter:
            def is_ready(self, role):
                return role == "planner"

            async def complete(self, role, messages, **kwargs):
                captured["critic"] = messages
                return SimpleNamespace(content='{"pass": true, "risk": "low", "reason": "可以"}')

        res = await run_adversarial_critic(
            _FakeRouter(), kind="skill_create", title="t", summary="s", payload={"a": 1}, config=rt.config
        )
        assert res["passed"] is True
        assert captured["critic"][0]["content"] == DEFAULT_GROWTH_CRITIC
        rt.config.save_prompt("growth_critic", "【覆盖】对抗审稿官")
        captured.clear()
        await run_adversarial_critic(
            _FakeRouter(), kind="skill_create", title="t", summary="s", payload={"a": 1}, config=rt.config
        )
        assert captured["critic"][0]["content"] == "【覆盖】对抗审稿官"
        rt.config.reset_prompt("growth_critic")

        # 5) B 站视频要点备忘：调用点读取 config.get_prompt
        src_bili = _inspect.getsource(build_bilibili_read_service)
        assert 'get_prompt("bilibili_video_summary"' in src_bili
        assert "DEFAULT_BILIBILI_VIDEO_SUMMARY" in src_bili
    finally:
        await rt.stop()
