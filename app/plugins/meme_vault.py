from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import hashlib
import io
import json
from pathlib import Path
import random
import re
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from app.config import ConfigManager


_SUPPORTED_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp", "GIF": ".gif"}

# 表情包情绪词表：一句话里出现的同义词归到同一桶，长句 intent 才能和库存短标签对上。
_EMOTION_LEXICON: dict[str, tuple[str, ...]] = {
    "无语": ("无语", "汗", "尬", "呵呵", "服了", "麻了", "离谱", "翻白眼"),
    "笑死": ("笑死", "哈哈", "好笑", "乐了", "绷不住", "搞笑", "逗"),
    "吐槽": ("吐槽", "编", "离谱", "逆天", "假", "骗", "敢说"),
    "嫌弃": ("嫌弃", "烦", "滚", "算了", "别来", "无聊"),
    "疑惑": ("疑惑", "问号", "啥", "不懂", "迷惑", "懵", "怎么回事"),
    "躺平": ("躺平", "摆烂", "躺", "累", "睡", "摸鱼", "歇"),
    "破防": ("破防", "哭", "委屈", "难受", "崩溃", "泪"),
    "贴贴": ("贴贴", "抱", "亲", "可爱", "乖", "rua", "摸摸"),
    "震惊": ("震惊", "卧槽", "天呐", "真的", "惊", "炸"),
    "赞同": ("确实", "赞同", "没错", "点头", "666", "支持"),
}
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _emotion_buckets(text: str) -> set[str]:
    low = str(text or "").lower()
    if not low:
        return set()
    return {name for name, words in _EMOTION_LEXICON.items() if any(w in low for w in words)}


def _reverse_needles(rec: Any) -> list[str]:
    """库存里适合「反向查」的短词：标题、情绪、用途、2-6 字标签。"""
    out: list[str] = []
    for raw in (rec.title, rec.emotion, *rec.tags):
        s = str(raw or "").strip().lower()
        if 2 <= len(s) <= 6 and s not in out:
            out.append(s)
    use = str(rec.use_case or "").strip().lower()
    if 2 <= len(use) <= 8:
        out.append(use)
    return out


def _is_long_cjk_query(query: str) -> bool:
    """长中文句子（>=8 个汉字、无空格）：这种 query 拿去当关键词必然 0 命中，得反向匹配。"""
    q = str(query or "").strip()
    if not q or " " in q:
        return False
    return len(_CJK_CHAR_RE.findall(q)) >= 8
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
]

_STARTER_MEMES: list[tuple[str, str, list[str], tuple[int, int, int], str]] = [
    ("(？_？)", "啥玩意", ["疑惑", "问号", "不懂", "迷惑", "懵", "啊"], (236, 240, 255), "歪头疑惑问号表情包"),
    ("( ˘•ω•˘ )", "暗中观察", ["观察", "偷看", "吃瓜", "窥屏", "看看"], (232, 248, 242), "偷偷探头暗中观察表情包"),
    ("(๑•̀ㅂ•́)و✧", "确实", ["点赞", "赞", "确实", "没错", "赞同", "666"], (255, 244, 224), "比大拇指赞同确实表情包"),
    ("ヾ(≧▽≦*)o", "笑死", ["笑死", "搞笑", "开心", "哈哈哈", "乐了", "好笑"], (255, 236, 242), "笑得满地打滚开心表情包"),
    ("(╥_╥)", "破防了", ["破防", "哭", "委屈", "难过", "泪目", "惨"], (234, 242, 255), "泪流满面破防委屈表情包"),
    ("(￣﹃￣)", "馋了", ["馋", "饿了", "想吃", "美食", "真香"], (255, 245, 230), "流口水想吃表情包"),
    ("(ㅎ_ㅎ)", "无语", ["无语", "翻白眼", "汗", "离谱", "麻了"], (243, 244, 248), "半眯眼极度无语表情包"),
    ("ヽ(✿ﾟ▽ﾟ)ノ", "好耶!", ["好耶", "期待", "激动", "太好了", "欢呼", "撒花"], (252, 238, 255), "举手欢呼撒花好耶表情包"),
    ("(つ≧▽≦)つ", "贴贴", ["贴贴", "抱抱", "可爱", "喜欢", "摸摸", "感谢"], (255, 238, 244), "伸手求抱抱贴贴表情包"),
    ("(:3[▓▓]", "睡大觉", ["困了", "晚安", "摸鱼", "摆烂", "睡觉", "躺平"], (238, 237, 252), "盖好被子准备睡觉摸鱼表情包"),
]


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        p = Path(path)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_starter_png(kaomoji: str, caption: str, bg: tuple[int, int, int]) -> bytes:
    img = Image.new("RGBA", (280, 280), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    border = (max(0, bg[0] - 42), max(0, bg[1] - 42), max(0, bg[2] - 32), 255)
    fill = (bg[0], bg[1], bg[2], 255)
    draw.rounded_rectangle([(12, 12), (268, 268)], radius=42, fill=fill, outline=border, width=4)

    face_font = _load_font(38)
    cap_font = _load_font(34)
    k_box = draw.textbbox((0, 0), kaomoji, font=face_font)
    kw = k_box[2] - k_box[0]
    kh = k_box[3] - k_box[1]
    draw.text(((280 - kw) / 2, 76 - kh / 2), kaomoji, fill=(45, 49, 66, 255), font=face_font)

    # Pill caption badge
    c_box = draw.textbbox((0, 0), caption, font=cap_font)
    cw = c_box[2] - c_box[0]
    ch = c_box[3] - c_box[1]
    px0 = max(28, (280 - cw) / 2 - 22)
    px1 = min(252, (280 + cw) / 2 + 22)
    draw.rounded_rectangle([(px0, 162), (px1, 224)], radius=22, fill=(255, 255, 255, 235), outline=border, width=2)
    draw.text(((280 - cw) / 2, 191 - ch / 2 - 3), caption, fill=(68, 60, 145, 255), font=cap_font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@dataclass
class MemeRecord:
    meme_id: str
    filename: str
    mime: str
    sha256: str
    description: str
    tags: list[str] = field(default_factory=list)
    title: str = ""
    emotion: str = ""
    use_case: str = ""
    source: str = "uploaded"  # builtin | stolen_qq | uploaded
    use_count: int = 0
    last_used_at: int = 0
    created_at: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "media_url": f"/api/memes/{self.meme_id}/raw",
        }


class MemeVault:
    """Manages local QQ/Web sticker library with optional starter pack, QQ auto-stealing, and tag search."""

    def __init__(self, root_dir: Path, config: ConfigManager | None = None) -> None:
        self.root_dir = root_dir.resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root_dir / "index.json"
        self.config = config
        self._records: dict[str, MemeRecord] = {}
        self._turns_since_meme: int = 99
        self._palette_cache_text: str = ""
        self._palette_cache_at: float = 0.0
        self._palette_cache_limit: int = 0
        self._palette_cache_ids: set[str] = set()
        self._load()
        self.ensure_starter_pack()

    def invalidate_palette_cache(self) -> None:
        self._palette_cache_text = ""
        self._palette_cache_at = 0.0
        self._palette_cache_limit = 0
        self._palette_cache_ids = set()

    def palette_meme_ids(self, limit: int = 16) -> set[str]:
        """返回当前已渲染常驻表情包清单（system 前缀 KV-locked）里的 meme_id 集合。

        供 turn_context 做去重：常驻清单里已经有的表情不再重复塞进【可用表情包】。
        """
        lim = max(1, min(24, int(limit or 16)))
        if (
            self._palette_cache_at > 0
            and self._palette_cache_limit == lim
        ):
            return set(self._palette_cache_ids)
        try:
            self.render_palette_block(limit=lim)
        except Exception:
            return set()
        if self._palette_cache_limit == lim:
            return set(self._palette_cache_ids)
        return set()

    def render_palette_block(self, limit: int = 16, *, refresh_interval_sec: int = 3600) -> str:
        """Render a compact, diversity-balanced meme palette for the static system prompt.

        KV-Cache lock: cached for `refresh_interval_sec` (default 1h) so background auto-steals
        and per-turn `mark_used()` never churn `system_hash` mid-conversation. Only explicit
        manual uploads, metadata edits, or deletions invalidate the snapshot immediately.
        """
        if self.config is not None and not bool(getattr(self.config.app.plugins.memes, "enabled", True)):
            return ""
        lim = max(1, min(24, int(limit or 16)))
        now = time.time()
        if (
            self._palette_cache_at > 0
            and self._palette_cache_limit == lim
            and (now - self._palette_cache_at) < max(60, int(refresh_interval_sec))
        ):
            return self._palette_cache_text

        candidates: list[MemeRecord] = []
        for rec in self._records.values():
            if not (self.root_dir / rec.filename).is_file():
                continue
            has_label = bool(rec.title.strip() or rec.tags or not self.is_placeholder_desc(rec.description))
            if not has_label:
                continue
            candidates.append(rec)

        if not candidates:
            self._palette_cache_text = ""
            self._palette_cache_at = now
            self._palette_cache_limit = lim
            self._palette_cache_ids = set()
            return ""

        # Prefer manually uploaded & already-used & tagged memes, deterministic tie-breaker on meme_id
        ranked = sorted(
            candidates,
            key=lambda r: (
                1 if r.source == "uploaded" else 0,
                min(int(r.use_count or 0), 5),
                1 if r.tags else 0,
                1 if r.title else 0,
                int(r.created_at or 0),
                r.meme_id,
            ),
            reverse=True,
        )

        # Diversity pass: cap 2 memes per emotion bucket first so the palette covers wide moods
        picked: list[MemeRecord] = []
        picked_ids: set[str] = set()
        bucket_counts: dict[str, int] = {}
        for rec in ranked:
            if len(picked) >= lim:
                break
            label_src = " ".join([rec.title, rec.emotion, *rec.tags, rec.description[:40]])
            buckets = _emotion_buckets(label_src)
            if buckets and all(bucket_counts.get(b, 0) >= 2 for b in buckets):
                continue
            picked.append(rec)
            picked_ids.add(rec.meme_id)
            for b in buckets:
                bucket_counts[b] = bucket_counts.get(b, 0) + 1
        if len(picked) < lim:
            for rec in ranked:
                if len(picked) >= lim:
                    break
                if rec.meme_id in picked_ids:
                    continue
                picked.append(rec)
                picked_ids.add(rec.meme_id)

        lines: list[str] = [
            "【手头顺手表情包（合拍或懒得打字时可单独写一行 `[meme:id]`，不用每轮都发）】"
        ]
        for rec in picked:
            parts: list[str] = []
            if rec.title.strip():
                parts.append(rec.title.strip()[:16])
            for t in rec.tags[:3]:
                tt = str(t).strip()
                if tt and tt not in parts:
                    parts.append(tt)
            if not parts and not self.is_placeholder_desc(rec.description):
                parts.append(rec.description.strip()[:18])
            summary = "/".join(parts[:4])[:28]
            lines.append(f"- {rec.meme_id}：{summary}")

        rendered = "\n".join(lines)
        self._palette_cache_text = rendered
        self._palette_cache_at = now
        self._palette_cache_limit = lim
        self._palette_cache_ids = set(picked_ids)
        return rendered

    def _seed_builtin_enabled(self) -> bool:
        if self.config is None:
            return False
        return bool(getattr(self.config.app.plugins.memes, "seed_builtin", False))

    def ensure_starter_pack(self) -> int:
        if not self._seed_builtin_enabled():
            return 0
        if any(r.source == "builtin" for r in self._records.values()):
            return 0
        added = 0
        for kaomoji, caption, tags, bg, desc in _STARTER_MEMES:
            png_bytes = _render_starter_png(kaomoji, caption, bg)
            self.save_meme_bytes(
                png_bytes,
                description=f"{caption} - {desc}",
                tags=[caption, *tags],
                source="builtin",
            )
            added += 1
        return added

    def purge_builtin(self) -> int:
        """删除所有预设文本表情包（索引记录 + 图片文件），返回删除数量。"""
        victims = [r.meme_id for r in self._records.values() if r.source == "builtin"]
        for meme_id in victims:
            rec = self._records.pop(meme_id, None)
            if rec is None:
                continue
            try:
                (self.root_dir / rec.filename).unlink(missing_ok=True)
            except Exception:
                pass
        if victims:
            self._save()
        return len(victims)

    def _load(self) -> None:
        if not self.index_path.exists():
            self._records = {}
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else []
            loaded: dict[str, MemeRecord] = {}
            for row in items or []:
                if not isinstance(row, dict) or not row.get("meme_id") or not row.get("filename"):
                    continue
                if not (self.root_dir / str(row["filename"])).is_file():
                    continue
                rec = MemeRecord(
                    meme_id=str(row["meme_id"]),
                    filename=str(row["filename"]),
                    mime=str(row.get("mime") or "image/png"),
                    sha256=str(row.get("sha256") or ""),
                    description=str(row.get("description") or "")[:240],
                    tags=[str(t).strip()[:20] for t in (row.get("tags") or []) if str(t).strip()][:12],
                    title=str(row.get("title") or "")[:60],
                    emotion=str(row.get("emotion") or "")[:24],
                    use_case=str(row.get("use_case") or "")[:120],
                    source=str(row.get("source") or "uploaded"),
                    use_count=int(row.get("use_count") or 0),
                    last_used_at=int(row.get("last_used_at") or 0),
                    created_at=int(row.get("created_at") or 0),
                )
                loaded[rec.meme_id] = rec
            self._records = loaded
        except Exception:
            self._records = {}

    def _save(self) -> None:
        payload = {"items": [asdict(r) for r in self._records.values()]}
        tmp = self.root_dir / ".index.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def _max_size(self) -> int:
        if self.config is not None:
            return max(20, int(self.config.app.plugins.memes.max_library_size))
        return 200

    def _prune_if_needed(self) -> None:
        cap = self._max_size()
        if len(self._records) <= cap:
            return
        # Never prune uploaded or builtin first; prune oldest/least-used stolen memes
        victims = sorted(
            [r for r in self._records.values() if r.source == "stolen_qq"],
            key=lambda r: (r.use_count, r.last_used_at, r.created_at),
        )
        while len(self._records) > cap and victims:
            v = victims.pop(0)
            self._records.pop(v.meme_id, None)
            try:
                (self.root_dir / v.filename).unlink(missing_ok=True)
            except Exception:
                pass

    @staticmethod
    def is_placeholder_desc(text: Any) -> bool:
        """判断表情包描述是否是空串或无信息占位符（防止盲盒哑巴图进库或被推荐给主脑）。"""
        s = str(text or "").strip()
        if s in {"", "[动画表情]", "[图片]", "[表情]", "动画表情", "图片", "表情", "QQ表情包", "网友发来的表情包"}:
            return True
        return bool(s.startswith("[") and s.endswith("]") and len(s) <= 12)

    def save_meme_bytes(
        self,
        raw_bytes: bytes,
        *,
        description: str = "",
        tags: list[str] | None = None,
        title: str = "",
        emotion: str = "",
        use_case: str = "",
        source: str = "uploaded",
    ) -> tuple[MemeRecord, bool]:
        """Stores validated meme image bytes, deduplicating by SHA256. Returns (record, created_new)."""
        if not raw_bytes or len(raw_bytes) > 6 * 1024 * 1024:
            raise ValueError("表情包图片为空或超过 6MB 限制")

        with Image.open(io.BytesIO(raw_bytes)) as im:
            fmt = (im.format or "PNG").upper()
            if fmt not in _SUPPORTED_FORMATS:
                raise ValueError(f"不支持的表情包格式: {fmt}")
            # 体积上限拦不住解压炸弹：100KB 的 12000×12000 单色 PNG 解码后约占 576MB，
            # 所以必须在 convert() 之前按像素数拒绝。
            if int(im.width) * int(im.height) > 40_000_000:
                raise ValueError(f"表情包像素过大（{im.width}x{im.height}），已拒绝解码")
            is_animated = bool(getattr(im, "is_animated", False)) and fmt in {"GIF", "WEBP"}
            final_bytes = raw_bytes
            ext = _SUPPORTED_FORMATS[fmt]
            mime = f"image/{fmt.lower()}"
            if not is_animated and (im.width > 640 or im.height > 640):
                out_im = im.convert("RGBA" if fmt in {"PNG", "WEBP"} else "RGB")
                out_im.thumbnail((640, 640), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                out_fmt = "PNG" if fmt in {"PNG", "WEBP"} else "JPEG"
                out_im.save(buf, format=out_fmt, quality=88)
                final_bytes = buf.getvalue()
                ext = ".png" if out_fmt == "PNG" else ".jpg"
                mime = f"image/{out_fmt.lower()}"

        digest = hashlib.sha256(final_bytes).hexdigest()
        clean_desc = (description or "网友发来的表情包").strip()
        if any(k in clean_desc for k in ("分析用户请求", "分析请求", "分析图片内容", "观察图片", "字数不超过", "不要输出分析步骤", "输出格式")):
            clean_desc = "网友发来的表情包"

        clean_tags: list[str] = []
        for t in (tags or []):
            s = str(t).strip()[:20]
            if s and s not in clean_tags and s != "[动画表情]":
                clean_tags.append(s)
        # 描述短到像一个标签时才拿它当 tag；长句是 VLM 的整段画面描述，
        # 用正则硬切成 2-8 字碎片只会得到一堆互相打架的垃圾标签。
        if not clean_tags and clean_desc != "网友发来的表情包" and len(clean_desc) <= 12:
            clean_tags.append(clean_desc.strip())

        for existing in self._records.values():
            if existing.sha256 == digest:
                # Upgrade metadata cleanly if caller provided richer info for an existing file
                changed = False
                if title.strip() and not existing.title:
                    existing.title = title.strip()[:60]
                    changed = True
                if emotion.strip() and not existing.emotion:
                    existing.emotion = emotion.strip()[:24]
                    changed = True
                if use_case.strip() and not existing.use_case:
                    existing.use_case = use_case.strip()[:120]
                    changed = True
                if not self.is_placeholder_desc(clean_desc) and self.is_placeholder_desc(existing.description):
                    existing.description = clean_desc[:240]
                    changed = True
                if clean_tags and (not existing.tags or existing.tags == ["[动画表情]"]):
                    existing.tags = clean_tags[:12]
                    changed = True
                if changed:
                    self._save()
                return existing, False

        meme_id = f"m_{digest[:12]}"
        filename = f"{meme_id}{ext}"
        (self.root_dir / filename).write_bytes(final_bytes)

        rec = MemeRecord(
            meme_id=meme_id,
            filename=filename,
            mime=mime,
            sha256=digest,
            description=clean_desc[:240],
            tags=clean_tags[:12],
            title=title.strip()[:60],
            emotion=emotion.strip()[:24],
            use_case=use_case.strip()[:120],
            source=source,
            use_count=0,
            last_used_at=0,
            created_at=int(time.time() * 1000),
        )
        self._records[meme_id] = rec
        self._prune_if_needed()
        self._save()
        if source == "uploaded" or not self._palette_cache_text:
            self.invalidate_palette_cache()
        return rec, True

    def list_all(self, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if not query.strip():
            items = sorted(self._records.values(), key=lambda r: (r.source != "stolen_qq", r.created_at), reverse=True)
            return [r.to_public_dict() for r in items[:limit]]
        return [r.to_public_dict() for r in self.search(query, limit=limit)]

    def get(self, meme_id: str) -> MemeRecord | None:
        return self._records.get(meme_id)

    def read_bytes(self, meme_id: str) -> tuple[bytes, MemeRecord] | None:
        rec = self._records.get(meme_id)
        if rec is None:
            return None
        path = self.root_dir / rec.filename
        if not path.is_file():
            return None
        return path.read_bytes(), rec

    def read_base64(self, meme_id: str) -> tuple[str, MemeRecord] | None:
        res = self.read_bytes(meme_id)
        if res is None:
            return None
        raw, rec = res
        return base64.b64encode(raw).decode("ascii"), rec

    def update_metadata(
        self,
        meme_id: str,
        *,
        description: str | None = None,
        tags: list[str] | None = None,
        title: str | None = None,
        emotion: str | None = None,
        use_case: str | None = None,
    ) -> MemeRecord | None:
        rec = self._records.get(meme_id)
        if rec is None:
            return None
        if description is not None:
            rec.description = description.strip()[:240]
        if tags is not None:
            rec.tags = [str(t).strip()[:20] for t in tags if str(t).strip() and str(t).strip() != "[动画表情]"][:12]
        if title is not None:
            rec.title = title.strip()[:60]
        if emotion is not None:
            rec.emotion = emotion.strip()[:24]
        if use_case is not None:
            rec.use_case = use_case.strip()[:120]
        self._save()
        self.invalidate_palette_cache()
        return rec

    def delete(self, meme_id: str) -> bool:
        rec = self._records.pop(meme_id, None)
        if rec is None:
            return False
        self.invalidate_palette_cache()
        try:
            (self.root_dir / rec.filename).unlink(missing_ok=True)
        except Exception:
            pass
        self._save()
        return True

    def mark_used(self, meme_id: str) -> None:
        rec = self._records.get(meme_id)
        if rec is None:
            return
        rec.use_count += 1
        rec.last_used_at = int(time.time() * 1000)
        self._turns_since_meme = 0
        self._save()

    def note_turn_without_meme(self) -> None:
        self._turns_since_meme += 1

    def in_cooldown(self) -> bool:
        if self.config is None:
            return False
        cfg = self.config.app.plugins.memes
        return self._turns_since_meme < max(0, int(cfg.cooldown_turns))

    def can_auto_attach(self) -> bool:
        if self.config is None:
            return False
        cfg = self.config.app.plugins.memes
        if not cfg.enabled or not self._records:
            return False
        if self.in_cooldown():
            return False
        return random.random() < max(0.0, min(1.0, float(cfg.send_probability)))

    def _search_scored(self, query: str, limit: int = 6, *, mood_label: str = "") -> list[tuple[float, MemeRecord]]:
        if not self._records:
            return []
        q = query.strip().lower()
        tokens = [t for t in re.split(r"[\s,，。.!！?？、/|]+", q) if t]
        now = int(time.time() * 1000)
        scored: list[tuple[float, MemeRecord]] = []
        # 长中文句：正向拿整句当关键词必然 0 命中，改用「库存短标签反向查句子里有没有」。
        long_q = _is_long_cjk_query(query)
        q_buckets = _emotion_buckets(q)
        mood_buckets = _emotion_buckets(mood_label)

        for rec in self._records.values():
            # Skip unannotated placeholder records when searching semantically
            if q and self.is_placeholder_desc(rec.description) and not rec.title and not [t for t in rec.tags if t != "[动画表情]"]:
                continue
            title_l = rec.title.lower()
            emo_l = rec.emotion.lower()
            use_l = rec.use_case.lower()
            desc_l = rec.description.lower()
            tags_l = [t.lower() for t in rec.tags if t != "[动画表情]"]

            token_total = 0.0
            matched_terms = 0
            for tok in tokens:
                best = 0.0
                if title_l:
                    if title_l == tok:
                        best = max(best, 8.0)
                    elif tok in title_l:
                        best = max(best, 6.0)
                if any(t == tok for t in tags_l):
                    best = max(best, 6.0)
                elif any(tok in t for t in tags_l):
                    best = max(best, 4.5)
                if emo_l:
                    if emo_l == tok:
                        best = max(best, 4.5)
                    elif tok in emo_l:
                        best = max(best, 3.8)
                if use_l and tok in use_l:
                    best = max(best, 3.2)
                if desc_l and tok in desc_l:
                    best = max(best, 2.2)
                if best == 0.0 and len(tok) >= 3:
                    hay = " ".join([title_l, emo_l, use_l, desc_l, *tags_l])
                    bgs = [tok[i : i + 2] for i in range(len(tok) - 1)]
                    hit = sum(1 for bg in bgs if bg in hay)
                    if hit > 0:
                        best = max(best, 2.4 * (hit / len(bgs)))
                if best > 0.0:
                    matched_terms += 1
                    token_total += best

            if len(tokens) > 1 and token_total > 0.0:
                token_total = token_total * ((matched_terms / len(tokens)) ** 2)

            reverse = 0.0
            if long_q or q_buckets or mood_buckets:
                rec_buckets = _emotion_buckets(" ".join([title_l, emo_l, use_l, desc_l, *tags_l]))
                if long_q or len(q) >= 4:
                    # 只用 2-6 字的短标签反查，别再拿整段画面描述去凑
                    for nd in _reverse_needles(rec):
                        if nd in q:
                            reverse = max(reverse, 5.0 if nd in (title_l, emo_l) else 4.2)
                shared = q_buckets & rec_buckets
                if shared:
                    reverse = max(reverse, 3.4 + 0.6 * (len(shared) - 1))
                if mood_buckets & rec_buckets:
                    # 情绪标签（mood_label）自己也能撑起一次匹配：语气嫌弃就配「嫌弃」那张
                    reverse = max(reverse, 2.4) + 1.2

            total = token_total + reverse
            if q and total <= 0.0:
                continue
            # Small tie-breaker favoring curated/uploaded over raw stolen when tied
            sort_key = total
            if rec.source in {"uploaded", "stolen_qq"} and total > 0.0:
                sort_key += 0.25
            if rec.last_used_at and (now - rec.last_used_at) < 300_000:
                sort_key -= 2.5
            sort_key += random.uniform(0.0, 0.15)
            scored.append((sort_key, total, rec))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [(raw_score, rec) for _, raw_score, rec in scored[:limit]]

    def search(self, query: str, limit: int = 6) -> list[MemeRecord]:
        return [r for _, r in self._search_scored(query, limit=limit)]

    def _weighted_top_pick(self, hits: list[tuple[float, MemeRecord]], *, spread: float = 0.6, top_n: int = 3) -> MemeRecord | None:
        """分数接近的 top3 里加权随机挑一张，别让同一张图永远霸榜。"""
        if not hits:
            return None
        best = float(hits[0][0])
        band = [(float(s), r) for s, r in hits[:top_n] if best - float(s) <= spread] or [hits[0]]
        weights = [max(0.05, s) for s, _ in band]
        total = sum(weights)
        roll = random.uniform(0.0, total)
        acc = 0.0
        for (_score, rec), w in zip(band, weights):
            acc += w
            if roll <= acc:
                return rec
        return band[-1][1]

    def pick_for_reply(
        self,
        *,
        meme_id: str | None = None,
        meme_query: str | None = None,
        intent_text: str = "",
        mood_label: str = "",
        allow_loose: bool = False,
    ) -> MemeRecord | None:
        if not self._records:
            return None
        if meme_id and meme_id.strip() in self._records:
            return self._records[meme_id.strip()]

        q = (meme_query or "").strip()
        if q:
            hits = self._search_scored(q, limit=3, mood_label=mood_label)
            min_score = 1.1 if allow_loose else 2.0
            if hits and hits[0][0] >= min_score:
                return self._weighted_top_pick(hits)
            return None

        hint = intent_text.strip()
        if hint:
            hits = self._search_scored(hint, limit=3, mood_label=mood_label)
            if allow_loose:
                min_hint_score = 2.0
            else:
                # 长句走反向匹配后分数本来就偏低，还卡 4.0 等于永远配不上图
                min_hint_score = 3.2 if _is_long_cjk_query(hint) else 4.0
            if hits and hits[0][0] >= min_hint_score:
                return self._weighted_top_pick(hits)
        # Never randomly attach an unrelated sticker!
        return None

    def list_sticker_hints(
        self,
        limit: int = 24,
        *,
        with_ids: bool = False,
        query_text: str = "",
        mood_label: str = "",
        exclude_ids: set[str] | None = None,
    ) -> str:
        """Compact summary of clear, well-described stickers (context-matched + diverse curated) for Planner."""
        _excluded = {str(x) for x in (exclude_ids or ()) if str(x)}
        named: list[str] = []
        seen_ids: set[str] = set()
        seen_labels: set[str] = set()

        def _brief_cue(r: MemeRecord) -> str:
            # 优先给出情绪/用途 + 简短画面要点，让主脑真正知道这张图长啥样、什么时候用
            parts: list[str] = []
            if r.emotion and r.emotion != r.title:
                parts.append(r.emotion[:8])
            if r.use_case:
                parts.append(r.use_case[:16])
            elif r.tags:
                extra = [t for t in r.tags if t and t != r.title and t != "[动画表情]" and t != r.emotion][:2]
                if extra:
                    parts.append("/".join(extra)[:16])
            if not parts and r.description and not self.is_placeholder_desc(r.description):
                d = re.sub(r"^\[[^\]]+\]\s*", "", r.description).strip()
                parts.append(d[:18])
            return "·".join(p for p in parts if p)[:22]

        def _append_rec(r: MemeRecord) -> bool:
            if r.meme_id in _excluded:
                return False
            if r.meme_id in seen_ids or self.is_placeholder_desc(r.description):
                return False
            label = r.title or (
                next((t for t in r.tags if t and t != "[动画表情]" and len(t) <= 8), "")
            )
            if not label:
                # 兜底用画面描述前 6 字，不再直接丢弃精标 stolen_qq
                d = re.sub(r"^\[[^\]]+\]\s*", "", r.description).strip()
                label = d[:8]
            if not label or label in seen_labels:
                return False
            seen_ids.add(r.meme_id)
            seen_labels.add(label)
            if with_ids:
                cue = _brief_cue(r)
                named.append(f"{label}({r.meme_id}){f'[{cue}]' if cue else ''}")
            else:
                named.append(label)
            return len(named) >= limit

        # 1) 上下文动态匹配：按当前对话关键词 + 心境先挑最多一半最贴合的库存图
        q = str(query_text or "").strip()
        m = str(mood_label or "").strip()
        if (q or m) and limit >= 4:
            # 去重模式（exclude_ids）：只补最多 limit 个贴合话题的新表情；否则维持原来的半数配比
            match_cap = int(limit) if _excluded else max(2, limit // 2)
            for _score, rec in self._search_scored(q or m, limit=match_cap * 2, mood_label=m):
                if _score < 1.2:
                    continue
                if _append_rec(rec) or len(named) >= match_cap:
                    break

        # 2) 补齐常驻多情绪槽精标图（避免永远只露按时间排序最新的 12 张）
        #    若调用方传了 exclude_ids（常驻 palette 已有清单），只补充「贴合当前话题的新表情」，
        #    没有额外匹配就直接返回空串——绝不重复塞一份菜单去暗示模型多发梗图。
        if _excluded:
            return "/".join(named)
        ordered = sorted(self._records.values(), key=lambda r: (0 if r.title else 1, -r.created_at))
        seen_emotions: set[str] = set()
        for r in ordered:
            emo = (r.emotion or "").strip()
            if emo and emo in seen_emotions:
                continue
            if _append_rec(r):
                break
            if emo:
                seen_emotions.add(emo)
        if len(named) < limit:
            for r in ordered:
                if _append_rec(r):
                    break
        return "/".join(named)

    def looks_like_meme(
        self,
        *,
        sub_type: Any = None,
        summary: str = "",
        description: str = "",
        width: int = 0,
        height: int = 0,
    ) -> bool:
        if str(sub_type or "") == "1":
            return True
        # 极端长条横幅（如游戏数据表格 1181x95）或手机整屏长截图不可能是表情包
        if width > 0 and height > 0:
            if (width / float(height)) >= 3.2 or (height / float(width)) >= 2.2:
                return False
        desc = str(description or "")
        # 拦截视觉思考链泄漏或明显的 UI/数据表/聊天记录截图，避免「与表情包无关」反向命中
        if re.search(
            r"(?:不是|非|并非|无关|不是一张).{0,8}(?:表情包|梗图|贴纸)|(?:表情包|卡通).{0,6}无关",
            desc,
        ):
            return False
        if any(
            bad in desc
            for bad in (
                "数据表格", "属性表", "UI表格", "表格截图", "角色速查表",
                "先检查是否匹配", "排行榜", "聊天记录截图", "整屏长截图", "网页截图",
            )
        ):
            return False
        combined = f"{summary} {desc}"
        return any(k in combined for k in ("表情包", "梗图", "贴纸", "斗图", "搞笑图", "熊猫头", "动画表情", "meme"))

    def status_dict(self) -> dict[str, Any]:
        counts = {"builtin": 0, "stolen_qq": 0, "uploaded": 0}
        for r in self._records.values():
            counts[r.source] = counts.get(r.source, 0) + 1
        return {
            "total": len(self._records),
            "counts": counts,
            "enabled": self.config.app.plugins.memes.enabled if self.config else True,
            "auto_steal": self.config.app.plugins.memes.auto_steal if self.config else True,
            "send_probability": self.config.app.plugins.memes.send_probability if self.config else 0.35,
        }
