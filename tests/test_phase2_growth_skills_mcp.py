from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import MCPServerConfig
from app.llm.gateway import LLMResponse
from app.plugins.registry import ToolContext
from app.runtime import SolivagaRuntime
from app.server.api import create_app


class _FakeSequenceRouter:
    """按序返回指定 JSON 响应的假路由器（用于精准测试 Proposer + Adversarial Critic）。"""

    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = list(payloads)
        self.calls = 0

    def is_ready(self, role: str) -> bool:
        return role in ("planner", "consolidator")

    async def complete(self, role: str, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        idx = min(self.calls, len(self.payloads) - 1)
        self.calls += 1
        return LLMResponse(content=json.dumps(self.payloads[idx], ensure_ascii=False))


async def _seed_evidence_messages(db: Any, items: list[tuple[str, str, int, str]]) -> None:
    for mid, sid, ts_ms, text in items:
        await db.execute(
            "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
            "VALUES(?, ?, 'p_friend', '群友', 0, ?, ?)",
            (mid, sid, text, ts_ms),
        )


# =====================================================================
# 1. 受控 PR 提案箱：多日多证据硬门槛 + 对抗式 Critic + 主人批准合入 + 恢复退役信念
# =====================================================================
@pytest.mark.asyncio
async def test_growth_proposal_evidence_gate_critic_and_approval(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        now_ms = int(time.time() * 1000)
        day_ms = 86_400_000
        await _seed_evidence_messages(
            rt.db,
            [
                ("ev_d1_a", "qq:group:1001", now_ms - 2 * day_ms, "最近在看数学证明和AI论文"),
                ("ev_d2_a", "qq:group:1001", now_ms - day_ms, "今天又刷到AI证明猜想的讨论"),
                ("ev_d2_b", "qq:group:1001", now_ms - day_ms + 60_000, "其实机器给答案人类没看懂更有意思"),
            ],
        )

        # (A) 只有单日/编造 msg_id -> 证据门禁自动拦截，绝不改 SELF.md！
        rt.growth_proposals.router = _FakeSequenceRouter([{"pass": True, "risk": "low", "reason": "ok"}])
        r_weak = await rt.growth_proposals.submit_proposal(
            kind="self_belief",
            title="单次偶发提案",
            summary="只有一天和假消息号",
            payload={"deltas": [{"op": "add", "section": "identity", "statement": "我以后再也不开玩笑了", "evidence_msg_ids": ["ev_d1_a", "fake_msg_999"]}]},
        )
        assert r_weak["decision"] == "insufficient_evidence"
        assert r_weak["proposal"]["status"] == "auto_rejected"
        assert "不开玩笑" not in rt.self_model.render_markdown()

        # (B) 满足多日多证据，但 Critic 判过度归纳/油腻 -> 自动拦截，不进待审箱，不改 SELF.md！
        rt.growth_proposals.router = _FakeSequenceRouter(
            [{"pass": False, "risk": "high", "reason": "把普通讨论过度升格为刻板规则"}]
        )
        r_critic_no = await rt.growth_proposals.submit_proposal(
            kind="self_belief",
            title="Critic 应拦下的提案",
            summary="测试 Critic 驳回",
            payload={
                "deltas": [
                    {
                        "op": "add",
                        "section": "identity",
                        "statement": "以后遇到硬核话题我都要先总结结论再展开三点",
                        "evidence_msg_ids": ["ev_d1_a", "ev_d2_a", "ev_d2_b"],
                    }
                ]
            },
        )
        assert r_critic_no["decision"] == "critic_rejected"
        assert r_critic_no["proposal"]["status"] == "auto_rejected"
        assert await rt.growth_proposals.count_pending() == 0

        # (C) 多日多证据 + Critic 通过 -> 进入 pending 待审，批准前仍不改生效 SELF.md！
        rt.growth_proposals.router = _FakeSequenceRouter(
            [{"pass": True, "risk": "low", "reason": "跨多日印证的真实自然兴趣，无AI腔"}]
        )
        r_ok = await rt.growth_proposals.submit_proposal(
            kind="self_belief",
            title="最近爱追AI与数学硬新闻",
            summary="跨两天三条真实对话印证",
            payload={
                "deltas": [
                    {
                        "op": "add",
                        "section": "interests_and_life",
                        "statement": "最近爱追数学和AI硬新闻的后续争论",
                        "trigger": "连续几天群聊",
                        "evidence_msg_ids": ["ev_d1_a", "ev_d2_a", "ev_d2_b"],
                    }
                ]
            },
        )
        assert r_ok["decision"] == "proposed"
        pid = r_ok["proposal"]["proposal_id"]
        assert r_ok["proposal"]["evidence_count"] == 3
        assert r_ok["proposal"]["evidence_days"] == 2
        assert "数学和AI硬新闻" not in rt.self_model.render_markdown()

        # 主人点击批准 -> 正式合入 SELF.md！
        app_res = await rt.growth_proposals.approve_proposal(pid, self_model=rt.self_model)
        assert app_res["ok"] is True
        assert "数学和AI硬新闻" in rt.self_model.render_markdown()

        # 退役后一键恢复测试（必须由主人来源触发，受控门禁会拦截非主人来源）
        bid = rt.self_model.state_dict()["beliefs"][0]["belief_id"]
        rt.self_model.apply_deltas(
            [{"op": "retire", "belief_id": bid, "section": "interests_and_life"}],
            source="owner_webui",
        )
        assert "数学和AI硬新闻" not in rt.self_model.render_markdown()
        assert rt.self_model.restore_belief(bid) is True
        assert "数学和AI硬新闻" in rt.self_model.render_markdown()
    finally:
        await rt.stop()


# =====================================================================
# 2. 按需加载 SKILL.md 软技能库 + skill_propose 走 PR + 版本回滚与纠偏淘汰
# =====================================================================
@pytest.mark.asyncio
async def test_progressive_skills_library_tools_rollback_and_demotion(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        # 初始无技能：索引为空，skill_load 自动隐藏（零 token 占用）
        assert rt.skill_store.render_index_block(trust_tier="group_social") == ""
        grp_ctx = ToolContext(
            stream_id="qq:group:1001",
            platform="qq",
            chat_type="group",
            sender_uid="10001",
            person_id="p1",
            trust_tier="group_social",
        )
        assert "skill_load" not in {s.name for s in rt.tools.available_for(grp_ctx)}

        # 模型调用 skill_propose：绝不直接写生效技能，而是进 PR 提案箱！
        rt.growth_proposals.router = _FakeSequenceRouter([{"pass": True, "risk": "low", "reason": "清晰可执行"}])
        prop_res = await rt.tools.execute(
            "skill_propose",
            {
                "skill_id": "riddle_solver",
                "name": "猜词推理玩法",
                "description": "群里玩猜词时一步步缩小范围",
                "when_to_use": "群里玩20问或海龟汤猜词游戏",
                "allowed_tiers": ["owner_private", "trusted_dm", "group_social"],
                "body": "1. 先盘点已有是/否线索。\n2. 每次只问一个高信息量问题。",
            },
            grp_ctx,
        )
        assert prop_res["ok"] is True
        assert prop_res["decision"] == "proposed"
        assert not rt.skill_store.has_active_skills()  # 批准前不生效！

        # 主人批准提案 -> 技能落盘生效
        app = await rt.growth_proposals.approve_proposal(prop_res["proposal_id"], skill_store=rt.skill_store)
        assert app["ok"] is True
        assert rt.skill_store.has_active_skills(trust_tier="group_social")
        assert "riddle_solver" in rt.skill_store.render_index_block(trust_tier="group_social")
        # allowed_tiers 不含 public_square，公开广场索引不可见且 load 被拒
        assert "riddle_solver" not in rt.skill_store.render_index_block(trust_tier="public_square")

        # 群聊中按需调用 skill_load -> 成功并计数
        load_ok = await rt.tools.execute("skill_load", {"skill_id": "riddle_solver"}, grp_ctx)
        assert load_ok["ok"] is True
        assert "高信息量问题" in load_ok["instructions"]
        pub_ctx = ToolContext(
            stream_id="bilibili:comment:1:99:1",
            platform="bilibili",
            chat_type="public_thread",
            sender_uid="20001",
            person_id="guest:bilibili:20001",
            trust_tier="public_square",
        )
        load_denied = await rt.tools.execute("skill_load", {"skill_id": "riddle_solver"}, pub_ctx)
        assert load_denied["ok"] is False

        # 更新到 v2 并测试回滚到 v1
        await rt.skill_store.save_skill(
            skill_id="riddle_solver",
            name="猜词推理玩法 v2",
            description="更新版",
            when_to_use="猜词",
            body="1. 这是 v2 新版步骤内容，测试回滚功能。",
        )
        assert rt.skill_store.list_history("riddle_solver") == [1]
        rb = await rt.skill_store.rollback("riddle_solver", 1)
        assert rb["ok"] is True
        assert "高信息量问题" in rb["skill"]["body"]

        # 连续 3 次纠偏反馈 -> 触发 needs_review 并支持 auto_archive 淘汰
        for _ in range(2):
            await rt.skill_store.record_feedback("riddle_solver", helpful=False, auto_archive=True)
        fb3 = await rt.skill_store.record_feedback("riddle_solver", helpful=False, auto_archive=True)
        assert fb3["skill"]["status"] == "archived"
    finally:
        await rt.stop()


# =====================================================================
# 3. 标准 MCP Client：真实本地 stdio 子进程 + Streamable HTTP Mock + 信任域隔离
# =====================================================================
@pytest.mark.asyncio
async def test_mcp_client_stdio_and_streamable_http_bridge(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        # (A) 真实本地 stdio MCP Server 子进程（纯标准库 Python 实现 JSON-RPC 2.0）
        server_script = tmp_path / "mini_mcp_server.py"
        server_script.write_text(
            """
import json, sys
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "serverInfo": {"name": "mini-math", "version": "0.1"}}}
    elif method == "tools/list":
        out = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "add_nums", "description": "Add two numbers", "inputSchema": {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a", "b"]}}]}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        ans = int(args.get("a", 0)) + int(args.get("b", 0))
        out = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"sum={ans}"}]}}
    else:
        continue
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
""",
            encoding="utf-8",
        )
        cfg = rt.config.app.model_copy(deep=True)
        cfg.mcp.enabled = True
        cfg.mcp.servers = [
            MCPServerConfig(
                server_id="localmath",
                name="本地算术 MCP",
                enabled=True,
                transport="stdio",
                command=sys.executable,
                args=[str(server_script)],
                allowed_tiers=["owner_private"],
                read_only=True,
                deferred=True,
            ),
            MCPServerConfig(
                server_id="remotehttp",
                name="远端 HTTP MCP",
                enabled=True,
                transport="http",
                url="https://mcp.example.test/rpc",
                allowed_tiers=["owner_private", "public_square"],
                read_only=True,
                deferred=False,
            ),
        ]
        rt.config.save_app(cfg)

        # 配置 HTTP Mock Transport（验证 Streamable HTTP SSE + Session-Id）
        def _http_mcp_handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            m = body.get("method")
            mid = body.get("id")
            if m == "initialize":
                return httpx.Response(
                    200,
                    headers={"Mcp-Session-Id": "sess_xyz", "Content-Type": "application/json"},
                    json={"jsonrpc": "2.0", "id": mid, "result": {"serverInfo": {"name": "http-demo"}}},
                )
            if m == "notifications/initialized":
                return httpx.Response(202, headers={"Mcp-Session-Id": "sess_xyz"})
            if m == "tools/list":
                assert req.headers.get("mcp-session-id") == "sess_xyz"
                sse = "event: message\ndata: " + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": mid,
                        "result": {
                            "tools": [
                                {
                                    "name": "ping_check",
                                    "description": "Public health ping",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    }
                ) + "\n\n"
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode("utf-8"))
            if m == "tools/call":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "pong_ok"}]}},
                )
            return httpx.Response(404)

        rt.mcp_manager._http_client_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_http_mcp_handler)
        )

        r_start = await rt.mcp_manager.start_all()
        assert r_start["connected"] == 2

        owner_ctx = ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p_o", is_owner=True)
        pub_ctx = ToolContext(stream_id="bilibili:comment:1:1:1", platform="bilibili", chat_type="public_thread", sender_uid="99", person_id="guest:b:99", is_owner=False)

        # 权限校验：localmath 仅 owner_private 可见；remotehttp 允许 public_square 可见
        owner_tools = {s.name for s in rt.tools.available_for(owner_ctx)}
        pub_tools = {s.name for s in rt.tools.available_for(pub_ctx)}
        assert "mcp_localmath__add_nums" in owner_tools
        assert "mcp_localmath__add_nums" not in pub_tools
        assert "mcp_remotehttp__ping_check" in pub_tools

        # 真实调用 stdio 子进程工具 + HTTP 工具
        res_add = await rt.tools.execute("mcp_localmath__add_nums", {"a": 19, "b": 23}, owner_ctx)
        assert res_add["ok"] is True and res_add["output"] == "sum=42"
        res_ping = await rt.tools.execute("mcp_remotehttp__ping_check", {}, pub_ctx)
        assert res_ping["ok"] is True and res_ping["output"] == "pong_ok"
    finally:
        await rt.stop()


# =====================================================================
# 4. Phase 2 REST API 端到端测试
# =====================================================================
@pytest.mark.asyncio
async def test_phase2_rest_apis_end_to_end(tmp_path: Path) -> None:
    rt = SolivagaRuntime(tmp_path)
    await rt.start()
    try:
        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            # Growth config & PR proposal + approve（通过真实 Critic 审稿，不再允许请求绕过门禁）
            rt.growth_proposals.router = _FakeSequenceRouter([{"pass": True, "risk": "low", "reason": "技能清晰可执行"}])
            r_gcfg = await client.put(
                "/api/growth/config",
                json={"proposal_review_required": True, "min_evidence_count": 3, "min_distinct_days": 2},
            )
            assert r_gcfg.status_code == 200 and r_gcfg.json()["config"]["min_distinct_days"] == 2

            r_pr = await client.post(
                "/api/growth/proposals",
                json={
                    "kind": "skill_create",
                    "title": "测试技能提案",
                    "summary": "API 端到端测试",
                    "payload": {
                        "skill_id": "api_demo_skill",
                        "name": "API 演示技能",
                        "description": "演示用技能",
                        "when_to_use": "用户提到演示测试时",
                        "body": "1. 保持简洁。\n2. 确认结果后回复。",
                    },
                },
            )
            assert r_pr.status_code == 200 and r_pr.json()["decision"] == "proposed"
            pid = r_pr.json()["proposal"]["proposal_id"]

            r_app = await client.post(f"/api/growth/proposals/{pid}/approve", json={})
            assert r_app.status_code == 200 and r_app.json()["proposal"]["status"] == "approved"

            # Skills list + seed templates + feedback
            r_seed = await client.post("/api/skills/seed_templates")
            assert r_seed.status_code == 200 and "fact_check_rumor" in r_seed.json()["created"]

            r_sk = await client.get("/api/skills")
            assert r_sk.status_code == 200
            sk_ids = {s["skill_id"] for s in r_sk.json()["items"]}
            assert {"api_demo_skill", "fact_check_rumor", "group_riddle_game"} <= sk_ids

            # MCP server CRUD (disabled so no live network needed)
            r_mcp = await client.post(
                "/api/mcp/servers",
                json={
                    "server_id": "demo_http",
                    "name": "Demo MCP",
                    "transport": "http",
                    "url": "https://example.invalid/mcp",
                    "enabled": False,
                    "allowed_tiers": ["owner_private"],
                },
            )
            assert r_mcp.status_code == 200
            assert any(s["server_id"] == "demo_http" for s in r_mcp.json()["servers"])
            r_del = await client.delete("/api/mcp/servers/demo_http")
            assert r_del.status_code == 200
            assert not any(s["server_id"] == "demo_http" for s in r_del.json()["servers"])
    finally:
        await rt.stop()
