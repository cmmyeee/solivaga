from __future__ import annotations

import json
import time

import httpx
import pytest

from app.brain.growth_proposals import _proposal_fingerprint
from app.brain.hot_session import HotSessionState
from app.llm.gateway import LLMResponse
from app.runtime import SoulFlowRuntime
from app.server.api import create_app


def _client(rt: SoulFlowRuntime):
    app = create_app(rt)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:9300",
        headers={"X-SF-Token": app.state.console_token},
    )


def _seed_hot_session(rt: SoulFlowRuntime, sid: str = "web:main") -> None:
    rt.heartflow.hot_sessions._sessions[sid] = HotSessionState(
        stream_id=sid, chat_type="web", system_hash="system"
    )


async def _insert_trace(rt: SoulFlowRuntime, trace_id: str, stream_id: str, ts: int) -> None:
    await rt.db.execute(
        "INSERT INTO thought_traces(trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (trace_id, stream_id, "followup", "spoke", "测试回复", ts),
    )
    await rt.db.execute(
        "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?)",
        (f"msg_{trace_id}", stream_id, "p_peer", "群友", 0, "这是后续的人类反馈", ts + 100),
    )


async def test_identity_approval_changed_false_keeps_pending_and_route_returns_400(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        await rt.self_model.ensure_bootstrapped(
            persona_store=rt.persona_store, self_notes=rt.self_notes, self_timeline=rt.self_timeline, force=True
        )
        rt.self_model.set_section_lock("identity", True)
        note = await rt.self_notes.add_note(
            "旧的临时自我笔记", source_stream="web:main", trigger="旧证据"
        )
        note_id = note["note_id"]
        sub = await rt.growth_proposals.submit_proposal(
            kind="self_belief",
            title="锁定章节的提案",
            summary="测试未实际变更不能批准",
            payload={
                "deltas": [{"op": "add", "section": "identity", "statement": "我习惯在群里先听完再开口"}],
                "retire_note_ids": [note_id],
            },
            source_scope="web:main",
            bypass_evidence_gate=True,
            run_critic=False,
        )
        assert sub.get("ok") is True and sub.get("proposal")
        pid = sub["proposal"]["proposal_id"]

        res = await rt.growth_proposals.approve_proposal(
            pid,
            self_model=rt.self_model,
            self_notes_store=rt.self_notes,
        )
        assert res["ok"] is False
        assert "保持待审状态" in str(res.get("error") or "")
        assert res["apply_result"]["changed"] is False
        assert res.get("applied") is None and res.get("skipped") is None
        assert (await rt.growth_proposals.get(pid))["status"] == "pending"
        row = await rt.db.fetchone("SELECT archived FROM self_notes WHERE note_id = ?", (note_id,))
        assert row is not None and int(row["archived"]) == 0

        async with _client(rt) as client:
            resp = await client.post(f"/api/growth/proposals/{pid}/approve")
            assert resp.status_code == 400
        assert (await rt.growth_proposals.get(pid))["status"] == "pending"
    finally:
        await rt.stop()


async def test_sleep_direct_apply_changed_false_does_not_archive_old_note(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        await rt.self_model.ensure_bootstrapped(
            persona_store=rt.persona_store, self_notes=rt.self_notes, self_timeline=rt.self_timeline, force=True
        )
        rt.config.app.growth.proposal_review_required = False
        note = await rt.self_notes.add_note(
            "等待吸收的旧自我笔记", source_stream="web:main", trigger="旧证据"
        )
        note_id = note["note_id"]
        rt.self_model.set_section_lock("identity", True)

        class FakeRouter:
            def is_ready(self, role: str) -> bool:
                return role in ("planner", "consolidator")

            async def complete(self, role, messages, **kwargs):
                return LLMResponse(
                    content=json.dumps(
                        {
                            "thought": "想更新但章节被锁",
                            "deltas": [{"op": "add", "section": "identity", "statement": "我更愿意先听完再开口"}],
                            "retire_note_ids": [note_id],
                        },
                        ensure_ascii=False,
                    )
                )

        monkeypatch.setattr(rt.heartflow.reflection, "router", FakeRouter())
        res = await rt.heartflow.reflection._sleep_consolidate_once(force_compile=True)
        assert res["decision"] == "unchanged"
        assert res["retired_notes"] == []
        assert res["skipped"]
        row = await rt.db.fetchone("SELECT archived FROM self_notes WHERE note_id = ?", (note_id,))
        assert row is not None and int(row["archived"]) == 0
    finally:
        await rt.stop()


def test_proposal_fingerprint_normalizes_and_includes_effective_fields():
    delta = {"op": "add", "section": "identity", "statement": "我 习惯  先听完", "belief_id": "b1"}
    base = {
        "deltas": [delta],
        "synthesis_sections": {"identity": "我更 愿意  先听完"},
        "retire_note_ids": ["sn_b", "sn_a"],
        "_source_scope": "web:main",
    }
    normalized = {
        "deltas": [{**delta, "statement": "我 习惯 先听完"}],
        "synthesis_sections": {"identity": "我更 愿意 先听完"},
        "retire_note_ids": ["sn_a", "sn_b"],
        "_source_scope": " web:main ",
    }
    fp = _proposal_fingerprint("self_belief", base)
    assert fp == _proposal_fingerprint("self_belief", normalized)
    assert fp != _proposal_fingerprint("self_belief", {**base, "deltas": [{**delta, "belief_id": "b2"}]})
    assert fp != _proposal_fingerprint("self_belief", {**base, "retire_note_ids": ["sn_a"]})
    assert fp != _proposal_fingerprint("self_belief", {**base, "synthesis_sections": {"identity": "不同"}})
    assert fp != _proposal_fingerprint("self_belief", {**base, "_source_scope": "qq:group:1"})

    skill = {
        "skill_id": "Test_Skill",
        "name": "技能",
        "description": "说明",
        "when_to_use": "场景",
        "body": "这是一段足够长的技能正文",
        "allowed_tiers": ["group_social", "owner_private"],
        "status": "active",
    }
    sfp = _proposal_fingerprint("skill_create", skill)
    assert sfp == _proposal_fingerprint("skill_create", {**skill, "allowed_tiers": ["owner_private", "group_social"]})
    assert sfp != _proposal_fingerprint("skill_create", {**skill, "allowed_tiers": ["owner_private", "trusted_dm"]})
    assert sfp != _proposal_fingerprint("skill_create", {**skill, "status": "archived"})
    assert sfp != _proposal_fingerprint("skill_update", skill)


async def test_pending_proposal_dedupe_skips_critic_and_respects_belief_id(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        calls = {"n": 0}

        async def fake_critic(*args, **kwargs):
            calls["n"] += 1
            return {"verdict": "passed", "passed": True, "reason": "", "risk": "low"}

        monkeypatch.setattr("app.brain.growth_proposals.run_adversarial_critic", fake_critic)
        base_payload = {
            "deltas": [{"op": "add", "section": "identity", "statement": "我 习惯 先听完"}],
            "synthesis_sections": {"identity": "我 更 愿意 先听完"},
            "retire_note_ids": ["sn_b", "sn_a"],
        }
        first = await rt.growth_proposals.submit_proposal(
            kind="self_belief", title="去重一", summary="一", payload=base_payload,
            source_scope="web:main", bypass_evidence_gate=True, run_critic=True,
        )
        second = await rt.growth_proposals.submit_proposal(
            kind="self_belief", title="去重二", summary="二",
            payload={**base_payload, "deltas": [{**base_payload["deltas"][0], "statement": "我 习惯  先听完"}]},
            source_scope="web:main", bypass_evidence_gate=True, run_critic=True,
        )
        assert second["deduped"] is True and second["proposal_id"] == first["proposal"]["proposal_id"]
        assert calls["n"] == 1
        assert await rt.growth_proposals.count_pending() == 1

        revise_b1 = await rt.growth_proposals.submit_proposal(
            kind="self_belief", title="修订 b1", summary="b1",
            payload={"deltas": [{"op": "revise", "belief_id": "b1", "section": "identity", "statement": "我会先听完再开口"}]},
            source_scope="web:main", bypass_evidence_gate=True, run_critic=False,
        )
        revise_b2 = await rt.growth_proposals.submit_proposal(
            kind="self_belief", title="修订 b2", summary="b2",
            payload={"deltas": [{"op": "revise", "belief_id": "b2", "section": "identity", "statement": "我会先听完再开口"}]},
            source_scope="web:main", bypass_evidence_gate=True, run_critic=False,
        )
        assert not revise_b1.get("deduped")
        assert not revise_b2.get("deduped")
        assert revise_b1["proposal"]["proposal_id"] != revise_b2["proposal"]["proposal_id"]
    finally:
        await rt.stop()


async def test_reflection_cursor_is_sql_prefiltered_and_consumer_independent(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        ref = rt.heartflow.reflection
        base = int(time.time() * 1000) - 400_000
        for i in range(100):
            await _insert_trace(rt, f"tr_bulk_{i:03d}", f"qq:group:{1000 + i}", base + i * 100)

        first = await ref._recent_review_turns(limit=100, consumer="bulk_consumer")
        assert len(first) == 80
        await ref._mark_reviewed(first, consumer="bulk_consumer", scope="public")
        rest = await ref._recent_review_turns(limit=100, consumer="bulk_consumer")
        assert len(rest) == 20
        assert {x["trace"]["trace_id"] for x in first}.isdisjoint({x["trace"]["trace_id"] for x in rest})

        rest[0]["trace"]
        assert await ref._recent_review_turns(limit=10, consumer="review_once")
        one = await ref._recent_review_turns(limit=1, consumer="review_once")
        one_tid = one[0]["trace"]["trace_id"]
        await ref._mark_reviewed(one, consumer="review_once", scope="public")
        assert all(x["trace"]["trace_id"] != one_tid for x in await ref._recent_review_turns(limit=100, consumer="review_once"))
        assert any(x["trace"]["trace_id"] == one_tid for x in await ref._recent_review_turns(limit=100, consumer="sleep_public"))
    finally:
        await rt.stop()


async def test_reflection_cursor_reopens_on_followup_and_not_on_parse_error(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        ref = rt.heartflow.reflection
        ts = int(time.time() * 1000) - 10_000
        await _insert_trace(rt, "tr_cursor", "qq:group:77", ts)
        first = await ref._recent_review_turns(limit=5, consumer="sleep_public")
        assert [x["trace"]["trace_id"] for x in first] == ["tr_cursor"]
        await ref._mark_reviewed(first, consumer="sleep_public", scope="public")
        assert await ref._recent_review_turns(limit=5, consumer="sleep_public") == []

        await rt.db.execute(
            "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            ("msg_later", "qq:group:77", "p_peer", "群友", 0, "后来又补了一句", ts + 9000),
        )
        reopened_later = await ref._recent_review_turns(limit=5, consumer="sleep_public")
        assert len(reopened_later) == 1
        # Fill the 12-message post_rows window and mark reviewed; unrelated messages beyond
        # the 12-message window must NOT invalidate the cursor in active groups.
        for idx in range(3, 13):
            await rt.db.execute(
                "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (f"msg_win_{idx}", "qq:group:77", "p_peer", "群友", 0, f"跟进消息 {idx}", ts + 10_000 + idx * 100),
            )
        full_win = await ref._recent_review_turns(limit=5, consumer="sleep_public")
        assert [x["trace"]["trace_id"] for x in full_win] == ["tr_cursor"]
        await ref._mark_reviewed(full_win, consumer="sleep_public", scope="public")
        assert await ref._recent_review_turns(limit=5, consumer="sleep_public") == []
        for idx in range(13, 16):
            await rt.db.execute(
                "INSERT INTO raw_messages(msg_id, stream_id, person_id, sender_name, is_self, content_text, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (f"msg_unrelated_{idx}", "qq:group:77", "p_peer", "群友", 0, f"很久以后无关闲聊 {idx}", ts + 90_000 + idx * 100),
            )
        assert await ref._recent_review_turns(limit=5, consumer="sleep_public") == []
        assert await ref._recent_review_turns(limit=5, consumer="review_once")

        class BoomPlanner:
            async def decide(self, *args, **kwargs):
                raise RuntimeError("llm failed")

        monkeypatch.setattr(ref, "planner", BoomPlanner())
        with pytest.raises(RuntimeError, match="llm failed"):
            await ref.review_once()
        assert await ref._recent_review_turns(limit=5, consumer="review_once")
    finally:
        await rt.stop()


async def test_self_model_and_skill_store_change_hooks_invalidate_hot_sessions(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        await rt.self_model.ensure_bootstrapped(
            persona_store=rt.persona_store, self_notes=rt.self_notes, self_timeline=rt.self_timeline, force=True
        )
        _seed_hot_session(rt)
        rt.self_model.mark_attempt()
        assert rt.heartflow.hot_sessions.get("web:main") is not None

        changed = rt.self_model.apply_deltas(
            [{"op": "add", "section": "identity", "statement": "我习惯先听完再开口"}],
            summary="hook-test", source="owner_webui",
        )
        assert changed["changed"] is True
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        rt.self_model.set_section_lock("identity", True)
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        saved = await rt.skill_store.save_skill(
            skill_id="hook_skill", name="钩子技能", description="测试", when_to_use="测试",
            body="这是一段足够长的技能步骤正文。", source="test",
        )
        assert saved["ok"] is True
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        await rt.skill_store.save_skill(
            skill_id="hook_skill", name="钩子技能", description="测试", when_to_use="测试",
            body="这是第二版足够长的技能步骤正文。", source="test",
        )
        assert rt.heartflow.hot_sessions.get("web:main") is None
        _seed_hot_session(rt)
        rolled = await rt.skill_store.rollback("hook_skill", 1)
        assert rolled["ok"] is True
        assert rt.heartflow.hot_sessions.get("web:main") is None

        _seed_hot_session(rt)
        await rt.skill_store.set_status("hook_skill", "archived")
        assert rt.heartflow.hot_sessions.get("web:main") is None
        _seed_hot_session(rt)
        seeded = await rt.skill_store.seed_starter_templates()
        assert seeded["created"]
        assert rt.heartflow.hot_sessions.get("web:main") is None
    finally:
        await rt.stop()


async def test_config_manager_write_hooks_invalidate_hot_sessions(tmp_path):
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
