"""自我进化全链路清理（v1.2.38）兼容性与契约回归单测。"""
from __future__ import annotations

import inspect
import json
import time
import pytest
from httpx import ASGITransport, AsyncClient

from app.brain.autonomy import INTENTION_KINDS, IntentionStore
from app.brain.prompt_overrides import PROMPT_SPECS
from app.brain.prompt_static import build_planner_system_prompt
from app.config import ConfigManager
from app.db.sqlite import Database
from app.memory.self_timeline import SelfTimelineStore
from app.memory.vault import MemoryVault
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def test_legacy_app_yaml_and_prompts_yaml_load_cleanly(tmp_path):
    """老版本残留的 growth / sleep_consolidate_* / max_active_self_notes / 废弃 prompts 键必须无报错加载。"""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "app.yaml").write_text(
        """
growth:
  proposal_review_required: true
  min_evidence_count: 3
  min_distinct_days: 2
  critic_enabled: true
  skills_enabled: true
autonomy:
  enabled: true
  sleep_consolidate_enabled: true
  sleep_reasoning_effort: high
  sleep_consolidate_mode: interval
  sleep_consolidate_interval_hours: 12.0
  sleep_consolidate_time: "03:30"
memory:
  max_active_self_notes: 6
  private_self_policy: abstracted
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (cfg_dir / "prompts.yaml").write_text(
        """
reflection_sleep_public: "旧睡眠提示词覆盖"
growth_critic: "旧审稿提示词覆盖"
constitution_gate: "旧宪法审校覆盖"
planner_rules: "保留的有效规则覆盖"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    cm = ConfigManager(tmp_path)
    assert not hasattr(cm.app, "growth")
    assert not hasattr(cm.app.autonomy, "sleep_consolidate_enabled")
    assert not hasattr(cm.app.autonomy, "sleep_reasoning_effort")
    assert not hasattr(cm.app.memory, "max_active_self_notes")
    assert not hasattr(cm.app.memory, "private_self_policy")

    spec_keys = {s.key for s in PROMPT_SPECS}
    for removed in (
        "constitution_gate",
        "reflection_interact",
        "reflection_sleep_public",
        "reflection_sleep_private",
        "growth_critic",
    ):
        assert removed not in spec_keys
    assert cm.get_prompt("planner_rules", "default") == "保留的有效规则覆盖"


def test_legacy_evolution_idea_intention_loads_and_resolves_but_new_rejected(tmp_path):
    """旧 intentions.json 里的 evolution_idea 条目仍可加载、展示并完结；禁止新增 evolution_idea/reflect。"""
    assert "evolution_idea" not in INTENTION_KINDS
    assert INTENTION_KINDS == ("explore", "chat_followup", "reminder")

    vault_root = tmp_path / "data" / "memory"
    self_dir = vault_root / "self"
    self_dir.mkdir(parents=True, exist_ok=True)
    now = int(time.time() * 1000)
    (self_dir / "intentions.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "intention_id": "int_legacy01",
                        "content": "历史遗留的想法",
                        "kind": "evolution_idea",
                        "target_stream_id": "web:main",
                        "status": "open",
                        "created_at": now,
                        "due_at": 0,
                        "updated_at": now,
                        "note": "",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = IntentionStore(vault_root)
    snap = store.render_all_snapshot()
    assert "int_legacy01" in snap
    assert "历史遗留的想法" in snap

    resolved = store.resolve("int_legacy01", status="done", note="已清理")
    assert resolved is not None and resolved["status"] == "done"

    with pytest.raises(ValueError):
        store.add(content="新进化点子", kind="evolution_idea")
    with pytest.raises(ValueError):
        store.add(content="新反思点子", kind="reflect")


async def test_legacy_sqlite_tables_preserved_no_drop_table(tmp_path):
    """数据库初始化严禁 DROP TABLE，历史冷表必须完整保留在 schema 中。"""
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {str(r["name"]) for r in rows}
        for legacy_table in (
            "growth_proposals",
            "reflection_cursors",
            "self_notes",
            "skill_stats",
            "expression_patterns",
        ):
            assert legacy_table in tables
    finally:
        await db.close()


async def test_pruned_and_preserved_routes_contract(tmp_path):
    """被砍路由全部返回 404，同文件共存的 MCP / usage / logs / persona / timeline / persons 必须全部 200。"""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        assert not hasattr(rt, "self_model")
        assert not hasattr(rt, "self_notes")
        assert not hasattr(rt, "persona_store")
        assert not hasattr(rt, "growth_proposals")
        assert not hasattr(rt, "skill_store")

        app = create_app(rt)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1:9300",
            headers=headers,
        ) as c:
            for removed_path in (
                "/api/growth/config",
                "/api/growth/proposals",
                "/api/skills",
                "/api/self_model",
                "/api/memory/self_notes",
                "/api/brain/expressions",
            ):
                resp = await c.get(removed_path)
                assert resp.status_code == 404, f"{removed_path} expected 404 got {resp.status_code}"

            r_pe = await c.post("/api/persona/evolution", json={"action": "add", "trait": "x"})
            assert r_pe.status_code == 404

            r_se = await c.post("/api/autonomy/trigger", json={"mode": "self_evolve"})
            assert r_se.status_code == 400

            for kept_path in (
                "/api/mcp/servers",
                "/api/usage",
                "/api/logs",
                "/api/config/persona",
                "/api/persons",
                "/api/brain/state",
            ):
                resp = await c.get(kept_path)
                assert resp.status_code == 200, f"{kept_path} expected 200 got {resp.status_code}: {resp.text}"

            # /api/config/persona 不再返回 evolution / voice_style_preview
            persona_body = (await c.get("/api/config/persona")).json()
            assert "evolution" not in persona_body
            assert "voice_style_preview" not in persona_body

            # /api/brain/state 不再返回 max_active_self_notes
            state_body = (await c.get("/api/brain/state")).json()
            assert "max_active_self_notes" not in (state_body.get("memory") or {})
    finally:
        await rt.stop()


def test_planner_system_prompt_has_no_self_model_block(tmp_path):
    """固定 System Prompt 只含 persona.md + timeline.md + speaking_style，不再注入 <self_model>。"""
    assert "self_model" not in inspect.signature(build_planner_system_prompt).parameters
    cm = ConfigManager(tmp_path)
    vault = MemoryVault(tmp_path / "data" / "memory")
    tl = SelfTimelineStore(vault, born_date="2026-11-19", owner_name="主人")
    tl.ensure_born_milestone()
    sys_prompt, sys_hash = build_planner_system_prompt(cm, self_timeline=tl)
    assert "<identity>" in sys_prompt
    assert "<speaking_style>" in sys_prompt
    assert "<self_model>" not in sys_prompt
    assert "活体自我模型" not in sys_prompt
    assert sys_hash


def _seed_hot_session(rt: SoulFlowRuntime) -> None:
    rt.heartflow.hot_sessions.commit_turn(
        "web:main",
        chat_type="web",
        system_msg={"role": "system", "content": "sys"},
        system_hash="h1",
        user_msg={"role": "user", "content": "hi"},
        turn_exchange=[{"role": "assistant", "content": "hello"}],
        last_msg_id="m_1",
        seen_msg_ids=["m_1"],
    )
    assert rt.heartflow.hot_sessions.get("web:main") is not None


async def test_config_manager_write_hooks_invalidate_hot_sessions(tmp_path):
    """配置、人设与提示词写操作仍自动作废 HotSession。"""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        _seed_hot_session(rt)
        rt.config.write_persona_text("核心人设测试")
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        rt.config.save_app(rt.config.app)
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        rt.config.save_prompt("planner_rules", "自定义测试规则")
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        rt.config.reset_prompt("planner_rules")
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        rt.config.reset_all_prompts()
        assert rt.heartflow.hot_sessions.get("web:main") is None
    finally:
        await rt.stop()


async def test_personality_facts_respect_visibility_domain(tmp_path):
    """私聊里提炼的性格事实只挂在 private:<peer>，不该出现在群里的人物块。"""
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        rec = await rt.persons.upsert_seen(
            "qq", "10002", "阿测", stream_tag="qq:private:10002"
        )
        pid = rec.person_id
        await rt.persons.upsert_fact(
            person_id=pid,
            category="personality",
            slot_key="trait",
            content="遇到压力会先自嘲",
            visibility="private:10002",
            source_stream="qq:private:10002",
            confidence=0.9,
        )
        in_group = await rt.persons.read_personality_facts(
            pid, limit=2, chat_type="group", stream_id="qq:group:10001", strict_group=True, unified=False
        )
        assert not any("自嘲" in x for x in in_group)
        in_private = await rt.persons.read_personality_facts(
            pid, limit=2, chat_type="private", stream_id="qq:private:10002", peer_pid="10002"
        )
        assert any("自嘲" in x for x in in_private)
    finally:
        await rt.stop()


def test_review_important_no_stale_copy_or_templates(tmp_path):
    """整分支终审 4 项 Important 回归锁：新手引导、脑区页、发行模板与时间线文案零残留已删子系统。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]

    onboarding = (root / "web" / "js" / "onboarding.js").read_text(encoding="utf-8")
    for stale in (
        "自主成长",
        "自我认知",
        "临时笔记",
        "记忆与成长",
        "可演化活体自我",
        "私域素材进全局自我策略",
        "睡眠整合",
        "SELF.md",
    ):
        assert stale not in onboarding, f"onboarding.js still mentions {stale!r}"

    brain_js = (root / "web" / "js" / "pages" / "brain.js").read_text(encoding="utf-8")
    for stale in ("睡眠整合", "自我认知审校", "成长提案审校"):
        assert stale not in brain_js, f"brain.js still mentions {stale!r}"

    beta_readme = (root / "desktop" / "beta_template" / "README_BETA.txt").read_text(encoding="utf-8")
    assert "SKILL.md" not in beta_readme and "成长与技能" not in beta_readme
    for tpl_rel in ("desktop/beta_template/config/app.yaml", "config/app.example.yaml"):
        tpl = (root / tpl_rel).read_text(encoding="utf-8")
        assert "\ngrowth:" not in tpl, f"{tpl_rel} still ships removed growth: block"

    vault = MemoryVault(tmp_path / "data" / "memory")
    tl = SelfTimelineStore(vault, born_date="2026-11-19", owner_name="主人")
    assert tl.record_model_if_changed("test-model-v1") is True
    assert "人格演化" not in "\n".join(tl.list_entries())
    assert tl.append_self_milestone("第一条测试里程碑记录", max_per_7_days=1)["ok"] is True
    limited = tl.append_self_milestone("第二条超限里程碑记录", max_per_7_days=1)
    assert limited["ok"] is False and limited.get("rate_limited") is True
    assert "self_notes" not in str(limited.get("error") or "")
