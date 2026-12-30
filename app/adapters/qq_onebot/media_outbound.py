"""QQ OneBot outbound media validation, staging and dispatch helpers."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import re
import time
from typing import Any
import uuid

from app.schemas import DeliveryReceipt


_MEDIA_MAX_BYTES = {"image": 10 * 1024 * 1024, "voice": 5 * 1024 * 1024,
                    "video": 20 * 1024 * 1024, "file": 25 * 1024 * 1024}
_MEDIA_EXTENSIONS = {
    "image": frozenset({"png", "jpg", "jpeg", "gif", "webp"}),
    "voice": frozenset({"mp3", "ogg", "amr", "silk", "wav", "flac", "aac"}),
    "video": frozenset({"mp4", "mov", "m4v"}),
    "file": frozenset({
        "pdf", "txt", "md", "csv", "json", "zip", "7z", "rar", "doc", "docx",
        "xls", "xlsx", "ppt", "pptx", "mp3", "m4a", "aac", "ogg", "wav", "flac",
        "mp4", "mov", "png", "jpg", "jpeg", "gif", "webp",
    }),
}
_MEDIA_ENGINE_KINDS = {
    "napuketto": frozenset({"image", "voice", "video", "file"}),
    "anchor": frozenset({"image", "voice"}),
    "external": frozenset({"image"}),
}
_EXECUTABLE_FILE_MAGIC = (b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
                          b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


def _media_name_and_ext(filename: str) -> tuple[str, str]:
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base, (Path(base).suffix.lower().lstrip(".") if base else "")


def _safe_media_display_name(filename: str, ext: str) -> str:
    base, _ = _media_name_and_ext(filename)
    base = re.sub(r"[\x00-\x1f\x7f\[\]\\/]", "_", base)
    base = re.sub(r"\s+", " ", base).strip()[:80]
    return base or f"attachment.{ext or 'bin'}"


def _inspect_image_ext(raw: bytes) -> tuple[str, str]:
    if not raw:
        return "", "图片内容为空"
    try:
        import io as _io
        from PIL import Image as _Image

        with _Image.open(_io.BytesIO(raw)) as im:
            fmt = str(im.format or "").upper()
            width, height = int(im.size[0] or 0), int(im.size[1] or 0)
            if width <= 0 or height <= 0 or width * height > 40_000_000:
                return "", "图片尺寸无效或超过像素上限"
            im.verify()
    except Exception:
        return "", "图片无法通过解码校验"
    ext = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}.get(fmt, "")
    if not ext:
        return "", "只允许 PNG/JPEG/WebP/GIF 图片"
    return ext, ""


def _sniff_media_ext(raw: bytes, kind: str) -> tuple[str, str]:
    """Validate media bytes by container/magic and return the canonical extension."""
    if kind == "image":
        return _inspect_image_ext(raw)
    if kind == "voice":
        if raw.startswith(b"ID3") or (len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0):
            return "mp3", ""
        if raw.startswith(b"OggS"):
            return "ogg", ""
        if raw.startswith(b"#!AMR"):
            return "amr", ""
        if raw.startswith(b"\x02#!SILK_V3") or raw.startswith(b"#!SILK_V3"):
            return "silk", ""
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
            return "wav", ""
        if raw.startswith(b"fLaC"):
            return "flac", ""
        if len(raw) >= 2 and raw[0] == 0xFF and (raw[1] & 0xF6) == 0xF0:
            return "aac", ""
        return "", "音频魔数不受支持（允许 MP3/Ogg/AMR/SILK/WAV/FLAC/AAC）"
    if kind == "video":
        if len(raw) >= 12 and raw[4:8] == b"ftyp":
            brand = raw[8:12].strip().lower()
            return ("mov" if brand == b"qt" else "mp4"), ""
        return "", "视频缺少 ISO BMFF ftyp 文件头"
    if kind == "file":
        if any(raw.startswith(sig) for sig in _EXECUTABLE_FILE_MAGIC):
            return "", "拒绝发送可执行文件"
        return "", ""
    return "", f"不支持的媒体类型: {kind}"


def _validate_media_payload(raw: bytes, kind: str, filename: str) -> tuple[str, str, str]:
    """Return ``(extension, display_name, error)`` for one outbound media payload."""
    limit = _MEDIA_MAX_BYTES.get(kind)
    if limit is None:
        return "", "", f"不支持的媒体类型: {kind}"
    if not raw:
        return "", "", "媒体内容为空"
    if len(raw) > limit:
        return "", "", f"媒体超过上限（{kind} ≤ {limit // (1024 * 1024)} MiB）"
    _, supplied_ext = _media_name_and_ext(filename)
    ext, err = _sniff_media_ext(raw, kind)
    if err:
        return "", "", err
    allowed = _MEDIA_EXTENSIONS[kind]
    if kind == "file":
        if not supplied_ext:
            return "", "", "文件必须带受支持的扩展名"
        ext = supplied_ext
    if ext not in allowed or (supplied_ext and supplied_ext not in allowed):
        return "", "", f"扩展名不允许（{kind}: {supplied_ext or ext}）"
    if supplied_ext and supplied_ext != ext and not (supplied_ext == "jpeg" and ext == "jpg"):
        return "", "", "文件扩展名与实际媒体类型不一致"
    return ext, _safe_media_display_name(filename, ext), ""


def sniff_image_ext(image_bytes: bytes, mime: str) -> str:
    if image_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "webp"
    low = str(mime or "").lower()
    if "gif" in low:
        return "gif"
    if "jpeg" in low or "jpg" in low:
        return "jpg"
    if "webp" in low:
        return "webp"
    return "png"


def stage_local_meme_file(adapter: Any, image_bytes: bytes, ext: str) -> str | None:
    ws_url = str(adapter.config.app.onebot.ws_url or "").lower()
    if not any(host in ws_url for host in ("127.0.0.1", "localhost", "::1")):
        return None
    try:
        out_dir = (adapter.config.data_dir / "memes" / "_outbound").resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for old in out_dir.iterdir():
            if old.is_file() and (now - old.stat().st_mtime) > 120.0:
                old.unlink(missing_ok=True)
        target = out_dir / f"meme_{int(now * 1000)}_{len(image_bytes)}.{ext}"
        target.write_bytes(image_bytes)
        # Anchor onebot.cjs checks `src.startsWith('file://') ? src.slice(7) : src`,
        # so `file://D:/...` keeps both the valid Windows path and `.gif` extension.
        return f"file://{target.as_posix()}"
    except Exception:
        return None


async def send_meme(
    adapter: Any,
    stream_id: str,
    image_bytes: bytes,
    *,
    mime: str = "image/png",
    reply_to_msg_id: str = "",
    summary: str = "",
) -> DeliveryReceipt:
    if not adapter.online:
        return DeliveryReceipt(ok=False, error="QQ OneBot 未在线")
    ext = sniff_image_ext(image_bytes, mime)
    # Anchor's onebot.cjs writes base64:// with .png extension, so Anchor needs a staged .gif path;
    # Napuketto and standard external OneBot v11 implementations decode GIF magic bytes directly from base64://.
    use_staged_gif = ext == "gif" and str(getattr(adapter.config.app.onebot, "engine_mode", "anchor") or "anchor") == "anchor"
    staged_file = stage_local_meme_file(adapter, image_bytes, ext) if use_staged_gif else None
    if staged_file:
        file_arg = staged_file
    else:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        file_arg = f"base64://{b64}"
    segments: list[dict[str, Any]] = []
    wire_rid = adapter.extract_onebot_wire_id(reply_to_msg_id)
    if wire_rid:
        segments.append({"type": "reply", "data": {"id": wire_rid}})
    seg_data: dict[str, Any] = {"file": file_arg, "sub_type": 1}
    if summary:
        seg_data["summary"] = summary[:20]
    segments.append({"type": "image", "data": seg_data})

    async def _dispatch_meme(segs: list[dict[str, Any]]) -> Any:
        if stream_id.startswith("qq:group:"):
            gid = stream_id.split("qq:group:", 1)[1]
            return await adapter.request("send_group_msg", {"group_id": int(gid) if gid.isdigit() else gid, "message": segs})
        uid = stream_id.split("qq:private:", 1)[1] if stream_id.startswith("qq:private:") else stream_id
        return await adapter.request("send_private_msg", {"user_id": int(uid) if uid.isdigit() else uid, "message": segs})

    async with adapter._send_lock:
        await adapter._pace_outbound()
        try:
            try:
                res = await _dispatch_meme(segments)
            except Exception as first_exc:
                err_s = str(first_exc)
                can_retry = (
                    bool(segments and segments[0].get("type") == "reply")
                    and not adapter.risk_breaker.is_tripped()
                    and not isinstance(first_exc, asyncio.TimeoutError)
                    and not any(tok in err_s for tok in ("未连接", "断开", "队列已满", "尚未连接"))
                )
                if can_retry:
                    res = await _dispatch_meme(segments[1:])
                else:
                    raise
            mid = str((res or {}).get("message_id") or "")
            if not mid or mid == "0":
                # 与 send_message 对齐：协议端没回有效 message_id = 状态不确定，不能当成功，
                # 否则会为一条没发出去的表情包写 SELF 消息并清未读。
                return DeliveryReceipt(ok=False, error="协议端未返回有效消息 ID（状态不确定）")
            return DeliveryReceipt(ok=True, message_id=adapter.format_onebot_msg_id(mid))
        except Exception as exc:
            return DeliveryReceipt(ok=False, error=adapter._format_exc_error(exc))


def stage_local_media_file(adapter: Any, media_bytes: bytes, ext: str) -> str | None:
    """Write a Napuketto file-upload payload below the allow-listed media root."""
    raw_dir = adapter.config.data_dir / "_media_outbound"
    try:
        if raw_dir.is_symlink():
            return None
        out_dir = raw_dir.resolve()
        if out_dir.parent != adapter.config.data_dir.resolve():
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        files = [
            p for p in out_dir.iterdir()
            if p.is_file() and not p.is_symlink()
        ]
        for old in files:
            if now - old.stat().st_mtime > 120.0:
                old.unlink(missing_ok=True)
        files = [
            p for p in out_dir.iterdir()
            if p.is_file() and not p.is_symlink()
        ]
        files.sort(key=lambda p: (p.stat().st_mtime, p.name))
        while len(files) >= 100:
            files.pop(0).unlink(missing_ok=True)
        target = out_dir / f"media_{int(now * 1000)}_{uuid.uuid4().hex[:10]}.{ext}"
        with target.open("xb") as fh:
            fh.write(media_bytes)
        return str(target)
    except Exception:
        return None


async def send_media(
    adapter: Any,
    stream_id: str,
    media_bytes: bytes,
    *,
    kind: str = "image",
    filename: str = "",
    mime: str = "",
    reply_to_msg_id: str = "",
    summary: str = "",
) -> DeliveryReceipt:
    """Send rich media through the engine-specific OneBot capability matrix."""
    if not adapter.online:
        return DeliveryReceipt(ok=False, error="QQ OneBot 未在线")
    kind = str(kind or "").strip().lower()
    engine = str(getattr(adapter.config.app.onebot, "engine_mode", "anchor") or "anchor").lower()
    if kind not in _MEDIA_MAX_BYTES:
        return DeliveryReceipt(ok=False, error=f"不支持的媒体类型: {kind or '(empty)'}")
    if kind not in _MEDIA_ENGINE_KINDS.get(engine, frozenset()):
        return DeliveryReceipt(ok=False, error=f"当前 QQ 引擎 {engine} 不支持 {kind} 外发")
    ext, display_name, err = _validate_media_payload(media_bytes, kind, filename)
    if err:
        return DeliveryReceipt(ok=False, error=err)

    if kind == "file":
        staged = stage_local_media_file(adapter, media_bytes, ext)
        if not staged:
            return DeliveryReceipt(ok=False, error="无法暂存文件媒体（目录不可用或被拒绝）")
        async with adapter._send_lock:
            await adapter._pace_outbound()
            try:
                if stream_id.startswith("qq:group:"):
                    gid = stream_id.split("qq:group:", 1)[1]
                    res = await adapter.request("upload_group_file", {
                        "group_id": int(gid) if gid.isdigit() else gid,
                        "file": staged,
                        "name": display_name,
                    })
                else:
                    uid = stream_id.split("qq:private:", 1)[1] if stream_id.startswith("qq:private:") else stream_id
                    res = await adapter.request("upload_private_file", {
                        "user_id": int(uid) if uid.isdigit() else uid,
                        "file": staged,
                        "name": display_name,
                    })
                fid = str((res or {}).get("file_id") or "").strip() if isinstance(res, dict) else ""
                if not fid or fid == "0":
                    return DeliveryReceipt(ok=False, error="协议端未返回有效文件 ID（状态不确定）")
                return DeliveryReceipt(ok=True, message_id=f"file_{fid}")
            except Exception as exc:
                return DeliveryReceipt(ok=False, error=adapter._format_exc_error(exc))

    b64 = base64.b64encode(media_bytes).decode("ascii")
    seg_type = {"image": "image", "voice": "record", "video": "video"}[kind]
    segments: list[dict[str, Any]] = []
    wire_rid = adapter.extract_onebot_wire_id(reply_to_msg_id)
    if wire_rid:
        segments.append({"type": "reply", "data": {"id": wire_rid}})
    data: dict[str, Any] = {"file": f"base64://{b64}"}
    if kind == "image" and summary:
        data["summary"] = str(summary)[:20]
    segments.append({"type": seg_type, "data": data})

    async def _dispatch(segs: list[dict[str, Any]]) -> Any:
        if stream_id.startswith("qq:group:"):
            gid = stream_id.split("qq:group:", 1)[1]
            return await adapter.request("send_group_msg", {
                "group_id": int(gid) if gid.isdigit() else gid,
                "message": segs,
            })
        uid = stream_id.split("qq:private:", 1)[1] if stream_id.startswith("qq:private:") else stream_id
        return await adapter.request("send_private_msg", {
            "user_id": int(uid) if uid.isdigit() else uid,
            "message": segs,
        })

    def _can_retry_without_reply(exc: Exception) -> bool:
        if not (segments and segments[0].get("type") == "reply"):
            return False
        if adapter.risk_breaker.is_tripped() or isinstance(exc, asyncio.TimeoutError):
            return False
        err_s = str(exc)
        return not any(tok in err_s for tok in ("未连接", "断开", "队列已满", "尚未连接"))

    async with adapter._send_lock:
        await adapter._pace_outbound()
        try:
            try:
                res = await _dispatch(segments)
            except Exception as first_exc:
                if _can_retry_without_reply(first_exc):
                    res = await _dispatch(segments[1:])
                else:
                    raise
            mid = str((res or {}).get("message_id") or "")
            if not mid or mid == "0":
                return DeliveryReceipt(ok=False, error="协议端未返回有效消息 ID（状态不确定）")
            return DeliveryReceipt(ok=True, message_id=adapter.format_onebot_msg_id(mid))
        except Exception as exc:
            return DeliveryReceipt(ok=False, error=adapter._format_exc_error(exc))
