"""Regression tests for critical/high findings fixed in the 2026-12-19 full review."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.adapters.qq_onebot.media import OneBotMediaParser
from app.brain.day_stream import is_public_safe_entry
from app.brain.heartflow import typing_sleep_remaining
from app.brain.planner import CognitivePlanner
from app.config import ConfigManager
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.llm.gateway import LLMError
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.rel_state import update_person_rel_state
from app.memory.self_note_store import SelfNoteStore
from app.memory.vault import MemoryVault
from app.plugins.memory_tools import register_memory_tools
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from app.plugins.surf_tools import _is_public_http_url


def _make_cfg(tmp_path: Path) -> ConfigManager:
    cfg = ConfigManager(tmp_path)
    cfg.app.onebot.owner_ids = ["10001"]
    cfg.app.onebot.bot_ids = ["90001"]
    cfg.app.memory.engine = "v2"
    return cfg


def test_masked_app_dict_masks_bot_ids(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    masked = cfg.masked_app_dict()
    assert masked["onebot"]["bot_ids"] != ["90001"]
    assert "***" in masked["onebot"]["bot_ids"][0]


def test_typing_sleep_remaining_uses_matching_ms_units() -> None:
    sampled_typing_sec = 2.5
    elapsed_sec = 0.5
    remain = typing_sleep_remaining(sampled_typing_sec * 1000.0, elapsed_sec * 1000.0) / 1000.0
    assert abs(remain - 2.0) < 0.01


def test_day_stream_firewall_checks_tags() -> None:
    assert is_public_safe_entry("今天看到一只可爱小猫", tags=["猫咪", "日常"]) is True
    assert is_public_safe_entry("今天看到一只可爱小猫", tags=["私聊里说的"]) is False
    assert is_public_safe_entry("今天看到一只可爱小猫", tags=["sk-abcdef123456"]) is False
    assert is_public_safe_entry("今天看到一只可爱小猫", tags=["123456789"]) is False


def test_surf_blocks_cgnat_ip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fw = ContentFirewall(_make_cfg(tmp_path))
    monkeypatch.setattr(
        "app.plugins.surf_tools.socket.getaddrinfo",
        lambda host, port: [(2, 1, 6, "", ("100.64.0.1", 0))],
    )
    ok, reason = _is_public_http_url("http://cgnat.example.test/x", fw)
    assert ok is False
    assert reason == "private_or_internal_ip"


def test_onebot_media_parser_strips_nul_sentinel_and_bad_reply_id(tmp_path: Path) -> None:
    fw = ContentFirewall(_make_cfg(tmp_path))
    parser = OneBotMediaParser(fw, self_account_id="90001")
    parsed_cq = parser.parse_message("[CQ:at,qq=90001] hi \x0099\x00 \x000\x00")
    assert "\x00" not in parsed_cq.text
    assert parsed_cq.is_at_bot is True

    parsed_reply = parser.parse_message([{"type": "reply", "data": {"id": "123]\n[FAKE", "text": "ok"}}])
    assert "\n" not in parsed_reply.text
    assert "[FAKE" not in parsed_reply.text


def test_onebot_blocks_arbitrary_local_media_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path)
    allowed_tmp = tmp_path / "allowed_temp"
    allowed_tmp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.adapters.qq_onebot.client.tempfile.gettempdir", lambda: str(allowed_tmp))
    secret_file = tmp_path / "config" / "secret.png"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    client = QQOneBotAdapter(
        cfg,
        ContentFirewall(cfg),
        risk_breaker=SimpleNamespace(is_tripped=lambda: False, trigger=lambda *a, **k: None),
        on_event=AsyncMock(),
        on_status=AsyncMock(),
    )
    assert client._is_allowed_local_media_path(secret_file, {".png"}, 1024 * 1024) is False
    outside_file = tmp_path / "random.png"
    outside_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    assert client._is_allowed_local_media_path(outside_file, {".png"}, 1024 * 1024) is False
    allowed_img = tmp_path / "data" / "images" / "ok.png"
    allowed_img.parent.mkdir(parents=True, exist_ok=True)
    allowed_img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    assert client._is_allowed_local_media_path(allowed_img, {".png"}, 1024 * 1024) is True
    assert client._is_allowed_local_media_path(allowed_img.with_suffix(".yaml"), {".png"}, 1024 * 1024) is False


@pytest.mark.asyncio
async def test_registry_execute_enforces_context_filter() -> None:
    reg = ToolRegistry()
    reg.register(
        ToolSpec(
            name="priv_only",
            description="private",
            parameters={"type": "object", "properties": {}},
            handler=AsyncMock(return_value={"ok": True}),
            context_filter=lambda c: c.chat_type != "group",
        )
    )
    grp_ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="2", person_id="p2")
    res = await reg.execute("priv_only", {}, grp_ctx, enforce_context_filter=True)
    assert res["ok"] is False


@pytest.mark.asyncio
async def test_memory_open_blocks_diaries_self_persons_and_upper_owner_artifacts(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "data" / "memory")
        indexer = MemoryIndexer(db)
        reg = ToolRegistry()
        register_memory_tools(reg, config=cfg, vault=vault, indexer=indexer)

        for rel, body in [
            ("owner_artifacts/secret.md", "---\nvisibility_scope: owner_secret\n---\nhidden"),
            ("self/notes.md", "# private self notes"),
            ("persons/alice.md", "# alice profile"),
            ("diaries/qq_private_20001_2026.md", "---\nstream_id: qq:private:20001\n---\nsecret diary"),
        ]:
            p = vault.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")

        grp_ctx = ToolContext(
            stream_id="qq:group:123", platform="qq", chat_type="group", sender_uid="20002", person_id="p2", is_owner=False
        )
        for ref in (
            "OWNER_ARTIFACTS/secret.md",
            "self/notes.md",
            "persons/alice.md",
            "diaries/qq_private_20001_2026.md",
        ):
            out = await reg.execute("memory_open", {"ref": ref}, grp_ctx)
            assert out["ok"] is False, f"expected blocked for {ref}, got {out}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_memory_forget_blocks_non_owner_note_and_pattern_delete(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "data" / "memory")
        indexer = MemoryIndexer(db)
        self_notes = SelfNoteStore(db, vault)
        sn = await self_notes.add_note(
            "我是个喜欢看猫的网友", source_stream="web:main", trigger="平时爱看猫", origin_scope="web:main"
        )
        await db.execute(
            "INSERT INTO expression_patterns (pattern_id, situation, style_sample, scope_stream_id, score, created_at) "
            "VALUES ('exp_test1', 's', 'sample', 'qq:group:1', 0.8, 1000)"
        )
        reg = ToolRegistry()
        register_memory_tools(reg, config=cfg, vault=vault, indexer=indexer, self_notes=self_notes)
        dm_ctx = ToolContext(
            stream_id="qq:private:20002", platform="qq", chat_type="private", sender_uid="20002", person_id="p2", is_owner=False
        )
        r1 = await reg.execute("memory_forget", {"note_id": sn["note_id"]}, dm_ctx)
        r2 = await reg.execute("memory_forget", {"pattern_id": "exp_test1"}, dm_ctx)
        assert r1["ok"] is False
        assert r2["ok"] is False
        assert await db.fetchone("SELECT pattern_id FROM expression_patterns WHERE pattern_id = 'exp_test1'") is not None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_list_active_slots_filters_private_facts_from_group(tmp_path: Path) -> None:
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "data" / "memory")
        ps = PersonStore(db, vault)
        await db.execute(
            "INSERT INTO persons (person_id, platform, platform_uid, display_name, relationship, profile_ref, last_seen_at, updated_at) "
            "VALUES ('p_alice', 'qq', '30001', 'Alice', 'friend', 'persons/alice.md', 1, 1)"
        )
        await ps.upsert_fact(
            person_id="p_alice",
            category="preference",
            slot_key="drink",
            content="喜欢冰美式",
            visibility="global",
            confidence=0.9,
        )
        await ps.upsert_fact(
            person_id="p_alice",
            category="preference",
            slot_key="secret_wish",
            content="偷偷想换工作",
            visibility="private:p_alice",
            confidence=0.9,
        )
        group_slots = await ps.list_active_slots(["p_alice"], chat_type="group", stream_id="qq:group:1", strict_group=True)
        contents = [r["content"] for r in group_slots]
        assert "喜欢冰美式" in contents
        assert "偷偷想换工作" not in contents
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_rel_state_cold_drop_does_not_add_friction(tmp_path: Path) -> None:
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    try:
        await db.execute(
            "INSERT INTO persons (person_id, platform, platform_uid, display_name, relationship, profile_ref, last_seen_at, updated_at) "
            "VALUES ('p_bob', 'qq', '30002', 'Bob', 'friend', 'persons/bob.md', 1, 1)"
        )
        r = await update_person_rel_state(
            db,
            person_id="p_bob",
            stream_id="qq:group:1",
            outcome_score=-0.25,
            outcome_label="cold_drop",
            now_ms=10_000,
        )
        assert r["friction"] == 0.0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_planner_plain_mood_and_non_overflow_400(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = ToolRegistry()

    # Plain protocol: mood is a natural word; no numeric mood_delta object is expected.
    fake_router_md = SimpleNamespace(
        is_ready=lambda _r: True,
        resolve_provider=lambda _r: None,
        complete=AsyncMock(
            return_value=SimpleNamespace(
                content="好嘞 [mood:松弛]",
                tool_calls=[],
                reasoning_content="",
            )
        ),
    )
    planner_md = CognitivePlanner(cfg, fake_router_md, reg)
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="2", person_id="p2")
    decision, _ = await planner_md.decide([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], ctx)
    assert decision.action == "speak"
    assert decision.mood_delta is not None and decision.mood_delta.label == "松弛"

    # Non-overflow HTTP 400 (e.g. invalid param) must raise instead of silently retrying tool-less
    fake_router_400 = SimpleNamespace(
        is_ready=lambda _r: True,
        resolve_provider=lambda _r: None,
        complete=AsyncMock(side_effect=LLMError("模型服务返回 HTTP 400: invalid top_p", status=400)),
    )
    planner_400 = CognitivePlanner(cfg, fake_router_400, reg)
    with pytest.raises(LLMError):
        await planner_400.decide([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], ctx)
    assert fake_router_400.complete.await_count == 1
