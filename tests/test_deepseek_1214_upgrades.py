from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.brain.planner import CognitivePlanner, planner_step_effort
from app.config import ConfigManager, ProviderConfig
from app.llm.gateway import LLMError, LLMGateway, LLMResponse, LLMToolCall
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec


def _ctx(**overrides: Any) -> ToolContext:
    base = dict(
        stream_id="qq:group:test_1214",
        platform="qq",
        chat_type="group",
        sender_uid="u_1",
        person_id="p_1",
        is_owner=False,
        trigger_type="at_mention",
    )
    base.update(overrides)
    return ToolContext(**base)


def test_parallel_read_only_tools_execute_concurrently_and_preserve_order(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        registry = ToolRegistry()

        in_flight = 0
        max_in_flight = 0
        both_started = asyncio.Event()

        async def _slow_ro(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight >= 2:
                both_started.set()
            try:
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.02)
            in_flight -= 1
            return {"ok": True, "tag": args.get("tag")}

        mut_in_flight = 0
        mut_max = 0
        mut_order: list[str] = []

        async def _mut_tool(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            nonlocal mut_in_flight, mut_max
            mut_in_flight += 1
            mut_max = max(mut_max, mut_in_flight)
            await asyncio.sleep(0.02)
            mut_order.append(str(args.get("step")))
            mut_in_flight -= 1
            return {"ok": True, "step": args.get("step")}

        registry.register(ToolSpec("ro_fetch", "只读", {"type": "object", "properties": {"tag": {"type": "string"}}}, _slow_ro, read_only=True))
        registry.register(ToolSpec("mut_write", "写入", {"type": "object", "properties": {"step": {"type": "string"}}}, _mut_tool, read_only=False))

        seen_tool_msgs: list[dict[str, Any]] = []

        class _ParallelRouter:
            def __init__(self) -> None:
                self.calls = 0

            def is_ready(self, role: str) -> bool:
                return True

            async def complete(self, role, messages, *, tools=None, temperature=0.7, max_tokens=512, reasoning_effort=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall(id="c1", name="ro_fetch", arguments={"tag": "first"}),
                            LLMToolCall(id="c2", name="ro_fetch", arguments={"tag": "second"}),
                            LLMToolCall(id="c3", name="mut_write", arguments={"step": "m1"}),
                            LLMToolCall(id="c4", name="mut_write", arguments={"step": "m2"}),
                        ],
                    )
                seen_tool_msgs.extend([m for m in messages if m.get("role") == "tool"])
                return LLMResponse(content='ok')

        planner = CognitivePlanner(cfg, _ParallelRouter(), registry)  # type: ignore[arg-type]
        dec, _ = await planner.decide([{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}], _ctx())
        assert dec.action == "speak"
        assert max_in_flight == 2, "只读工具应并发执行"
        assert mut_max == 1, "写入工具必须串行执行"
        assert mut_order == ["m1", "m2"]
        assert [m["tool_call_id"] for m in seen_tool_msgs] == ["c1", "c2", "c3", "c4"]

    asyncio.run(_run())


def test_tool_discover_unlocks_before_same_turn_parallel_call(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        registry = ToolRegistry()

        async def _deferred_handler(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"ok": True, "val": args.get("q")}

        registry.register(ToolSpec("core_ping", "核心", {"type": "object", "properties": {}}, _deferred_handler, read_only=True))
        registry.register(ToolSpec("deep_lookup", "延迟工具", {"type": "object", "properties": {"q": {"type": "string"}}}, _deferred_handler, deferred=True, read_only=True))

        seen_tool_msgs: list[dict[str, Any]] = []

        class _DiscoverBatchRouter:
            def __init__(self) -> None:
                self.calls = 0

            def is_ready(self, role: str) -> bool:
                return True

            async def complete(self, role, messages, *, tools=None, temperature=0.7, max_tokens=512, reasoning_effort=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(
                        content="",
                        tool_calls=[
                            LLMToolCall(id="d1", name="tool_discover", arguments={"names": ["deep_lookup"]}),
                            LLMToolCall(id="d2", name="deep_lookup", arguments={"q": "hello"}),
                        ],
                    )
                seen_tool_msgs.extend([m for m in messages if m.get("role") == "tool"])
                return LLMResponse(content='[SILENT]')

        planner = CognitivePlanner(cfg, _DiscoverBatchRouter(), registry)  # type: ignore[arg-type]
        await planner.decide([{"role": "system", "content": "sys"}, {"role": "user", "content": "test"}], _ctx())
        assert len(seen_tool_msgs) == 2
        assert '"val": "hello"' in str(seen_tool_msgs[1]["content"])

    asyncio.run(_run())


def test_planner_top_p_and_native_effort_tiers(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        cfg.app.heartflow.planner_top_p = 0.97

        captured: list[dict[str, Any]] = []

        class _CaptureRouter:
            def is_ready(self, role: str) -> bool:
                return True

            async def complete(self, role, messages, *, tools=None, temperature=0.7, top_p=None, max_tokens=512, reasoning_effort=None):
                captured.append({"top_p": top_p, "effort": reasoning_effort})
                return LLMResponse(content='[SILENT]')

        planner = CognitivePlanner(cfg, _CaptureRouter(), ToolRegistry())  # type: ignore[arg-type]
        await planner.decide(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "【近期对话】\n路人 -> 群: 刚吃饱"}],
            _ctx(trigger_type="name_mention"),
        )
        # 默认不暗中降档（effort=None 跟随模型配置默认），显式配置则透传
        assert captured == [{"top_p": 0.97, "effort": None}]

        # Confirm planner_step_effort never emits "medium" (DS 1214 silently maps medium -> high)
        for trig in ("heartflow_tick", "followup", "name_mention", "bili_done", "at_mention", "private_dm"):
            eff = planner_step_effort(_ctx(trigger_type=trig), 0, [{"role": "user", "content": "哈哈"}], config=cfg)
            assert eff in (None, "none", "low", "high", "max")

    asyncio.run(_run())


def test_gateway_sends_top_p_in_payload(monkeypatch: Any) -> None:
    async def _run() -> None:
        sent_payloads: list[dict[str, Any]] = []

        class _FakeResp:
            status_code = 200

            def json(self) -> dict[str, Any]:
                return {
                    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }

        class _FakeClient:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> "_FakeClient":
                return self

            async def __aexit__(self, *args: Any) -> None:
                pass

            async def post(self, url: str, *, headers: Any = None, json: Any = None) -> _FakeResp:
                sent_payloads.append(dict(json or {}))
                return _FakeResp()

        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
        gw = LLMGateway()
        prov = ProviderConfig(
            id="ds-test",
            name="DS",
            base_url="https://api.deepseek.com/v1",
            api_key="sk-test-fake",
            model="deepseek-flash",
        )
        await gw.chat_completion(prov, [{"role": "user", "content": "hi"}], top_p=0.96, reasoning_effort="low")
        assert sent_payloads[0]["top_p"] == 0.96
        assert sent_payloads[0]["reasoning_effort"] == "low"

    asyncio.run(_run())


def test_multimodal_tool_output_and_400_flatten_fallback(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        registry = ToolRegistry()

        async def _vision_stub(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {
                "ok": True,
                "text": "图里有一只戴墨镜的橘猫",
                "_attach_images": ["data:image/jpeg;base64,AAAA"],
            }

        registry.register(ToolSpec("vision_read", "读图", {"type": "object", "properties": {}}, _vision_stub, read_only=True))

        seen_contents: list[Any] = []

        class _RejectThenAcceptRouter:
            def __init__(self) -> None:
                self.calls = 0

            def is_ready(self, role: str) -> bool:
                return True

            async def complete(self, role, messages, *, tools=None, temperature=0.7, max_tokens=512, reasoning_effort=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(content="", tool_calls=[LLMToolCall(id="v1", name="vision_read", arguments={})])
                tool_msg = next(m for m in messages if m.get("role") == "tool")
                seen_contents.append(tool_msg["content"])
                if self.calls == 2:
                    # Simulate non-multimodal-tool provider rejecting list content with HTTP 400
                    assert isinstance(tool_msg["content"], list)
                    assert "_attach_images" not in tool_msg["content"][0]["text"]
                    assert tool_msg["content"][1]["type"] == "image_url"
                    raise LLMError("HTTP 400: tool content must be string", status=400)
                assert isinstance(tool_msg["content"], str)
                return LLMResponse(content='哈哈这橘猫够帅')

        planner = CognitivePlanner(cfg, _RejectThenAcceptRouter(), registry)  # type: ignore[arg-type]
        dec, _ = await planner.decide([{"role": "system", "content": "sys"}, {"role": "user", "content": "看图"}], _ctx())
        assert dec.action == "speak"
        assert len(seen_contents) == 2

    asyncio.run(_run())


def test_deepseek_native_search_opt_in_replaces_local_surf_tools(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        cfg.app.plugins.surf.enabled = True
        cfg.app.plugins.surf.allow_web_read = True
        cfg.app.plugins.surf.use_deepseek_native_search = True

        registry = ToolRegistry()

        async def _noop(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"ok": True}

        registry.register(ToolSpec("web_search", "搜", {"type": "object", "properties": {}}, _noop, category="surf", read_only=True))
        registry.register(ToolSpec("web_read", "读", {"type": "object", "properties": {}}, _noop, category="surf", read_only=True))
        registry.register(ToolSpec("memory_search", "记", {"type": "object", "properties": {}}, _noop, category="memory", read_only=True))

        seen_tools: list[list[dict[str, Any]]] = []

        class _DSRouter:
            def is_ready(self, role: str) -> bool:
                return True

            def resolve_provider(self, role: str) -> ProviderConfig:
                return ProviderConfig(
                    id="ds",
                    name="DeepSeek",
                    base_url="https://api.deepseek.com/v1",
                    api_key="sk-fake",
                    model="deepseek-flash",
                )

            async def complete(self, role, messages, *, tools=None, temperature=0.7, max_tokens=512, reasoning_effort=None, **kwargs):
                seen_tools.append(list(tools or []))
                return LLMResponse(content='[SILENT]')

        planner = CognitivePlanner(cfg, _DSRouter(), registry)  # type: ignore[arg-type]
        await planner.decide([{"role": "system", "content": "sys"}, {"role": "user", "content": "查一下"}], _ctx())

        fn_names = [t["function"]["name"] for t in seen_tools[0] if t.get("type") == "function"]
        server_types = [t["type"] for t in seen_tools[0] if t.get("type") != "function"]
        assert "memory_search" in fn_names
        assert "web_search" not in fn_names
        assert "web_read" not in fn_names
        assert "deepseek_web_search" in server_types
        assert "deepseek_read_url" in server_types

    asyncio.run(_run())
