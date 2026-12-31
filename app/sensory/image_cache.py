"""Short-lived on-disk cache for inbound chat images.

The first-pass describer only needs the bytes once, but the Planner may later want to
re-read one specific picture at a higher resolution / with a targeted question. Keep the
recent ones around (bounded by count and total size) so `vision_read` can work after the
turn that received them has already finished.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, field, field
import base64
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

_RAW_SUMMARY_PLACEHOLDERS = frozenset({
    "",
    "图片",
    "动画表情",
    "表情",
    "视频",
    "[图片]",
    "[动画表情]",
    "[表情]",
    "[视频]",
})
_QQ_SHORT_BRACKET_TAG_RE = re.compile(r"^\[[^\[\]]{1,16}\]$")
_SUMMARY_MAX_CHARS = 640
# 普通图片的速记只有 130 字；整屏长截图要能装下「谁: 说了什么」的转录，上限得放宽（否则正文被腰斩）。


def is_placeholder_summary(text: Any) -> bool:
    """区分 QQ 协议层自带的短占位标签（[图片]/[动画表情]/[忘了]）与真正的视觉描述存根。"""
    s = str(text or "").strip()
    if not s or s in _RAW_SUMMARY_PLACEHOLDERS:
        return True
    return bool(_QQ_SHORT_BRACKET_TAG_RE.fullmatch(s))


@dataclass
class CachedImage:
    image_id: str
    filename: str
    mime: str
    size: int
    stream_id: str = ""
    platform: str = ""
    chat_type: str = ""
    msg_id: str = ""
    summary: str = ""
    width: int = 0
    height: int = 0
    created_at: int = 0
    media_kind: str = "image"  # image | gif | webp_anim | video
    is_animated: bool = False
    n_frames: int = 1
    duration_sec: float = 0.0
    stream_ids: list[str] = field(default_factory=list)
    # 同字节图片被多条消息/多个窗口引用时，不能只记最后一个 msg_id：否则撤回旧消息
    # 找不到图、撤回新消息又会误删仍在别处使用的图。这里保留每条消息到窗口的引用。
    message_refs: dict[str, str] = field(default_factory=dict)

    def visible_in_stream(self, target_stream_id: str) -> bool:
        """同图（同 sha256）在多窗口先后出现时，每个曾出现过的窗口都可见，未出现过的群仍严格隔离。"""
        target = str(target_stream_id or "").strip()
        known = [s for s in (self.stream_ids or []) if s]
        if self.stream_id and self.stream_id not in known:
            known.append(self.stream_id)
        if not known:
            return True
        return bool(target) and target in known

    def to_public_dict(self) -> dict[str, Any]:
        return asdict(self)


class ImageCache:
    """Bounded local store of recent inbound images (data/images)."""

    def __init__(self, root_dir: Path, *, max_files: int = 200, max_mb: int = 300, max_age_days: int = 7) -> None:
        self.root = Path(root_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.json"
        self.max_files = max(2, int(max_files))
        self.max_bytes = max(50, int(max_mb)) * 1024 * 1024
        self.max_age_ms = max(1, int(max_age_days)) * 86_400_000
        self._items: dict[str, CachedImage] = {}
        # A022：(image_id, max_edge, prefer_jpeg) -> (b64, mime, is_anim)。
        # 同一张图在同一回合会被 Planner(1280) 和 Talker(1024) 各编码一次，35~300ms 纯白做。
        self._prepared: OrderedDict[tuple[str, int, bool], tuple[str, str, bool]] = OrderedDict()
        self._summary_requester: Any = None
        self._metrics: dict[str, int] = {
            "summary_lookups": 0,
            "summary_hits": 0,
            "summary_requests": 0,
            "prepared_hits": 0,
            "prepared_misses": 0,
        }
        self._load()
        before = len(self._items)
        self._prune()
        if len(self._items) != before:
            self._save_index()

    def _load(self) -> None:
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            self._items = {}
            return
        items: dict[str, CachedImage] = {}
        for row in (raw.get("items") if isinstance(raw, dict) else []) or []:
            if not isinstance(row, dict) or not row.get("image_id") or not row.get("filename"):
                continue
            if not (self.root / str(row["filename"])).is_file():
                continue
            try:
                raw_sid = str(row.get("stream_id") or "")
                raw_msg = str(row.get("msg_id") or "")
                raw_refs = row.get("message_refs")
                message_refs: dict[str, str] = {}
                if isinstance(raw_refs, dict):
                    for mid, sid in raw_refs.items():
                        key = str(mid or "").strip()
                        if key:
                            message_refs[key] = str(sid or "").strip()
                if not message_refs and raw_msg:
                    message_refs[raw_msg] = raw_sid
                raw_sids = [str(x).strip() for x in (row.get("stream_ids") or []) if str(x).strip()]
                if raw_sid and raw_sid not in raw_sids:
                    raw_sids.append(raw_sid)
                if message_refs:
                    # 旧索引没有引用映射；迁移时以可证明的 msg_id→stream_id 为准，
                    # 不把上一版追加过的全部 stream_ids 当成永久授权。
                    raw_sids = list(dict.fromkeys(s for s in message_refs.values() if s))
                items[str(row["image_id"])] = CachedImage(
                    image_id=str(row["image_id"]),
                    filename=str(row["filename"]),
                    mime=str(row.get("mime") or "image/jpeg"),
                    size=int(row.get("size") or 0),
                    stream_id=raw_sid,
                    platform=str(row.get("platform") or ""),
                    chat_type=str(row.get("chat_type") or ""),
                    msg_id=raw_msg,
                    summary="" if is_placeholder_summary(row.get("summary")) else str(row.get("summary") or "").strip()[:_SUMMARY_MAX_CHARS],
                    width=int(row.get("width") or 0),
                    height=int(row.get("height") or 0),
                    created_at=int(row.get("created_at") or 0),
                    media_kind=str(row.get("media_kind") or ("video" if str(row.get("mime") or "").startswith("video/") else ("gif" if str(row.get("mime") or "").lower() == "image/gif" else "image"))),
                    is_animated=bool(row.get("is_animated", False)),
                    n_frames=max(1, int(row.get("n_frames") or 1)),
                    duration_sec=float(row.get("duration_sec") or 0.0),
                    stream_ids=raw_sids,
                    message_refs=message_refs,
                )
            except Exception:
                continue
        self._items = items

    def _save_index(self) -> None:
        payload = {"items": [asdict(r) for r in self._items.values()]}
        tmp = self.root / ".index.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    _PREPARE_LRU_MAX = 16

    def summary_for(self, image_id: str) -> str:
        """已有视觉存根（空串 = 还没有）。同 sha256 的图复用，不必再问一次 VLM。"""
        self._metrics["summary_lookups"] += 1
        rec = self._items.get(str(image_id))
        raw = str(getattr(rec, "summary", "") or "").strip()
        out = "" if is_placeholder_summary(raw) else raw
        if out:
            self._metrics["summary_hits"] += 1
        return out

    def set_summary_requester(self, requester: Any) -> None:
        """Register a background summary scheduler (the concrete scheduler lives in the QQ adapter)."""
        self._summary_requester = requester if callable(requester) else None

    def request_summary(self, image_id: str, stream_id: str = "") -> bool:
        """Ask the background summarizer to describe an older/otherwise uncached image."""
        requester = self._summary_requester
        if not callable(requester):
            return False
        self._metrics["summary_requests"] += 1
        try:
            return bool(requester(str(image_id or "").strip(), str(stream_id or "")))
        except Exception:
            return False

    def prepare_for_model(
        self,
        image_id: str,
        *,
        max_edge: int = 1280,
        prefer_jpeg: bool = True,
    ) -> tuple[CachedImage, str, str, bool] | None:
        """取图并编码成模型可直接用的 base64，同一 (image_id, max_edge) 只做一次 PIL。

        A022：一次回合里 Planner 和 Talker 拿的是同一张图，重复重采样纯属浪费。
        """
        key = (str(image_id), int(max_edge), bool(prefer_jpeg))
        hit = self._prepared.get(key)
        if hit is not None:
            rec = self._items.get(str(image_id))
            if rec is not None:
                self._metrics["prepared_hits"] += 1
                self._prepared.move_to_end(key)
                return rec, hit[0], hit[1], hit[2]
            self._prepared.pop(key, None)
        self._metrics["prepared_misses"] += 1
        got = self.get(image_id)
        if got is None:
            return None
        rec, raw_bytes = got
        from app.plugins.vision_tools import _prepare_image_with_meta, probe_media_meta

        try:
            prepared, out_mime, is_anim, total_frames = _prepare_image_with_meta(
                raw_bytes, max_edge=int(max_edge), prefer_jpeg=bool(prefer_jpeg)
            )
        except Exception:
            return None
        if is_anim and (not rec.is_animated or rec.n_frames <= 1 or rec.duration_sec <= 0.0):
            try:
                mk, nf, dur = probe_media_meta(raw_bytes, rec.mime)
                rec.media_kind = mk
                rec.is_animated = True
                rec.n_frames = max(int(total_frames or 1), int(nf or 1))
                rec.duration_sec = float(dur or 0.0)
                self._save_index()
            except Exception:
                rec.is_animated = True
                rec.n_frames = max(rec.n_frames, int(total_frames or 1))
        payload = (base64.b64encode(prepared).decode("ascii"), str(out_mime), bool(is_anim))
        self._prepared[key] = payload
        self._prepared.move_to_end(key)
        while len(self._prepared) > self._PREPARE_LRU_MAX:
            self._prepared.popitem(last=False)
        return rec, payload[0], payload[1], payload[2]

    def save(
        self,
        raw_bytes: bytes,
        mime: str = "image/jpeg",
        *,
        stream_id: str = "",
        platform: str = "",
        chat_type: str = "",
        msg_id: str = "",
        summary: str = "",
        width: int = 0,
        height: int = 0,
        media_kind: str = "",
        n_frames: int = 0,
        duration_sec: float = 0.0,
    ) -> CachedImage | None:
        if not raw_bytes:
            return None
        digest = hashlib.sha256(raw_bytes).hexdigest()
        image_id = f"img_{digest[:12]}"
        existing = self._items.get(image_id)
        if existing is not None and (self.root / existing.filename).is_file():
            changed = False
            if msg_id:
                target = str(msg_id).strip()
                aliases = {target, target[3:] if target.startswith("ob_") else f"ob_{target}"}
                ref_key = next((k for k in existing.message_refs if k in aliases), None)
                ref_sid = str(stream_id or existing.stream_id or "")
                if ref_key is None:
                    existing.message_refs[target] = ref_sid
                    changed = True
                elif ref_sid and existing.message_refs.get(ref_key) != ref_sid:
                    existing.message_refs[ref_key] = ref_sid
                    changed = True
            if existing.message_refs:
                merged_sids = list(dict.fromkeys(s for s in existing.message_refs.values() if s))
                if merged_sids != existing.stream_ids:
                    existing.stream_ids = merged_sids
                    changed = True
                if stream_id and stream_id not in existing.stream_ids:
                    existing.stream_ids.append(stream_id)
                    changed = True
            else:
                if existing.stream_id and existing.stream_id not in existing.stream_ids:
                    existing.stream_ids.append(existing.stream_id)
                    changed = True
                if stream_id and stream_id not in existing.stream_ids:
                    existing.stream_ids.append(stream_id)
                    changed = True
            existing.stream_id = stream_id or existing.stream_id
            existing.msg_id = msg_id or existing.msg_id
            if media_kind and existing.media_kind == "image":
                existing.media_kind = media_kind
                changed = True
            if n_frames > 1 and existing.n_frames <= 1:
                existing.n_frames = n_frames
                existing.is_animated = True
                changed = True
            if duration_sec > 0 and existing.duration_sec <= 0:
                existing.duration_sec = float(duration_sec)
                changed = True
            if changed:
                self._save_index()
            return existing

        mk = str(media_kind or "").strip()
        nf = int(n_frames or 0)
        dur = float(duration_sec or 0.0)
        if not mk:
            low_m = str(mime or "").lower()
            if (
                low_m in ("image/gif", "image/webp")
                or low_m.startswith("video/")
                or raw_bytes.startswith((b"GIF87a", b"GIF89a"))
                or (len(raw_bytes) >= 12 and raw_bytes[4:8] == b"ftyp")
            ):
                try:
                    from app.plugins.vision_tools import probe_media_meta

                    mk, nf, dur = probe_media_meta(raw_bytes, mime)
                except Exception:
                    mk, nf, dur = "image", 1, 0.0
            else:
                mk, nf, dur = "image", 1, 0.0

        ext = {
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "video/mp4": ".mp4",
            "video/webm": ".webm",
            "video/quicktime": ".mov",
            "application/octet-stream": ".mp4" if raw_bytes[4:8] == b"ftyp" else ".jpg",
        }.get(str(mime or "").lower(), ".mp4" if raw_bytes[4:8] == b"ftyp" else ".jpg")
        filename = f"{image_id}{ext}"
        try:
            (self.root / filename).write_bytes(raw_bytes)
        except Exception:
            return None
        w_val = int(width or 0)
        h_val = int(height or 0)
        if (w_val <= 0 or h_val <= 0) and mk != "video" and not str(mime or "").lower().startswith("video/"):
            try:
                import io as _io
                from PIL import Image as _Image

                with _Image.open(_io.BytesIO(raw_bytes)) as _im:
                    w_val, h_val = int(_im.size[0] or 0), int(_im.size[1] or 0)
            except Exception:
                pass
        rec = CachedImage(
            image_id=image_id,
            filename=filename,
            mime=str(mime or "image/jpeg"),
            size=len(raw_bytes),
            stream_id=stream_id,
            platform=platform,
            chat_type=chat_type,
            msg_id=msg_id,
            summary="" if is_placeholder_summary(summary) else str(summary or "").strip()[:_SUMMARY_MAX_CHARS],
            width=w_val,
            height=h_val,
            created_at=int(time.time() * 1000),
            media_kind=mk or "image",
            is_animated=bool(mk in ("gif", "webp_anim", "video") or nf > 1),
            n_frames=max(1, nf),
            duration_sec=max(0.0, dur),
            stream_ids=[stream_id] if stream_id else [],
            message_refs=({str(msg_id).strip(): stream_id} if str(msg_id or "").strip() else {}),
        )
        self._items[image_id] = rec
        self._prune()
        self._save_index()
        return rec

    def get_meta(self, image_id: str) -> CachedImage | None:
        return self._items.get(str(image_id or "").strip())

    def find_by_msg_id(self, msg_id: str) -> list[CachedImage]:
        """查找已按指定 msg_id 缓存的图片记录（用于引用原图复用，避免重复下载/识图）。"""
        target = str(msg_id or "").strip()
        if not target:
            return []
        cands = {target, target[3:] if target.startswith("ob_") else f"ob_{target}"}
        out: list[CachedImage] = []
        for rec in self._items.values():
            ref_keys = rec.message_refs.keys() if rec.message_refs else {str(rec.msg_id or "").strip()}
            if any(str(k).strip() in cands for k in ref_keys) and (self.root / rec.filename).is_file():
                out.append(rec)
        out.sort(key=lambda r: r.created_at)
        return out

    def update_summary(self, image_id: str, summary: str) -> None:
        clean = str(image_id or "").strip()
        rec = self._items.get(clean)
        txt = str(summary or "").strip()[:_SUMMARY_MAX_CHARS]
        if rec is None or not txt or is_placeholder_summary(txt):
            return
        if rec.summary == txt:
            return
        rec.summary = txt
        try:
            self._save_index()
        except Exception:
            pass

    def get(self, image_id: str) -> tuple[CachedImage, bytes] | None:
        clean = str(image_id or "").strip()
        rec = self._items.get(clean)
        if rec is None:
            return None
        path = self.root / rec.filename
        if not path.is_file():
            return None
        try:
            return rec, path.read_bytes()
        except Exception:
            return None

    def delete_by_msg_id(self, msg_id: str) -> int:
        """删除某条消息对应的缓存图（用于撤回 G12 / 控制台删消息 G13）。"""
        target = str(msg_id or "").strip()
        if not target:
            return 0
        cands = {target, target[3:] if target.startswith("ob_") else f"ob_{target}"}
        removed = 0
        changed = False
        for iid, rec in list(self._items.items()):
            if rec.message_refs:
                to_drop = [k for k in rec.message_refs if str(k).strip() in cands]
                if not to_drop:
                    continue
                for key in to_drop:
                    rec.message_refs.pop(key, None)
                changed = True
                if rec.message_refs:
                    # 删除这一条引用，但另外窗口仍在用的原图必须保持可用。
                    rec.stream_ids = list(dict.fromkeys(s for s in rec.message_refs.values() if s))
                    rec.stream_id = rec.stream_ids[-1] if rec.stream_ids else ""
                    rec.msg_id = next(reversed(rec.message_refs))
                    continue
            elif str(rec.msg_id or "").strip() not in cands:
                continue
            self._items.pop(iid, None)
            for pk in [k for k in self._prepared if k[0] == iid]:
                self._prepared.pop(pk, None)
            try:
                (self.root / rec.filename).unlink(missing_ok=True)
            except Exception:
                pass
            removed += 1
        if removed or changed:
            self._save_index()
        return removed

    def _prune(self) -> None:
        now_ms = int(time.time() * 1000)
        expire_before = now_ms - getattr(self, "max_age_ms", 7 * 86_400_000)
        for iid, rec in list(self._items.items()):
            if rec.created_at and rec.created_at < expire_before:
                self._items.pop(iid, None)
                for pk in [k for k in self._prepared if k[0] == iid]:
                    self._prepared.pop(pk, None)
                try:
                    (self.root / rec.filename).unlink(missing_ok=True)
                except Exception:
                    pass
        ordered = sorted(self._items.values(), key=lambda r: r.created_at)
        total = sum(r.size for r in ordered)
        while ordered and (len(ordered) > self.max_files or total > self.max_bytes):
            victim = ordered.pop(0)
            total -= victim.size
            self._items.pop(victim.image_id, None)
            try:
                (self.root / victim.filename).unlink(missing_ok=True)
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        summary_lookups = self._metrics["summary_lookups"]
        summary_hits = self._metrics["summary_hits"]
        prepared_lookups = self._metrics["prepared_hits"] + self._metrics["prepared_misses"]
        return {
            "count": len(self._items),
            "total_bytes": sum(r.size for r in self._items.values()),
            "max_files": self.max_files,
            "max_mb": self.max_bytes // (1024 * 1024),
            "metrics": dict(self._metrics),
            "summary_hit_rate": round(summary_hits / summary_lookups * 100.0, 1) if summary_lookups else 0.0,
            "prepared_hit_rate": (
                round(self._metrics["prepared_hits"] / prepared_lookups * 100.0, 1) if prepared_lookups else 0.0
            ),
        }
