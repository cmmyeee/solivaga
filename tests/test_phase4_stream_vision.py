from __future__ import annotations

import subprocess

from PIL import Image, ImageDraw
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.plugins.registry import ToolContext, ToolRegistry
from app.plugins.stream_vision.ocr import BandSplitOCR
from app.plugins.stream_vision.plugin import StreamVisionService, register_stream_vision_tools


def _make_frame(fill: tuple[int, int, int], box: tuple[int, int, int, int] | None = None) -> Image.Image:
    img = Image.new("RGB", (320, 180), fill)
    if box is not None:
        draw = ImageDraw.Draw(img)
        draw.rectangle(box, fill=(240, 240, 240))
    return img


async def test_stream_vision_diff_ocr_blacklist_and_group_guard(tmp_path):
    cm = ConfigManager(tmp_path)
    cm.app.plugins.stream_vision.enabled = True
    cm.app.plugins.stream_vision.allow_in_public_groups = False
    cm.app.plugins.stream_vision.cooldown_ms = 0

    db = Database(tmp_path / "data" / "brain.sqlite")
    await db.connect()
    try:
        router = BrainModelRouter(cm, LLMGateway(), UsageTracker(db))
        state = {"img": _make_frame((20, 20, 20)), "title": "Game - Hollow Knight", "ocr": "HP 5/5\nStart"}

        sv = StreamVisionService(
            cm,
            tmp_path / "data" / "sv",
            router,
            capture_fn=lambda: (state["img"], 1920, 1080),
            title_fn=lambda: state["title"],
            ocr_hook=lambda crop: state["ocr"],
        )

        # 1) Initial frame + unchanged second frame -> gated still frame produces 0 new motion events
        await sv.sample_once(force_record=True)
        still = await sv.sample_once()
        assert still["recorded"] is False

        # 2) Strong scene change -> records event + SVG <= 2400 chars
        state["img"] = _make_frame((20, 20, 20), box=(80, 40, 240, 140))
        moved = await sv.sample_once()
        assert moved["recorded"] is True
        ev = moved["event"]
        assert ev["strength"] >= 12.0
        assert len(sv.last_svg) <= 2400

        # 3) Lossless events queue + staleSince clamping
        q1 = sv.read_events(since_id=0)
        assert len(q1["events"]) == 2
        assert q1["events"][-1]["where"] == "center"

        # 4) OCR stability filter: requires >=1.2s between recognitions
        scan1 = await sv.scan_text_once()
        assert scan1["ok"] is True
        assert scan1["stable_added"] == []  # first observation only
        # Backdate pending timestamp to simulate >=1.2s stability window without real sleep
        for k, (ts, txt) in list(sv.ocr._pending.items()):
            sv.ocr._pending[k] = (ts - 1.5, txt)
        scan2 = await sv.scan_text_once()
        assert len(scan2["stable_added"]) >= 1

        # 5) Blacklisted window skips capture & OCR completely
        state["title"] = "1Password - Vault"
        skipped = await sv.sample_once(force_record=True)
        assert skipped["skipped"] is True
        assert skipped["reason"] == "blacklisted_window"

        # 6) Group privacy guard blocks sv_watch in public groups, allows in owner DM / web
        reg = ToolRegistry()
        register_stream_vision_tools(reg, config=cm, service=sv)
        ctx_grp = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="222", person_id="p2")
        ctx_dm = ToolContext(stream_id="qq:private:1", platform="qq", chat_type="private", sender_uid="100", person_id="p1", is_owner=True)

        denied = await reg.execute("sv_blocks", {"mode": "latest"}, ctx_grp)
        assert denied["ok"] is False

        allowed = await reg.execute("sv_blocks", {"mode": "latest"}, ctx_dm)
        assert allowed["ok"] is True
        assert "<svg" in allowed["svg"]
    finally:
        await db.close()


def test_ocr_custom_cmd_never_goes_through_a_shell(monkeypatch):
    """ocr_cmd 来自控制台配置，必须按 argv 执行：shell 元字符不得被解释（防 RCE）。"""
    ocr = BandSplitOCR(custom_cmd="myocr --img {file} --lang chs")
    argv = ocr._build_custom_argv(r"C:\tmp\shot.png")
    assert argv[0] == "myocr"
    assert r"C:\tmp\shot.png" in argv  # 占位符替换且 Windows 反斜杠保留
    assert argv[-1] == "chs"

    # 没有 {file} 占位符时把临时文件追加到末尾
    bare = BandSplitOCR(custom_cmd="myocr")
    assert bare._build_custom_argv("a.png") == ["myocr", "a.png"]

    captured: dict[str, object] = {}

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        captured["cmd"] = cmd
        captured["shell"] = kwargs.get("shell")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout='{"text": "HP 5/5"}', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    injected = BandSplitOCR(custom_cmd="myocr {file} | whoami")
    out = injected._recognize_crop_sync(_make_frame((10, 10, 10)))
    assert out == "HP 5/5"
    assert captured["shell"] is False
    cmd = captured["cmd"]
    assert isinstance(cmd, list) and "|" in cmd and "whoami" in cmd  # 真被当参数，而非管道

