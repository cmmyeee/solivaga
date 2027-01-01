from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import copy
import hashlib
import json
import re
import time
import uuid
from typing import Any

from app.memory.compaction import estimate_text_tokens


_IMAGE_STUB_TEXT = "[历史附图已看过，为省流此处略去原图]"
_TOOL_IMG_STUB_TEXT = "[历史工具附图已看过，此处略去原图]"
_TOOL_NAME_RE = re.compile(r"<<UNTRUSTED_TOOL_DATA\s+name=([^\s>]+)>>")
_IMG_ID_RE = re.compile(r"#(img_[0-9a-f]{8,16})")
_MAX_RETAINED_IMAGE_URL_CHARS = 600_000
_MAX_RETAINED_MSG_IMAGE_CHARS = 1_600_000
MAX_HOT_DELTA_PASSIVE_RECALLS = 4


def hash_system_prompt(system_content: str) -> str:
    return hashlib.sha256(str(system_content or "").encode("utf-8")).hexdigest()[:16]


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    """Fast, safe token estimate for an OpenAI/DeepSeek chat message dict."""
    total = 8
    content = msg.get("content")
    if isinstance(content, str):
        total += estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                total += estimate_text_tokens(str(part.get("text") or ""))
            elif ptype == "image_url":
                # Multimodal vision tile budget approximation
                total += 600
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            total += estimate_text_tokens(str(fn.get("name") or ""))
            total += estimate_text_tokens(str(fn.get("arguments") or ""))
            total += 10
    return total


def _lookup_image_summary(image_id: str, lookup: Callable[[str], str] | Mapping[str, str] | None) -> str:
    """Best-effort one-line summary lookup, bounded to 90 chars for hot-history stubs."""
    if lookup is None:
        return ""
    try:
        raw = lookup(image_id) if callable(lookup) else lookup.get(image_id, "")
    except Exception:
        return ""
    if not raw:
        return ""
    text = " ".join(str(raw).split())
    if len(text) > 90:
        text = text[:89].rstrip() + "…"
    return text


def _count_image_url_parts(msg: dict[str, Any]) -> int:
    content = msg.get("content")
    if not isinstance(content, list):
        return 0
    count = 0
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            continue
        image = part.get("image_url")
        if isinstance(image, dict) and str(image.get("url") or "").strip():
            count += 1
    return count


def _images_within_retain_byte_budget(msg: dict[str, Any]) -> bool:
    """Whether a user message is safe to keep natively in the hot-window history."""
    if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
        return False
    total = 0
    valid = 0
    for part in msg["content"]:
        if not isinstance(part, dict) or part.get("type") != "image_url":
            continue
        image = part.get("image_url")
        url = str(image.get("url") or "").strip() if isinstance(image, dict) else ""
        if not url or len(url) > _MAX_RETAINED_IMAGE_URL_CHARS:
            return False
        total += len(url)
        if total > _MAX_RETAINED_MSG_IMAGE_CHARS:
            return False
        valid += 1
    return valid > 0


def _extract_image_ids_from_msg(msg: dict[str, Any]) -> list[str]:
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    out: list[str] = []
    for part in content:
        if not isinstance(part, dict) or part.get("type") != "text":
            continue
        for iid in _IMG_ID_RE.findall(str(part.get("text") or "")):
            if iid not in out:
                out.append(iid)
    return out


def _image_ids_in_msg_order(msg: dict[str, Any]) -> list[str]:
    """按 image_url part 的出现顺序取它紧邻上文锚点里的 #img_xxx（取不到给空串）。"""
    content = msg.get("content")
    if not isinstance(content, list):
        return []
    out: list[str] = []
    last_text = ""
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text":
            last_text = str(part.get("text") or "")
        elif ptype == "image_url":
            ids = _IMG_ID_RE.findall(last_text)
            out.append(ids[-1] if ids else "")
    return out


def _downgrade_stub_text(
    ids: list[str],
    image_summary_lookup: Callable[[str], str] | Mapping[str, str] | None = None,
) -> str:
    """本轮被降级为轻存根的图片说明（commit 时一次性写入，之后永不改写旧轮字节）。"""
    stub_items: list[str] = []
    for iid in ids[:4]:
        cap = _lookup_image_summary(iid, image_summary_lookup) if iid else ""
        stub_items.append(f"#{iid}({cap})" if (iid and cap) else (f"#{iid}" if iid else ""))
    tag = "；".join(x for x in stub_items if x)
    if not tag:
        return _IMAGE_STUB_TEXT
    return (
        f"[历史附图 {tag} 已看过，为省流略去原图；看清小字/细节调 vision_read，"
        "查梗图含义/认脸/出处调 search_image（query 留空最准）]"
    )


def sanitize_message_for_hot_history(
    msg: dict[str, Any],
    *,
    tool_commit_max_chars: int = 0,
    image_summary_lookup: Callable[[str], str] | Mapping[str, str] | None = None,
    keep_images: bool = False,
    keep_image_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Normalize a committed turn message for multi-turn storage:
    1. Strip DeepSeek intra-turn `reasoning_content` (official multi-turn rule).
    2. With `keep_images=True`, retain clean user `image_url` parts inside the byte budget; otherwise downgrade
       them to lightweight text stubs so older images aren't resent every turn.
    3. Optionally compact oversized `role=tool` outputs ONCE at commit time so subsequent turns stay lean
       and never mutate earlier prefix bytes mid-session.
    4. Keep standard OpenAI/DeepSeek fields only (`role`, `content`, `tool_calls`, `tool_call_id`).
    """
    role = str(msg.get("role") or "user")
    out: dict[str, Any] = {"role": role}
    content = msg.get("content")
    if isinstance(content, list):
        _keep_nonempty_set = (
            {str(x).strip() for x in keep_image_ids if str(x).strip()}
            if keep_image_ids is not None
            else None
        )
        _selective = role == "user" and bool(_keep_nonempty_set)
        _keep_all = (
            bool(keep_images)
            and keep_image_ids is None
            and role == "user"
            and _images_within_retain_byte_budget(msg)
        )
        if _selective or _keep_all:
            _within_budget = _images_within_retain_byte_budget(msg)
            _keep_set: set[str] | None = None if _keep_all else _keep_nonempty_set
            clean_parts: list[dict[str, Any]] = []
            _dropped: list[str] = []
            _kept_any_img = False
            _last_text = ""
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    text = str(part.get("text") or "")
                    if text:
                        clean_parts.append({"type": "text", "text": text})
                    _last_text = text
                elif ptype == "image_url":
                    image = part.get("image_url")
                    if not isinstance(image, dict):
                        continue
                    url = str(image.get("url") or "").strip()
                    if not url:
                        continue
                    _ids = _IMG_ID_RE.findall(_last_text)
                    _iid = _ids[-1] if _ids else ""
                    _keep = _within_budget and (_keep_set is None or (_iid and _iid in _keep_set))
                    if not _keep:
                        _dropped.append(_iid)
                        continue
                    clean_image: dict[str, Any] = {"url": url}
                    if isinstance(image.get("detail"), str):
                        clean_image["detail"] = image["detail"]
                    clean_parts.append({"type": "image_url", "image_url": clean_image})
                    _kept_any_img = True
            if _dropped:
                clean_parts.append(
                    {"type": "text", "text": _downgrade_stub_text(_dropped, image_summary_lookup)}
                )
            if not _kept_any_img:
                out["content"] = "\n".join(
                    str(p.get("text") or "").strip()
                    for p in clean_parts
                    if p.get("type") == "text" and str(p.get("text") or "").strip()
                )
            else:
                out["content"] = clean_parts or ""
        else:
            text_chunks: list[str] = []
            had_img = False
            seen_img_ids: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    t = str(part.get("text") or "").strip()
                    if t:
                        text_chunks.append(t)
                        for iid in _IMG_ID_RE.findall(t):
                            if iid not in seen_img_ids:
                                seen_img_ids.append(iid)
                elif ptype == "image_url":
                    had_img = True
            if had_img:
                if role == "tool":
                    text_chunks.append(_TOOL_IMG_STUB_TEXT)
                elif seen_img_ids:
                    text_chunks.append(_downgrade_stub_text(seen_img_ids, image_summary_lookup))
                else:
                    text_chunks.append(_IMAGE_STUB_TEXT)
            out["content"] = "\n".join(text_chunks)
    else:
        out["content"] = str(content or "")

    if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
        clean_tcs: list[dict[str, Any]] = []
        for tc in msg["tool_calls"]:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            clean_tcs.append(
                {
                    "id": str(tc.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name") or ""),
                        "arguments": str(fn.get("arguments") or "{}"),
                    },
                }
            )
        if clean_tcs:
            out["tool_calls"] = clean_tcs
    if role == "tool" and msg.get("tool_call_id"):
        out["tool_call_id"] = str(msg["tool_call_id"])
    if role == "tool" and tool_commit_max_chars > 0:
        raw_t = str(out.get("content") or "")
        if len(raw_t) > tool_commit_max_chars and not raw_t.startswith("[旧工具结果已微压缩:"):
            keep_head = max(400, min(1200, tool_commit_max_chars // 2))
            out["content"] = _compact_tool_text(raw_t, max_preview=keep_head)
    return out


def _compact_tool_text(raw: str, max_preview: int = 150) -> str:
    txt = str(raw or "")
    m = _TOOL_NAME_RE.search(txt)
    tname = m.group(1) if m else "tool"
    body = _TOOL_NAME_RE.sub("", txt).replace("<<END_UNTRUSTED_TOOL_DATA>>", "").strip()
    one_line = " ".join(body.split())
    preview = one_line[:max_preview] + ("..." if len(one_line) > max_preview else "")
    return f"[旧工具结果已微压缩: {tname} · 原 {len(txt)} 字] {preview}"


@dataclass
class HotSessionState:
    stream_id: str
    chat_type: str
    system_hash: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    messages: list[dict[str, Any]] = field(default_factory=list)
    created_at_ms: int = 0
    last_active_ms: int = 0
    turn_count: int = 0
    last_msg_id: str = ""
    seen_msg_ids: set[str] = field(default_factory=set)
    injected_memory_ids: set[str] = field(default_factory=set)
    mem_index_map: dict[int, str] = field(default_factory=dict)
    # 跨轮稳定的消息编号：对话行里的 #N → 真实 msg_id（冷启动 #1..#K，热增量严格顺延）
    msg_index_map: dict[int, str] = field(default_factory=dict)
    turn_summaries: list[str] = field(default_factory=list)
    micro_compactions: int = 0
    visual_cheatsheet_sent: bool = False
    seen_image_ids: set[str] = field(default_factory=set)
    retained_image_count: int = 0
    retained_image_ids: set[str] = field(default_factory=set)
    last_global_notes_sig: str = ""
    last_mood_sig: str = ""
    hot_delta_recall_count: int = 0
    seen_memewiki_titles: set[str] = field(default_factory=set)

    def approx_tokens(self) -> int:
        return sum(estimate_message_tokens(m) for m in self.messages)

    def next_mem_index_start(self) -> int:
        if not self.mem_index_map:
            return 1
        return max(self.mem_index_map.keys()) + 1

    def tool_message_count(self) -> int:
        return sum(1 for m in self.messages if m.get("role") == "tool")


class HotSessionManager:
    """Lightweight Agent Hot Rolling Session Window with Two-Level Compaction.

    Keeps an append-only native multi-turn `messages[]` per active `stream_id`:
    - Cold start: `[system, user_init]` -> after reply -> `[system, user_init, ...tool_pairs, assistant]`
    - Hot continuation: appends `[user_delta]` (ONLY new chat lines + new memories + focus anchor/images),
      preserving previous turns' tool calls/results and assistant `thought` JSON natively while keeping
      earlier prefix bytes immutable for high KV-Cache hit rates.
    - Level 1 Micro-Compaction: when tokens cross 70% of budget, compacts older `tool` outputs into 1-line stubs.
    - Level 2 Watermark Rollover: when tokens still exceed budget or turns exceed max_turns, gracefully resets
      the hot window while carrying over a 2-line active-thought handover note (idle expiry resets cleanly
      with zero carryover to prevent cross-hour echo loops).
    """

    def __init__(self, config: Any = None) -> None:
        self.config = config
        self._sessions: dict[str, HotSessionState] = {}
        self._stats: dict[str, int] = {
            "hits": 0,
            "misses": 0,
            "commits": 0,
            "micro_compactions": 0,
            "rollovers": 0,
            "invalidations": 0,
        }

    def _cfg(self, name: str, default: Any) -> Any:
        try:
            hf = getattr(getattr(self.config, "app", None), "heartflow", None)
            if hf is not None and hasattr(hf, name):
                val = getattr(hf, name)
                if val is not None:
                    return val
        except Exception:
            pass
        return default

    def is_enabled(self) -> bool:
        return bool(self._cfg("hot_session_enabled", True))

    def _limits_for(self, chat_type: str) -> tuple[int, int, int]:
        base_ttl = max(120, int(self._cfg("hot_session_ttl_sec", 7200) or 7200))
        raw_turns = self._cfg("hot_session_max_turns", 0)
        base_turns = max(0, int(raw_turns or 0))
        base_tokens = max(6000, int(self._cfg("hot_session_max_tokens", 50000) or 50000))
        if chat_type != "group":
            return max(base_ttl, 1800), (max(base_turns, 20) if base_turns > 0 else 0), max(base_tokens, 50000)
        return base_ttl, base_turns, base_tokens

    def get(self, stream_id: str) -> HotSessionState | None:
        return self._sessions.get(stream_id)

    def will_continue_hot(
        self,
        stream_id: str,
        *,
        chat_type: str,
        recent_msg_ids: list[str],
        system_hash: str = "",
        now_ms: int | None = None,
    ) -> bool:
        """Read-only peek with parity to `prepare_turn()`: whether `stream_id` will continue hot.

        Checks TTL, optional `system_hash`, message structure, cursor presence, stale-cache
        rollover threshold, turn cap, and token cap without mutating session state or stats.
        """
        if not self.is_enabled():
            return False
        sess = self._sessions.get(stream_id)
        if sess is None or not sess.last_msg_id:
            return False
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        ttl_sec, max_turns, max_tokens = self._limits_for(chat_type)
        idle_sec = max(0.0, (now - sess.last_active_ms) / 1000.0)
        if idle_sec > ttl_sec:
            return False
        if system_hash and sess.system_hash != system_hash:
            return False
        if not sess.messages or sess.messages[0].get("role") != "system" or sess.messages[-1].get("role") != "assistant":
            return False
        if not recent_msg_ids or sess.last_msg_id not in set(recent_msg_ids):
            return False
        # 群聊明显冷场换场：与 prepare_turn() 严格同口径（否则召回会误判为热增量）
        if chat_type == "group":
            _gap_sec = int(self._cfg("hot_session_group_topic_gap_sec", 1800) or 0)
            _min_turns = int(self._cfg("hot_session_group_topic_gap_min_turns", 6) or 0)
            if _gap_sec > 0 and idle_sec >= _gap_sec and sess.turn_count >= _min_turns:
                return False
        stale_idle = int(self._cfg("hot_session_stale_cache_idle_sec", 0) or 0)
        stale_min_tok = int(self._cfg("hot_session_stale_cache_min_tokens", 16000) or 16000)
        cur_tokens = sess.approx_tokens()
        if stale_idle > 0 and idle_sec > stale_idle and cur_tokens >= stale_min_tok:
            return False
        if max_turns > 0 and sess.turn_count >= max_turns:
            return False
        # prepare_turn() 会先对旧工具输出做 L1 微压缩，再按压缩后的 token 数判断
        # 是否满水位；只读预览必须使用同一口径，否则召回会误判为冷启。
        cur_tokens = self._preview_tokens_after_micro_compaction(sess, max_tokens)
        if cur_tokens >= max_tokens:
            return False
        return True

    def _preview_tokens_after_micro_compaction(self, sess: HotSessionState, max_tokens: int) -> int:
        """Read-only token preview matching prepare_turn()'s pre-rollover compaction."""
        cur = sess.approx_tokens()
        if cur < int(max_tokens * 0.70):
            return cur
        clone = copy.deepcopy(sess)
        if self._micro_compact_session(clone) > 0:
            return clone.approx_tokens()
        return cur

    def prepare_turn(
        self,
        stream_id: str,
        *,
        chat_type: str,
        system_hash: str,
        recent_msg_ids: list[str],
        now_ms: int | None = None,
    ) -> tuple[HotSessionState | None, str]:
        """Decide whether `stream_id` can continue an existing hot window or must cold-start.

        Returns `(session_or_none, handover_note)`:
        - If `session_or_none` is not None, caller should build an incremental delta user message
          and append it to `session.messages`.
        - If `session_or_none` is None, caller should cold-start a fresh window (and may include
          `handover_note` in `<context>` if this was an active watermark rollover rather than idle expiry).
        """
        if not self.is_enabled():
            return None, ""

        now = int(now_ms if now_ms is not None else time.time() * 1000)
        sess = self._sessions.get(stream_id)
        if sess is None:
            self._stats["misses"] += 1
            return None, ""

        ttl_sec, max_turns, max_tokens = self._limits_for(chat_type)
        idle_sec = max(0.0, (now - sess.last_active_ms) / 1000.0)

        # Hard reset triggers (no carryover on idle/system-change/structural-invalidation)
        if idle_sec > ttl_sec:
            self._sessions.pop(stream_id, None)
            self._stats["misses"] += 1
            return None, ""
        if system_hash and sess.system_hash != system_hash:
            self._sessions.pop(stream_id, None)
            self._stats["misses"] += 1
            return None, ""
        if not sess.messages or sess.messages[0].get("role") != "system" or sess.messages[-1].get("role") != "assistant":
            self._sessions.pop(stream_id, None)
            self._stats["misses"] += 1
            return None, ""
        # If the anchor cursor message disappeared from recent_messages (e.g. diary compaction or purge), cold-start.
        if sess.last_msg_id and recent_msg_ids and sess.last_msg_id not in recent_msg_ids:
            self._sessions.pop(stream_id, None)
            self._stats["misses"] += 1
            return None, ""

        # 群聊跨场静默温和换窗：只在明显冷场换场（默认 30 分钟）且本热窗已累计足够轮次时平滑重置，
        # 不按轮数硬切——群聊连续活跃对聊期间完全不触发，KV-Cache 命中率维持 ~90%。
        if chat_type == "group":
            gap_sec = int(self._cfg("hot_session_group_topic_gap_sec", 1800) or 0)
            min_turns = int(self._cfg("hot_session_group_topic_gap_min_turns", 6) or 0)
            if gap_sec > 0 and idle_sec >= gap_sec and sess.turn_count >= min_turns:
                handover = self._build_handover_note(sess)
                self._sessions.pop(stream_id, None)
                self._stats["rollovers"] += 1
                self._stats["misses"] += 1
                return None, handover

        # Optional stale-cache smart rollover (default 0/disabled for DeepSeek's multi-hour disk KV cache;
        # users on ~5-min RAM-cache providers like OpenAI/Anthropic can set e.g. 360s).
        stale_idle = int(self._cfg("hot_session_stale_cache_idle_sec", 0) or 0)
        stale_min_tok = int(self._cfg("hot_session_stale_cache_min_tokens", 16000) or 16000)
        cur_tokens = sess.approx_tokens()
        if stale_idle > 0 and idle_sec > stale_idle and cur_tokens >= stale_min_tok:
            handover = self._build_handover_note(sess)
            self._sessions.pop(stream_id, None)
            self._stats["rollovers"] += 1
            self._stats["misses"] += 1
            return None, handover

        # Level 1 Micro-Compaction: when crossing 70% token watermark, fold older tool outputs.
        if cur_tokens >= int(max_tokens * 0.70):
            compacted = self._micro_compact_session(sess)
            if compacted > 0:
                sess.micro_compactions += compacted
                self._stats["micro_compactions"] += compacted
                cur_tokens = sess.approx_tokens()

        # Level 2 Watermark Rollover: active conversation exceeded token cap (or optional explicit turn cap) -> rollover with brief handover.
        hit_turn_cap = bool(max_turns > 0 and sess.turn_count >= max_turns)
        if hit_turn_cap or cur_tokens >= max_tokens:
            handover = self._build_handover_note(sess)
            self._sessions.pop(stream_id, None)
            self._stats["rollovers"] += 1
            self._stats["misses"] += 1
            return None, handover

        self._stats["hits"] += 1
        return sess, ""

    def _micro_compact_session(self, sess: HotSessionState) -> int:
        """Fold older `role=tool` outputs (>320 chars) outside the most recent 2 user turns."""
        user_indices = [i for i, m in enumerate(sess.messages) if m.get("role") == "user"]
        if len(user_indices) <= 2:
            return 0
        cutoff_idx = user_indices[-2]
        changed = 0
        for idx in range(1, cutoff_idx):
            m = sess.messages[idx]
            if m.get("role") != "tool":
                continue
            txt = str(m.get("content") or "")
            if len(txt) <= 320 or txt.startswith("[旧工具结果已微压缩:"):
                continue
            m["content"] = _compact_tool_text(txt)
            changed += 1
        return changed

    @staticmethod
    def _build_handover_note(sess: HotSessionState) -> str:
        tail = [s for s in sess.turn_summaries[-2:] if s]
        if not tail:
            return ""
        return (
            "【刚滚动换窗的近两轮思路衔接（上下文刚做完轻量压缩，以下仅用于保持当下连续性，换话题就放下）】\n"
            + "\n".join(f"- {line}" for line in tail)
        )

    def commit_turn(
        self,
        stream_id: str,
        *,
        chat_type: str,
        system_msg: dict[str, Any] | None,
        system_hash: str,
        user_msg: dict[str, Any],
        turn_exchange: list[dict[str, Any]],
        last_msg_id: str,
        seen_msg_ids: list[str] | set[str],
        injected_mem_map: dict[int, str] | None = None,
        msg_index_map: dict[int, str] | None = None,
        thought_summary: str = "",
        now_ms: int | None = None,
        visual_cheatsheet_sent: bool = False,
        seen_image_ids: list[str] | set[str] | None = None,
        global_notes_sig: str = "",
        mood_sig: str = "",
        expected_turn_count: int | None = None,
        expected_session_id: str = "",
        image_summary_lookup: Callable[[str], str] | Mapping[str, str] | None = None,
        attached_image_ids: list[str] | set[str] | None = None,
        retain_images_allowed: bool = True,
        retainable_image_ids: list[str] | set[str] | None = None,
        delta_recalled_count: int = 0,
        memewiki_title: str = "",
    ) -> bool:
        """Commit a completed turn (`user` + `assistant/tool*` + final `assistant`) into the hot window."""
        if not self.is_enabled():
            return False
        if not turn_exchange or turn_exchange[-1].get("role") != "assistant":
            return False

        # Validate tool_calls <-> tool pairing before committing so we never corrupt history
        if not self._is_valid_exchange(turn_exchange):
            self._sessions.pop(stream_id, None)
            return False

        now = int(now_ms if now_ms is not None else time.time() * 1000)
        sess = self._sessions.get(stream_id)
        # A hot-delta commit is only valid against the exact session it was prepared from.
        # Never let a mid-turn invalidation/reset resurrect a delta-only prompt as a fresh window.
        expected_sid = str(expected_session_id or "")
        if expected_sid and (sess is None or sess.session_id != expected_sid):
            return False
        if expected_turn_count is not None and sess is None and expected_turn_count > 0:
            return False
        # 乐观并发守卫：若在本轮投递期间有另一后台回合修改过同一热窗口，放弃本次乱序提交并作废重开
        if expected_turn_count is not None and sess is not None and sess.turn_count != expected_turn_count:
            self.invalidate(stream_id, reason="concurrent_turn_conflict")
            return False
        if sess is None or sess.system_hash != system_hash:
            if system_msg is None or system_msg.get("role") != "system":
                return False
            sess = HotSessionState(
                stream_id=stream_id,
                chat_type=chat_type,
                system_hash=system_hash,
                messages=[{"role": "system", "content": str(system_msg.get("content") or "")}],
                created_at_ms=now,
                last_active_ms=now,
            )
            self._sessions[stream_id] = sess

        tool_cap = int(self._cfg("hot_session_tool_commit_max_chars", 3200) or 0)
        max_retained = max(0, int(self._cfg("hot_session_max_retained_images", 4) or 0))
        msg_img_count = _count_image_url_parts(user_msg) if user_msg.get("role") == "user" else 0
        _within_budget = _images_within_retain_byte_budget(user_msg)
        keep_image_ids: set[str] | None = None
        if retainable_image_ids is not None:
            # 调用方显式指定了「只留这些信息图」：其余（纯动画表情/顺手 same_sender_prev 图）
            # 在 commit 当轮一次性降级为轻存根，绝不回改旧轮字节。
            _want_ids = {str(x).strip() for x in retainable_image_ids if str(x).strip()}
            _remaining = max(0, max_retained - sess.retained_image_count)
            if retain_images_allowed and _remaining > 0 and msg_img_count > 0 and _within_budget and _want_ids:
                _ordered = [iid for iid in _image_ids_in_msg_order(user_msg) if iid in _want_ids]
                keep_image_ids = set(_ordered[:_remaining])
            else:
                keep_image_ids = set()
            can_retain_imgs = False
        else:
            can_retain_imgs = bool(
                retain_images_allowed
                and max_retained > 0
                and msg_img_count > 0
                and (sess.retained_image_count + msg_img_count) <= max_retained
                and _within_budget
            )
        sanitized_user = sanitize_message_for_hot_history(
            user_msg,
            image_summary_lookup=image_summary_lookup,
            keep_images=can_retain_imgs,
            keep_image_ids=keep_image_ids,
        )
        sess.messages.append(sanitized_user)
        kept_cnt = (
            _count_image_url_parts(sanitized_user)
            if isinstance(sanitized_user.get("content"), list)
            else 0
        )
        if kept_cnt > 0:
            sess.retained_image_count += kept_cnt
            # 只登记「确实还留在热窗里」的图（按 image_url part 顺序取锚点 id）。
            kept_ids = [iid for iid in _image_ids_in_msg_order(sanitized_user) if iid]
            if not kept_ids and attached_image_ids is not None:
                kept_ids = [str(x).strip() for x in attached_image_ids if str(x).strip()]
            if not kept_ids:
                kept_ids = _extract_image_ids_from_msg(user_msg)
            for iid in kept_ids:
                sess.retained_image_ids.add(iid)
        for m in turn_exchange:
            sess.messages.append(sanitize_message_for_hot_history(m, tool_commit_max_chars=tool_cap))
        sess.last_active_ms = now
        sess.turn_count += 1
        if last_msg_id:
            sess.last_msg_id = last_msg_id
        for mid in seen_msg_ids or ():
            if mid:
                sess.seen_msg_ids.add(str(mid))
        if injected_mem_map:
            for k, v in injected_mem_map.items():
                if v:
                    sess.mem_index_map[int(k)] = str(v)
                    sess.injected_memory_ids.add(str(v))
        if msg_index_map:
            for k, v in msg_index_map.items():
                if v:
                    sess.msg_index_map[int(k)] = str(v)
        if thought_summary:
            sess.turn_summaries.append(thought_summary[:140])
            if len(sess.turn_summaries) > 6:
                sess.turn_summaries = sess.turn_summaries[-6:]
        if visual_cheatsheet_sent:
            sess.visual_cheatsheet_sent = True
        for iid in seen_image_ids or ():
            if iid:
                sess.seen_image_ids.add(str(iid))
        if global_notes_sig:
            sess.last_global_notes_sig = str(global_notes_sig)
        if mood_sig:
            sess.last_mood_sig = str(mood_sig)
        try:
            sess.hot_delta_recall_count += max(0, int(delta_recalled_count or 0))
        except (TypeError, ValueError):
            pass
        _mt = str(memewiki_title or "").strip()
        if _mt:
            sess.seen_memewiki_titles.add(_mt)
        self._stats["commits"] += 1
        return True

    @staticmethod
    def _is_valid_exchange(exchange: list[dict[str, Any]]) -> bool:
        if not exchange or exchange[-1].get("role") != "assistant":
            return False
        if exchange[-1].get("tool_calls"):
            return False
        expected_tool_ids: list[str] = []
        for m in exchange:
            role = m.get("role")
            if role == "assistant":
                if expected_tool_ids:
                    return False
                tcs = m.get("tool_calls") or []
                if isinstance(tcs, list) and tcs:
                    expected_tool_ids = [str(tc.get("id") or "") for tc in tcs if isinstance(tc, dict)]
            elif role == "tool":
                tid = str(m.get("tool_call_id") or "")
                if not expected_tool_ids or tid not in expected_tool_ids:
                    return False
                expected_tool_ids.remove(tid)
            elif role == "user":
                # Allow internal final nudge only when no pending tool_calls
                if expected_tool_ids:
                    return False
            else:
                return False
        return not expected_tool_ids

    def invalidate(self, stream_id: str, *, reason: str = "") -> bool:
        existed = self._sessions.pop(stream_id, None) is not None
        if existed:
            self._stats["invalidations"] += 1
        return existed

    def invalidate_if_contains_msg(self, stream_id: str, msg_ids: set[str] | list[str], *, reason: str = "") -> bool:
        sess = self._sessions.get(stream_id)
        if sess is None:
            return False
        cands = {str(x) for x in msg_ids if x}
        if not cands or (sess.seen_msg_ids & cands) or (sess.last_msg_id in cands):
            return self.invalidate(stream_id, reason=reason)
        return False

    def invalidate_if_contains_memory(
        self,
        memory_ids: set[str] | list[str] | str,
        *,
        stream_id: str = "",
        reason: str = "",
        force_all: bool = False,
    ) -> int:
        """Invalidate hot sessions whose injected/cached memory references overlap mutated IDs."""
        if force_all:
            return self.invalidate_all(reason=reason or "memory_mutated_all")
        raw_ids = [memory_ids] if isinstance(memory_ids, str) else list(memory_ids or ())
        cands: set[str] = set()
        for raw in raw_ids:
            s = str(raw or "").strip()
            if not s:
                continue
            cands.add(s)
            if s.startswith("sn_"):
                cands.add(f"self:{s}")
            elif s.startswith("self:"):
                cands.add(s[5:])
        target_stream = str(stream_id or "").strip()
        if not cands and not target_stream:
            return 0
        to_drop: list[str] = []
        for sid, sess in list(self._sessions.items()):
            if target_stream and sid == target_stream:
                to_drop.append(sid)
                continue
            if cands and (
                (sess.injected_memory_ids & cands)
                or (set(sess.mem_index_map.values()) & cands)
            ):
                to_drop.append(sid)
                continue
            if cands and any(c in (sess.last_global_notes_sig or "") for c in cands):
                to_drop.append(sid)
                continue
            if cands:
                hit_msg = False
                for m in sess.messages:
                    content = m.get("content")
                    if isinstance(content, str):
                        if any(c in content for c in cands):
                            hit_msg = True
                            break
                    elif isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and part.get("type") == "text":
                                txt = str(part.get("text") or "")
                                if any(c in txt for c in cands):
                                    hit_msg = True
                                    break
                        if hit_msg:
                            break
                if hit_msg:
                    to_drop.append(sid)
        dropped = 0
        for sid in to_drop:
            if self.invalidate(sid, reason=reason or "memory_mutated"):
                dropped += 1
        return dropped

    def invalidate_all(self, *, reason: str = "") -> int:
        n = len(self._sessions)
        self._sessions.clear()
        self._stats["invalidations"] += n
        return n

    def status_dict(self) -> dict[str, Any]:
        now = int(time.time() * 1000)
        items: list[dict[str, Any]] = []
        for sid, s in sorted(self._sessions.items(), key=lambda kv: kv[1].last_active_ms, reverse=True):
            items.append(
                {
                    "stream_id": sid,
                    "chat_type": s.chat_type,
                    "turns": s.turn_count,
                    "messages": len(s.messages),
                    "tool_msgs": s.tool_message_count(),
                    "approx_tokens": s.approx_tokens(),
                    "idle_sec": round(max(0.0, (now - s.last_active_ms) / 1000.0), 1),
                    "micro_compactions": s.micro_compactions,
                    "retained_images": s.retained_image_count,
                }
            )
        return {
            "enabled": self.is_enabled(),
            "active_count": len(items),
            **self._stats,
            "sessions": items,
        }
