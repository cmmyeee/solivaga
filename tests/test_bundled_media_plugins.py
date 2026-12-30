from __future__ import annotations

import asyncio
import io
import json
import shutil
import socket
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image as PILImage

from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.plugins.loader import ExternalPluginManager
from app.plugins.registry import ToolContext, ToolRegistry
from app.schemas import UnifiedMessageEvent
from app.sensory.image_cache import ImageCache

REPO_ROOT = Path(__file__).resolve().parent.parent
SENTINEL_COOKIE = "SENTINEL_COOKIE"
SONG_ID = "90000001"
YOUTUBE_ID = "synthTEST01"
BVID = "BV1SynthTst0"


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    """No test may perform a real DNS lookup; every host resolves to a public IP."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 0)))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


class _SendStub:
    def __init__(self, result=None):
        self.calls: list[dict] = []
        self.result = dict(result) if result is not None else {
            "ok": True,
            "delivered": True,
            "message_id": "m_80001234",
        }

    async def __call__(self, stream_id, media_bytes, **kwargs):
        self.calls.append({"stream_id": stream_id, "bytes": media_bytes, **kwargs})
        result = self.result
        if callable(result):
            result = result(self.calls[-1])
        return dict(result)


def _make_manager(tmp_path: Path, plugin_ids: list[str], *, send=None):
    tools = ToolRegistry()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for plugin_id in plugin_ids:
        shutil.copytree(REPO_ROOT / "plugins" / plugin_id, plugins_dir / plugin_id)
    stub = send if send is not None else _SendStub()
    logs: list[tuple[str, str, str]] = []
    firewall = ContentFirewall(ConfigManager(tmp_path))
    cache = ImageCache(tmp_path / "images")
    manager = ExternalPluginManager(
        plugins_dir=plugins_dir,
        data_dir=tmp_path / "ext_data",
        tools=tools,
        send_media_fn=stub,
        image_cache=cache,
        firewall=firewall,
        on_log=lambda level, source, message: logs.append((level, source, message)),
    )
    return manager, tools, stub, logs


async def _enable(manager: ExternalPluginManager, plugin_id: str):
    await manager.scan_and_load_all()
    result = await manager.set_enabled(plugin_id, True)
    assert result["ok"] is True, result
    return manager._records[plugin_id]


def _install_transport(monkeypatch, manager, plugin_id, handler):
    module = manager._records[plugin_id].module
    requests: list[httpx.Request] = []

    def wrapped(request):
        requests.append(request)
        return handler(request)

    transport = httpx.MockTransport(wrapped)

    def factory(**kwargs):
        kwargs.setdefault("trust_env", False)
        return httpx.AsyncClient(transport=transport, **kwargs)

    monkeypatch.setattr(module, "_CLIENT_FACTORY", factory, raising=False)
    return requests


def _install_async_transport(monkeypatch, manager, plugin_id, handler):
    module = manager._records[plugin_id].module
    requests: list[httpx.Request] = []

    async def wrapped(request):
        requests.append(request)
        return await handler(request)

    transport = httpx.MockTransport(wrapped)

    def factory(**kwargs):
        kwargs.setdefault("trust_env", False)
        return httpx.AsyncClient(transport=transport, **kwargs)

    monkeypatch.setattr(module, "_CLIENT_FACTORY", factory, raising=False)
    return requests


def _event(text: str, **overrides) -> UnifiedMessageEvent:
    data = {
        "msg_id": "80001234",
        "stream_id": "qq:group:80001234",
        "platform": "qq",
        "chat_type": "group",
        "chat_name": "测试群",
        "sender_uid": "80001234",
        "sender_name": "合成成员",
        "content_text": text,
        "created_at": 1,
    }
    data.update(overrides)
    return UnifiedMessageEvent(**data)


def _ctx(stream_id: str = "qq:group:80001234") -> ToolContext:
    return ToolContext(
        stream_id=stream_id,
        platform="qq",
        chat_type="group",
        sender_uid="80001234",
        person_id="p_80001234",
    )


def _mp3_bytes(size: int = 16 * 1024 + 64) -> bytes:
    frame = b"\xff\xfb\x90\x64" + b"\x00" * 60
    body = b"ID3\x04\x00\x00\x00\x00\x00\x00" + frame * ((size // len(frame)) + 2)
    return body[:size]


def _mp4_bytes() -> bytes:
    return b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (4, 4), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Task 5: NetEase Cloud Music plugin
# ---------------------------------------------------------------------------


async def test_netease_plugin_loads_default_disabled_and_tools_deferred(tmp_path: Path):
    manager, tools, stub, logs = _make_manager(tmp_path, ["netease_music"])
    manifest = json.loads((REPO_ROOT / "plugins" / "netease_music" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "netease_music"
    assert manifest["default_enabled"] is False
    assert manifest["name"] and manifest["version"] and manifest["author"] and manifest["description"]

    await manager.scan_and_load_all()
    rec = manager._records["netease_music"]
    assert rec.enabled is False and rec.loaded is False and rec.status == "disabled"
    assert tools.list_specs() == []

    enabled = await manager.set_enabled("netease_music", True)
    assert enabled["ok"] is True
    rec = manager._records["netease_music"]
    assert rec.enabled is True and rec.loaded is True
    specs = {spec.name: spec for spec in tools.list_specs()}
    assert set(specs) == {"netease_search", "netease_song_detail", "netease_share_song"}
    for name in ("netease_search", "netease_song_detail"):
        spec = specs[name]
        assert spec.deferred is True and spec.autonomy_core is True
        assert spec.read_only is True and spec.public_safe is True
        assert spec.category == "netease_music"
    share = specs["netease_share_song"]
    assert share.deferred is True and share.autonomy_core is False
    assert share.read_only is False and share.public_safe is False

    search_params = specs["netease_search"].parameters
    assert search_params["required"] == ["query"]
    assert search_params["properties"]["limit"]["minimum"] == 1
    assert search_params["properties"]["limit"]["maximum"] == 20
    assert search_params["properties"]["kind"]["enum"] == ["song", "artist", "album", "playlist"]
    detail_params = specs["netease_song_detail"].parameters
    assert detail_params["required"] == ["song_id"]
    assert detail_params["properties"]["song_id"]["pattern"] == "^\\d{1,20}$"
    share_params = specs["netease_share_song"].parameters
    assert share_params["required"] == ["song_id"]
    assert set(share_params["properties"]["mode"]["enum"]) == {"auto", "link", "voice", "file"}

    route_keys = {(route["method"], route["path"]) for route in rec.routes}
    assert {("GET", "status"), ("POST", "config"), ("POST", "test_search")} <= route_keys
    panels = rec.panels
    assert panels and panels[0]["summary_route"] == "status" and panels[0]["action_route"] == "config"
    field_keys = {field["key"] for field in panels[0]["fields"]}
    assert {"default_share_mode", "api_base", "music_u_cookie", "enrich_links"} <= field_keys

    code, status = await manager.dispatch_route("netease_music", "GET", "status")
    assert code == 200 and status["ok"] is True and status["cookie_configured"] is False
    assert SENTINEL_COOKIE not in json.dumps(status, ensure_ascii=False)
    code, saved = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"music_u_cookie": SENTINEL_COOKIE}
    )
    assert code == 200 and saved["ok"] is True and saved["cookie_configured"] is True
    assert SENTINEL_COOKIE not in json.dumps(saved, ensure_ascii=False)
    code, status = await manager.dispatch_route("netease_music", "GET", "status")
    assert status["cookie_configured"] is True
    assert SENTINEL_COOKIE not in json.dumps(status, ensure_ascii=False)
    code, invalid = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"default_share_mode": "bogus"}
    )
    assert invalid["ok"] is False and invalid["error"] == "invalid_default_share_mode"

    old_api = rec.api
    assert len(old_api._enrich_hooks) == 1
    await manager.unload_plugin("netease_music")
    assert tools.list_specs() == []
    assert old_api._enrich_hooks == [] and old_api._routes == {} and old_api._panels == []
    rec = manager._records["netease_music"]
    assert rec.enabled is False and rec.loaded is False and rec.api is None


def _netease_metadata_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "/api/search/get/web" in url:
        return httpx.Response(
            200,
            json={
                "result": {
                    "songCount": 1,
                    "songs": [
                        {
                            "id": 90000001,
                            "name": "合成歌曲",
                            "ar": [{"name": "合成歌手"}],
                            "al": {"name": "合成专辑"},
                            "dt": 123000,
                        }
                    ],
                }
            },
        )
    if "/api/song/detail" in url:
        return httpx.Response(
            200,
            json={
                "songs": [
                    {
                        "id": 90000001,
                        "name": "合成歌曲",
                        "ar": [{"name": "合成歌手"}],
                        "al": {"name": "合成专辑"},
                        "dt": 123000,
                    }
                ]
            },
        )
    if "/api/song/lyric" in url:
        return httpx.Response(
            200,
            json={
                "lrc": {
                    "lyric": "[ti:合成歌曲]\n[ar:合成歌手]\n[00:01.00]第一句\n[00:02.50]第二句\n\n\n[00:03.00]第三句"
                }
            },
        )
    if "/api/v1/resource/comments/R_SO_4_90000001" in url:
        comments = [{"content": f"短评{i}", "likedCount": i} for i in range(1, 6)]
        comments.append({"content": "长" * 300, "likedCount": 99})
        comments.append({"content": "长" * 300, "likedCount": 98})
        return httpx.Response(200, json={"hotComments": comments})
    raise AssertionError("unexpected request " + url)


async def test_netease_search_and_song_detail_strip_lrc_and_mark_untrusted(tmp_path: Path, monkeypatch):
    manager, tools, stub, logs = _make_manager(tmp_path, ["netease_music"])
    await _enable(manager, "netease_music")
    requests = _install_transport(monkeypatch, manager, "netease_music", _netease_metadata_handler)
    ctx = _ctx()

    result = await tools.execute("netease_search", {"query": "合成关键词", "limit": 5}, ctx)
    assert result["ok"] is True and result["untrusted"] is True
    assert result["results"][0]["name"] == "合成歌曲"
    assert result["results"][0]["artists"] == ["合成歌手"]
    assert result["results"][0]["untrusted"] is True
    search_request = requests[-1]
    assert search_request.url.host == "music.163.com"
    assert search_request.url.path == "/api/search/get/web"
    assert "cookie" not in search_request.headers
    assert b"type=1" in search_request.content
    assert b"limit=5" in search_request.content

    detail = await tools.execute("netease_song_detail", {"song_id": SONG_ID}, ctx)
    assert detail["ok"] is True and detail["untrusted"] is True
    assert detail["title"] == "合成歌曲" and detail["artists"] == ["合成歌手"]
    lyrics = detail["lyrics"]
    assert "第一句" in lyrics and "第三句" in lyrics
    assert "[00:" not in lyrics and "[ti:" not in lyrics and "\n\n\n" not in lyrics
    assert len(lyrics) <= 900
    assert len(detail["comments"]) == 5
    assert all(len(comment["content"]) <= 120 for comment in detail["comments"])
    assert all(comment["untrusted"] is True for comment in detail["comments"])
    assert all("cookie" not in str(value).lower() for value in detail.values())

    def bad_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/search/get/web" in url:
            return httpx.Response(500, text="upstream error")
        if "/api/song/lyric" in url:
            return httpx.Response(200, text="not-json")
        return httpx.Response(500, text="upstream error")

    requests = _install_transport(monkeypatch, manager, "netease_music", bad_handler)
    bad_search = await tools.execute("netease_search", {"query": "任意"}, ctx)
    assert bad_search["ok"] is False and bad_search["error"]
    bad_detail = await tools.execute("netease_song_detail", {"song_id": SONG_ID}, ctx)
    assert bad_detail["ok"] is False and bad_detail["error"]
    before = len(requests)
    invalid = await tools.execute("netease_song_detail", {"song_id": "not-a-number"}, ctx)
    assert invalid["ok"] is False and invalid["error"] == "invalid_song_id"
    assert len(requests) == before
    empty = await tools.execute("netease_search", {"query": "   "}, ctx)
    assert empty["ok"] is False


async def test_netease_share_song_voice_file_and_vip_html_fallback(tmp_path: Path, monkeypatch):
    manager, tools, stub, logs = _make_manager(tmp_path, ["netease_music"])
    await _enable(manager, "netease_music")
    code, saved = await manager.dispatch_route(
        "netease_music",
        "POST",
        "config",
        payload={"default_share_mode": "link", "music_u_cookie": SENTINEL_COOKIE},
    )
    assert code == 200 and saved["ok"] is True
    mp3 = _mp3_bytes()
    audio_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/song/detail" in url:
            return httpx.Response(
                200,
                json={"songs": [{"id": 90000001, "name": "合成歌曲", "ar": [{"name": "合成歌手"}]}]},
            )
        if request.url.host == "music.163.com" and "/song/media/outer/url" in request.url.path:
            audio_requests.append(request)
            return httpx.Response(302, headers={"Location": "https://m8.music.126.net/audio/90000001.mp3"})
        if request.url.host == "m8.music.126.net":
            audio_requests.append(request)
            assert "cookie" not in request.headers
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=mp3)
        raise AssertionError("unexpected request " + url)

    requests = _install_transport(monkeypatch, manager, "netease_music", handler)

    auto = await tools.execute(
        "netease_share_song", {"song_id": SONG_ID, "mode": "auto"}, _ctx("qq:group:80003001")
    )
    assert auto["ok"] is True and auto["mode"] == "link" and auto["delivered"] is False
    assert auto["url"] == "https://music.163.com/song?id=90000001"
    assert auto["title"] == "合成歌曲" and auto["artists"] == ["合成歌手"]
    assert audio_requests == []
    assert stub.calls == []

    voice_ctx = _ctx("qq:group:80003002")
    voice = await tools.execute("netease_share_song", {"song_id": SONG_ID, "mode": "voice"}, voice_ctx)
    assert voice["ok"] is True and voice["mode"] == "voice" and voice["delivered"] is True
    assert len(stub.calls) == 1
    call = stub.calls[0]
    assert call["stream_id"] == "qq:group:80003002" and call["kind"] == "voice"
    assert call["bytes"][:3] == b"ID3" and len(call["bytes"]) >= 16 * 1024
    assert any(req.url.host == "m8.music.126.net" for req in audio_requests)
    audio_request_count = len(requests)
    second = await tools.execute("netease_share_song", {"song_id": SONG_ID, "mode": "voice"}, voice_ctx)
    assert second["mode"] == "cooldown" and second["delivered"] is False
    assert len(stub.calls) == 1 and len(requests) == audio_request_count

    file_result = await tools.execute(
        "netease_share_song", {"song_id": SONG_ID, "mode": "file"}, _ctx("qq:group:80003003")
    )
    assert file_result["ok"] is True and file_result["mode"] == "file" and file_result["delivered"] is True
    assert len(stub.calls) == 2 and stub.calls[1]["kind"] == "file"

    failure_cases = [
        ("html_ct", httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>login</html>" + b"x" * 20000)),
        ("html_body", httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"<html>not audio</html>" + b"x" * 20000)),
        ("too_small", httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=mp3[:100])),
        ("empty", httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"")),
        (
            "too_large",
            httpx.Response(
                200,
                headers={"Content-Type": "audio/mpeg", "Content-Length": str(5 * 1024 * 1024 + 1)},
                content=mp3[:1024],
            ),
        ),
        ("bad_redirect", httpx.Response(302, headers={"Location": "https://evil.example/x.mp3"})),
    ]
    for index, (name, audio_response) in enumerate(failure_cases):
        def failure_handler(request: httpx.Request, audio_response=audio_response) -> httpx.Response:
            url = str(request.url)
            if "/api/song/detail" in url:
                return httpx.Response(
                    200,
                    json={"songs": [{"id": 90000001, "name": "合成歌曲", "ar": [{"name": "合成歌手"}]}]},
                )
            if "/song/media/outer/url" in url:
                return audio_response
            raise AssertionError("unexpected request " + url)

        requests = _install_transport(monkeypatch, manager, "netease_music", failure_handler)
        before = len(stub.calls)
        result = await tools.execute(
            "netease_share_song",
            {"song_id": SONG_ID, "mode": "voice"},
            _ctx(f"qq:group:800040{index:02d}"),
        )
        assert result["ok"] is True and result["mode"] == "link_fallback", (name, result)
        assert result["delivered"] is False and result["url"] == "https://music.163.com/song?id=90000001"
        assert result["title"] == "合成歌曲" and result["artists"] == ["合成歌手"]
        assert len(stub.calls) == before, name
        assert not any(req.url.host == "evil.example" for req in requests), name

    module = manager._records["netease_music"].module
    magic_samples = {
        "mp3": _mp3_bytes()[:256],
        "ogg": b"OggS" + b"\x00" * 200,
        "flac": b"fLaC" + b"\x00" * 200,
        "wav": b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 200,
        "aac": b"\xff\xf1" + b"\x00" * 200,
        "silk": b"#!SILK_V3" + b"\x00" * 200,
        "amr": b"#!AMR\n" + b"\x00" * 200,
    }
    for expected, raw in magic_samples.items():
        assert module._sniff_audio(raw) == expected, expected
    assert module._sniff_audio(b"<html>not audio</html>") == ""

    _install_transport(monkeypatch, manager, "netease_music", handler)
    stub.result = {"ok": False, "delivered": False, "error": "blocked"}
    before = len(stub.calls)
    failing_ctx = _ctx("qq:group:80003100")
    sent_failed = await tools.execute("netease_share_song", {"song_id": SONG_ID, "mode": "voice"}, failing_ctx)
    assert sent_failed["ok"] is False and sent_failed["delivered"] is False and sent_failed["error"]
    assert len(stub.calls) == before + 1
    stub.result = {"ok": True, "delivered": True, "message_id": "m_80001234"}
    retry = await tools.execute("netease_share_song", {"song_id": SONG_ID, "mode": "voice"}, failing_ctx)
    assert retry["ok"] is True and retry["delivered"] is True
    assert any("/api/song/detail" in str(req.url) for req in requests)


async def test_netease_pre_ingress_enriches_song_url_and_never_logs_cookie(tmp_path: Path, monkeypatch):
    manager, tools, stub, logs = _make_manager(tmp_path, ["netease_music"])
    await _enable(manager, "netease_music")
    code, saved = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"music_u_cookie": SENTINEL_COOKIE}
    )
    assert code == 200 and saved["ok"] is True
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        url = str(request.url)
        if request.url.host == "163cn.tv":
            assert "cookie" not in request.headers
            return httpx.Response(302, headers={"Location": "https://music.163.com/song?id=90000001"})
        if "/api/song/detail" in url:
            assert request.headers.get("cookie") == "MUSIC_U=" + SENTINEL_COOKIE
            return httpx.Response(
                200,
                json={"songs": [{"id": 90000001, "name": "合成歌曲", "ar": [{"name": "合成歌手"}]}]},
            )
        raise AssertionError("unexpected request " + url)

    _install_transport(monkeypatch, manager, "netease_music", handler)
    ev = _event("看看这个 https://music.163.com/#/song?id=90000001")
    previews = await manager.enrich_incoming_message(ev)
    assert previews == ["网易云音乐 · 《合成歌曲》- 合成歌手"]
    assert ev.content_text.count("[入站预览]") == 1
    assert "[入站预览] 网易云音乐 · 《合成歌曲》- 合成歌手" in ev.content_text
    original = ev.content_text
    assert await manager.enrich_incoming_message(ev) == []
    assert ev.content_text == original
    assert not any("/api/song/lyric" in str(req.url) for req in requests)
    assert not any("R_SO_4" in str(req.url) for req in requests)
    assert not any("/song/media/outer/url" in str(req.url) for req in requests)

    short = _event("短链 https://163cn.tv/abc")
    short_previews = await manager.enrich_incoming_message(short)
    assert short_previews == ["网易云音乐 · 《合成歌曲》- 合成歌手"]
    assert any(req.url.host == "163cn.tv" for req in requests)

    def failing(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, text="upstream error")

    _install_transport(monkeypatch, manager, "netease_music", failing)
    bad = _event("失败 https://music.163.com/song?id=90000001")
    assert await manager.enrich_incoming_message(bad) == []
    assert bad.content_text == "失败 https://music.163.com/song?id=90000001"

    code, status = await manager.dispatch_route("netease_music", "GET", "status")
    blob = json.dumps(status, ensure_ascii=False) + json.dumps(logs, ensure_ascii=False, default=str)
    assert code == 200 and status["cookie_configured"] is True
    assert SENTINEL_COOKIE not in blob
    assert stub.calls == []


# ---------------------------------------------------------------------------
# Task 6: multi-platform link preview / video card plugin
# ---------------------------------------------------------------------------


def _media_platform_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    path = request.url.path
    if host == "api.github.com" and path == "/repos/acme/demo":
        return httpx.Response(
            200,
            json={
                "full_name": "acme/demo",
                "description": "合成仓库描述",
                "owner": {"login": "acme"},
            },
        )
    if host == "www.youtube.com" and path == "/oembed":
        return httpx.Response(
            200,
            json={
                "title": "合成视频标题",
                "author_name": "合成频道",
                "thumbnail_url": "https://i.ytimg.com/vi/synthTEST01/cover.jpg",
            },
        )
    if host == "api.bilibili.com" and path == "/x/web-interface/view":
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": BVID,
                    "title": "合成B站视频",
                    "desc": "合成简介",
                    "pic": "https://i0.hdslb.com/cover.png",
                    "owner": {"name": "合成UP"},
                },
            },
        )
    raise AssertionError("unexpected request " + host + path)


async def test_media_link_share_pre_ingress_previews_github_youtube_bilibili_and_blocks_ssrf(
    tmp_path: Path, monkeypatch
):
    manager, tools, stub, logs = _make_manager(tmp_path, ["media_link_share"])
    await _enable(manager, "media_link_share")
    requests = _install_transport(monkeypatch, manager, "media_link_share", _media_platform_handler)
    cases = [
        ("https://github.com/acme/demo", "GitHub · acme/demo"),
        (f"https://youtu.be/{YOUTUBE_ID}", "YouTube · 合成视频标题 - 合成频道"),
        (f"https://www.bilibili.com/video/{BVID}", "哔哩哔哩 · 合成B站视频 - 合成UP"),
    ]
    for url, expected in cases:
        ev = _event(f"看 {url}")
        previews = await manager.enrich_incoming_message(ev)
        assert previews == [expected], (url, previews)
        assert ev.content_text.count("[入站预览]") == 1
        assert f"[入站预览] {expected}" in ev.content_text
        assert url.split("://", 1)[1] not in previews[0]
    assert all(req.url.host not in ("i.ytimg.com", "i0.hdslb.com") for req in requests)
    assert not any(req.url.path.lower().endswith((".mp4", ".png", ".jpg")) for req in requests)

    www_previews = await manager.enrich_incoming_message(
        _event(f"看 www.youtube.com/watch?v={YOUTUBE_ID}")
    )
    assert www_previews == ["YouTube · 合成视频标题 - 合成频道"]

    count_before = len(requests)
    for bad_url in (
        "http://127.0.0.1:9300/secret",
        "http://169.254.169.254/latest/meta-data",
        "https://user:pass@github.com/acme/demo",
        "file:///etc/passwd",
    ):
        ev = _event(f"看 {bad_url}")
        original = ev.content_text
        assert await manager.enrich_incoming_message(ev) == []
        assert ev.content_text == original
    assert len(requests) == count_before

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(302, headers={"Location": "https://evil.example/steal"})
        raise AssertionError("unexpected request " + str(request.url))

    requests = _install_transport(monkeypatch, manager, "media_link_share", redirect_handler)
    redirected = _event("看 https://github.com/acme/redirected")
    original = redirected.content_text
    assert await manager.enrich_incoming_message(redirected) == []
    assert redirected.content_text == original
    assert all(req.url.host != "evil.example" for req in requests)

    before = len(requests)
    for text, overrides in (
        ("普通聊天", {}),
        ("看 https://github.com/acme/demo [入站预览] 旧", {}),
        ("看 https://github.com/acme/demo", {"is_self": True}),
    ):
        ev = _event(text, **overrides)
        original = ev.content_text
        assert await manager.enrich_incoming_message(ev) == []
        assert ev.content_text == original
    assert len(requests) == before

    def two_url_handler(request: httpx.Request) -> httpx.Response:
        repo = request.url.path.rsplit("/", 1)[-1]
        if repo == "ok3":
            return httpx.Response(200, json={"full_name": "acme/ok3", "owner": {"login": "acme"}})
        return httpx.Response(404, json={"message": "not found"})

    requests = _install_transport(monkeypatch, manager, "media_link_share", two_url_handler)
    limited = _event(
        "看 https://github.com/acme/fail1 https://github.com/acme/fail2 https://github.com/acme/ok3"
    )
    assert await manager.enrich_incoming_message(limited) == []
    assert len(requests) == 2
    assert all("ok3" not in str(req.url) for req in requests)

    def never_handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("cache miss for " + str(request.url))

    requests = _install_transport(monkeypatch, manager, "media_link_share", never_handler)
    cached_ev = _event("再看 https://github.com/acme/demo")
    cached_previews = await manager.enrich_incoming_message(cached_ev)
    assert cached_previews == ["GitHub · acme/demo"]
    assert requests == []


async def test_media_link_share_inspect_metadata_cache_and_parser_contract(tmp_path: Path, monkeypatch):
    manager, tools, stub, logs = _make_manager(tmp_path, ["media_link_share"])
    await _enable(manager, "media_link_share")
    counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "api.github.com":
            raise AssertionError("unexpected request " + str(request.url))
        repo = request.url.path.rsplit("/", 1)[-1]
        counts[repo] = counts.get(repo, 0) + 1
        if repo == "missing":
            return httpx.Response(404, json={"message": "not found"})
        if repo == "huge":
            return httpx.Response(200, content=b"{" + b" " * (512 * 1024 + 10) + b"}")
        return httpx.Response(
            200,
            json={
                "full_name": f"acme/{repo}",
                "description": "合成描述",
                "owner": {"login": "acme"},
            },
        )

    requests = _install_transport(monkeypatch, manager, "media_link_share", handler)
    ctx = _ctx()
    first = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo"}, ctx)
    assert first["ok"] is True and first["untrusted"] is True
    assert first["platform"] == "github"
    assert first["canonical_url"] == "https://github.com/acme/demo"
    assert first["title"] == "acme/demo"
    assert first["author"] == "acme" and first["description"] == "合成描述"
    assert "cover_url" not in first
    assert counts["demo"] == 1
    second = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo"}, ctx)
    assert second == first and counts["demo"] == 1
    unknown = await tools.execute("inspect_web_link", {"url": "https://example.org/x"}, ctx)
    assert unknown["ok"] is False and unknown["error"] == "unsupported_platform"
    bad_scheme = await tools.execute("inspect_web_link", {"url": "javascript:alert(1)"}, ctx)
    assert bad_scheme["ok"] is False
    huge = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/huge"}, ctx)
    assert huge["ok"] is False and huge["error"] == "response_too_large"

    clock = {"now": 1000.0}
    module = manager._records["media_link_share"].module
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    failure_a = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/missing"}, ctx)
    failure_b = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/missing"}, ctx)
    assert failure_a["ok"] is False and failure_b["ok"] is False and counts["missing"] == 1
    clock["now"] += 30
    await tools.execute("inspect_web_link", {"url": "https://github.com/acme/missing"}, ctx)
    assert counts["missing"] == 1
    clock["now"] += 31
    await tools.execute("inspect_web_link", {"url": "https://github.com/acme/missing"}, ctx)
    assert counts["missing"] == 2
    ttl_first = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/ttl"}, ctx)
    assert ttl_first["ok"] is True and counts["ttl"] == 1
    clock["now"] += 599
    await tools.execute("inspect_web_link", {"url": "https://github.com/acme/ttl"}, ctx)
    assert counts["ttl"] == 1
    clock["now"] += 2
    await tools.execute("inspect_web_link", {"url": "https://github.com/acme/ttl"}, ctx)
    assert counts["ttl"] == 2

    parser_state = {"mode": "huge", "calls": 0}

    def parser_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1" and request.url.port == 8123:
            parser_state["calls"] += 1
            mode = parser_state["mode"]
            if mode == "huge":
                return httpx.Response(200, content=b'{"title":"' + b"x" * (64 * 1024 + 10) + b'"}')
            if mode == "nonjson":
                return httpx.Response(200, text="not-json")
            if mode == "missing":
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                json={
                    "title": "解析器标题",
                    "author": "解析器作者",
                    "description": "解析器简介",
                    "cover_url": "https://img.example.org/cover.png",
                    "videos": [{"url": "not a url", "mime": "video/mp4"}],
                },
            )
        if request.url.host == "api.github.com":
            return httpx.Response(404, json={"message": "not found"})
        raise AssertionError("unexpected request " + str(request.url))

    config_path = manager.data_dir / "media_link_share" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"parser_api_base": "http://127.0.0.1:8123"}), encoding="utf-8")
    requests = _install_transport(monkeypatch, manager, "media_link_share", parser_handler)
    for mode, repo in (("huge", "parser-huge"), ("nonjson", "parser-nonjson"), ("missing", "parser-missing")):
        parser_state["mode"] = mode
        failed = await tools.execute("inspect_web_link", {"url": f"https://github.com/acme/{repo}"}, ctx)
        assert failed["ok"] is False, (mode, failed)
    parser_state["mode"] = "ok"
    parsed_ok = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/parser-ok"}, ctx)
    assert parsed_ok["ok"] is True and parsed_ok["title"] == "解析器标题"
    assert parsed_ok["author"] == "解析器作者" and parsed_ok["platform"] == "github"
    assert "videos" not in parsed_ok
    assert any(
        req.url.host == "127.0.0.1" and req.url.params.get("url") == "https://github.com/acme/parser-ok"
        for req in requests
    )

    def html_handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "www.xiaohongshu.com" and path == "/explore/abc123":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text=(
                    "<html><head><title>小红书标题</title>"
                    "<meta property='og:description' content='合成简介'>"
                    "<meta property='og:image' content='https://sns-img.xhscdn.com/cover.png'>"
                    "<meta name='author' content='合成作者'>"
                    "</head></html>"
                ),
            )
        if host == "v.douyin.com" and path == "/abc":
            return httpx.Response(302, headers={"Location": "https://www.douyin.com/video/123456?from=share"})
        if host == "www.douyin.com" and path == "/video/123456":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text=(
                    "<html><head><meta property='og:title' content='抖音标题'>"
                    "<meta property='og:description' content='抖音简介'></head></html>"
                ),
            )
        if host == "b23.tv" and path == "/short":
            return httpx.Response(302, headers={"Location": "https://www.bilibili.com/video/BV1SynthTst0"})
        if host == "api.bilibili.com" and path == "/x/web-interface/view":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1SynthTst0",
                        "title": "合成B站视频",
                        "desc": "合成简介",
                        "pic": "https://i0.hdslb.com/cover.png",
                        "owner": {"name": "合成UP"},
                    },
                },
            )
        raise AssertionError("unexpected request " + str(request.url))

    _install_transport(monkeypatch, manager, "media_link_share", html_handler)
    xhs = await tools.execute("inspect_web_link", {"url": "https://www.xiaohongshu.com/explore/abc123"}, ctx)
    assert xhs["ok"] is True and xhs["platform"] == "xiaohongshu"
    assert xhs["title"] == "小红书标题" and xhs["description"] == "合成简介"
    assert xhs["author"] == "合成作者" and xhs["cover_url"] == "https://sns-img.xhscdn.com/cover.png"
    douyin = await tools.execute("inspect_web_link", {"url": "https://v.douyin.com/abc"}, ctx)
    assert douyin["ok"] is True and douyin["platform"] == "douyin" and douyin["title"] == "抖音标题"
    assert douyin["canonical_url"] == "https://www.douyin.com/video/123456"
    bili = await tools.execute("inspect_web_link", {"url": "https://b23.tv/short"}, ctx)
    assert bili["ok"] is True and bili["platform"] == "bilibili" and bili["title"] == "合成B站视频"
    assert bili["canonical_url"] == "https://www.bilibili.com/video/BV1SynthTst0"

    lru_dir = tmp_path / "lru"
    lru_manager, lru_tools, _stub, _logs = _make_manager(lru_dir, ["media_link_share"])
    await _enable(lru_manager, "media_link_share")
    lru_counts: dict[str, int] = {}

    def lru_handler(request: httpx.Request) -> httpx.Response:
        repo = request.url.path.rsplit("/", 1)[-1]
        lru_counts[repo] = lru_counts.get(repo, 0) + 1
        return httpx.Response(200, json={"full_name": f"acme/{repo}", "owner": {"login": "acme"}})

    _install_transport(monkeypatch, lru_manager, "media_link_share", lru_handler)
    for index in range(129):
        ok = await lru_tools.execute(
            "inspect_web_link", {"url": f"https://github.com/acme/lru{index}"}, _ctx()
        )
        assert ok["ok"] is True
    assert lru_counts["lru0"] == 1
    await lru_tools.execute("inspect_web_link", {"url": "https://github.com/acme/lru0"}, _ctx())
    assert lru_counts["lru0"] == 2

    sem_dir = tmp_path / "sem"
    sem_manager, sem_tools, _stub2, _logs2 = _make_manager(sem_dir, ["media_link_share"])
    await _enable(sem_manager, "media_link_share")
    sem_config = sem_manager.data_dir / "media_link_share" / "config.json"
    sem_config.parent.mkdir(parents=True, exist_ok=True)
    sem_config.write_text(json.dumps({"parser_api_base": "http://127.0.0.1:8124"}), encoding="utf-8")
    sem_state = {"active": 0, "max": 0}

    async def sem_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(404, json={"message": "not found"})
        if request.url.host == "127.0.0.1" and request.url.port == 8124:
            sem_state["active"] += 1
            sem_state["max"] = max(sem_state["max"], sem_state["active"])
            try:
                await asyncio.sleep(0.05)
            finally:
                sem_state["active"] -= 1
            return httpx.Response(200, json={"title": "并发标题"})
        raise AssertionError("unexpected request " + str(request.url))

    _install_async_transport(monkeypatch, sem_manager, "media_link_share", sem_handler)
    results = await asyncio.gather(
        *(
            sem_tools.execute("inspect_web_link", {"url": f"https://github.com/acme/sem{i}"}, _ctx())
            for i in range(6)
        )
    )
    assert all(result["ok"] is True for result in results)
    assert sem_state["max"] <= 2


async def test_share_video_card_mp4_send_media_and_summary_fallback(tmp_path: Path, monkeypatch):
    manager, tools, stub, logs = _make_manager(tmp_path, ["media_link_share"])
    await _enable(manager, "media_link_share")
    config_path = manager.data_dir / "media_link_share" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)

    def write_config(**overrides):
        cfg = {"parser_api_base": "http://127.0.0.1:8124", "max_video_mb": 4}
        cfg.update(overrides)
        config_path.write_text(json.dumps(cfg), encoding="utf-8")

    write_config()
    clock = {"now": 5000.0}
    module = manager._records["media_link_share"].module
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    call_log: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        call_log.append(request)
        host = request.url.host
        path = request.url.path
        if host == "api.github.com" and path.startswith("/repos/acme/"):
            repo = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={"full_name": f"acme/{repo}", "owner": {"login": "acme"}, "description": "合成描述"},
            )
        if host == "127.0.0.1" and request.url.port == 8124 and path == "/parse":
            page = request.url.params.get("url", "")
            case = page.rsplit("/", 1)[-1]
            if case in ("clip", "sendnotdelivered", "cooldown"):
                return httpx.Response(
                    200,
                    json={
                        "title": "解析标题",
                        "videos": [{"url": "https://cdn.example.org/clip.mp4", "mime": "video/mp4"}],
                    },
                )
            if case == "webm":
                return httpx.Response(
                    200,
                    json={
                        "title": "解析标题",
                        "videos": [{"url": "https://cdn.example.org/clip.webm", "mime": "video/webm"}],
                    },
                )
            if case == "wrongct":
                return httpx.Response(
                    200,
                    json={
                        "title": "解析标题",
                        "videos": [{"url": "https://cdn.example.org/wrongct.mp4", "mime": "video/mp4"}],
                    },
                )
            if case == "localvideo":
                return httpx.Response(
                    200,
                    json={
                        "title": "解析标题",
                        "videos": [{"url": "http://127.0.0.1:9999/x.mp4", "mime": "video/mp4"}],
                    },
                )
            if case in ("badftyp", "htmlvideo", "oversize", "private_redirect"):
                return httpx.Response(
                    200,
                    json={
                        "title": "解析标题",
                        "videos": [{"url": f"https://cdn.example.org/{case}.mp4", "mime": "video/mp4"}],
                    },
                )
            if case == "novideos":
                return httpx.Response(200, json={"title": "无视频解析"})
            return httpx.Response(200, json={"title": "解析标题"})
        if host == "cdn.example.org":
            name = path.rsplit("/", 1)[-1]
            if name == "clip.mp4":
                return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=_mp4_bytes())
            if name == "badftyp.mp4":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4"},
                    content=b"not-an-mp4-file" + b"\x00" * 64,
                )
            if name == "htmlvideo.mp4":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>login</html>")
            if name == "oversize.mp4":
                return httpx.Response(
                    200,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(4 * 1024 * 1024 + 1),
                    },
                    content=_mp4_bytes(),
                )
            if name == "private_redirect.mp4":
                return httpx.Response(302, headers={"Location": "http://10.0.0.1/private.mp4"})
            if name == "wrongct.mp4":
                return httpx.Response(200, headers={"Content-Type": "video/webm"}, content=_mp4_bytes())
            if name == "clip.webm":
                return httpx.Response(200, headers={"Content-Type": "video/webm"}, content=_mp4_bytes())
            raise AssertionError("unexpected cdn path " + path)
        if host == "api.bilibili.com" and path == "/x/web-interface/view":
            bvid = request.url.params.get("bvid")
            if bvid == "BV1SynthBad0":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": bvid,
                            "title": "坏封面",
                            "owner": {"name": "合成UP"},
                            "pic": "https://i0.hdslb.com/bad-cover.png",
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1SynthCov0",
                        "title": "合成B站视频",
                        "desc": "合成简介",
                        "owner": {"name": "合成UP"},
                        "pic": "https://i0.hdslb.com/cover.png",
                    },
                },
            )
        if host == "i0.hdslb.com" and path == "/cover.png":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=_png_bytes())
        if host == "i0.hdslb.com" and path == "/bad-cover.png":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"<svg>not png</svg>")
        raise AssertionError("unexpected request " + str(request.url))

    _install_transport(monkeypatch, manager, "media_link_share", handler)
    clip_ctx = _ctx("qq:group:80002001")
    result = await tools.execute(
        "share_video_card", {"url": "https://github.com/acme/clip", "clip_mode": "video"}, clip_ctx
    )
    assert result["ok"] is True and result["mode"] == "video" and result["delivered"] is True
    assert len(stub.calls) == 1 and stub.calls[0]["kind"] == "video"
    assert stub.calls[0]["bytes"][4:8] == b"ftyp"
    assert stub.calls[0]["stream_id"] == "qq:group:80002001"
    before = len(call_log)
    cooled = await tools.execute(
        "share_video_card", {"url": "https://github.com/acme/clip", "clip_mode": "video"}, clip_ctx
    )
    assert cooled["delivered"] is False and cooled["mode"] == "cooldown"
    assert len(stub.calls) == 1 and len(call_log) == before
    clock["now"] += 61
    again = await tools.execute(
        "share_video_card", {"url": "https://github.com/acme/clip", "clip_mode": "auto"}, clip_ctx
    )
    assert again["delivered"] is True and len(stub.calls) == 2

    for index, case in enumerate(("badftyp", "htmlvideo", "oversize", "private_redirect", "webm", "localvideo", "wrongct")):
        before_calls = len(stub.calls)
        before_requests = len(call_log)
        failed = await tools.execute(
            "share_video_card",
            {"url": f"https://github.com/acme/{case}", "clip_mode": "video"},
            _ctx(f"qq:group:800021{index:02d}"),
        )
        assert failed["ok"] is True and failed["delivered"] is False, (case, failed)
        assert failed["mode"] == "summary_fallback", (case, failed)
        assert len(stub.calls) == before_calls, case
        new_requests = call_log[before_requests:]
        assert not any(req.url.host == "10.0.0.1" for req in new_requests), case
        assert not any(req.url.host == "127.0.0.1" and req.url.port == 9999 for req in new_requests), case

    write_config(parser_api_base="")
    before_calls = len(stub.calls)
    no_parser = await tools.execute(
        "share_video_card", {"url": "https://github.com/acme/noparser", "clip_mode": "auto"}, _ctx("qq:group:80002200")
    )
    assert no_parser["ok"] is True and no_parser["mode"] == "summary_fallback"
    assert no_parser["delivered"] is False and len(stub.calls) == before_calls

    write_config()
    no_videos = await tools.execute(
        "share_video_card", {"url": "https://github.com/acme/novideos", "clip_mode": "auto"}, _ctx("qq:group:80002201")
    )
    assert no_videos["ok"] is True and no_videos["mode"] == "summary_fallback"
    assert no_videos["delivered"] is False and len(stub.calls) == before_calls

    write_config(parser_api_base="")
    cover_url = "https://www.bilibili.com/video/BV1SynthCov0"
    cover_before = len(stub.calls)
    cover_result = await tools.execute(
        "share_video_card",
        {"url": cover_url, "clip_mode": "auto", "send_cover": True},
        _ctx("qq:group:80002202"),
    )
    assert cover_result["ok"] is True and cover_result["mode"] == "summary_fallback"
    assert cover_result["delivered"] is True and cover_result["cover_sent"] is True
    assert len(stub.calls) == cover_before + 1 and stub.calls[-1]["kind"] == "image"
    assert stub.calls[-1]["mime"] == "image/png" and stub.calls[-1]["bytes"][:8] == b"\x89PNG\r\n\x1a\n"
    no_cover = await tools.execute(
        "share_video_card", {"url": cover_url, "clip_mode": "auto"}, _ctx("qq:group:80002203")
    )
    assert no_cover["ok"] is True and no_cover["delivered"] is False
    assert len(stub.calls) == cover_before + 1
    bad_cover = await tools.execute(
        "share_video_card",
        {"url": "https://www.bilibili.com/video/BV1SynthBad0", "clip_mode": "auto", "send_cover": True},
        _ctx("qq:group:80002204"),
    )
    assert bad_cover["ok"] is True and bad_cover["delivered"] is False
    assert bad_cover["mode"] == "summary_fallback" and bad_cover.get("cover_error")
    assert len(stub.calls) == cover_before + 1

    write_config()
    stub.result = {"ok": True, "delivered": False}
    before_calls = len(stub.calls)
    not_delivered = await tools.execute(
        "share_video_card",
        {"url": "https://github.com/acme/sendnotdelivered", "clip_mode": "video"},
        _ctx("qq:group:80002300"),
    )
    assert not_delivered["ok"] is False and not_delivered["delivered"] is False
    assert len(stub.calls) == before_calls + 1
    stub.result = {"ok": True, "delivered": True, "message_id": "m_80001234"}

    write_config(parser_api_base="", max_video_mb=100)
    code, status = await manager.dispatch_route("media_link_share", "GET", "status")
    assert code == 200 and status["max_video_mb"] == 20
    write_config(parser_api_base="", max_video_mb=1)
    code, status = await manager.dispatch_route("media_link_share", "GET", "status")
    assert code == 200 and status["max_video_mb"] == 4


async def test_media_plugin_tools_metadata_and_core_tool_count_unchanged(tmp_path: Path):
    manager, tools, stub, logs = _make_manager(tmp_path, ["media_link_share", "netease_music"])
    await manager.scan_and_load_all()
    for plugin_id in ("media_link_share", "netease_music"):
        rec = manager._records[plugin_id]
        assert rec.enabled is False and rec.loaded is False and rec.status == "disabled"
    manifest = json.loads(
        (REPO_ROOT / "plugins" / "media_link_share" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["default_enabled"] is False
    assert await manager.set_enabled("media_link_share", True)
    assert await manager.set_enabled("netease_music", True)
    specs = {spec.name: spec for spec in tools.list_specs()}
    inspect_spec = specs["inspect_web_link"]
    assert inspect_spec.deferred is True and inspect_spec.autonomy_core is True
    assert inspect_spec.read_only is True and inspect_spec.public_safe is True
    assert inspect_spec.short_label == "预览分享链接"
    share_spec = specs["share_video_card"]
    assert share_spec.deferred is True and share_spec.autonomy_core is False
    assert share_spec.read_only is False and share_spec.public_safe is False
    assert share_spec.parameters["properties"]["clip_mode"]["enum"] == ["auto", "video"]
    assert share_spec.parameters["properties"]["send_cover"]["default"] is False
    netease_share = specs["netease_share_song"]
    assert netease_share.deferred is True and netease_share.read_only is False
    assert netease_share.public_safe is False
    assert specs["netease_search"].category_label == "网易云音乐"
    assert specs["inspect_web_link"].category_label == "多平台链接预览与视频分享"

    normal = _ctx()
    for name in (
        "inspect_web_link",
        "share_video_card",
        "netease_search",
        "netease_song_detail",
        "netease_share_song",
    ):
        assert tools.is_deferred_for(specs[name], normal) is True, name
    normal_tools = tools.openai_tools_for(normal)
    names = [tool["function"]["name"] for tool in normal_tools]
    catalog = next(
        tool["function"]["description"] for tool in normal_tools
        if tool["function"]["name"] == "tool_discover"
    )
    assert "网易云音乐(netease_search" in catalog
    matched_netease, _info = tools.discover_tools(normal, query="网易云")
    assert "netease_search" in matched_netease
    for name in specs:
        assert name not in names, name
    assert names == ["tool_discover", "tool_invoke"]

    auto = ToolContext(
        stream_id="autonomy:self",
        platform="web",
        chat_type="web",
        sender_uid="",
        person_id="",
        trust_tier="owner_private",
    )
    assert tools.is_deferred_for(specs["inspect_web_link"], auto) is False
    assert tools.is_deferred_for(specs["netease_search"], auto) is False
    assert tools.is_deferred_for(specs["netease_song_detail"], auto) is False
    assert tools.is_deferred_for(specs["share_video_card"], auto) is True
    assert tools.is_deferred_for(specs["netease_share_song"], auto) is True


async def test_post_review_panel_cookie_retention_non_mp3_ext_and_bili_space_preview(tmp_path: Path, monkeypatch):
    # 1) netease_music: empty cookie field in panel save preserves saved MUSIC_U; CLEAR wipes it;
    #    non-MP3 audio stream uses sniffed .ogg extension matching QQOneBotAdapter validation.
    manager, tools, stub, _logs = _make_manager(tmp_path / "ne", ["netease_music"])
    await _enable(manager, "netease_music")
    code, s1 = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"music_u_cookie": SENTINEL_COOKIE, "default_share_mode": "link"}
    )
    assert code == 200 and s1["cookie_configured"] is True
    # Simulated WebUI panel save where cookie input is left blank ("")
    code, s2 = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"default_share_mode": "voice", "music_u_cookie": ""}
    )
    assert code == 200 and s2["cookie_configured"] is True and s2["default_share_mode"] == "voice"
    # Explicit CLEAR removes it
    code, s3 = await manager.dispatch_route(
        "netease_music", "POST", "config", payload={"music_u_cookie": "CLEAR"}
    )
    assert code == 200 and s3["cookie_configured"] is False

    ogg_bytes = b"OggS" + b"\x00" * (20 * 1024)

    def ogg_handler(request: httpx.Request) -> httpx.Response:
        if "/api/song/detail" in str(request.url):
            return httpx.Response(200, json={"songs": [{"id": 90000001, "name": "Ogg曲", "ar": [{"name": "歌手"}]}]})
        if "/song/media/outer/url" in str(request.url):
            return httpx.Response(200, headers={"Content-Type": "audio/ogg"}, content=ogg_bytes)
        raise AssertionError(str(request.url))

    _install_transport(monkeypatch, manager, "netease_music", ogg_handler)
    shared = await tools.execute("netease_share_song", {"song_id": SONG_ID, "mode": "voice"}, _ctx("qq:group:80005555"))
    assert shared["ok"] is True and shared["delivered"] is True
    assert stub.calls[-1]["filename"].endswith(".ogg")

    # 2) media_link_share: panel has action_route="config" & POST config persists changes;
    #    space.bilibili.com/<mid> is supported in inbound preview and inspect_web_link.
    m2, t2, _stub2, _logs2 = _make_manager(tmp_path / "mls", ["media_link_share"])
    rec2 = await _enable(m2, "media_link_share")
    assert rec2.panels and rec2.panels[0]["action_route"] == "config"
    code, saved2 = await m2.dispatch_route(
        "media_link_share",
        "POST",
        "config",
        payload={"douyin_enabled": False, "max_video_mb": 12, "parser_api_base": "http://127.0.0.1:8123"},
    )
    assert code == 200 and saved2["ok"] is True
    assert saved2["platforms"]["douyin"] is False and saved2["max_video_mb"] == 12
    assert saved2["parser_configured"] is True

    def space_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.bilibili.com" and request.url.path == "/x/web-interface/card":
            return httpx.Response(
                200,
                json={"code": 0, "data": {"card": {"name": "空间UP", "sign": "欢迎来玩", "face": "https://i0.hdslb.com/a.jpg"}}},
            )
        raise AssertionError(str(request.url))

    _install_transport(monkeypatch, m2, "media_link_share", space_handler)
    ev = _event("看这个主页 https://space.bilibili.com/90001234/video")
    previews = await m2.enrich_incoming_message(ev)
    assert previews == ["哔哩哔哩 · 空间UP的B站空间"]
    inspected = await t2.execute("inspect_web_link", {"url": "https://space.bilibili.com/90001234"}, _ctx())
    assert inspected["ok"] is True and inspected["canonical_url"] == "https://space.bilibili.com/90001234"


async def test_media_link_share_github_extended_metadata_routes_and_readme(tmp_path: Path, monkeypatch):
    manager, tools, _stub, _logs = _make_manager(tmp_path, ["media_link_share"])
    await _enable(manager, "media_link_share")
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        path = request.url.path
        requested.append(path)
        if path == "/repos/acme/demo":
            return httpx.Response(200, json={
                "full_name": "acme/demo", "description": "合成描述", "owner": {"login": "acme"},
                "stargazers_count": 1234, "forks_count": 56, "language": " Python ",
                "license": {"spdx_id": "MIT"},
                "topics": ["ai", "chat", "ai", "x", "y", "z", "w"],
                "pushed_at": "2026-12-30T12:00:00Z",
            })
        if path == "/users/acme":
            return httpx.Response(200, json={
                "login": "acme", "name": "Acme Person", "bio": "Bio text",
                "followers": 42, "public_repos": 7,
            })
        if path == "/repos/acme/demo/issues/12":
            return httpx.Response(200, json={
                "title": "测试议题", "body": " Issue body\n second line ",
                "user": {"login": "reporter"}, "state": "open", "comments": 3,
            })
        if path == "/repos/acme/demo/pulls/34":
            return httpx.Response(200, json={
                "title": "测试合并请求", "body": "PR body", "user": {"login": "dev"},
                "state": "closed", "merged": True, "comments": 5,
            })
        if path == "/repos/acme/demo/releases/latest":
            return httpx.Response(200, json={
                "tag_name": "v2.0.0", "name": "Version 2", "body": "Release notes",
                "author": {"login": "releaser"},
            })
        if path == "/repos/acme/demo/releases/tags/v1.2.3":
            return httpx.Response(200, json={
                "tag_name": "v1.2.3", "name": "Hotfix", "body": "Tag notes",
                "author": {"login": "releaser"},
            })
        if path == "/repos/acme/demo/readme":
            return httpx.Response(
                200, headers={"Content-Type": "text/plain; charset=utf-8"},
                content=b"# Demo\n\nHello \x00world\x07\n",
            )
        if path == "/repos/acme/no-readme":
            return httpx.Response(200, json={"full_name": "acme/no-readme", "owner": {"login": "acme"}})
        return httpx.Response(404, json={"message": "not found"})

    _install_transport(monkeypatch, manager, "media_link_share", handler)
    ctx = _ctx()
    repo = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo"}, ctx)
    assert repo["ok"] is True
    assert repo["stars"] == 1234 and repo["forks"] == 56
    assert repo["language"] == "Python" and repo["license"] == "MIT"
    assert repo["topics"] == ["ai", "chat", "x", "y", "z", "w"]
    assert repo["updated_at"] == "2026-12-30T12:00:00Z"
    assert requested.count("/repos/acme/demo") == 1
    assert "/repos/acme/demo/readme" not in requested

    user = await tools.execute("inspect_web_link", {"url": "https://github.com/acme"}, ctx)
    assert user["ok"] is True and user["canonical_url"] == "https://github.com/acme"
    assert user["title"] == "acme (Acme Person)" and user["author"] == "acme"
    assert user["description"] == "Bio text" and user["followers"] == 42 and user["public_repos"] == 7

    before = len(requested)
    reserved = await tools.execute("inspect_web_link", {"url": "https://github.com/settings"}, ctx)
    assert reserved["ok"] is False and reserved["error"] == "invalid_github_url"
    assert len(requested) == before

    issue = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo/issues/12"}, ctx)
    assert issue["ok"] is True and issue["title"] == "#12 测试议题"
    assert issue["author"] == "reporter" and issue["description"] == "Issue body second line"
    assert issue["state"] == "open" and issue["comments"] == 3
    assert issue["canonical_url"] == "https://github.com/acme/demo/issues/12"

    pull = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo/pull/34"}, ctx)
    assert pull["ok"] is True and pull["title"] == "#34 测试合并请求"
    assert pull["state"] == "merged" and pull["comments"] == 5 and pull["author"] == "dev"
    assert pull["canonical_url"] == "https://github.com/acme/demo/pull/34"

    release = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo/releases/latest"}, ctx)
    assert release["ok"] is True and release["title"].startswith("acme/demo v2.0.0")
    assert "Version 2" in release["title"] and release["author"] == "releaser"
    assert release["description"] == "Release notes"
    tagged = await tools.execute(
        "inspect_web_link", {"url": "https://github.com/acme/demo/releases/tag/v1.2.3"}, ctx,
    )
    assert tagged["ok"] is True and tagged["title"].startswith("acme/demo v1.2.3")
    assert "Hotfix" in tagged["title"] and tagged["description"] == "Tag notes"
    bad_tag = await tools.execute(
        "inspect_web_link", {"url": "https://github.com/acme/demo/releases/tag/v1..2"}, ctx,
    )
    assert bad_tag["ok"] is False and bad_tag["error"] == "invalid_github_url"

    repo_request_count = requested.count("/repos/acme/demo")
    with_readme = await tools.execute(
        "inspect_web_link", {"url": "https://github.com/acme/demo", "include_readme": True}, ctx,
    )
    assert with_readme["ok"] is True and with_readme["title"] == "acme/demo"
    assert with_readme["readme_excerpt"] == "# Demo Hello world"
    assert requested.count("/repos/acme/demo/readme") == 1
    assert requested.count("/repos/acme/demo") == repo_request_count
    again = await tools.execute(
        "inspect_web_link", {"url": "https://github.com/acme/demo", "include_readme": True}, ctx,
    )
    assert again == with_readme and requested.count("/repos/acme/demo/readme") == 1
    plain = await tools.execute("inspect_web_link", {"url": "https://github.com/acme/demo"}, ctx)
    assert "readme_excerpt" not in plain and "readme_error" not in plain

    degraded = await tools.execute(
        "inspect_web_link", {"url": "https://github.com/acme/no-readme", "include_readme": True}, ctx,
    )
    assert degraded["ok"] is True and degraded["title"] == "acme/no-readme"
    assert degraded["readme_error"] == "http_404" and "readme_excerpt" not in degraded
