from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.bilibili.policy import (
    channel_write_capability,
    can_use_tool,
    resolve_surface,
)
from app.bilibili.session import BilibiliSession
from app.channels.bilibili import BilibiliChannelAdapter
from app.config import ConfigManager
from app.plugins.bilibili_tools import register_bilibili_tools
from app.plugins.registry import ToolContext, ToolRegistry


def _ctx(surface: str) -> ToolContext:
    if surface == "autonomy":
        return ToolContext(stream_id="autonomy:self", platform="qq", chat_type="group", sender_uid="SELF", person_id="SELF")
    if surface == "web":
        return ToolContext(stream_id="web:main", platform="web", chat_type="web", sender_uid="owner", person_id="p")
    if surface == "private":
        return ToolContext(stream_id="qq:private:1", platform="qq", chat_type="private", sender_uid="1", person_id="p")
    if surface == "public_square":
        return ToolContext(
            stream_id="bilibili:comment:1:2:3", platform="bilibili", chat_type="public_thread",
            sender_uid="1", person_id="p", trust_tier="public_square",
        )
    return ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p")


def test_bilibili_tool_policy_matrix_preserves_surface_boundaries() -> None:
    public = {"bili_search", "bili_open", "bili_search_users", "bili_user_space"}
    explore = {"bili_trending", "bili_following", "bili_comments", "bili_subtitles"}
    watch = {"bili_watch_async"}
    for surface in ("group", "autonomy", "web", "private", "public_square"):
        ctx = _ctx(surface)
        assert resolve_surface(ctx) == surface
        for name in public:
            assert can_use_tool(name, ctx) is True, (surface, name)
        for name in explore:
            assert can_use_tool(name, ctx) is (surface in {"autonomy", "web", "private"}), (surface, name)
        for name in watch:
            assert can_use_tool(name, ctx) is (surface != "public_square"), (surface, name)
    assert channel_write_capability("bilibili:comment:1:2:3") == "channel_comment_write"
    assert channel_write_capability("bilibili:private:1") == "channel_dm_write"
    assert channel_write_capability("qq:group:1") == ""


def test_bilibili_session_and_channel_share_identity_and_headers(tmp_path: Path) -> None:
    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.bilibili.enabled = True
    auth = SimpleNamespace(
        get_cookies_dict=lambda: {"SESSDATA": "demo-session", "bili_jct": "demo-csrf", "DedeUserID": "demo-uid"},
        get_sessdata=lambda: "demo-session",
    )
    session = BilibiliSession(cfg, auth)
    assert session.auth_info() == ("demo-session", "demo-csrf", "demo-uid")
    headers = session.headers("https://space.bilibili.com/1/")
    assert "(KHTML, like Gecko)" in headers["User-Agent"]
    assert headers["Origin"] == "https://space.bilibili.com"
    assert headers["Accept"].startswith("application/json")
    assert "SESSDATA=demo-session" in headers["Cookie"]
    assert "bili_jct=demo-csrf" in headers["Cookie"]
    assert "DedeUserID=demo-uid" in headers["Cookie"]

    channel = BilibiliChannelAdapter(cfg, auth, session=session)
    assert channel._session is session
    assert channel._get_auth_info() == session.auth_info()
    assert channel._headers("https://space.bilibili.com/1/") == headers

    reg = ToolRegistry()
    register_bilibili_tools(reg, config=cfg, auth_manager=auth, session=session)
    specs = {spec.name: spec for spec in reg.list_specs()}
    assert len(specs) == 9
    group = _ctx("group")
    autonomy = _ctx("autonomy")
    assert specs["bili_search"].context_filter is not None and specs["bili_search"].context_filter(group)
    assert specs["bili_following"].context_filter is not None and not specs["bili_following"].context_filter(group)
    assert specs["bili_following"].context_filter(autonomy)
    assert specs["bili_watch_async"].read_only is False and specs["bili_search"].read_only is True


def test_bilibili_public_square_surface_also_recognizes_trust_tier() -> None:
    from app.bilibili import auth as auth_module
    from app.bilibili import session as session_module

    ctx = ToolContext(
        stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p",
        trust_tier="public_square",
    )
    assert resolve_surface(ctx) == "public_square"
    assert can_use_tool("bili_search", ctx) is True
    assert can_use_tool("bili_watch_async", ctx) is False
    assert auth_module.BILIBILI_USER_AGENT == session_module.BILIBILI_USER_AGENT
    assert "(KHTML, like Gecko)" in auth_module.BILIBILI_USER_AGENT


def test_bilibili_session_invalidates_ticket_and_wbi_on_auth_change(tmp_path: Path) -> None:
    from app.bilibili.auth import BilibiliAuthManager

    cfg = ConfigManager(tmp_path)
    auth = BilibiliAuthManager(cfg, tmp_path / "bili_auth.json")
    session = BilibiliSession(cfg, auth)

    auth._save({"sessdata": "sess-a", "bili_jct": "csrf-a", "dede_user_id": "1001", "uname": "Alice"})
    assert session.cookie_map()["SESSDATA"] == "sess-a"

    session.wbi_cache.update({
        "img_key": "img-a",
        "sub_key": "sub-a",
        "expires": 9999999999.0,
        "buvid3": "buvid3-keep",
        "buvid4": "buvid4-keep",
        "bili_ticket": "ticket-a",
        "ticket_expires": 9999999999.0,
        "ticket_retry_at": 12345.0,
    })
    assert session.cookie_map()["bili_ticket"] == "ticket-a"

    # Switching account via BilibiliAuthManager automatically invalidates account-bound WBI/ticket cache.
    auth._save({"sessdata": "sess-b", "bili_jct": "csrf-b", "dede_user_id": "1002", "uname": "Bob"})
    cookies = session.cookie_map()
    assert cookies["SESSDATA"] == "sess-b"
    assert cookies["bili_jct"] == "csrf-b"
    assert "bili_ticket" not in cookies
    assert session.wbi_cache["img_key"] == ""
    assert session.wbi_cache["sub_key"] == ""
    assert session.wbi_cache["expires"] == 0.0
    assert session.wbi_cache["bili_ticket"] == ""
    assert session.wbi_cache["ticket_expires"] == 0.0
    assert session.wbi_cache["ticket_retry_at"] == 0.0
    assert session.wbi_cache["buvid3"] == "buvid3-keep"
    assert session.wbi_cache["buvid4"] == "buvid4-keep"

    # Logout also clears cached ticket/WBI and explicit invalidation is idempotent.
    session.wbi_cache.update({"img_key": "img-b", "sub_key": "sub-b", "bili_ticket": "ticket-b"})
    auth.logout()
    cookies_after_logout = session.cookie_map()
    assert "SESSDATA" not in cookies_after_logout
    assert "bili_ticket" not in cookies_after_logout
    assert session.wbi_cache["img_key"] == ""
    session.invalidate_auth_cache()
    assert session.wbi_cache["buvid3"] == "buvid3-keep"
