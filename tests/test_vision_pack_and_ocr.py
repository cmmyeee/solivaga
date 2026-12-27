from __future__ import annotations

import base64
import io
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw

from app.config import ConfigManager
from app.plugins.registry import ToolContext
from app.plugins.stream_vision import ocr
from app.plugins.vision_tools import (
    VisionReader,
    _prepare_image,
    _prepare_image_with_meta,
)
from app.sensory.image_cache import ImageCache


def _large_screenshot_png() -> bytes:
    """A deterministic screenshot-like image: PNG >500KB but JPEG q88 <200KB."""
    width, height = 1080, 1122
    yy, xx = np.mgrid[0:height, 0:width]
    gray = (xx * 255 // width).astype(np.int16)
    rng = np.random.default_rng(42)
    gray = np.clip(gray + rng.integers(-2, 3, size=(height, width), dtype=np.int16), 0, 255).astype("uint8")
    image = Image.fromarray(np.repeat(gray[:, :, None], 3, axis=2), "RGB")
    draw = ImageDraw.Draw(image)
    for i in range(24):
        y = 20 + i * 40
        draw.rectangle((20, y, 1050, y + 22), outline=(30, 30, 30), width=1)
        draw.line((30, y + 10, 500 + i * 15, y + 10), fill=(30, 30, 30), width=1)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


async def test_pack_attach_images_keeps_large_screenshot_under_400k_as_jpeg(tmp_path: Path):
    raw = _large_screenshot_png()
    assert len(raw) > 500_000
    png_bytes, png_mime = _prepare_image(raw, max_edge=1280)
    assert png_mime == "image/png" and len(png_bytes) > 400_000
    jpeg_bytes, jpeg_mime = _prepare_image(raw, max_edge=1280, prefer_jpeg=True, jpeg_quality=88)
    assert jpeg_mime == "image/jpeg" and len(jpeg_bytes) < 200_000

    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.vision.enabled = True
    cfg.app.plugins.vision.windows_ocr_fallback = False
    cfg.app.plugins.vision.multimodal_tool_output = True
    cache = ImageCache(tmp_path / "ivcache")
    rec = cache.save(raw, "image/png", stream_id="qq:group:1", summary="一张待核实的截图")
    assert rec is not None

    class _NoVlmRouter:
        def is_ready(self, role: str) -> bool:
            return True

        def supports_multimodal_tool_output(self, role: str) -> bool:
            return True

        async def complete(self, *args, **kwargs):
            raise AssertionError("direct_attach must not fall back to VLM")

    vr = VisionReader(cfg, cache, _NoVlmRouter())
    vctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p1")
    direct = await vr.read(rec.image_id, ctx=vctx)
    assert direct["ok"] is True
    assert direct["mode"] == "direct_attach"
    assert len(direct["_attach_images"]) == 1
    data_url = direct["_attach_images"][0]
    assert data_url.startswith("data:image/jpeg;base64,")
    decoded = base64.b64decode(data_url.split(",", 1)[1])
    assert len(decoded) <= 400_000
    with Image.open(io.BytesIO(decoded)) as attached:
        assert max(attached.size) <= 1280

    cropped = await vr.read(rec.image_id, ctx=vctx, region="0.0,0.2,1.0,0.9")
    assert cropped["ok"] is True and cropped["mode"] == "direct_attach"
    cropped_url = cropped["_attach_images"][0]
    assert cropped_url.startswith("data:image/jpeg;base64,")
    assert len(base64.b64decode(cropped_url.split(",", 1)[1])) <= 400_000

    # Non-prefer_jpeg (OCR / small-region detail) stays lossless PNG, even after a crop.
    still_lossless, lossless_mime = _prepare_image(
        raw, max_edge=1280, region="0.0,0.2,1.0,0.9", prefer_jpeg=False
    )
    assert lossless_mime == "image/png" and len(still_lossless) > 0
    prefer_mime = _prepare_image_with_meta(
        raw, max_edge=1280, region="0.0,0.2,1.0,0.9", prefer_jpeg=True
    )[1]
    assert prefer_mime == "image/jpeg"


def test_windows_ocr_scripts_force_bom_free_utf8_and_no_window(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    ocr._run_windows_ocr_sync(Path("dummy.png"))
    ocr._run_windows_ocr_lines_sync(Path("dummy.png"))
    ocr._run_windows_ocr_words_sync(Path("dummy.png"))
    assert len(calls) == 3
    for argv, kwargs in calls:
        script = argv[-1]
        assert ocr._PS_UTF8_PRELUDE in script
        assert "New-Object System.Text.UTF8Encoding($false)" in script
        assert "[Console]::OutputEncoding=$utf8" in script
        assert "$OutputEncoding=$utf8" in script
        assert kwargs["encoding"] == "utf-8"
        if os.name == "nt":
            assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
    line_script = calls[1][0][-1]
    assert "foreach($w in $ln.Words)" in line_script
    assert "$ln.Words[0].BoundingRect" not in line_script


@pytest.mark.skipif(os.name != "nt", reason="Windows built-in OCR uses PowerShell")
def test_windows_ocr_utf8_prelude_real_subprocess_roundtrip():
    phrase = "测试中文做爱行房发生性关系操 ABC123"
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ocr._PS_UTF8_PRELUDE + "Write-Output '" + phrase + "'"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        creationflags=ocr._SUBPROC_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == phrase
    assert "\ufeff" not in proc.stdout


def test_band_split_custom_ocr_uses_utf8_replacement_and_hidden_window(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[list[str], dict]] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"text":"测试中文"}')

    monkeypatch.setattr(ocr.subprocess, "run", fake_run)
    reader = ocr.BandSplitOCR(custom_cmd='{file}')
    out = reader._recognize_crop_sync(Image.new("RGB", (20, 12), (255, 255, 255)))
    assert out == "测试中文"
    assert len(calls) == 1
    _argv, kwargs = calls[0]
    assert kwargs["shell"] is False and kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace" and kwargs["timeout"] == 8
    if os.name == "nt":
        assert kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW

def test_all_explicit_text_mode_subprocess_calls_use_replacement_decoding():
    import ast

    names = {"run", "Popen", "check_output", "check_call"}
    missing: list[str] = []
    for path in (Path(__file__).resolve().parents[1] / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            direct = (
                isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess" and node.func.attr in names
            )
            indirect = any(
                isinstance(a, ast.Attribute) and isinstance(a.value, ast.Name)
                and a.value.id == "subprocess" and a.attr in names
                for a in node.args
            )
            if not (direct or indirect):
                continue
            kw = {k.arg: k.value for k in node.keywords if k.arg}
            tv = kw.get("text")
            if isinstance(tv, ast.Constant) and tv.value is True:
                ev = kw.get("errors")
                if not (isinstance(ev, ast.Constant) and ev.value == "replace"):
                    missing.append(f"{path}:{node.lineno}")
    assert missing == [], "Windows GBK 子进程输出会炸读取线程；补 errors='replace'：" + ", ".join(missing)