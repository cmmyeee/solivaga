from __future__ import annotations

import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import app.plugins.qq_tools as qq_tools
from app.config import ConfigManager
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.memory.person_store import PersonStore
from app.memory.vault import MemoryVault
from app.plugins.qq_tools import (
    _download_qq_avatar_bytes,
    register_qq_tools,
)
from app.plugins.registry import ToolContext, ToolRegistry
from app.sensory.image_cache import ImageCache

GROUP = "80001234"
SELF = "90001122"
MEMBER = "10001234"
STRANGER = "10009999"


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (48, 48), (240, 200, 40)).save(buf, format="PNG")
    return buf.getvalue()


def _ctx(**kw: Any) -> ToolContext:
    base = dict(
        stream_id=f"qq:group:{GROUP}", platform="qq", chat_type="group",
        sender_uid=MEMBER, person_id="p_guest", is_owner=False, trust_tier="group_social",
    )
    base.update(kw)
    return ToolContext(**base)


class FakeBot:
    def __init__(self) -> None:
        self.online = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.responses: dict[str, Any] = {}

    async def request(self, action: str, params: dict[str, Any]) -> Any:
        self.calls.append((action, dict(params)))
        v = self.responses.get(action)
        if isinstance(v, Exception):
            raise v
        if callable(v):
            return v(params)
        return v if v is not None else {}

    def extract_onebot_wire_id(self, msg_id: str) -> str | None:
        s = str(msg_id or "")
        bare = s[3:] if s.startswith("ob_") else s
        if bare.startswith("n") and "_" in bare:
            bare = bare.split("_", 1)[1]
        return bare if bare.lstrip("-").isdigit() and bare != "-" else None

    def count(self, action: str) -> int:
        return sum(1 for a, _ in self.calls if a == action)


def _cm(tmp_path: Path) -> ConfigManager:
    cm = ConfigManager(tmp_path)
    cm.app.onebot.account_id = SELF
    cm.app.onebot.owner_ids = []
    cm.app.onebot.allowed_private_users = []
    cm.app.onebot.profile_lookup_mode = "confirm"
    cm.app.persona.name = "测试机器人"
    cm.app.guard.quiet_hours_enabled = False
    return cm


def _members_list() -> list[dict[str, Any]]:
    return [
        {"user_id": "10001234", "card": "阿星", "nickname": "星", "role": "owner", "title": "群主头衔",
         "level": "9", "join_time": 1700000000, "last_sent_time": 1700001000, "shut_up_timestamp": 0},
        {"user_id": "80001234", "card": "管理甲", "nickname": "管理", "role": "admin", "title": "",
         "level": "5", "join_time": 1700000100, "last_sent_time": 1700000900, "shut_up_timestamp": 0},
        {"user_id": SELF, "card": "小索", "nickname": "索", "role": "member", "title": "",
         "level": "3", "join_time": 1700000200, "last_sent_time": 1700000800, "shut_up_timestamp": 0},
    ]


async def test_qq_read_profile_resolves_group_nickname_merges_member_and_stranger_without_raw_uid(tmp_path: Path):
    cm = _cm(tmp_path)
    bot = FakeBot()
    bot.responses["get_group_member_list"] = {"members": _members_list()}
    bot.responses["get_group_member_info"] = lambda p: {
        "user_id": MEMBER, "card": "阿星", "nickname": "星", "role": "admin", "title": "头衔",
        "level": "5", "join_time": 1700000000, "last_sent_time": 1700001000, "shut_up_timestamp": 0,
    } if str(p.get("user_id")) == MEMBER else {}
    bot.responses["get_stranger_info"] = lambda p: {
        "nickname": "阿星" if str(p.get("user_id")) == MEMBER else "陌生人",
        "sex": "male", "age": 20, "qqLevel": 42, "long_nick": "摸鱼第一名",
    }
    approvals: dict[str, dict[str, Any]] = {}
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals=approvals,
    )
    ctx = _ctx()
    res = await reg.execute("qq_read_profile", {"person": "阿星"}, ctx)
    assert res["ok"] is True and res["nickname"] == "阿星"
    assert res["group_role"] == "管理员" and res["sign"] == "摸鱼第一名"
    assert any(a == "get_group_member_info" for a, _ in bot.calls)
    assert any(a == "get_stranger_info" for a, _ in bot.calls)
    dumped = json.dumps(res, ensure_ascii=False)
    for raw in (GROUP, SELF, MEMBER, STRANGER):
        assert raw not in dumped
    # Stranger bare QQ still needs approval; the returned payload never echoes the raw number.
    res2 = await reg.execute("qq_read_profile", {"userId": STRANGER}, ctx)
    assert res2["ok"] is False and res2["status"] == "needs_confirmation"
    assert STRANGER not in json.dumps(res2, ensure_ascii=False)
    assert any(v.get("target_uid") == STRANGER for v in approvals.values())
    # Self lookup is allowed.
    res3 = await reg.execute("qq_read_profile", {"person": "self"}, ctx)
    assert res3["ok"] is True
    assert SELF not in json.dumps(res3, ensure_ascii=False)


async def test_qq_inspect_avatar_text_only_planner_runs_vision_and_caches_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    class _NoHttp:
        def __init__(self, *a: Any, **k: Any) -> None:
            raise AssertionError("invalid avatar URLs must be rejected before any HTTP client")

    monkeypatch.setattr(qq_tools.httpx, "AsyncClient", _NoHttp)
    bad = await _download_qq_avatar_bytes(
        ["http://q1.qlogo.cn/g?b=qq&nk=10001234&s=640", "https://evil.example.com/a.png", "https://q1.qlogo.cn.evil.com/a.png"]
    )
    assert bad is None

    cm = _cm(tmp_path)
    bot = FakeBot()
    bot.responses["get_group_member_list"] = {"members": _members_list()}
    bot.responses["get_group_member_info"] = lambda p: {
        "card": "阿星", "nickname": "星", "role": "owner"
    } if str(p.get("user_id")) == MEMBER else {}
    png = _png_bytes()
    downloads: list[list[str]] = []

    async def _fake_download(urls: list[str]) -> tuple[bytes, str] | None:
        downloads.append(list(urls))
        return png, "image/png"

    monkeypatch.setattr(qq_tools, "_download_qq_avatar_bytes", _fake_download)

    class _Vision:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def read(self, image_id: str, **kw: Any) -> dict[str, Any]:
            self.calls.append({"image_id": image_id, **kw})
            return {"ok": True, "text": "一只戴墨镜的黄色小鸭"}

    vision = _Vision()
    text_router = SimpleNamespace(
        resolve_provider=lambda role: SimpleNamespace(effective_supports_vision=lambda: False),
        supports_multimodal_tool_output=lambda role: False,
    )
    cache = ImageCache(tmp_path / "images")
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={}, image_cache=cache,
        vision_reader=vision, router=text_router,
    )
    ctx = _ctx()
    r_self = await reg.execute("qq_inspect_avatar", {"target": "self"}, ctx)
    assert r_self["ok"] is True and r_self["image_id"].startswith("img_")
    assert "小鸭" in r_self["description"]
    assert len(downloads) == 1 and len(vision.calls) == 1
    assert SELF not in json.dumps(r_self, ensure_ascii=False)
    # 10-minute cache: same person/self does not hit the CDN again.
    r_self2 = await reg.execute("qq_inspect_avatar", {"target": "self"}, ctx)
    assert r_self2["image_id"] == r_self["image_id"] and len(downloads) == 1
    # Group member by nickname
    r_member = await reg.execute("qq_inspect_avatar", {"target": "阿星"}, ctx)
    assert r_member["ok"] is True and len(downloads) == 2
    assert MEMBER not in json.dumps(r_member, ensure_ascii=False)
    # Group avatar
    r_group = await reg.execute("qq_inspect_avatar", {"target": "group"}, ctx)
    assert r_group["ok"] is True and r_group["target_kind"] == "group"
    assert downloads[-1] == [f"https://p.qlogo.cn/gh/{GROUP}/{GROUP}/640/"]
    assert GROUP not in json.dumps(r_group, ensure_ascii=False)

    # Multimodal planner: attach the image data directly instead of running vision_reader.
    mm_router = SimpleNamespace(
        resolve_provider=lambda role: SimpleNamespace(effective_supports_vision=lambda: True),
        supports_multimodal_tool_output=lambda role: None,
    )
    reg_mm = ToolRegistry()
    register_qq_tools(
        reg_mm, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={}, image_cache=cache,
        vision_reader=None, router=mm_router,
    )
    r_mm = await reg_mm.execute("qq_inspect_avatar", {"target": "self"}, ctx)
    assert r_mm["ok"] is True
    assert isinstance(r_mm.get("_attach_images"), list) and r_mm["_attach_images"]
    assert r_mm["_attach_images"][0].startswith("data:image/png;base64,")
    assert "description" not in r_mm


async def test_qq_group_info_all_scopes_caching_degradation_and_public_block(tmp_path: Path):
    cm = _cm(tmp_path)
    now = int(time.time())
    bot = FakeBot()
    bot.responses["get_group_info"] = {"group_name": "测试群", "member_count": 3, "max_member_count": 200}
    bot.responses["get_group_member_list"] = {"members": _members_list()}
    bot.responses["get_group_shut_list"] = [{"user_id": "10001234", "shut_up_timestamp": now + 600}]
    bot.responses["get_group_honor_info"] = {
        "current_talkative": {"user_id": "10001234", "nickname": "阿星", "description": "连续3天"},
        "talkative_list": [{"user_id": "10001234", "nickname": "阿星", "description": "龙王"}],
        "performer_list": [{"user_id": "80001234", "nickname": "管理甲", "description": "群聊之火"}],
        "legend_list": [], "emotion_list": [],
    }
    bot.responses["get_essence_msg_list"] = [{
        "sender": {"user_id": "10001234", "nickname": "阿星"},
        "time": 1700000000,
        "content": [{"type": "text", "data": {"text": "这是精华消息正文"}}],
    }]
    bot.responses["get_group_root_files"] = {
        "folders": [{"folder_id": "folder_1", "folder_name": "资料", "total_file_count": 2}],
        "files": [{"file_name": "攻略.txt", "file_size": 2048, "uploader_name": "管理", "upload_time": 1700000000}],
    }
    bot.responses["get_group_files_by_folder"] = {
        "folders": [],
        "files": [{"file_name": "子文件.txt", "file_size": 4096, "uploader_name": "阿星", "upload_time": 1700000000}],
    }
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={},
    )
    ctx = _ctx()
    for scope in ("overview", "admins", "members", "muted", "honor", "essence", "files"):
        res = await reg.execute("qq_group_info", {"scope": scope}, ctx)
        assert res["ok"] is True, (scope, res)
        dumped = json.dumps(res, ensure_ascii=False)
        for raw in (GROUP, SELF, MEMBER, "80001234"):
            assert raw not in dumped, (scope, raw, dumped)
    files_sub = await reg.execute("qq_group_info", {"scope": "files", "folder_id": "folder_1"}, ctx)
    assert files_sub["ok"] is True and files_sub["files"][0]["file_name"] == "子文件.txt"
    # 60s member cache: repeated members scope must not re-request get_group_member_list.
    before = bot.count("get_group_member_list")
    await reg.execute("qq_group_info", {"scope": "members"}, ctx)
    assert bot.count("get_group_member_list") == before
    # QQ group context locks the current group even if a groupId is supplied.
    await reg.execute("qq_group_info", {"scope": "overview", "groupId": "90001122"}, ctx)
    gi_calls = [p for a, p in bot.calls if a == "get_group_info"]
    assert gi_calls and all(int(p["group_id"]) == int(GROUP) for p in gi_calls)

    # Protocol endpoint without optional APIs: graceful unsupported / muted fallback.
    bot2 = FakeBot()
    members = _members_list()
    members[0]["shut_up_timestamp"] = now + 300
    bot2.responses["get_group_member_list"] = {"members": members}
    bot2.responses["get_group_shut_list"] = RuntimeError("unsupported")
    bot2.responses["get_group_honor_info"] = RuntimeError("unsupported")
    bot2.responses["get_essence_msg_list"] = RuntimeError("unsupported")
    bot2.responses["get_group_root_files"] = RuntimeError("unsupported")
    reg2 = ToolRegistry()
    register_qq_tools(
        reg2, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot2,
        recent_mentions={}, pending_approvals={},
    )
    muted_fb = await reg2.execute("qq_group_info", {"scope": "muted"}, ctx)
    assert muted_fb["ok"] is True and muted_fb["count"] == 1
    assert muted_fb["muted"][0]["muted_remaining_sec"] > 0
    assert "10001234" not in json.dumps(muted_fb, ensure_ascii=False)
    for scope in ("honor", "essence", "files"):
        r = await reg2.execute("qq_group_info", {"scope": scope}, ctx)
        assert r["ok"] is False and r.get("unsupported") is True

    # Public square must be hard-blocked.
    pub_ctx = _ctx(stream_id="bilibili:comment:1", platform="bilibili", chat_type="public_thread", trust_tier="public_square")
    r_pub = await reg.execute("qq_group_info", {"scope": "members"}, pub_ctx)
    assert r_pub["ok"] is False


async def test_qq_social_action_guards_recall_like_status_and_forward(tmp_path: Path):
    cm = _cm(tmp_path)
    db = Database(tmp_path / "s.sqlite")
    await db.connect()
    try:
        persons = PersonStore(db, MemoryVault(tmp_path / "vault"))
        people = {}
        for uid, name in ((MEMBER, "熟人"), ("10001111", "甲"), ("10002222", "乙"), ("10003333", "丙"), ("10004444", "丁")):
            people[name] = await persons.upsert_seen("qq", uid, name)
        now = int(time.time() * 1000)
        raw = [
            ("ob_nabc123_1", SELF, 1, "我自己刚发的", now - 10_000),
            ("ob_nabc123_2", MEMBER, 0, "别人发的", now - 10_000),
            ("ob_nabc123_3", SELF, 1, "我自己很久前发的", now - 200_000),
        ]
        for mid, uid, is_self, text, ts in raw:
            await db.execute(
                "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at) "
                "VALUES (?,?,?,?,?,0,?,'{}',1,?)",
                (mid, f"qq:group:{GROUP}", "SELF" if is_self else "p_other", "小索" if is_self else "熟人", is_self, text, ts),
            )
        bot = FakeBot()
        bot.responses["get_group_member_list"] = {"members": _members_list() + [
            {"user_id": "10001111", "card": "甲", "nickname": "甲", "role": "member"},
            {"user_id": "10002222", "card": "乙", "nickname": "乙", "role": "member"},
            {"user_id": "10003333", "card": "丙", "nickname": "丙", "role": "member"},
        ]}
        bot.responses["get_group_member_info"] = lambda p: {"card": "熟人", "nickname": "熟人", "role": "member"}
        reg = ToolRegistry()
        register_qq_tools(
            reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
            recent_mentions={}, pending_approvals={}, persons=persons,
        )
        ctx = _ctx(msg_index_map={1: "ob_nabc123_1"})

        # recall_self: never others, never >120s; success marks local row [已撤回].
        r_other = await reg.execute("qq_social_action", {"action": "recall_self", "msg_id": "ob_nabc123_2"}, ctx)
        assert r_other["ok"] is False
        r_old = await reg.execute("qq_social_action", {"action": "recall_self", "msg_id": "ob_nabc123_3"}, ctx)
        assert r_old["ok"] is False
        r_ok = await reg.execute("qq_social_action", {"action": "recall_self", "msg_id": "#1"}, ctx)
        assert r_ok["ok"] is True
        del_calls = [p for a, p in bot.calls if a == "delete_msg"]
        assert del_calls and del_calls[-1]["message_id"] == 1
        row = await db.fetchone("SELECT content_text FROM raw_messages WHERE msg_id = ?", ("ob_nabc123_1",))
        assert row["content_text"].startswith("[已撤回]")

        # like_profile: per-user 10/day, global 30/day, never self.
        r_like = await reg.execute("qq_social_action", {"action": "like_profile", "person": "熟人", "times": 5}, ctx)
        assert r_like["ok"] is True
        r_like_over = await reg.execute("qq_social_action", {"action": "like_profile", "person": "熟人", "times": 6}, ctx)
        assert r_like_over["ok"] is False
        for name, times in (("甲", 10), ("乙", 10), ("丙", 5)):
            rl = await reg.execute("qq_social_action", {"action": "like_profile", "person": name, "times": times}, ctx)
            assert rl["ok"] is True, (name, rl)
        r_global = await reg.execute("qq_social_action", {"action": "like_profile", "person": "丁", "times": 1}, ctx)
        assert r_global["ok"] is False
        assert "10001111" not in json.dumps(r_like, ensure_ascii=False)

        # set_self_status: online status 5-minute cooldown.
        r_on = await reg.execute("qq_social_action", {"action": "set_self_status", "status_kind": "online_status", "text": "摸鱼中"}, ctx)
        assert r_on["ok"] is True
        r_on2 = await reg.execute("qq_social_action", {"action": "set_self_status", "status_kind": "online_status", "text": "安静发呆"}, ctx)
        assert r_on2["ok"] is False
        on_calls = [p for a, p in bot.calls if a == "set_diy_online_status"]
        assert on_calls and on_calls[-1]["wording"] == "摸鱼中" and on_calls[-1]["face_type"] == "1"
        # longnick 2/day
        for _ in range(2):
            r_ln = await reg.execute("qq_social_action", {"action": "set_self_status", "status_kind": "longnick", "text": "今天也要开心"}, ctx)
            assert r_ln["ok"] is True
        r_ln3 = await reg.execute("qq_social_action", {"action": "set_self_status", "status_kind": "longnick", "text": "第三次"}, ctx)
        assert r_ln3["ok"] is False
        # group_card 2/day, always locked to self_uid even when an attacker passes user_id.
        for _ in range(2):
            r_card = await reg.execute(
                "qq_social_action",
                {"action": "set_self_status", "status_kind": "group_card", "text": "小索本索", "user_id": MEMBER},
                ctx,
            )
            assert r_card["ok"] is True
        card_calls = [p for a, p in bot.calls if a == "set_group_card"]
        assert card_calls and all(int(p["user_id"]) == int(SELF) and int(p["group_id"]) == int(GROUP) for p in card_calls)
        r_card3 = await reg.execute("qq_social_action", {"action": "set_self_status", "status_kind": "group_card", "text": "第三次"}, ctx)
        assert r_card3["ok"] is False

        # send_forward: 2~6 cards, self-only nodes, 60s cooldown.
        r_f1 = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["只有一条"]}, ctx)
        assert r_f1["ok"] is False
        r_f7 = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["a"] * 7}, ctx)
        assert r_f7["ok"] is False
        r_f = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["第一条", "第二条", "第三条"]}, ctx)
        assert r_f["ok"] is True and r_f["count"] == 3
        fwd_calls = [p for a, p in bot.calls if a == "send_group_forward_msg"]
        assert fwd_calls
        nodes = fwd_calls[-1]["messages"]
        assert len(nodes) == 3
        assert all(str(n["data"]["uin"]) == SELF and n["data"]["name"] == "测试机器人" for n in nodes)
        r_f2 = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["a", "b"]}, ctx)
        assert r_f2["ok"] is False
    finally:
        await db.close()


async def test_qq_read_profile_preserves_real_nickname_and_masks_numbers_everywhere(tmp_path: Path):
    cm = _cm(tmp_path)
    bot = FakeBot()
    bot.responses["get_group_member_list"] = {"members": [
        {"user_id": MEMBER, "card": "群名片12345678", "nickname": "真昵称98765432", "role": "member",
         "title": "头衔55555555", "level": "3", "join_time": 1700000000, "last_sent_time": 1700001000, "shut_up_timestamp": 0},
    ]}
    bot.responses["get_group_member_info"] = {
        "user_id": MEMBER, "card": "群名片12345678", "nickname": "真昵称98765432", "role": "member",
        "title": "头衔55555555", "level": "3", "join_time": 1700000000, "last_sent_time": 1700001000, "shut_up_time": 180,
    }
    bot.responses["get_stranger_info"] = {
        "nickname": "真昵称98765432", "sex": "male", "age": 20, "qqLevel": 18, "long_nick": "联系66666666",
    }
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={},
    )
    ctx = _ctx()
    res = await reg.execute("qq_read_profile", {"person": "群名片12345678"}, ctx)
    assert res["ok"] is True
    assert res["nickname"].startswith("真昵称") and res["group_card"].startswith("群名片")
    assert res["nickname"] != res["group_card"]
    assert res["muted_remaining_sec"] == 180
    dumped = json.dumps(res, ensure_ascii=False)
    for raw in ("12345678", "98765432", "55555555", "66666666", MEMBER):
        assert raw not in dumped
    # Also verify qq_group_info members masks numbers in display_name/nickname/title.
    mres = await reg.execute("qq_group_info", {"scope": "members"}, ctx)
    assert mres["ok"] is True
    mdumped = json.dumps(mres, ensure_ascii=False)
    for raw in ("12345678", "98765432", "55555555", MEMBER):
        assert raw not in mdumped


async def test_qq_inspect_avatar_text_planner_reuses_cached_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cm = _cm(tmp_path)
    bot = FakeBot()
    png = _png_bytes()

    async def _fake_download(urls: list[str]) -> tuple[bytes, str] | None:
        return png, "image/png"

    monkeypatch.setattr(qq_tools, "_download_qq_avatar_bytes", _fake_download)

    class _Vision:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def read(self, image_id: str, **kw: Any) -> dict[str, Any]:
            self.calls.append({"image_id": image_id, **kw})
            return {"ok": True, "text": f"描述第{len(self.calls)}次"}

    vision = _Vision()
    text_router = SimpleNamespace(
        resolve_provider=lambda role: SimpleNamespace(effective_supports_vision=lambda: False),
        supports_multimodal_tool_output=lambda role: False,
    )
    cache = ImageCache(tmp_path / "images")
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={}, image_cache=cache,
        vision_reader=vision, router=text_router,
    )
    ctx = _ctx()
    r1 = await reg.execute("qq_inspect_avatar", {"target": "self"}, ctx)
    assert r1["ok"] is True and r1["description"] == "描述第1次" and len(vision.calls) == 1
    # Cached hit with no custom question must reuse cached summary without calling VLM again.
    r2 = await reg.execute("qq_inspect_avatar", {"target": "self"}, ctx)
    assert r2["ok"] is True and r2["description"] == "描述第1次" and len(vision.calls) == 1
    # Custom question bypasses the generic summary and invokes VLM.
    r3 = await reg.execute("qq_inspect_avatar", {"target": "self", "question": "背景是什么颜色"}, ctx)
    assert r3["ok"] is True and r3["description"] == "描述第2次" and len(vision.calls) == 2


async def test_qq_group_info_muted_relative_seconds_and_essence_sender_time(tmp_path: Path):
    cm = _cm(tmp_path)
    bot = FakeBot()
    bot.responses["get_group_member_list"] = {"members": _members_list()}
    bot.responses["get_group_shut_list"] = [{"user_id": MEMBER, "shut_up_time": 300}]
    bot.responses["get_essence_msg_list"] = [{
        "sender_nick": "热心群友77777777",
        "sender_time": 1700000000,
        "content": [{"type": "text", "data": {"text": "置顶精华"}}],
    }]
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={},
    )
    ctx = _ctx()
    m_res = await reg.execute("qq_group_info", {"scope": "muted"}, ctx)
    assert m_res["ok"] is True and m_res["count"] == 1
    assert m_res["muted"][0]["muted_remaining_sec"] == 300

    e_res = await reg.execute("qq_group_info", {"scope": "essence"}, ctx)
    assert e_res["ok"] is True and e_res["count"] == 1
    assert e_res["messages"][0]["time"] != ""
    assert "77777777" not in json.dumps(e_res, ensure_ascii=False)


async def test_qq_social_action_guard_blocks_forward_stranger_like_no_ticket_and_negative_recall(tmp_path: Path):
    from app.guard.delivery_guard import DeliveryGuard
    from app.guard.rate_limiter import RateLimiter
    from app.guard.risk_breaker import RiskBreaker

    cm = _cm(tmp_path)
    db = Database(tmp_path / "sg.sqlite")
    await db.connect()
    try:
        persons = PersonStore(db, MemoryVault(tmp_path / "vault"))
        now_ms = int(time.time() * 1000)
        await db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at) "
            "VALUES (?,?,?,?,1,0,?,'{}',1,?)",
            ("ob_-987654321", f"qq:group:{GROUP}", "SELF", "小索", "负ID消息", now_ms - 5_000),
        )
        bot = FakeBot()
        bot.responses["get_group_member_list"] = {"members": _members_list()}
        bot.responses["get_group_member_info"] = lambda p: {}
        approvals: dict[str, dict[str, Any]] = {}
        breaker = RiskBreaker()
        limiter = RateLimiter()
        guard = DeliveryGuard(cm, breaker, limiter)
        reg = ToolRegistry()
        register_qq_tools(
            reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
            recent_mentions={}, pending_approvals=approvals, persons=persons, guard=guard,
        )
        ctx = _ctx()

        # Stranger like_profile must be rejected directly without creating a profile-lookup approval ticket.
        r_stranger = await reg.execute("qq_social_action", {"action": "like_profile", "person": STRANGER, "times": 1}, ctx)
        assert r_stranger["ok"] is False
        assert approvals == {}
        assert bot.count("send_like") == 0

        # send_forward respects paused_speaking and risk_breaker.
        cm.app.guard.paused_speaking = True
        r_paused = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["第一条", "第二条"]}, ctx)
        assert r_paused["ok"] is False and bot.count("send_group_forward_msg") == 0
        cm.app.guard.paused_speaking = False

        breaker.trigger("risk_test", duration_sec=60)
        r_tripped = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["第一条", "第二条"]}, ctx)
        assert r_tripped["ok"] is False and bot.count("send_group_forward_msg") == 0
        breaker.clear()

        r_ok = await reg.execute("qq_social_action", {"action": "send_forward", "items": ["第一条", "第二条"]}, ctx)
        assert r_ok["ok"] is True and bot.count("send_group_forward_msg") == 1

        # Negative int32 OneBot wire message_id works for recall_self.
        r_neg = await reg.execute("qq_social_action", {"action": "recall_self", "msg_id": "ob_-987654321"}, ctx)
        assert r_neg["ok"] is True
        del_calls = [p for a, p in bot.calls if a == "delete_msg"]
        assert del_calls and del_calls[-1]["message_id"] == -987654321
    finally:
        await db.close()


async def test_qq_group_info_members_title_stats_use_full_list_before_limit(tmp_path: Path):
    cm = _cm(tmp_path)
    bot = FakeBot()
    members = [
        {
            "user_id": str(30000000 + index), "card": f"成员{index}", "nickname": f"昵称{index}",
            "role": "member", "title": f"头衔{index}" if index < 20 else "",
        }
        for index in range(50)
    ]
    bot.responses["get_group_member_list"] = {"members": members}
    reg = ToolRegistry()
    register_qq_tools(
        reg, config=cm, firewall=ContentFirewall(cm), get_onebot=lambda: bot,
        recent_mentions={}, pending_approvals={},
    )
    result = await reg.execute("qq_group_info", {"scope": "members", "limit": 10}, _ctx())
    assert result["ok"] is True
    assert result["total_count"] == 50 and result["matched_count"] == 50
    assert result["titled_count"] == 20 and result["returned_count"] == 10
    assert len(result["members"]) == 10

    filtered = await reg.execute("qq_group_info", {"scope": "members", "limit": 40, "query": "标题不存在"}, _ctx())
    assert filtered["ok"] is True and filtered["matched_count"] == 0
    assert filtered["titled_count"] == 20 and filtered["returned_count"] == 0
