"""高精度「再读一眼」：让 Planner 主动对某张已收到的图片申请更清晰的读取。

首轮自动描述只求便宜够用（1536px、140 字、一次过），截图里的数值/配置/聊天记录往往看不清。
这里提供 `vision_read`：拿聊天气泡里 `[图片#img_xxxx …]` 的 id，按需放大、按指定区域裁切、
或纯文字逐行 OCR，最后由大脑带着具体问题去问视觉模型。
"""

from __future__ import annotations

import io
import re
import time
from typing import Any

from app.config import ConfigManager
from app.sensory.image_cache import CachedImage, ImageCache
from app.sensory.vision_clean import clean_vision_description

from .registry import ToolContext, ToolRegistry, ToolSpec

_OCR_PROMPT = (
    "请把这张图片里出现的所有文字逐行原样抄写出来：保留原有换行与顺序，"
    "不要翻译、不要总结、不要补充画面描述。图中没有文字就输出空字符串。"
)
_SCENE_PROMPT = (
    "你正在放大查看聊天里收到的一张原图{region_hint}。\n"
    "【特别想知道】{focus}\n"
    "要求：\n"
    "1. 只描述图中实际可见的像素细节与文字：人物动作/神态/位置、图上原字（逐字抄写数字、标签、用户名）、以及可见的对话气泡指向；\n"
    "2. 若这是按时间展开的动图/视频关键帧序列，请记住真人在聊天里看到的是一张会连续播放/循环动的单画面，直接合并描述从头到尾的连续动作或变化，严禁在结果里出现“#1到#6/第1格/六宫格/拼图”这类抽帧技术词；若含常见梗图出处或画面/文案反差包袱，顺带用大白话点破；\n"
    "3. 不用 markdown 标题或编号列表，直接输出大白话正文；\n"
    "4. 用中文，最多 {max_chars} 字。"
)

_STORYBOARD_JARGON_RE = re.compile(
    r"(?:在|从)?\s*#?1\s*(?:到|至|-|~|～)\s*#?[2-6]\s*(?:帧|格)?(?:中|里)?[，,、：:]?\s*"
    r"|[（(][^（）()\n]{0,16}#\d[^（）()\n]{0,16}[）)]"
    r"|(?<=[\u4e00-\u9fff，,。])(?:左上角|右下角)?(?:标着|带有)?\s*#[1-6]\s*(?:标签|标号|帧)?",
    re.IGNORECASE,
)


def strip_storyboard_jargon(text: str) -> str:
    """去掉视觉模型偶尔泄漏的「从#1到#6帧」「（#1、#2）」等抽帧拼图术语，还原自然动图描述。"""
    cleaned = _STORYBOARD_JARGON_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[，,]{2,}", "，", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ，,")
    return cleaned


def probe_media_meta(raw_bytes: bytes, mime: str = "") -> tuple[str, int, float]:
    """轻量探测媒体真实形态，返回 `(media_kind, n_frames, duration_sec)`。

    media_kind: 'gif' | 'webp_anim' | 'video' | 'image'
    """
    if not raw_bytes:
        return "image", 1, 0.0
    if _is_video_bytes(raw_bytes) or str(mime or "").lower().startswith("video/"):
        dur = 0.0
        total = 1
        try:
            import tempfile
            from pathlib import Path
            import cv2

            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
                tmp_path = Path(tf.name)
                tf.write(raw_bytes)
            try:
                cap = cv2.VideoCapture(str(tmp_path))
                try:
                    total = max(1, int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 1))
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                    if fps > 0.1 and total > 1:
                        dur = round(total / fps, 1)
                finally:
                    cap.release()
            finally:
                tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return "video", total, dur

    try:
        from PIL import Image, ImageSequence

        with Image.open(io.BytesIO(raw_bytes)) as im:
            n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
            is_anim = bool(getattr(im, "is_animated", False) and n_frames > 1)
            if not is_anim:
                return "image", 1, 0.0
            fmt = str(getattr(im, "format", "") or "").upper()
            kind = "gif" if fmt == "GIF" else "webp_anim"
            sampled = 0
            total_ms = 0
            for frame in ImageSequence.Iterator(im):
                d_ms = int(frame.info.get("duration") or 0)
                if d_ms <= 0:
                    d_ms = 100
                total_ms += d_ms
                sampled += 1
                if sampled >= 180:
                    break
            if sampled > 0 and n_frames > sampled:
                total_ms = int(total_ms * (n_frames / sampled))
            dur = round(total_ms / 1000.0, 2) if total_ms > 0 else 0.0
            return kind, n_frames, dur
    except Exception:
        return "image", 1, 0.0


def format_media_tag_meta(media_kind: str, n_frames: int = 1, duration_sec: float = 0.0) -> str:
    """生成写入消息标签的紧凑媒体属性（如 `GIF动图·17帧·1.4秒`、`视频·6.2秒`），静态图返回空串。"""
    kind = str(media_kind or "image").lower()
    dur = float(duration_sec or 0.0)
    frames = int(n_frames or 1)
    if kind == "video":
        return f"视频·{dur:.1f}秒" if dur > 0 else "视频"
    if kind in ("gif", "webp_anim") or frames > 1:
        parts = ["GIF动图"]
        if frames > 1:
            parts.append(f"{frames}帧")
        if dur > 0:
            parts.append(f"{dur:.1f}秒")
        return "·".join(parts)
    return ""


def format_anim_attachment_note(media_kind: str = "gif", n_frames: int = 1, duration_sec: float = 0.0) -> str:
    """生成给多模态模型的清晰动图说明，防止把 6 格抽帧拼图误当成六宫格静图。"""
    kind = str(media_kind or "gif").lower()
    dur = float(duration_sec or 0.0)
    frames = int(n_frames or 1)
    if kind == "video":
        dur_txt = f"约{dur:.1f}秒" if dur > 0 else "短视频"
        return f" · 这是一段视频（{dur_txt}，下方6格按时间顺序抽帧，请按连续视频剧情理解，不要提格子编号）"
    pace = ""
    if 0 < dur <= 0.85:
        pace = "高频快速循环"
    elif dur > 0:
        pace = f"约{dur:.1f}秒循环播放"
    else:
        pace = "连续循环播放"
    f_txt = f"{frames}帧/" if frames > 1 else ""
    return f" · 这是单张会{pace}的GIF动图（{f_txt}下方6格仅按时间顺序展开，真人看到的是一张会动的图，绝不是六格漫画/多物体拼图，也切勿把帧标 t1..t6 当成物体编号）"


def _compact_cache_summary(text: str, limit: int = 260) -> str:
    """把视觉再读结果压成高信息密度存根：超长时保留头尾，避免开头场景废话把末尾 OCR 文字截丢。"""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(flat) <= limit:
        return flat
    head_len = max(60, int(limit * 0.45))
    tail_len = max(60, limit - head_len - 3)
    return f"{flat[:head_len].rstrip()} … {flat[-tail_len:].lstrip()}"


def _parse_region(raw: str) -> tuple[str, float, float, float, float] | None:
    """Accepts "x1,y1,x2,y2" as fractions (0~1) or pixels; returns (mode, x1, y1, x2, y2)."""
    txt = str(raw or "").strip()
    if not txt:
        return None
    parts = [p for p in txt.replace("，", ",").split(",") if p.strip()]
    if len(parts) != 4:
        return None
    try:
        vals = [float(p) for p in parts]
    except ValueError:
        return None
    x1, y1, x2, y2 = vals
    if x2 <= x1 or y2 <= y1:
        return None
    mode = "frac" if all(v <= 1.0 for v in vals) else "px"
    return (mode, x1, y1, x2, y2)


def _render_animated_storyboard(im: Any, *, max_edge: int, region: str = "") -> tuple[bytes, str, int]:
    """Samples up to 6 evenly-spaced frames from an animated GIF/WebP into a 3x2 temporal storyboard."""
    from PIL import Image, ImageDraw, ImageSequence

    total = max(1, int(getattr(im, "n_frames", 1)))
    parsed = _parse_region(region)
    k = min(6, total)
    indices = list(dict.fromkeys(round(i * (total - 1) / max(1, k - 1)) for i in range(k)))

    frames: list[Image.Image] = []
    # 使用中性浅灰底而非刺眼纯白，避免透明背景的白字/浅色表情包被吞掉
    bg_color = (236, 238, 242, 255)
    canvas_rgba = Image.new("RGBA", im.size, bg_color)
    cur_idx = 0
    target_set = set(indices)
    sampled_map: dict[int, Image.Image] = {}
    for frame in ImageSequence.Iterator(im):
        disposal = frame.info.get("disposal")
        prev_canvas = canvas_rgba.copy() if disposal == 3 else None
        rgba = frame.convert("RGBA")
        if disposal == 2:
            frame_canvas = Image.alpha_composite(Image.new("RGBA", im.size, bg_color), rgba)
            canvas_rgba = Image.new("RGBA", im.size, bg_color)
        else:
            frame_canvas = Image.alpha_composite(canvas_rgba, rgba)
            canvas_rgba = prev_canvas if prev_canvas is not None else frame_canvas
        if cur_idx in target_set:
            f_rgb = frame_canvas.convert("RGB")
            if parsed is not None:
                mode, vx1, vy1, vx2, vy2 = parsed
                w0, h0 = f_rgb.size
                box = (
                    (int(vx1 * w0), int(vy1 * h0), int(vx2 * w0), int(vy2 * h0))
                    if mode == "frac"
                    else (int(vx1), int(vy1), int(vx2), int(vy2))
                )
                box = (max(0, box[0]), max(0, box[1]), min(w0, box[2]), min(h0, box[3]))
                if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
                    f_rgb = f_rgb.crop(box)
            sampled_map[cur_idx] = f_rgb
        cur_idx += 1
        if len(sampled_map) == len(target_set):
            break

    for idx in indices:
        if idx in sampled_map:
            frames.append(sampled_map[idx])
    if not frames:
        im.seek(0)
        frames = [im.convert("RGB")]

    cols = 3 if len(frames) >= 3 else len(frames)
    rows = (len(frames) + cols - 1) // cols
    pad = 6
    fw, fh = frames[0].size
    cell_cap = max(200, min(420, max_edge // max(cols, rows)))
    if max(fw, fh) > cell_cap:
        r = cell_cap / float(max(fw, fh))
        fw, fh = max(1, int(fw * r)), max(1, int(fh * r))
        frames = [f.resize((fw, fh), Image.Resampling.LANCZOS) for f in frames]

    grid_w = cols * fw + (cols + 1) * pad
    grid_h = rows * fh + (rows + 1) * pad
    sheet = Image.new("RGB", (grid_w, grid_h), (28, 30, 36))
    draw = ImageDraw.Draw(sheet)

    for i, f_im in enumerate(frames):
        c = i % cols
        r_idx = i // cols
        x0 = pad + c * (fw + pad)
        y0 = pad + r_idx * (fh + pad)
        sheet.paste(f_im, (x0, y0))
        badge = f"t{i + 1}"
        draw.rectangle([x0 + 3, y0 + 3, x0 + 24, y0 + 18], fill=(24, 26, 32))
        draw.text((x0 + 6, y0 + 4), badge, fill=(190, 200, 215))

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=90)
    return buf.getvalue(), "image/jpeg", total


def _is_video_bytes(raw_bytes: bytes) -> bool:
    if len(raw_bytes) < 12:
        return False
    if raw_bytes[4:8] == b"ftyp":
        return True
    if raw_bytes[:4] == b"\x1a\x45\xdf\xa3":  # WebM / MKV
        return True
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"AVI ":
        return True
    return False


def _render_video_storyboard(raw_bytes: bytes, *, max_edge: int, region: str = "") -> tuple[bytes, str, int]:
    """Decodes an MP4/WebM/MOV video via OpenCV (cv2) and renders 6 evenly-spaced frames into a 3x2 storyboard."""
    import tempfile
    from pathlib import Path
    import cv2
    from PIL import Image, ImageDraw

    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
        tmp_path = Path(tf.name)
        tf.write(raw_bytes)

    frames: list[Image.Image] = []
    total = 0
    parsed = _parse_region(region)
    try:
        cap = cv2.VideoCapture(str(tmp_path))
        try:
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if total <= 0:
                total = 30
            k = min(6, max(1, total))
            indices = list(dict.fromkeys(round(i * max(0, total - 1) / max(1, k - 1)) for i in range(k)))
            for idx in indices:
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ok, bgr = cap.read()
                if not ok or bgr is None:
                    continue
                rgb_arr = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                f_rgb = Image.fromarray(rgb_arr)
                if parsed is not None:
                    mode, vx1, vy1, vx2, vy2 = parsed
                    w0, h0 = f_rgb.size
                    box = (
                        (int(vx1 * w0), int(vy1 * h0), int(vx2 * w0), int(vy2 * h0))
                        if mode == "frac"
                        else (int(vx1), int(vy1), int(vx2), int(vy2))
                    )
                    box = (max(0, box[0]), max(0, box[1]), min(w0, box[2]), min(h0, box[3]))
                    if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
                        f_rgb = f_rgb.crop(box)
                frames.append(f_rgb)
        finally:
            cap.release()
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass

    if not frames:
        raise ValueError("视频关键帧提取失败")

    cols = 3 if len(frames) >= 3 else len(frames)
    rows = (len(frames) + cols - 1) // cols
    pad = 6
    fw, fh = frames[0].size
    cell_cap = max(220, min(460, max_edge // max(cols, rows)))
    if max(fw, fh) > cell_cap:
        r = cell_cap / float(max(fw, fh))
        fw, fh = max(1, int(fw * r)), max(1, int(fh * r))
        frames = [f.resize((fw, fh), Image.Resampling.LANCZOS) for f in frames]

    grid_w = cols * fw + (cols + 1) * pad
    grid_h = rows * fh + (rows + 1) * pad
    sheet = Image.new("RGB", (grid_w, grid_h), (24, 26, 32))
    draw = ImageDraw.Draw(sheet)

    for i, f_im in enumerate(frames):
        c = i % cols
        r_idx = i // cols
        x0 = pad + c * (fw + pad)
        y0 = pad + r_idx * (fh + pad)
        sheet.paste(f_im, (x0, y0))
        badge = f"t{i + 1}"
        draw.rectangle([x0 + 3, y0 + 3, x0 + 24, y0 + 18], fill=(24, 26, 32))
        draw.text((x0 + 6, y0 + 4), badge, fill=(190, 200, 215))

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=90)
    return buf.getvalue(), "image/jpeg", max(len(frames), total)


def _prepare_image_with_meta(
    raw_bytes: bytes,
    *,
    max_edge: int,
    region: str = "",
    prefer_jpeg: bool = False,
) -> tuple[bytes, str, bool, int]:
    """Crop (optional) + downscale to max_edge; if animated GIF/WebP or MP4/WebM video, render a 6-frame storyboard."""
    from PIL import Image

    if _is_video_bytes(raw_bytes):
        b_out, mime_out, total = _render_video_storyboard(raw_bytes, max_edge=max_edge, region=region)
        return b_out, mime_out, True, total

    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            is_anim = bool(getattr(im, "is_animated", False) and n_frames > 1)
            if is_anim:
                b_out, mime_out, total = _render_animated_storyboard(im, max_edge=max_edge, region=region)
                return b_out, mime_out, True, total
            im.load()
            frame = im.convert("RGB")
    except Exception:
        # Fallback: try OpenCV video decode if PIL could not open the container
        b_out, mime_out, total = _render_video_storyboard(raw_bytes, max_edge=max_edge, region=region)
        return b_out, mime_out, True, total
    width, height = frame.size
    parsed = _parse_region(region)
    if parsed is not None:
        mode, vx1, vy1, vx2, vy2 = parsed
        if mode == "frac":
            box = (int(vx1 * width), int(vy1 * height), int(vx2 * width), int(vy2 * height))
        else:
            box = (int(vx1), int(vy1), int(vx2), int(vy2))
        box = (max(0, box[0]), max(0, box[1]), min(width, box[2]), min(height, box[3]))
        if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
            frame = frame.crop(box)
    w, h = frame.size
    if max(w, h) > max_edge:
        ratio = max_edge / float(max(w, h))
        frame = frame.resize((max(1, int(w * ratio)), max(1, int(h * ratio))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    if parsed is not None or (not prefer_jpeg and max(frame.size) <= 1400):
        # 裁切/细看小图优先无损，避免 JPEG 振铃把细小文字糊掉；首轮/群聊附图优先轻量化 JPEG
        frame.save(buf, format="PNG")
        return buf.getvalue(), "image/png", False, 1
    frame.save(buf, format="JPEG", quality=92)
    return buf.getvalue(), "image/jpeg", False, 1


def _prepare_image(raw_bytes: bytes, *, max_edge: int, region: str = "") -> tuple[bytes, str]:
    """Crop (optional) + downscale to max_edge, returning encoded bytes and mime."""
    b_out, mime_out, _, _ = _prepare_image_with_meta(raw_bytes, max_edge=max_edge, region=region)
    return b_out, mime_out


class VisionReader:
    """Shared implementation behind the `vision_read` tool."""

    def __init__(self, config: ConfigManager, cache: ImageCache | None, router: Any, entities: Any = None) -> None:
        self.config = config
        self.cache = cache
        self.router = router
        self.entities = entities

    @property
    def cfg(self):
        return self.config.app.plugins.vision

    def _visible_to(self, ctx: ToolContext, rec: CachedImage) -> bool:
        if ctx.platform == "web" or ctx.is_owner:
            return True
        vis_fn = getattr(rec, "visible_in_stream", None)
        if callable(vis_fn):
            return bool(vis_fn(ctx.stream_id))
        return bool(rec.stream_id) and rec.stream_id == ctx.stream_id

    def _ocr(self, image_bytes: bytes) -> str:
        import tempfile
        from pathlib import Path

        from PIL import Image

        from app.plugins.stream_vision.ocr import _run_windows_ocr_sync

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp = Path(tf.name)
        try:
            # 本机 OCR 对小字不友好：小图先放大再识别
            with Image.open(io.BytesIO(image_bytes)) as im:
                frame = im.convert("RGB")
            if max(frame.size) < 1200:
                ratio = 1600.0 / max(1, max(frame.size))
                frame = frame.resize(
                    (int(frame.width * ratio), int(frame.height * ratio)),
                    Image.Resampling.LANCZOS,
                )
            frame.save(tmp, format="PNG")
            text = str(_run_windows_ocr_sync(tmp) or "").strip()
            # Windows OCR 会把中文逐字用空格隔开（"配 置 项"），还原成正常词句
            return re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
        except Exception:
            return ""
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    async def read(
        self,
        image_id: str,
        *,
        ctx: ToolContext,
        focus: str = "",
        region: str = "",
        detail: str = "high",
        text_only: bool = False,
    ) -> dict[str, Any]:
        cfg = self.cfg
        if not cfg.enabled:
            return {"ok": False, "error": "图片再读功能已在控制台关闭"}
        if self.cache is None:
            return {"ok": False, "error": "图片缓存未启用，无法再读"}
        got = self.cache.get(image_id)
        if got is None:
            return {
                "ok": False,
                "error": "这张图已不在本地缓存里（缓存有上限，会滚动清理旧图），只能按已有描述理解",
            }
        rec, raw = got
        if not self._visible_to(ctx, rec):
            return {"ok": False, "error": "隐私限制：只能再读当前会话窗口里收到的图片"}

        # 本轮高清原图已直接附在 Planner 消息末尾时，拦截无 region/OCR 的重复调用（省掉 13~27s 卡顿与二手误认）
        already_attached = set(getattr(ctx, "attached_image_ids", None) or [])
        if rec.image_id in already_attached and not str(region or "").strip() and not text_only:
            matched = ""
            if self.entities is not None:
                try:
                    hit = self.entities.lookup_by_hash(raw)
                    if hit and hit.get("name"):
                        matched = str(hit["name"])
                except Exception:
                    matched = ""
            return {
                "ok": True,
                "image_id": rec.image_id,
                "mode": "already_attached",
                "matched_entity": matched or None,
                "text": (
                    "这张高清原图已经直接附在本轮消息末尾的 [附图] 里，请直接以你亲眼看到的原图为准，无需重复调用 vision_read；"
                    "仅在局部小字确实看不清时传 region 裁切放大，或传 text_only=True 走本机 OCR。"
                ),
                "elapsed_ms": 0,
            }

        max_edge = cfg.max_edge_px if str(detail).lower() == "max" else cfg.high_edge_px
        t0 = time.time()
        invalid_region_note = ""
        if str(region or "").strip() and _parse_region(region) is None:
            invalid_region_note = "（提示：region 仅支持归一化坐标如 '0.2,0.5,0.8,1.0'，中文描述不会触发裁切，已返回整图供直接观察）"
        try:
            prepared, mime, is_anim, total_frames = _prepare_image_with_meta(
                raw, max_edge=max(320, int(max_edge)), region=region
            )
        except Exception as exc:
            return {"ok": False, "error": f"图片解码失败: {str(exc)[:120]}"}

        def _planner_mm_ok() -> bool:
            if not bool(getattr(cfg, "multimodal_tool_output", True)):
                return False
            if self.router is not None and hasattr(self.router, "supports_multimodal_tool_output"):
                if self.router.supports_multimodal_tool_output("planner") is False:
                    return False
            return True

        def _pack_attach_images() -> list[str]:
            if not (_planner_mm_ok() and not text_only):
                return []
            import base64 as _b64

            # Always cap pixel edge to <= 1280px for tool-output re-attachment:
            # a 3000px PNG may stay <400KB in bytes yet consume 25,000+ vision tokens in the planner!
            try:
                compact_bytes, compact_mime = _prepare_image(raw, max_edge=1280, region=region)
                if compact_bytes and len(compact_bytes) > 260_000:
                    compact_bytes, compact_mime = _prepare_image(raw, max_edge=960, region=region)
                if compact_bytes and len(compact_bytes) <= 400_000:
                    return [f"data:{compact_mime};base64,{_b64.b64encode(compact_bytes).decode('ascii')}"]
            except Exception:
                return []
            return []

        # 极速直看通道：主脑自身支持多模态 tool 返回，当本地已有可用缓存速记（或本次只是有效坐标裁切）且非 text_only/max 时，
        # 直接把原图/裁切图通过 _attach_images 递给主脑亲眼看，省掉 7~38s 二手视觉模型转述与转述脑补。
        cached_summary = ""
        if self.cache is not None:
            try:
                cached_summary = str(self.cache.summary_for(image_id) or "").strip()
            except Exception:
                cached_summary = ""
        if (
            not text_only
            and str(detail).lower() != "max"
            and _planner_mm_ok()
            and (cached_summary or (_parse_region(region) is not None))
        ):
            attach_fast = _pack_attach_images()
            if attach_fast:
                matched_fast = ""
                if self.entities is not None:
                    try:
                        hit = self.entities.lookup_by_hash(raw)
                        if hit and hit.get("name"):
                            matched_fast = str(hit["name"])
                    except Exception:
                        matched_fast = ""
                anim_note = (
                    format_anim_attachment_note(
                        getattr(rec, "media_kind", "gif"),
                        int(total_frames or 1),
                        float(getattr(rec, "duration_sec", 0.0) or 0.0),
                    )
                    if is_anim
                    else ""
                )
                base_txt = (
                    f"已直接附上原图/裁切图供你亲眼核实{anim_note}{invalid_region_note}；"
                    + (f"历史速记仅供参考（冲突时以你亲眼看到的原图为准）：{cached_summary}" if cached_summary else "请直接以所附裁切原图为准。")
                )
                return {
                    "ok": True,
                    "image_id": rec.image_id,
                    "mode": "direct_attach",
                    "detail": detail,
                    "is_animated": is_anim,
                    "n_frames": total_frames,
                    "matched_entity": matched_fast or None,
                    "text": base_txt,
                    "_attach_images": attach_fast,
                    "elapsed_ms": int((time.time() - t0) * 1000),
                }

        # 纯文字诉求：先走本机 Windows OCR（零 token、逐字准确），失败再交给视觉模型
        if text_only and cfg.windows_ocr_fallback:
            text = self._ocr(prepared)
            if text:
                limit = max(200, int(cfg.detail_max_chars))
                if self.cache is not None:
                    try:
                        self.cache.update_summary(image_id, _compact_cache_summary(text))
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "image_id": rec.image_id,
                    "mode": "ocr",
                    "detail": detail,
                    "is_animated": is_anim,
                    "n_frames": total_frames,
                    "text": text[:limit],
                    "elapsed_ms": int((time.time() - t0) * 1000),
                }

        role = "vision" if self.router.is_ready("vision") else ("planner" if self.router.is_ready("planner") else "")
        if not role:
            return {"ok": False, "error": "未配置可用的视觉模型"}

        import base64

        b64 = base64.b64encode(prepared).decode("ascii")
        matched_entity_name = ""
        cheatsheet_block = ""
        if self.entities is not None:
            try:
                hit = self.entities.lookup_by_hash(raw)
                if hit and hit.get("name"):
                    matched_entity_name = str(hit["name"])
            except Exception:
                matched_entity_name = ""
            try:
                cs = str(self.entities.render_cheatsheet(limit=16) or "").strip()
                if cs:
                    cheatsheet_block = f"【已知角色与变种速查（优先比对是否为以下角色或其P图魔改变种）】\n{cs}\n\n"
            except Exception:
                cheatsheet_block = ""
        from app.brain.prompt_overrides import safe_render
        from app.llm.router import llm_stage

        if text_only:
            prompt = (
                self.config.get_prompt("vision_ocr", _OCR_PROMPT)
                if hasattr(self.config, "get_prompt")
                else _OCR_PROMPT
            )
        else:
            anim_hint = f"（这是一张共 {total_frames} 帧的 GIF 动图，已按时间顺序均匀抽样为 #1..#6 关键帧拼图）" if is_anim else ""
            region_hint = f"（只看用户圈定的区域：{region}）" if region else ""
            hash_hint = f"（本地图鉴指纹高度匹配：{matched_entity_name}，请先核实确认）" if matched_entity_name else ""
            scene_tpl = (
                self.config.get_prompt("vision_detail_scene", _SCENE_PROMPT)
                if hasattr(self.config, "get_prompt")
                else _SCENE_PROMPT
            )
            prompt = cheatsheet_block + safe_render(
                scene_tpl,
                region_hint=f"{anim_hint}{region_hint}{hash_hint}",
                focus=(focus or ("动图从 #1 到 #6 的连续动作、神态变化与文字" if is_anim else "图中所有关键信息，尤其是角色身份、文字与数字")),
                max_chars=max(200, int(cfg.detail_max_chars)),
            )
        raw_text = ""
        raw_ve = str(getattr(cfg, "reasoning_effort", "high") or "").strip().lower()
        v_effort: str | None = raw_ve if raw_ve in ("none", "low", "high", "max") else None
        for attempt in range(2):
            try:
                cur_effort = "none" if attempt > 0 else v_effort
                cur_max = 800 if attempt > 0 else min(2048, max(1200, int(cfg.detail_max_tokens or 1600)))
                with llm_stage("vision_read"):
                    resp = await self.router.complete(
                        role,  # type: ignore[arg-type]
                        [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt},
                                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                                ],
                            }
                        ],
                        temperature=0.1,
                        max_tokens=cur_max,
                        reasoning_effort=cur_effort,
                    )
                raw_text = str(resp.content or "").strip()
                if raw_text:
                    break
            except Exception as exc:
                if attempt == 0:
                    continue
                return {"ok": False, "error": f"视觉模型调用失败: {str(exc)[:160]}"}
        if text_only:
            text = raw_text[: max(200, int(cfg.detail_max_chars))]
        else:
            text = clean_vision_description(raw_text, limit=max(200, int(cfg.detail_max_chars)))
            if is_anim:
                text = strip_storyboard_jargon(text)
        if not text:
            return {"ok": False, "error": "视觉模型没给出可用内容（可能只输出了思考过程），可以换个 focus 再试"}
        if is_anim and not text.startswith("【GIF动图"):
            text = f"【GIF动图·{total_frames}帧】{text}"
        if invalid_region_note:
            text = f"{text} {invalid_region_note}"
        # 清洗并压缩后再回写缓存：保留开头场景与末尾 OCR 文字，避免长前缀把关键文字全截丢
        if self.cache is not None:
            try:
                self.cache.update_summary(image_id, _compact_cache_summary(text))
            except Exception:
                pass
        out: dict[str, Any] = {
            "ok": True,
            "image_id": rec.image_id,
            "mode": "vlm",
            "detail": detail,
            "is_animated": is_anim,
            "n_frames": total_frames,
            "matched_entity": matched_entity_name or None,
            "text": text,
            "elapsed_ms": int((time.time() - t0) * 1000),
        }
        attach_imgs = _pack_attach_images()
        if attach_imgs:
            out["_attach_images"] = attach_imgs
        return out


def register_vision_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    cache: ImageCache | None,
    router: Any,
    entities: Any = None,
) -> VisionReader:
    reader = VisionReader(config, cache, router, entities=entities)

    if entities is not None:

        async def handle_entity_learn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
            name = str(args.get("name") or "").strip()
            image_id = str(args.get("image_id") or "").strip()
            image_bytes = None
            if image_id and cache is not None:
                got = cache.get(image_id)
                if got is not None and reader._visible_to(ctx, got[0]):
                    image_bytes = got[1]
                elif got is not None:
                    return {"ok": False, "error": "隐私保护：该图片不在当前窗口可见范围内，禁止写入全局图鉴。"}
            return entities.learn(
                name,
                appearance=str(args.get("appearance") or ""),
                meme=str(args.get("meme") or ""),
                search_query=str(args.get("search_query") or ""),
                image_bytes=image_bytes,
            )

        registry.register(
            ToolSpec(
                name="visual_entity_learn",
                description="将认出的角色记入视觉图鉴（外貌/梗点/搜索词，可选 image_id）。",
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "appearance": {"type": "string"},
                        "meme": {"type": "string"},
                        "search_query": {"type": "string"},
                        "image_id": {"type": "string"},
                    },
                    "required": ["name"],
                },
                handler=handle_entity_learn,
                category="vision",
                is_enabled=lambda: bool(config.app.plugins.vision.enabled),
                deferred=True,
            )
        )

    def _enabled() -> bool:
        return bool(config.app.plugins.vision.enabled)

    async def handle_vision_read(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        image_id = str(args.get("image_id") or args.get("image") or "").strip()
        if not image_id:
            return {
                "ok": False,
                "error": "需要 image_id：把消息里 `[图片#img_xxxxxxxx …]` 的 img_ 开头那串填进来",
            }
        return await reader.read(
            image_id,
            ctx=ctx,
            focus=str(args.get("focus") or "").strip()[:200],
            region=str(args.get("region") or "").strip()[:40],
            detail=str(args.get("detail") or "high"),
            text_only=bool(args.get("text_only")),
        )

    registry.register(
        ToolSpec(
            name="vision_read",
            description="重看历史原图细节/局部放大或 OCR（末尾已附原图时无需调）。",
            parameters={
                "type": "object",
                "properties": {
                    "image_id": {"type": "string"},
                    "focus": {"type": "string"},
                    "region": {"type": "string"},
                    "detail": {"type": "string", "enum": ["high", "max"]},
                    "text_only": {"type": "boolean"},
                },
                "required": ["image_id"],
            },
            handler=handle_vision_read,
            category="vision",
            is_enabled=_enabled,
            autonomy_deferred=True,
            read_only=True,
        )
    )
    return reader
