from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import shutil
import sqlite3
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from app.config import ConfigManager
from app.net import async_client
from . import safe_http
from .registry import ToolContext, ToolRegistry, ToolSpec

_BUNDLED_DB = Path(__file__).resolve().parent / "memewiki_assets" / "memes.db"
_CNMEME_INTEGRATIONS_BASE = "https://cnmeme.wiki/api/v1/integrations"
_CNMEME_PUBLIC_MEME_URL = "https://cnmeme.wiki/api/v1/public/memes/"
_OFFICIAL_REPO = "thawline/dsh-memewiki"
_OFFICIAL_REPO_URL = f"https://github.com/{_OFFICIAL_REPO}"
_OFFICIAL_DB_SOURCES: tuple[tuple[str, dict[str, str]], ...] = (
    ("https://raw.githubusercontent.com/thawline/dsh-memewiki/main/data/memes.db", {}),
    (
        "https://api.github.com/repos/thawline/dsh-memewiki/contents/data/memes.db?ref=main",
        {"Accept": "application/vnd.github.raw+json"},
    ),
)
_OFFICIAL_DB_MAX_BYTES = 64 * 1024 * 1024
_OFFICIAL_DB_HOSTS = frozenset({"raw.githubusercontent.com", "api.github.com", "github.com"})
_MEMEWIKI_COLUMNS = ("title", "slug", "tags", "usage", "origin", "other", "summary", "aliases")

_ASK_MEME_RE = re.compile(
    r"(?:是)?(?:什么梗|啥梗|什么来头|什么来历|什么出处|什么意思|啥意思|怎么用|怎么接|怎么玩|如何用)(?:啊|呀|呢|的|啊这是)?[？?。！!~～]*$"
)
_BARE_WORD_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9·]{2,10}$")
_TEACH_MEME_RE = re.compile(
    r"(?:这|那)(?:个)?(?:梗)?(?:其实|本来|就)?是\s*[「“\"'『]?([^，,。！!？?：:；;\s「」“”\"'『』]{1,16})[」”\"'』]?\s*的(?:梗|段子|说法|出处|来源)"
)
_QUESTION_HEAD_RE = re.compile(r"^(?:谁|啥|什么|哪|哪个|哪位|咋|怎么|为什么|多少|几)")
_SENTENCE_PART_RE = re.compile(r"怎么样|怎么|多少|为什么|能不能|是不是|什么|了吗|了没|一下|你说|要不要|有没有")

_MEANINGLESS = {
    "这", "那", "它", "他", "她", "这个", "那个", "你", "这句话", "那句话", "上面", "刚才", "下文", "前面",
}
_STOPWORDS = {
    "在吗", "在不在", "哈哈", "哈哈哈", "笑死", "好的", "好吧", "晚安", "早安",
    "睡觉", "吃饭", "干嘛", "没事", "收到", "谢谢", "好耶", "草", "典", "乐", "啥玩意",
    "不是", "马上", "对", "行", "好", "别这样", "算了", "确实", "没有", "知道", "不懂",
    "真的", "假的", "可以", "不行", "不要", "不想", "怎么", "什么", "为什么",
}
_ASCII_NON_SLANG = {
    "ok", "bot", "qq", "ai", "ds", "pc", "ui", "ws", "id", "img", "gif", "png", "jpg", "jpeg", "webp",
    "http", "https", "com", "cn", "www", "be", "like", "the", "and", "for", "you", "are", "not", "yes", "no",
}
_CHITCHAT_PHRASES = {
    "我是谁", "错了", "情绪", "接下一句", "你也学一个", "今天看什么", "到底多少了",
    "搜出来了吗", "来点贴吧评价", "都是同龄人", "你同事", "道德这么高",
    "这是谁的手臂", "比我能串", "宝宝你醒了", "中国人能不能飞", "你现在什么人格",
    "你再想想", "再想想", "你先别说话了", "我等会重启你", "回的啥", "评价一下", "你评价一下",
    "不是", "没事", "马上", "对", "行", "好", "好的", "别这样", "算了", "确实",
    "没有", "知道", "不懂", "真的", "假的", "可以", "不行", "不要", "不想",
    "怎么", "什么", "为什么",
}
_WAKE_WORDS = ("deepseek", "ds")  # 另外还会动态加入机器人自己的名字/别名（见 _wake_words）
_CONVERSATIONAL_PRONOUN_RE = re.compile(r"^[你我他她咱们](?:们)?(?:先|再|去|等会|刚才|到底|怎么|为啥|干嘛|别|在|把|给|说|问|想|看|听|觉得)")


def _wake_words() -> tuple[str, ...]:
    from app.memory.bot_aliases import self_names

    dyn = tuple(n.lower() for n in self_names())
    return tuple(sorted({*dyn, *_WAKE_WORDS}, key=len, reverse=True))


def _clip(text: Any, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def _strip_msg_noise(text: str) -> str:
    t = str(text or "").strip()
    t = re.sub(r"(?:\[引用:[^\]]+\]|\[图片#[^\]]+\]|\[图片\]|\[表情包:[^\]]+\]|\[@\S+\])\s*", "", t).strip()
    t = re.sub(r"^(?:@\S+\s*)+", "", t).strip()
    low = t.lower()
    for w in _wake_words():
        if low.startswith(w):
            t = t[len(w):].strip(" ，,。.！!？?:：")
            break
    return t.strip()


def extract_meme_query(text: str) -> str | None:
    """Ported from thawline/dsh-memewiki: extract meme term only when user appears to ask or drop a bare meme."""
    t = _strip_msg_noise(text)
    if not t:
        return None
    m = _ASK_MEME_RE.search(t)
    if m:
        head = t[: m.start()].strip(" ，,。.！!？?")
        head = head.strip("是").strip()
        head = re.sub(r"(?:这个梗|那个梗|这梗|那梗|这个|那个)$", "", head).strip()
        head = re.sub(r"(?:到底|究竟)$", "", head).strip()
        if not head or head in _MEANINGLESS:
            return None
        if len(head) <= 2 and head[0] in "这那它他她":
            return None
        if 2 <= len(head) <= 12:
            return head
        return None
    if _BARE_WORD_RE.match(t) and t not in _STOPWORDS and t not in _CHITCHAT_PHRASES:
        if _SENTENCE_PART_RE.search(t) or _CONVERSATIONAL_PRONOUN_RE.search(t):
            return None
        return t
    return None


def extract_teach_meme(text: str) -> str:
    t = _strip_msg_noise(text)
    if not t:
        return ""
    m = _TEACH_MEME_RE.search(t)
    if not m or _QUESTION_HEAD_RE.match(m.group(1)):
        return ""
    return t


def _html_to_markdown(html: str) -> str:
    s = str(html or "")
    s = re.sub(r"<h([1-6])[^>]*>([\s\S]*?)</h\1>", lambda m: "\n" + "#" * int(m.group(1)) + " " + re.sub(r"<[^>]+>", "", m.group(2)).strip() + "\n\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>([\s\S]*?)</li>", lambda m: "- " + re.sub(r"<[^>]+>", "", m.group(1)).strip() + "\n", s, flags=re.I)
    s = re.sub(r"<p[^>]*>([\s\S]*?)</p>", lambda m: re.sub(r"<[^>]+>", "", m.group(1)).strip() + "\n\n", s, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    for k, v in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        s = s.replace(k, v)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _append_section(body: str, section_name: str, addition: str) -> str:
    heading = f"## {section_name}"
    lines = str(body or "").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == heading), -1)
    if start == -1:
        base = str(body or "").strip()
        return ((base + "\n\n") if base else "") + f"{heading}\n\n{addition.strip()}\n"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^#{1,2}\s", lines[i]):
            end = i
            break
    head_part = "\n".join(lines[:end]).rstrip()
    tail_part = "\n".join(lines[end:]).lstrip()
    return head_part + "\n\n" + addition.strip() + (("\n\n" + tail_part) if tail_part else "\n")


class MemeWikiService:
    """Offline 6,792-entry meme/slang encyclopedia adapted from thawline/dsh-memewiki."""

    def __init__(self, config: ConfigManager, data_dir: Path) -> None:
        self.config = config
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "memes.db"
        self.feedback_path = self.data_dir / "feedback.json"
        self._update_lock = asyncio.Lock()

    def _active_read_db(self) -> Path | None:
        if self.db_path.exists():
            return self.db_path
        if _BUNDLED_DB.exists():
            return _BUNDLED_DB
        return None

    def _ensure_writable_db(self) -> Path | None:
        if not self.db_path.exists():
            if _BUNDLED_DB.exists():
                shutil.copyfile(_BUNDLED_DB, self.db_path)
            else:
                with sqlite3.connect(str(self.db_path)) as conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS memes (title TEXT PRIMARY KEY, slug TEXT, tags TEXT, usage TEXT, origin TEXT, other TEXT, summary TEXT, aliases TEXT)"
                    )
                    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                    conn.commit()
        return self.db_path

    def _connect_ro(self) -> sqlite3.Connection | None:
        path = self._active_read_db()
        if path is None:
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def status_dict(self) -> dict[str, Any]:
        conn = self._connect_ro()
        total = 0
        built_at = ""
        if conn is not None:
            try:
                row = conn.execute("SELECT COUNT(*) AS n FROM memes").fetchone()
                total = int(row["n"]) if row else 0
                try:
                    m = conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
                    built_at = str(m["value"] or "") if m else ""
                except sqlite3.Error:
                    pass
            finally:
                conn.close()
        cfg = self.config.app.plugins.memewiki
        fb = self._read_feedback()
        cred = fb.get("credential") or {}
        return {
            "enabled": bool(cfg.enabled),
            "auto_prefetch": bool(cfg.auto_prefetch),
            "troll_override": bool(cfg.troll_override),
            "troll_level": int(cfg.troll_level),
            "submit_nickname": cfg.submit_nickname,
            "total": total,
            "built_at": built_at,
            "connected_feedback": bool(cred.get("token")),
            "feedback_expires_at": str(cred.get("expires_at") or ""),
            "submissions": (fb.get("submissions") or [])[:15],
            "official_repo": _OFFICIAL_REPO,
            "official_url": _OFFICIAL_REPO_URL,
        }

    def lookup_alias_exact(self, token: str) -> dict[str, Any] | None:
        q = str(token or "").strip()
        if not q:
            return None
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM memes WHERE aliases IS NOT NULL AND instr(',' || lower(aliases) || ',', ',' || lower(?) || ',') > 0 LIMIT 1",
                (q,),
            ).fetchone()
            return dict(row) if row else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def lookup(self, query: str) -> dict[str, Any] | None:
        q = str(query or "").strip()
        if not q:
            return None
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            # 1) Exact title match
            row = conn.execute("SELECT * FROM memes WHERE title = ?", (q,)).fetchone()
            if row:
                return dict(row)
            # 2) Comma-separated alias exact item match
            row = conn.execute(
                "SELECT * FROM memes WHERE aliases IS NOT NULL AND instr(',' || lower(aliases) || ',', ',' || lower(?) || ',') > 0 LIMIT 1",
                (q,),
            ).fetchone()
            if row:
                return dict(row)
            # 3) Prefix match — only >=3 chars (2-char words like 不是 must not hit 不是商单)
            if len(q) >= 3:
                row = conn.execute(
                    "SELECT * FROM memes WHERE lower(title) LIKE lower(?) || '%' ORDER BY length(title) ASC LIMIT 1",
                    (q,),
                ).fetchone()
                if row:
                    return dict(row)
            # 4) Reverse containment (message contains title)
            row = conn.execute(
                "SELECT * FROM memes WHERE length(title) >= 2 AND instr(?, title) > 0 ORDER BY length(title) DESC LIMIT 1",
                (q,),
            ).fetchone()
            if row:
                return dict(row)
            # 5) Substring match when query >= 3 chars or >= 2 ascii alnum
            allow_short = len(q) >= 2 and q.isascii() and q.isalnum()
            if len(q) >= 3 or allow_short:
                row = conn.execute(
                    "SELECT * FROM memes WHERE instr(title, ?) > 0 ORDER BY length(title) ASC LIMIT 1",
                    (q,),
                ).fetchone()
                if row:
                    return dict(row)
            return None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def _troll_hint(self) -> str:
        cfg = self.config.app.plugins.memewiki
        if not cfg.troll_override:
            return ""
        v = max(0, min(100, int(cfg.troll_level)))
        if v <= 20:
            return "玩梗尺度偏稳（不接黑称）"
        if v <= 45:
            return "玩梗尺度微串（可调侃操作，不碰长相/黑称）"
        if v <= 70:
            return "玩梗尺度正常（跟着群友气氛接）"
        return "玩梗尺度放开（别人甩出的黑称也可以顺手接）"

    def format_entry_compact(self, row: dict[str, Any], *, from_prefetch: bool = False) -> str:
        title = str(row.get("title") or "").strip()
        usage = _clip(row.get("usage"), 260)
        summary = _clip(row.get("summary") or row.get("origin"), 220)
        tags = _clip(row.get("tags"), 60)
        parts = [f"[梗百科]「{title}」" + (f" ({tags})" if tags else "")]
        if usage:
            parts.append(f"怎么接: {usage}")
        if summary:
            parts.append(f"出处: {summary}")
        troll = self._troll_hint()
        if troll:
            parts.append(troll)
        if from_prefetch:
            parts.append("接梗提示: 对方不是问百科就别科普，顺着怎么接回一两句；对方真问啥意思再简短解释。")
        return "\n".join(parts)

    def prefetch_for_messages(
        self,
        recent_messages: list[dict[str, Any]],
        *,
        skip_titles: set[str] | None = None,
        matched_title_out: list[str] | None = None,
    ) -> str:
        cfg = self.config.app.plugins.memewiki
        if not cfg.enabled or not cfg.auto_prefetch:
            return ""
        latest_user_text = ""
        for m in reversed(recent_messages or []):
            if not m.get("is_self") and str(m.get("content_text") or "").strip():
                latest_user_text = str(m["content_text"])
                break
        if not latest_user_text:
            return ""
        taught = extract_teach_meme(latest_user_text)
        if taught:
            return (
                f"[梗百科·对方在给你讲梗] 对方刚说了「{_clip(taught, 55)}」。"
                "先顺着他的说法接一句，别辩解别反驳，也可顺口问一句要不要帮他补进梗维基（同意了再调 feedback_meme_wiki）。"
            )
        query = extract_meme_query(latest_user_text)
        row = self.lookup(query) if query else None
        if row is None:
            cleaned = _strip_msg_noise(latest_user_text)
            for m in re.finditer(r"(?<![A-Za-z0-9_])([A-Za-z]{2,6})(?![A-Za-z0-9_])", cleaned):
                tok = m.group(1)
                if tok.lower() in _ASCII_NON_SLANG:
                    continue
                hit = self.lookup_alias_exact(tok)
                if hit:
                    row = hit
                    break
        if not row:
            return ""
        title = str(row.get("title") or "").strip()
        if skip_titles and title in skip_titles:
            return ""
        if matched_title_out is not None and title:
            matched_title_out.append(title)
        return self.format_entry_compact(row, from_prefetch=True)

    def list_entries(self, query: str = "", limit: int = 30, offset: int = 0) -> tuple[int, list[dict[str, Any]]]:
        conn = self._connect_ro()
        if conn is None:
            return 0, []
        q = str(query or "").strip()
        limit = max(1, min(100, int(limit)))
        offset = max(0, int(offset))
        try:
            if q:
                like = f"%{q}%"
                total = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM memes WHERE title LIKE ? OR tags LIKE ? OR summary LIKE ? OR aliases LIKE ?",
                        (like, like, like, like),
                    ).fetchone()["n"]
                )
                rows = conn.execute(
                    "SELECT title, tags, usage, origin, summary, aliases FROM memes "
                    "WHERE title LIKE ? OR tags LIKE ? OR summary LIKE ? OR aliases LIKE ? ORDER BY title LIMIT ? OFFSET ?",
                    (like, like, like, like, limit, offset),
                ).fetchall()
            else:
                total = int(conn.execute("SELECT COUNT(*) AS n FROM memes").fetchone()["n"])
                rows = conn.execute(
                    "SELECT title, tags, usage, origin, summary, aliases FROM memes ORDER BY title LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            return total, [dict(r) for r in rows]
        finally:
            conn.close()

    def get_entry(self, title: str) -> dict[str, Any] | None:
        conn = self._connect_ro()
        if conn is None:
            return None
        try:
            row = conn.execute("SELECT * FROM memes WHERE title = ?", (title.strip(),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def save_entry(self, payload: dict[str, Any]) -> dict[str, Any]:
        title = str(payload.get("title") or "").strip()
        if not title or len(title) > 60:
            raise ValueError("词条名不能为空且不超过 60 字")
        old_title = str(payload.get("old_title") or "").strip()
        db_file = self._ensure_writable_db()
        if db_file is None:
            raise RuntimeError("词库不可写")
        with sqlite3.connect(str(db_file)) as conn:
            conn.row_factory = sqlite3.Row
            rename = bool(old_title and old_title != title)
            existing = conn.execute("SELECT * FROM memes WHERE title = ?", (old_title if rename else title,)).fetchone()
            if rename and not existing:
                raise LookupError("原词条不存在")
            if rename and conn.execute("SELECT title FROM memes WHERE title = ?", (title,)).fetchone():
                raise ValueError(f"已存在「{title}」")
            aliases = str(payload.get("aliases") if "aliases" in payload else (existing["aliases"] if existing else "") or "")
            other = str(payload.get("other") if "other" in payload else (existing["other"] if existing else "") or "")
            slug = str(payload.get("slug") or (existing["slug"] if existing and existing["slug"] else title))
            tags = str(payload.get("tags") or "")
            usage = str(payload.get("usage") or "")
            origin = str(payload.get("origin") or "")
            summary = str(payload.get("summary") or "")
            if rename:
                conn.execute(
                    "UPDATE memes SET title=?, slug=?, tags=?, usage=?, origin=?, other=?, summary=?, aliases=? WHERE title=?",
                    (title, slug, tags, usage, origin, other, summary, aliases, old_title),
                )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO memes (title, slug, tags, usage, origin, other, summary, aliases) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (title, slug, tags, usage, origin, other, summary, aliases),
                )
            conn.commit()
        return self.get_entry(title) or {"title": title}

    def delete_entry(self, title: str) -> bool:
        t = str(title or "").strip()
        if not t:
            return False
        db_file = self._ensure_writable_db()
        if db_file is None:
            return False
        with sqlite3.connect(str(db_file)) as conn:
            cur = conn.execute("DELETE FROM memes WHERE title = ?", (t,))
            conn.commit()
            return cur.rowcount > 0

    @staticmethod
    def _validate_official_db(path: Path) -> tuple[list[tuple[Any, ...]], dict[str, str]]:
        with path.open("rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                raise ValueError("下载内容不是 SQLite 数据库")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            check = conn.execute("PRAGMA quick_check").fetchone()
            if not check or str(check[0]).lower() != "ok":
                raise ValueError("官方词库完整性检查失败")
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(memes)")}
            missing = [name for name in _MEMEWIKI_COLUMNS if name not in columns]
            if missing:
                raise ValueError(f"官方词库表结构不兼容（缺少 {', '.join(missing)}）")
            rows = [
                tuple(row)
                for row in conn.execute(
                    "SELECT title,slug,tags,usage,origin,other,summary,aliases FROM memes"
                )
            ]
            if not rows or any(not str(row[0] or "").strip() for row in rows):
                raise ValueError("官方词库为空或存在空标题")
            meta: dict[str, str] = {}
            try:
                meta = {str(row[0]): str(row[1] or "") for row in conn.execute("SELECT key,value FROM meta")}
            except sqlite3.Error:
                pass
            return rows, meta
        finally:
            conn.close()

    def _backup_local_db(self, db_file: Path) -> Path:
        backup = self.data_dir / f"memes.db.bak-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        try:
            with sqlite3.connect(str(db_file), timeout=30) as src, sqlite3.connect(str(backup)) as dst:
                src.backup(dst)
        except Exception:
            backup.unlink(missing_ok=True)
            raise
        return backup

    def _prune_backups(self, keep: int = 5) -> None:
        try:
            backups = sorted(
                self.data_dir.glob("memes.db.bak-*"),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for old in backups[max(1, int(keep)):]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def _official_proxy_url(self) -> str:
        surf = getattr(getattr(self.config.app, "plugins", None), "surf", None)
        return str(getattr(surf, "proxy_url", "") or "").strip()

    async def _download_official_db(self) -> bytes:
        def _validate(candidate: str) -> tuple[bool, str]:
            try:
                parsed = urlparse(candidate)
            except Exception:
                return False, "official_source_invalid_url"
            if parsed.scheme != "https" or (parsed.hostname or "").lower() not in _OFFICIAL_DB_HOSTS:
                return False, "official_source_host_not_allowed"
            return safe_http.validate_public_url(candidate, None)

        errors: list[str] = []
        for url, extra_headers in _OFFICIAL_DB_SOURCES:
            headers = {"User-Agent": "SoulFlow-MemeWiki-Updater/1.0", **extra_headers}
            try:
                result = await safe_http.fetch(
                    url,
                    client_factory=lambda timeout: async_client(timeout=timeout, proxy_url=self._official_proxy_url()),
                    headers=headers,
                    timeout=60.0,
                    max_bytes=_OFFICIAL_DB_MAX_BYTES,
                    validate=_validate,
                )
            except Exception as exc:
                errors.append(type(exc).__name__)
                continue
            body = result.get("body") if isinstance(result, dict) else b""
            if result.get("ok") and isinstance(body, (bytes, bytearray)) and body:
                return bytes(body)
            errors.append(str(result.get("error") or "download_failed"))
        raise RuntimeError("; ".join(dict.fromkeys(errors))[:160] or "download_failed")

    async def pull_official_update(self) -> dict[str, Any]:
        """Download the upstream GitHub memes.db, then run SQLite work off the event loop."""
        async with self._update_lock:
            try:
                raw = await self._download_official_db()
            except Exception as exc:
                return {"ok": False, "error": f"下载官方词库失败：{str(exc)[:160]}"}
            return await asyncio.to_thread(self._apply_official_update, raw)

    def _apply_official_update(self, raw: bytes) -> dict[str, Any]:
        """Blocking validation/backup/merge body, always called via asyncio.to_thread."""
        tmp = self.data_dir / f".official-memes-{uuid.uuid4().hex}.db"
        try:
            tmp.write_bytes(raw)
            rows, official_meta = self._validate_official_db(tmp)
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": f"官方词库校验失败：{str(exc)[:160]}"}
        try:
            db_file = self._ensure_writable_db()
            if db_file is None:
                raise RuntimeError("本地词库不可写")
            with sqlite3.connect(str(db_file), timeout=30) as conn:
                existing = {str(row[0]) for row in conn.execute("SELECT title FROM memes")}
            official_titles = {str(row[0]) for row in rows}
            added = len(official_titles - existing)
            updated = len(official_titles & existing)
            local_only = len(existing - official_titles)
            total = len(existing | official_titles)
            backup = self._backup_local_db(db_file)
            with sqlite3.connect(str(db_file), timeout=30) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    "INSERT OR REPLACE INTO memes "
                    "(title,slug,tags,usage,origin,other,summary,aliases) VALUES (?,?,?,?,?,?,?,?)",
                    rows,
                )
                conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                meta_rows = [
                    ("count", str(total)),
                    ("source", f"github:{_OFFICIAL_REPO}/data/memes.db"),
                    ("updated_at", time.strftime("%Y-%m-%d %H:%M:%S")),
                ]
                if official_meta.get("built_at"):
                    meta_rows.append(("built_at", official_meta["built_at"]))
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key,value) VALUES (?,?)", meta_rows,
                )
                conn.commit()
            self._prune_backups()
            return {
                "ok": True,
                "added": added,
                "updated": updated,
                "local_only": local_only,
                "total": total,
                "built_at": official_meta.get("built_at") or "",
                "backup": backup.name,
            }
        except Exception as exc:
            return {"ok": False, "error": f"写入本地词库失败：{str(exc)[:160]}"}
        finally:
            tmp.unlink(missing_ok=True)
    def _read_feedback(self) -> dict[str, Any]:
        if self.feedback_path.exists():
            try:
                data = json.loads(self.feedback_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {"credential": None, "submissions": [], "instance_id": ""}

    def _write_feedback(self, data: dict[str, Any]) -> None:
        self.feedback_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    async def claim_feedback_credential(self) -> dict[str, Any]:
        cfg = self.config.app.plugins.memewiki
        contact = str(cfg.feedback_contact or "").strip()
        if not contact:
            return {"ok": False, "error": "先填写联系方式（仅用于向 cnmeme.wiki 领凭证，不公开）"}
        fb = self._read_feedback()
        if not fb.get("instance_id"):
            fb["instance_id"] = "sf-" + uuid.uuid4().hex[:8]
        async with async_client(timeout=20.0, headers={"user-agent": "CNMemeWikiPlugin/1.0"}) as cli:
            r = await cli.post(
                f"{_CNMEME_INTEGRATIONS_BASE}/clients",
                json={
                    "platform": "dsh",
                    "client_id": fb["instance_id"],
                    "name": (cfg.submit_nickname or "SoulFlow").strip()[:40] or "SoulFlow",
                    "contact": contact[:200],
                    "plugin_name": "dsh-memewiki",
                    "plugin_version": "0.1.20",
                    "homepage": "https://github.com/thawline/dsh-memewiki",
                },
            )
        if r.status_code != 201:
            return {"ok": False, "error": f"领凭证失败 HTTP {r.status_code}"}
        data = r.json()
        fb["credential"] = {
            "token": data.get("token", ""),
            "client_id": data.get("client_id", fb["instance_id"]),
            "expires_at": data.get("expires_at", ""),
            "claimed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._write_feedback(fb)
        return {"ok": True, "expires_at": fb["credential"]["expires_at"]}

    async def submit_feedback(
        self,
        *,
        title: str,
        addition: str,
        reason: str,
        section: str = "用法",
    ) -> dict[str, Any]:
        fb = self._read_feedback()
        cred = fb.get("credential") or {}
        if not cred.get("token"):
            return {"ok": False, "error": "还没连接梗维基（可先在插件页填联系方式领凭证）"}
        row = self.get_entry(title.strip())
        if not row:
            return {"ok": False, "error": f"词库里没有「{title}」（标题要精确匹配）"}
        slug = str(row.get("slug") or "").strip()
        if not slug:
            return {"ok": False, "error": "该词条缺少 slug，暂不支持在线提交"}
        async with async_client(timeout=20.0, headers={"user-agent": "CNMemeWikiPlugin/1.0"}) as cli:
            orig_resp = await cli.get(f"{_CNMEME_PUBLIC_MEME_URL}{slug}")
            if orig_resp.status_code != 200:
                return {"ok": False, "error": "拉不到梗维基原文，无法追加"}
            orig_data = orig_resp.json()
            item = orig_data.get("item") if isinstance(orig_data, dict) and isinstance(orig_data.get("item"), dict) else orig_data
            orig_md = _html_to_markdown(str((item or {}).get("content_html") or ""))
            new_md = _append_section(orig_md, section.strip() or "用法", addition.strip())[:20000]
            sub_resp = await cli.post(
                f"{_CNMEME_INTEGRATIONS_BASE}/entry-requests",
                headers={
                    "authorization": f"Bearer {cred['token']}",
                    "idempotency-key": f"sf-{int(time.time()*1000)}-{uuid.uuid4().hex[:6]}",
                },
                json={
                    "kind": "edit",
                    "entry_slug": slug,
                    "changes": {"content_md": new_md},
                    "reason": reason.strip()[:2000],
                },
            )
        if sub_resp.status_code != 202:
            if sub_resp.status_code == 401:
                fb["credential"] = None
                self._write_feedback(fb)
                return {"ok": False, "error": "凭证已过期，需要重新连接梗维基"}
            return {"ok": False, "error": f"提交失败 HTTP {sub_resp.status_code}"}
        res_data = sub_resp.json()
        rec = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "title": title.strip(),
            "request_id": res_data.get("request_id", ""),
            "status": res_data.get("status", "queued"),
        }
        fb["submissions"] = [rec, *(fb.get("submissions") or [])][:50]
        self._write_feedback(fb)
        return {"ok": True, **rec}


def register_memewiki_tools(
    registry: ToolRegistry,
    *,
    config: ConfigManager,
    service: MemeWikiService,
) -> None:
    def _enabled() -> bool:
        return bool(config.app.plugins.memewiki.enabled)

    async def handle_search_meme_wiki(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()
        if not q:
            return {"ok": False, "error": "请传入要查的梗或黑话关键词"}
        row = service.lookup(q)
        if not row:
            return {
                "ok": True,
                "found": False,
                "message": (
                    f"没查到「{q}」。如果是B站/贴吧视觉梗图（像图上带文案），可以顺手调 bili_search 搜图上那句文案再看评论区；"
                    "真没听过就直说没听过，嘴上别提“词库/百科”。"
                ),
            }
        return {
            "ok": True,
            "found": True,
            "title": row["title"],
            "entry": service.format_entry_compact(row, from_prefetch=False),
        }

    async def handle_feedback_meme_wiki(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        title = str(args.get("title") or "").strip()
        addition = str(args.get("addition") or "").strip()
        reason = str(args.get("reason") or "").strip()
        section = str(args.get("section") or "用法").strip() or "用法"
        if not title or not addition or not reason:
            return {"ok": False, "error": "title / addition / reason 都不能为空"}
        return await service.submit_feedback(title=title, addition=addition, reason=reason, section=section)

    registry.register(
        ToolSpec(
            name="search_meme_wiki",
            description="查本地梗百科（网络热词/黑话/缩写）。",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            handler=handle_search_meme_wiki,
            category="memewiki",
            is_enabled=_enabled,
            autonomy_deferred=True,
            read_only=True,
            public_safe=True,
        )
    )
    registry.register(
        ToolSpec(
            name="feedback_meme_wiki",
            description="仅在对方明确同意后，向梗维基补充词条说明。",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "addition": {"type": "string"},
                    "reason": {"type": "string"},
                    "section": {"type": "string"},
                },
                "required": ["title", "addition", "reason"],
            },
            handler=handle_feedback_meme_wiki,
            category="memewiki",
            is_enabled=_enabled,
            context_filter=lambda c: c.chat_type != "group",
            deferred=True,
        )
    )
