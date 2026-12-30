"""Task 5 regressions: per-group QQ cards, ghost UID guard, and current-window refs."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

from app.adapters.qq_onebot.cache import OneBotLazyCache
from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.brain.person_ref import build_person_refs, resolve_person_ref_async
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker
from app.memory.person_store import PersonStore
from app.memory.recall import RecallBundle
from app.memory.vault import MemoryVault
from app.schemas import ChatStreamState, PersonRecord, SelfState


def _prompt_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")


def test_onebot_cache_isolates_member_names_by_group():
    cache = OneBotLazyCache()
    # A legacy/global member entry must never leak into a group-scoped lookup.
    cache.members["990001"] = "旧全局群名片"
    assert cache.member_name("990001", group_id="88001") == ""
    cache.set_member_name("990001", "群A名片", group_id="88001")
    cache.set_member_name("990001", "群B名片", group_id="88002")
    assert cache.member_name("990001", group_id="88001") == "群A名片"
    assert cache.member_name("990001", group_id="88002") == "群B名片"
    assert cache.member_name("990001") == "旧全局群名片"
    assert cache.can_lookup_member("990001", group_id="88003") is True
    cache.mark_member_attempt("990001", group_id="88003")
    assert cache.can_lookup_member("990001", group_id="88003") is False
    assert cache.can_lookup_member("990001", group_id="88004") is True


async def test_onebot_client_prefers_group_card_and_keeps_private_remark(tmp_path):
    cm = ConfigManager(tmp_path)
    cm.app.onebot.account_id = "999999"
    cm.app.onebot.group_enabled = True
    events: list[Any] = []

    async def _on_event(ev):
        events.append(ev)

    adapter = QQOneBotAdapter(cm, ContentFirewall(cm), RiskBreaker(), on_event=_on_event)
    adapter.online = False
    adapter.cache.update_friends(
        [{"user_id": "990002", "nickname": "QQ昵称", "remark": "好友备注名"}],
        self_id="999999",
    )

    def group_payload(gid: str, card: str, mid: str) -> dict[str, Any]:
        return {
            "post_type": "message",
            "message_type": "group",
            "group_id": gid,
            "user_id": "990002",
            "message_id": mid,
            "time": int(time.time()),
            "message": [{"type": "text", "data": {"text": "大家好"}}],
            "raw_message": "大家好",
            "sender": {"user_id": "990002", "card": card, "nickname": "QQ昵称", "remark": "好友备注名"},
        }

    await adapter.handle_raw_event_for_test(group_payload("88001", "群A名片", "m1"))
    await adapter.handle_raw_event_for_test(group_payload("88002", "群B名片", "m2"))
    await adapter.handle_raw_event_for_test(group_payload("88001", "群A名片", "m3"))
    group_events = [e for e in events if e.chat_type == "group"]
    assert [e.sender_name for e in group_events] == ["群A名片", "群B名片", "群A名片"]
    assert adapter.cache.member_name("990002", group_id="88002") == "群B名片"

    await adapter.handle_raw_event_for_test({
        "post_type": "message",
        "message_type": "private",
        "user_id": "990002",
        "message_id": "m4",
        "time": int(time.time()),
        "message": [{"type": "text", "data": {"text": "私聊"}}],
        "raw_message": "私聊",
        "sender": {"user_id": "990002", "nickname": "QQ昵称", "remark": "好友备注名"},
    })
    private_events = [e for e in events if e.chat_type == "private"]
    assert private_events and private_events[-1].sender_name.startswith("好友备注名")


async def test_person_store_keeps_one_person_with_concurrent_per_group_cards(tmp_path):
    db = Database(tmp_path / "b.sqlite")
    await db.connect()
    try:
        store = PersonStore(db, MemoryVault(tmp_path / "vault"))
        a, b = await asyncio.gather(
            store.upsert_seen("qq", "990003", "名片A", stream_id="qq:group:88001", stream_tag="群A"),
            store.upsert_seen("qq", "990003", "名片B", stream_id="qq:group:88002", stream_tag="群B"),
        )
        assert a.person_id and a.person_id == b.person_id
        rec = await store.get(a.person_id)
        assert rec is not None
        assert rec.group_cards["qq:group:88001"] == "名片A"
        assert rec.group_cards["qq:group:88002"] == "名片B"
        assert rec.display_name_for_stream("qq:group:88001") == "名片A"
        assert rec.display_name_for_stream("qq:group:88002") == "名片B"
        rows = await db.fetchall("SELECT person_id FROM persons WHERE platform_uid = ?", ("990003",))
        assert len(rows) == 1

        ghost = await store.upsert_seen("qq", "0", "系统通知", stream_id="qq:group:88001", stream_tag="群A")
        blank = await store.upsert_seen("qq", "", "系统通知", stream_id="qq:group:88001", stream_tag="群A")
        assert ghost.person_id == "" and blank.person_id == ""
        ghost_rows = await db.fetchall(
            "SELECT person_id FROM persons WHERE platform = 'qq' AND platform_uid IN ('', '0')"
        )
        ghost_idents = await db.fetchall(
            "SELECT person_id FROM person_identities WHERE platform = 'qq' AND platform_uid IN ('', '0')"
        )
        assert ghost_rows == [] and ghost_idents == []
    finally:
        await db.close()


async def test_person_store_bad_card_json_and_merge_preserve_cards(tmp_path):
    db = Database(tmp_path / "b.sqlite")
    await db.connect()
    try:
        store = PersonStore(db, MemoryVault(tmp_path / "vault"))
        left = await store.upsert_seen("qq", "990004", "左群名片", stream_id="qq:group:88001", stream_tag="群A")
        right = await store.upsert_seen("qq", "990005", "右群名片", stream_id="qq:group:88002", stream_tag="群B")
        await db.execute("UPDATE persons SET group_cards_json = ? WHERE person_id = ?", ("not-json", right.person_id))
        broken = await store.get(right.person_id)
        assert broken is not None and broken.group_cards == {}
        # Restore a valid card before merge, then verify the target keeps both streams.
        await store.upsert_seen("qq", "990005", "右群名片", stream_id="qq:group:88002", stream_tag="群B")
        res = await store.merge_persons(left.person_id, right.person_id)
        assert res["ok"] is True
        merged = await store.get(left.person_id)
        assert merged is not None
        assert merged.group_cards["qq:group:88001"] == "左群名片"
        assert merged.group_cards["qq:group:88002"] == "右群名片"
    finally:
        await db.close()


async def test_prompt_context_renders_current_group_card_and_other_cards(tmp_path):
    now = int(time.time() * 1000)
    rec = PersonRecord(
        person_id="p_990006",
        platform="qq",
        platform_uid="990006",
        display_name="QQ昵称",
        canonical_name="QQ昵称",
        relationship="friend",
        short_gist="常聊游戏",
        profile_ref="persons/p_990006.md",
        last_seen_at=now,
        updated_at=now,
        group_cards={
            "qq:group:88001": "名片A",
            "qq:group:88002": "名片B",
            "qq:group:88003": "名片C",
        },
    )
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    stream = ChatStreamState(stream_id="qq:group:88001", platform="qq", chat_type="group", chat_name="群A")
    msgs = [{
        "msg_id": "m1", "created_at": now, "is_self": False, "sender_name": "名片A",
        "person_id": rec.person_id, "content_text": "在吗",
    }]
    out = pb.build_planner_messages(
        self_state=SelfState(), stream=stream, recall=RecallBundle(persons=[rec]),
        recent_messages=msgs, trigger_type="at_mention",
    )
    user_txt = _prompt_text(out[1])
    assert "【认得的人】" in user_txt
    assert "- 名片A(id=p_990006" in user_txt
    assert "他群名片:名片B/名片C" in user_txt

    public_stream = ChatStreamState(
        stream_id="bili:public_thread:1", platform="bilibili", chat_type="public_thread", chat_name="评论区"
    )
    public_out = pb.build_planner_messages(
        self_state=SelfState(), stream=public_stream, recall=RecallBundle(persons=[rec]),
        recent_messages=[], trigger_type="comment_mention",
    )
    public_txt = _prompt_text(public_out[1])
    assert "他群名片" not in public_txt and "名片B" not in public_txt


async def test_person_ref_only_uses_current_stream_card(tmp_path):
    now = int(time.time() * 1000)
    rec = PersonRecord(
        person_id="p_990007", platform="qq", platform_uid="990007",
        display_name="QQ昵称", canonical_name="QQ昵称", relationship="friend",
        short_gist="", profile_ref="persons/p_990007.md", last_seen_at=now, updated_at=now,
        group_cards={"qq:group:88001": "名片A", "qq:group:88002": "名片B"},
    )

    refs_a = build_person_refs([], [rec], stream_id="qq:group:88001")
    assert refs_a.get("名片a") == rec.person_id
    assert refs_a.get("名片b") is None

    class _Store:
        async def list_all(self, limit: int = 300):
            return [rec]

    ctx = SimpleNamespace(stream_id="qq:group:88001", person_refs={})
    assert await resolve_person_ref_async("名片A", ctx, _Store()) == rec.person_id
    assert await resolve_person_ref_async("名片B", ctx, _Store()) == ""
    ctx_b = SimpleNamespace(stream_id="qq:group:88002", person_refs={})
    assert await resolve_person_ref_async("名片B", ctx_b, _Store()) == rec.person_id

