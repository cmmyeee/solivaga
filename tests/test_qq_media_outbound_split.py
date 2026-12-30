from __future__ import annotations

import inspect
from pathlib import Path

from app.adapters.qq_onebot import client as qq_client
from app.adapters.qq_onebot.client import QQOneBotAdapter, _validate_media_payload
from app.config import ConfigManager
from app.guard.content_firewall import ContentFirewall
from app.guard.risk_breaker import RiskBreaker


def _png_bytes() -> bytes:
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2), (7, 8, 9)).save(buf, "PNG")
    return buf.getvalue()


async def _noop_event(_ev) -> None:
    return None


def test_qq_media_outbound_facade_signatures_are_stable():
    media = inspect.signature(QQOneBotAdapter.send_media)
    assert list(media.parameters) == [
        "self", "stream_id", "media_bytes", "kind", "filename", "mime", "reply_to_msg_id", "summary",
    ]
    assert media.parameters["kind"].kind is inspect.Parameter.KEYWORD_ONLY
    meme = inspect.signature(QQOneBotAdapter.send_meme)
    assert list(meme.parameters) == ["self", "stream_id", "image_bytes", "mime", "reply_to_msg_id", "summary"]
    assert meme.parameters["mime"].kind is inspect.Parameter.KEYWORD_ONLY
    for name in ("_sniff_image_ext", "_stage_local_meme_file", "_stage_local_media_file"):
        assert hasattr(QQOneBotAdapter, name), name
    assert qq_client._validate_media_payload is _validate_media_payload


def test_qq_media_validation_helpers_keep_behavior():
    png = _png_bytes()
    assert _validate_media_payload(png, "image", "pic.png") == ("png", "pic.png", "")
    assert QQOneBotAdapter._sniff_image_ext(b"GIF89a" + b"\x00" * 16, "image/png") == "gif"
    assert QQOneBotAdapter._sniff_image_ext(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, "image/jpeg") == "png"
    ext, name, err = _validate_media_payload(png, "image", "pic.jpg")
    assert ext == "" and name == "" and "不一致" in err
    ext, name, err = _validate_media_payload(b"MZ" + b"\x00" * 16, "file", "tool.zip")
    assert ext == "" and name == "" and "可执行文件" in err


async def test_anchor_gif_meme_stages_local_file_and_napuketto_uses_base64(tmp_path: Path):
    gif = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    for engine in ("anchor", "napuketto"):
        cm = ConfigManager(tmp_path / engine)
        cm.app.onebot.engine_mode = engine
        cm.app.onebot.ws_url = "ws://127.0.0.1:3001"
        adapter = QQOneBotAdapter(cm, ContentFirewall(cm), RiskBreaker(), on_event=_noop_event)
        adapter.online = True
        calls: list[tuple[str, dict]] = []

        async def fake_request(action, params, out=calls, **_kwargs):
            out.append((action, params))
            return {"message_id": "321"}

        adapter.request = fake_request  # type: ignore[method-assign]
        res = await adapter.send_meme("qq:group:1001", gif, mime="image/gif", summary="gif test")
        assert res.ok is True, res.error
        action, params = calls[-1]
        assert action == "send_group_msg"
        data = params["message"][0]["data"]
        if engine == "anchor":
            assert data["file"].startswith("file://")
            assert "memes/_outbound" in data["file"]
            assert Path(data["file"][len("file://"):]).is_file()
        else:
            assert data["file"].startswith("base64://")
        assert data["summary"] == "gif test"
