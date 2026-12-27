"""P2A: 连续内在意识流（Day Stream）——24 小时滚动的工作意识，全程零 LLM。

设计约束（与 SPEC-P2A 对齐）：
1. **零额外模型调用**：条目全部来自已有产物（自主探索的 thought、B 站观后摘要、社交反馈分数），
   这里只做确定性过滤 + 落盘 + 渲染。
2. **硬隐私防火墙**：私聊 / 网页私下对话 / 疑似密钥 / 裸长数字 ID 一律拒绝入库，
   因为这份文件会被注入到「可能产出公开群发言」的提示词里。
3. **单进程内天然串行**：append 是同步函数（内部无 await），所以同一个事件循环里
   任何两个协程都不可能在它中间交错，不需要额外加锁；落盘走 tmp + os.replace 原子替换。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .thread_graph import escape_xml_delimiters

DAY_STREAM_VERSION = 1
DEFAULT_TTL_HOURS = 24.0
DEFAULT_MAX_ITEMS = 6
MAX_TEXT_CHARS = 90
MAX_TAGS = 5
MIN_TAG_CHARS = 2
MAX_TAG_CHARS = 12
MAX_INTEREST_KEYWORDS = 40
DEDUP_JACCARD = 0.55

# 类型 -> 中文标签（渲染用）
KIND_LABELS: dict[str, str] = {
    "explore": "独处所见",
    "bili": "刚看完视频",
    "social": "群聊余温",
    "incubate": "静心想到",
    "thought": "随想",
}
ALLOWED_KINDS: tuple[str, ...] = tuple(KIND_LABELS.keys())

# 硬隐私模式：命中任意一条直接拒绝
_PRIVATE_TEXT_RE = re.compile(r"私聊|悄悄告诉|别告诉别人|保密|主人私下|只跟你说")
_SECRET_RE = re.compile(r"sk-[a-zA-Z0-9]{12,}|console_token|Bearer\s+[A-Za-z0-9._-]{12,}")
# 裸长数字 ID：连续 8 位以上纯数字（年份 2026、86亿、54秒 都不受影响）
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{8,}(?!\d)")

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#._-]{1,15}")
_INTEREST_SECTION_RE = re.compile(r"兴趣|爱好|关注|喜欢|在乎|着迷")

# 通用停用词：只挡「一定不是话题」的词，宁可漏挡也别把真实兴趣挡掉
_ZH_STOPWORDS: frozenset[str] = frozenset(
    "今天 昨天 明天 现在 刚才 刚刚 最近 时候 时间 东西 事情 一个 一下 一点 有点 一些 "
    "我们 你们 他们 她们 它们 自己 别人 大家 人家 这个 那个 这些 那些 这种 那种 这里 那里 "
    "什么 怎么 为什么 怎样 多少 哪儿 哪里 哪个 如何 是否 可以 可能 应该 需要 觉得 感觉 知道 "
    "其实 就是 还是 但是 因为 所以 而且 然后 虽然 如果 只是 已经 没有 不是 不会 不能 不要 "
    "这样 那样 一样 真的 确实 特别 非常 比较 一直 出来 起来 下来 上去 进来 出去 "
    "看到 看着 说的 说了 变得 让我 给我 跟你 和我 和他 和她 在我 在你 在他 "
    "的话 一边 之后 之前 于是 不过 反正 大概 好像 似乎 以为 认为 有点".split()
)
_EN_STOPWORDS: frozenset[str] = frozenset(
    "the and for are but not you all any can had her was one our out day get has him his how man "
    "new now old see two way who boy did its let put say she too use that with have this will your "
    "from they know want been good much some time very when come here just like long make many more "
    "only over such take than them well were what about would there their which could other after".split()
)


# ---------------------------------------------------------------- 纯函数工具


def _norm_text(text: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """压缩所有空白（含换行）并截断到 limit 个字符。"""
    s = " ".join(str(text or "").split()).strip()
    return s[: max(1, int(limit))]


def _norm_chars(text: Any) -> str:
    return "".join(
        ch for ch in str(text or "") if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"
    ).lower()


def _bigrams(text: Any) -> set[str]:
    clean = _norm_chars(text)
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i : i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _clean_tags(tags: Any) -> list[str]:
    """最多 5 个 2~12 字短词，去重保序。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in list(tags or []):
        tag = _norm_text(raw, limit=MAX_TAG_CHARS)
        if not (MIN_TAG_CHARS <= len(tag) <= MAX_TAG_CHARS):
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
        if len(out) >= MAX_TAGS:
            break
    return out


from app.memory.scopes import scope_is_private


def is_public_safe_entry(
    text: str,
    *,
    source_stream: str = "",
    visibility: str = "public_safe",
    kind: str = "",
    tags: list[str] | None = None,
) -> bool:
    """硬隐私防火墙：任何一条不过，这条意识就绝不能进 day_stream。

    这份文件会被塞进「可能产出公开群发言」的提示词里，所以宁可错杀不可放过：
    1. visibility 不是 public_safe 直接拒绝；
    2. 来源是任何平台的私聊（*:private:*）直接拒绝；
    3. 来源是网页主窗口（web:main）且不是独处探索（explore）直接拒绝；
    4. 正文命中 私聊措辞 / 密钥令牌 / 裸 8 位以上数字 ID 直接拒绝。
    """
    if str(visibility or "").strip() != "public_safe":
        return False
    src = str(source_stream or "").strip()
    if scope_is_private(src):
        return False
    if src == "web:main" and str(kind or "").strip() not in ("explore",):
        return False
    body = _norm_text(text, limit=100_000)
    if not body:
        return False
    if _PRIVATE_TEXT_RE.search(body):
        return False
    if _SECRET_RE.search(body):
        return False
    if _LONG_DIGITS_RE.search(body):
        return False
    for tg in tags or []:
        t = _norm_text(tg, limit=64)
        if t and (_PRIVATE_TEXT_RE.search(t) or _SECRET_RE.search(t) or _LONG_DIGITS_RE.search(t)):
            return False
    return True


def _extract_words(text: str, *, cap: int = 24) -> list[str]:
    """从一段中文/英文文本里抽 2~6 字的实词候选（纯规则，无词典）。"""
    out: list[str] = []
    seen: set[str] = set()
    s = str(text or "")
    for m in _ASCII_WORD_RE.finditer(s):
        w = m.group(0).strip()
        if len(w) < 2 or w.lower() in _EN_STOPWORDS or w.isdigit():
            continue
        key = w.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
        if len(out) >= cap:
            return out
    for run in _CJK_RUN_RE.findall(s):
        # 短片段整段就是候选词；长句按 2 字窗口切（中文实词以双字为主），
        # 否则「短剧成本砍九成」这种跨词长片段会占满名额又几乎不可能命中。
        cands = [run] if 2 <= len(run) <= 6 else [run[i : i + 2] for i in range(len(run) - 1)]
        for w in cands:
            if not (2 <= len(w) <= 6) or w in _ZH_STOPWORDS:
                continue
            if w in seen:
                continue
            seen.add(w)
            out.append(w)
            if len(out) >= cap:
                return out
    return out


# ---------------------------------------------------------------- 存储


class DayStreamStore:
    """<vault>/self/day_stream.json 的读写门面（最多 6 条、24 小时滚动）。"""

    def __init__(self, vault_root: Path) -> None:
        self.path = Path(vault_root) / "self" / "day_stream.json"
        self._entries: list[dict[str, Any]] = []
        self._load()

    # ---------------------------------------------------------- 磁盘 IO

    def _load(self) -> None:
        self._entries = []
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            # 坏文件留档改名，绝不让下一次 _save() 用空状态把它直接覆盖掉
            try:
                from app.config import quarantine_broken_file

                quarantine_broken_file(self.path)
            except Exception:
                pass
            return
        rows = raw.get("entries") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            return
        for row in rows:
            entry = self._sanitize_row(row)
            if entry is not None:
                self._entries.append(entry)
        self._entries.sort(key=lambda e: int(e.get("ts") or 0), reverse=True)
        del self._entries[DEFAULT_MAX_ITEMS :]

    @staticmethod
    def _sanitize_row(row: Any) -> dict[str, Any] | None:
        """读盘时二次过防火墙：手改过的文件也不能把隐私内容带进提示词。"""
        if not isinstance(row, dict):
            return None
        eid = str(row.get("id") or "").strip()
        kind = str(row.get("kind") or "").strip()
        if not eid or kind not in ALLOWED_KINDS:
            return None
        try:
            ts = int(row.get("ts") or 0)
        except Exception:
            return None
        if ts <= 0:
            return None
        text = _norm_text(row.get("text"))
        clean_tags = _clean_tags(row.get("tags"))
        if not is_public_safe_entry(
            text,
            source_stream=str(row.get("source_stream") or ""),
            visibility=str(row.get("visibility") or "public_safe"),
            kind=kind,
            tags=clean_tags,
        ):
            return None
        return {
            "id": eid,
            "ts": ts,
            "kind": kind,
            "text": text,
            "tags": clean_tags,
            "visibility": "public_safe",
            "source_stream": str(row.get("source_stream") or ""),
        }

    def _save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": DAY_STREAM_VERSION, "entries": list(self._entries)}
            tmp = self.path.with_name(self.path.name + ".tmp." + str(os.getpid()))
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except Exception:
            return False

    # ---------------------------------------------------------- 滚动淘汰

    def prune(
        self,
        now_ms: int | None = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> list[dict[str, Any]]:
        """清掉超过 ttl 的条目、只留最新 max_items 条；返回留下来的条目（不落盘）。"""
        return self._trim(now_ms=now_ms, ttl_hours=ttl_hours, max_items=max_items)

    def _trim(
        self,
        *,
        now_ms: int | None = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> list[dict[str, Any]]:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        floor = now - int(max(0.0, float(ttl_hours)) * 3_600_000)
        kept = [e for e in self._entries if int(e.get("ts") or 0) >= floor]
        kept.sort(key=lambda e: int(e.get("ts") or 0), reverse=True)
        kept = kept[: max(0, int(max_items))]
        self._entries = kept
        return [dict(e) for e in kept]

    # ---------------------------------------------------------- 写入

    def append(
        self,
        *,
        kind: str,
        text: str,
        tags: list[str] | None = None,
        source_stream: str = "autonomy:self",
        visibility: str = "public_safe",
        now_ms: int | None = None,
    ) -> dict[str, Any] | None:
        """过防火墙 -> 24h 去重刷新 -> 裁剪落盘。不通过防火墙就返回 None（绝不抛异常）。"""
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        k = str(kind or "").strip()
        if k not in ALLOWED_KINDS:
            k = "thought"
        body = _norm_text(text)
        clean_tags = _clean_tags(tags)
        if not is_public_safe_entry(
            body, source_stream=source_stream, visibility=visibility, kind=k, tags=clean_tags
        ):
            return None
        self._trim(now_ms=now)
        new_bg = _bigrams(body)
        for entry in self._entries:
            if _jaccard(new_bg, _bigrams(str(entry.get("text") or ""))) >= DEDUP_JACCARD:
                # 相似就原地刷新：同一件事想到第二遍，不该在意识流里出现两行
                entry["ts"] = now
                entry["text"] = body
                entry["tags"] = clean_tags
                self._trim(now_ms=now)
                self._save()
                return dict(entry)
        entry = {
            "id": "ds_" + uuid.uuid4().hex[:8],
            "ts": now,
            "kind": k,
            "text": body,
            "tags": clean_tags,
            "visibility": "public_safe",
            "source_stream": str(source_stream or "autonomy:self"),
        }
        self._entries.append(entry)
        self._trim(now_ms=now)
        self._save()
        return dict(entry)

    def delete(self, entry_id: str) -> bool:
        eid = str(entry_id or "").strip()
        if not eid:
            return False
        kept = [e for e in self._entries if str(e.get("id") or "") != eid]
        if len(kept) == len(self._entries):
            return False
        self._entries = kept
        self._save()
        return True

    # ---------------------------------------------------------- 读取

    def list_active(
        self, now_ms: int | None = None, limit: int = DEFAULT_MAX_ITEMS
    ) -> list[dict[str, Any]]:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        floor = now - int(DEFAULT_TTL_HOURS * 3_600_000)
        rows = [e for e in self._entries if int(e.get("ts") or 0) >= floor]
        rows.sort(key=lambda e: int(e.get("ts") or 0), reverse=True)
        return [dict(e) for e in rows[: max(0, int(limit))]]

    # ---------------------------------------------------------- 渲染

    def render_prompt_block(
        self,
        now_ms: int | None = None,
        *,
        max_items: int = 4,
        max_chars: int = 260,
        source_filter: Callable[[str], bool] | None = None,
    ) -> str:
        """渲染成 <context> / autonomy 里的极精简块；没有有效条目时返回空串。"""
        items = self.list_active(
            now_ms=now_ms,
            limit=max_items if source_filter is None else DEFAULT_MAX_ITEMS,
        )
        if source_filter is not None:
            items = [e for e in items if source_filter(str(e.get("source_stream") or ""))][:max_items]
        if not items:
            return ""
        header = (
            "【今天挂在心上的事（你的内在生活流，不是播报任务；"
            "闲聊被问「干嘛呢」或话题碰巧沾边时自然带一句，没沾边绝不硬插）】"
        )
        lines: list[str] = [header]
        used = len(header)
        for entry in items:
            ts = int(entry.get("ts") or 0)
            try:
                stamp = datetime.fromtimestamp(ts / 1000).strftime("%H:%M")
            except Exception:
                stamp = "--:--"
            label = KIND_LABELS.get(str(entry.get("kind") or ""), "随想")
            body = escape_xml_delimiters(str(entry.get("text") or ""))
            line = "- [" + stamp + " · " + label + "] " + body
            if used + len(line) + 1 > int(max_chars):
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines) if len(lines) > 1 else ""

    def extract_interest_keywords(
        self, self_model_text: str = "", now_ms: int | None = None
    ) -> list[str]:
        """合并「SELF.md 兴趣段 + day_stream 标签 + 正文实词」，去重最多 40 个。

        顺序即优先级：SELF.md 兴趣段落最能代表「我关心什么」，其次是人工打过的 tags。
        """
        out: list[str] = []
        seen: set[str] = set()

        def _add(word: str) -> None:
            w = _norm_text(word, limit=MAX_TAG_CHARS)
            if len(w) < 2 or w in _ZH_STOPWORDS or w.lower() in _EN_STOPWORDS:
                return
            key = w.lower()
            if key in seen or len(out) >= MAX_INTEREST_KEYWORDS:
                return
            seen.add(key)
            out.append(w)

        for line in str(self_model_text or "").splitlines():
            if not _INTEREST_SECTION_RE.search(line):
                continue
            for w in _extract_words(line, cap=12):
                _add(w)

        for entry in self.list_active(now_ms=now_ms, limit=DEFAULT_MAX_ITEMS):
            for tag in entry.get("tags") or []:
                _add(str(tag))
            for w in _extract_words(str(entry.get("text") or ""), cap=10):
                _add(w)

        for w in _extract_words(str(self_model_text or ""), cap=16):
            _add(w)
        return out[:MAX_INTEREST_KEYWORDS]
