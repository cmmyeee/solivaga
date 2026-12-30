from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.plugins.registry import ToolContext
from app.schemas import MoodDelta, PlannerDecision, SpeechPlan


def _dumps_capped_trace(obj: dict[str, Any], max_chars: int = 900) -> str:
    """Serialize planner trace payload to valid JSON within max_chars (never slice JSON mid-string)."""
    try:
        raw = json.dumps(obj, ensure_ascii=False)
    except Exception:
        return "{}"
    if len(raw) <= max_chars:
        return raw

    def _shrink(val: Any, str_cap: int, list_cap: int) -> Any:
        if isinstance(val, str):
            return (val[: max(1, str_cap - 1)] + "…") if len(val) > str_cap else val
        if isinstance(val, list):
            return [_shrink(x, str_cap, list_cap) for x in val[:list_cap]]
        if isinstance(val, dict):
            return {str(k): _shrink(v, str_cap, list_cap) for k, v in val.items()}
        return val

    for str_cap, list_cap in ((180, 4), (100, 3), (60, 2), (32, 1)):
        trimmed = _shrink(obj, str_cap, list_cap)
        raw = json.dumps(trimmed, ensure_ascii=False)
        if len(raw) <= max_chars:
            return raw

    minimal: dict[str, Any] = {}
    for k in ("silent", "action", "to", "target_person_id", "mood"):
        if k in obj and obj[k] not in (None, "", []):
            minimal[k] = str(obj[k])[:40] if isinstance(obj[k], str) else obj[k]
    if "thought" in obj and obj["thought"]:
        minimal["thought"] = str(obj["thought"])[:120]
    if "reply" in obj and isinstance(obj["reply"], list) and obj["reply"]:
        minimal["reply"] = [str(obj["reply"][0])[:120]]
    elif "reply" in obj and isinstance(obj["reply"], str) and obj["reply"]:
        minimal["reply"] = obj["reply"][:120]
    raw = json.dumps(minimal, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw
    return json.dumps({"thought": str(obj.get("thought") or "")[:60]}, ensure_ascii=False)


LEGACY_PROTOCOL_KEYS = frozenset({
    "action", "speech_plan", "reply_plans", "bubbles", "mood_delta",
    "used_memory_ids", "used_self_note_ids", "replies", "meme", "meme_id",
    "meme_query", "meme_only", "reply_to_msg_id", "target_person_id",
    "mention", "mention_person_id", "target_stream_id", "to", "reason",
})
AUTONOMY_JSON_KEYS = frozenset({"reply", "silent", "to_stream", "thought", "mood", "mem"})
_PROTOCOL_LEAK_KEYS = (
    "thought", "speech_plan", "reply_plans", "bubbles", "action", "used_memory_ids",
    "used_self_note_ids", "mood_delta", "replies", "silent", "mood", "mem", "reply",
    "to_stream",
)
_PROTOCOL_LEAK_RE = re.compile(
    r'"(?:' + "|".join(re.escape(k) for k in _PROTOCOL_LEAK_KEYS) + r')"\s*:'
)


def looks_structured_leak(text: str) -> bool:
    """Is a free-text reply actually a protocol body rather than human speech?"""
    t = str(text or "").strip()
    if not t:
        return False
    if re.search(r"<\s*[｜|]*\s*DSML", t, re.IGNORECASE):
        return True
    if t.startswith("{"):
        return True
    if re.search(r"对方[「『\"].{1,40}[」』\"]\s*(?:→|->)\s*\{", t):
        return True
    return len(_PROTOCOL_LEAK_RE.findall(t)) >= 2


@dataclass(frozen=True)
class ParseEnvironment:
    """Immutable per-turn facts needed to turn a model result into PlannerDecision."""

    platform: str = ""
    msg_index_map: Mapping[int, str] = field(default_factory=dict)
    person_refs: Mapping[str, str] = field(default_factory=dict)
    injected_memory_ids: frozenset[str] = field(default_factory=frozenset)
    injected_self_note_ids: frozenset[str] = field(default_factory=frozenset)
    memory_index: Mapping[int, str] = field(default_factory=dict)
    auto_fallback_reply_id: str | None = None
    fallback_target_pid: str | None = None
    reasoning_content: str = ""

    @classmethod
    def from_context(
        cls,
        ctx: ToolContext,
        *,
        auto_fallback_reply_id: str | None = None,
        fallback_target_pid: str | None = None,
        reasoning_content: str = "",
    ) -> "ParseEnvironment":
        try:
            memory_index = {int(k): str(v) for k, v in (getattr(ctx, "injected_memory_index", None) or {}).items()}
        except (TypeError, ValueError):
            memory_index = {}
        try:
            msg_index_map = {int(k): str(v) for k, v in (getattr(ctx, "msg_index_map", None) or {}).items()}
        except (TypeError, ValueError):
            msg_index_map = {}
        return cls(
            platform=str(getattr(ctx, "platform", "") or ""),
            msg_index_map=msg_index_map,
            person_refs=dict(getattr(ctx, "person_refs", None) or {}),
            injected_memory_ids=frozenset(
                str(x) for x in (getattr(ctx, "injected_memory_ids", []) or []) if str(x).strip()
            ),
            injected_self_note_ids=frozenset(
                str(x) for x in (getattr(ctx, "injected_self_note_ids", []) or []) if str(x).strip()
            ),
            memory_index=memory_index,
            auto_fallback_reply_id=auto_fallback_reply_id,
            fallback_target_pid=fallback_target_pid,
            reasoning_content=str(reasoning_content or ""),
        )


@dataclass(frozen=True)
class ParseResult:
    decision: PlannerDecision
    trace: str
    retryable: bool = False


_PLAIN_SILENT_RE = re.compile(r"^(?:[\[【]?SILENT[\]】]?|[\[【]沉默[\]】])[。\.!！\s]*$", re.IGNORECASE)
_PLAIN_TO_RE = re.compile(r"^[\[【]to\s*[:：]\s*#?(\d{1,20}|ob_[0-9A-Za-z_]+)[\]】]\s*", re.IGNORECASE)
_PLAIN_AT_RE = re.compile(r"^[\[【]@([^\]】\n]{1,32})[\]】]\s*")
_PLAIN_HTML_BREAK_RE = re.compile(r"<\s*/?\s*(?:br|hr)\s*/?\s*>", re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>([\s\S]*?)</think>", re.IGNORECASE)
_STRAY_THINK_OPEN_RE = re.compile(r"^[\s\S]*?</think>\s*", re.IGNORECASE)
_PLAIN_COT_LINE_RE = re.compile(
    r"(?:短回复即可|简短回(?:一句|复)?|保持极短|回一句短的|回复要短|不要太啰嗦|用大白话回|顺着回一句)"
    r"|(?:其实我是想(?:调侃|吐槽|问|说|接|回)[^。！？\n]{0,20}[。\.!！]\s*(?:短回复|简短|保持|回|发))"
    r"|^(?:思考|分析|回复策略|内心旁白)\s*[:：]",
    re.IGNORECASE,
)
_BARE_AT_SEP_CHARS = frozenset(" \t,，:：/!?！？。…~～")
_PLAIN_MEME_RE = re.compile(r"[\[【]meme\s*[:：]\s*([^\]】\n]{1,40})[\]】]", re.IGNORECASE)
_PLAIN_MOOD_RE = re.compile(r"[\[【]mood\s*[:：]\s*([^\]】\n]{1,20})[\]】]", re.IGNORECASE)
_PLAIN_MEM_RE = re.compile(r"[\[【]mem\s*[:：]\s*([^\]】\n]{1,60})[\]】]", re.IGNORECASE)
_PLAIN_REACT_RE = re.compile(
    r"^[\[【]react\s*[:：]\s*(?:#?(\d{1,20}|ob_[0-9A-Za-z_]+)\s+)?([^\]】\n]{1,16})[\]】]$",
    re.IGNORECASE,
)
_MEME_ID_RE = re.compile(r"^m_[0-9A-Za-z_-]{4,}$")
_FAKE_TRANSCRIPT_LINE_RE = re.compile(
    r"^(?:\[#\d+\s+\d{2}:\d{2}\]\s*"
    r"|\[[^\]\n]{1,20}(?:新发来|发来了|发送了|发来|撤回了|拍了拍|戳了戳|加入群|退出群)[^\]\n]*\])$"
)
_PLAIN_INTERNAL_LEAK_RE = re.compile(
    r"(?:\b(?:Not found|Think myself|Actually maybe|Perhaps the|Hmm another|Desired )\b"
    r"|<\s*[｜|]*\s*DSML|我们需要回答)",
    re.IGNORECASE,
)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p for p in re.split(r"[,，\s]+", value.strip()) if p]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _map_mem_ref(value: Any, env: ParseEnvironment) -> str:
    s = str(value if value is not None else "").strip()
    if not s:
        return ""
    stripped = s.strip("[]【】() ").lstrip("#＃").strip()
    if stripped.isdigit():
        return str(env.memory_index.get(int(stripped)) or "")
    return s


def _resolve_to_ref(raw_to: Any, env: ParseEnvironment) -> str | None:
    if raw_to is None:
        return None
    s = str(raw_to).strip().lstrip("#＃").strip()
    if not s or s.lower() in ("null", "none"):
        return None
    if s.isdigit():
        hit = env.msg_index_map.get(int(s))
        if hit:
            return str(hit)
        return s if len(s) >= 6 else None
    return s


def _resolve_mention_name(raw: Any, env: ParseEnvironment | None = None) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    ref = str(raw or "").strip()
    if not ref:
        return None
    from app.brain.person_ref import resolve_person_ref

    return resolve_person_ref(ref, env) or None


def _match_leading_bare_at(line: str, env: ParseEnvironment) -> tuple[str, str] | None:
    if not line.startswith("@") or line.startswith("[@"):
        return None
    rest = line[1:]
    if not rest:
        return None
    refs = env.person_refs
    if not isinstance(refs, Mapping) or not refs:
        return None
    rest_low = rest.lower()
    cand_keys = sorted(
        (k for k in refs.keys() if k and k != "我" and not k.startswith("p_")),
        key=len,
        reverse=True,
    )
    for k in cand_keys:
        if not rest_low.startswith(k):
            continue
        end = len(k)
        if end >= len(rest):
            continue
        nxt_ch = rest[end]
        if nxt_ch not in _BARE_AT_SEP_CHARS:
            continue
        tail = rest[end:].lstrip(" \t,，:：").strip()
        if not tail:
            continue
        pid = str(refs.get(k) or "").strip()
        if pid:
            return pid, tail
    return None


def _resolve_react_target(raw_ref: Any, env: ParseEnvironment) -> tuple[bool, str | None]:
    """Resolve a reaction target. Returns (valid_target, msg_id_or_none)."""
    ref = str(raw_ref or "").strip().lstrip("#")
    if not ref:
        return True, env.auto_fallback_reply_id
    if ref.startswith("ob_"):
        return True, ref
    if ref.isdigit():
        mapped = env.msg_index_map.get(int(ref))
        if mapped:
            return True, str(mapped)
        return False, None
    return True, ref

def _normalise_text(raw_text: str, reasoning_content: str) -> tuple[str, str]:
    txt = str(raw_text or "").strip()
    rc_tail = str(reasoning_content or "").strip()
    if "<think" in txt.lower():
        chunks = [c.strip() for c in _THINK_BLOCK_RE.findall(txt) if c.strip()]
        txt = _THINK_BLOCK_RE.sub("", txt).strip()
        if "</think>" in txt.lower():
            txt = _STRAY_THINK_OPEN_RE.sub("", txt).strip()
        if chunks and not rc_tail:
            rc_tail = "\n".join(chunks)
    fence = chr(96) * 3
    if txt.startswith(fence) and txt.endswith(fence):
        txt = re.sub(r"^" + fence + r"[a-zA-Z0-9_-]*\s*|\s*" + fence + r"$", "", txt, flags=re.MULTILINE).strip()
    return txt, rc_tail


def parse_plain_chat_output(raw_text: str, env: ParseEnvironment) -> ParseResult:
    """Parse the plain-text protocol used by normal chat. NEVER accepts JSON as speech."""
    txt, rc_tail = _normalise_text(raw_text, env.reasoning_content)
    thought_txt = (rc_tail[-220:] if rc_tail else "").strip()[:300]
    if not txt:
        return ParseResult(
            PlannerDecision(action="silent", thought=thought_txt, reason="planner_plain_empty"),
            "{}",
            retryable=True,
        )

    if _PLAIN_INTERNAL_LEAK_RE.search(txt):
        return ParseResult(
            PlannerDecision(action="silent", thought=thought_txt, reason="planner_cot_or_dsml_leak_blocked"),
            txt[:300],
            retryable=True,
        )
    if looks_structured_leak(txt):
        return ParseResult(
            PlannerDecision(action="silent", thought=thought_txt, reason="planner_structured_leak_blocked"),
            txt[:300],
            retryable=True,
        )

    mood_word: str | None = None
    mem_refs_raw: list[Any] = []

    def _eat_mood(m: re.Match[str]) -> str:
        nonlocal mood_word
        val = m.group(1).strip()[:20]
        if val:
            mood_word = val
        return ""

    def _eat_mem(m: re.Match[str]) -> str:
        mem_refs_raw.extend(_as_list(m.group(1)))
        return ""

    cleaned_txt = _PLAIN_MOOD_RE.sub(_eat_mood, txt)
    cleaned_txt = _PLAIN_MEM_RE.sub(_eat_mem, cleaned_txt).strip()
    plain_md = MoodDelta(valence=0.0, arousal=0.0, label=mood_word) if mood_word else None
    plain_used_mems = [
        m for m in (_map_mem_ref(x, env) for x in mem_refs_raw) if m and m in env.injected_memory_ids
    ][:12]
    plain_used_notes: list[str] = []
    for _raw_ref in mem_refs_raw:
        _s = str(_raw_ref or "").strip().strip("[]【】() ")
        if not _s.lower().startswith("self:"):
            continue
        _nid = _s.split(":", 1)[1].strip()
        if _nid and _nid in env.injected_self_note_ids and _nid not in plain_used_notes:
            plain_used_notes.append(_nid)

    if _PLAIN_SILENT_RE.match(cleaned_txt):
        trace_payload: dict[str, Any] = {"silent": True}
        if thought_txt:
            trace_payload["thought"] = thought_txt
        if mood_word:
            trace_payload["mood"] = mood_word
        return ParseResult(
            PlannerDecision(
                action="silent", thought=thought_txt, reason="planner_SILENT",
                used_memory_ids=plain_used_mems, used_self_note_ids=plain_used_notes, mood_delta=plain_md,
            ),
            _dumps_capped_trace(trace_payload, max_chars=900),
        )

    plain_plans: list[dict[str, Any]] = []
    cur_p: dict[str, Any] | None = None
    _norm_plain = _PLAIN_HTML_BREAK_RE.sub("\n", cleaned_txt)
    for raw_ln in _norm_plain.splitlines():
        ln = raw_ln.strip()
        if not ln or _PLAIN_SILENT_RE.match(ln):
            continue
        if _FAKE_TRANSCRIPT_LINE_RE.match(ln) or _PLAIN_COT_LINE_RE.search(ln):
            continue
        line_to: str | None = None
        line_mention_pid: str | None = None
        for _ in range(3):
            m_to = _PLAIN_TO_RE.match(ln)
            if m_to:
                resolved_to = _resolve_to_ref(m_to.group(1), env)
                if resolved_to:
                    line_to = resolved_to
                ln = ln[m_to.end():].strip()
                continue
            m_at = _PLAIN_AT_RE.match(ln)
            if m_at:
                raw_nm = m_at.group(1).strip()
                resolved_pid = _resolve_mention_name(raw_nm, env)
                if resolved_pid:
                    line_mention_pid = resolved_pid
                    ln = ln[m_at.end():].strip()
                else:
                    ln = f"@{raw_nm} {ln[m_at.end():].strip()}".strip()
                continue
            bare_at = _match_leading_bare_at(ln, env)
            if bare_at is not None:
                line_mention_pid, ln = bare_at
                continue
            break

        line_meme_id: str | None = None
        line_meme_query: str | None = None
        line_react_emoji: str | None = None
        line_react_msg_id: str | None = None
        m_react = _PLAIN_REACT_RE.match(ln)
        if m_react:
            _emoji_name = str(m_react.group(2) or "").strip()
            try:
                from app.adapters.qq_onebot.qq_faces import resolve_qq_face_id

                _emoji_ok = bool(resolve_qq_face_id(_emoji_name))
            except Exception:
                _emoji_ok = False
            if _emoji_ok:
                _target_ok, _target_mid = _resolve_react_target(m_react.group(1) or "", env)
                if _target_ok:
                    line_react_emoji = _emoji_name[:16]
                    line_react_msg_id = _target_mid or line_to
            # Unknown face name or stale #N: drop the protocol line silently (no garbage text).
            ln = ""

        def _eat_meme(m: re.Match[str]) -> str:
            nonlocal line_meme_id, line_meme_query
            val = m.group(1).strip()
            if val:
                if _MEME_ID_RE.match(val):
                    line_meme_id = val[:24]
                else:
                    line_meme_query = val[:40]
            return ""

        ln = _PLAIN_MEME_RE.sub(_eat_meme, ln).strip()
        if not ln and not line_meme_id and not line_meme_query and line_react_emoji is None:
            continue

        _cur_has_content = bool(
            cur_p and (cur_p["bubbles"] or cur_p["meme_id"] or cur_p["meme_query"] or cur_p.get("reaction_emoji"))
        )
        need_new_plan = (
            cur_p is None
            or (_cur_has_content and line_to is not None and cur_p["reply_to_msg_id"] != line_to)
            or (
                _cur_has_content
                and line_mention_pid is not None
                and cur_p["mention_person_id"] != line_mention_pid
            )
        )
        if need_new_plan:
            cur_p = {
                "bubbles": [],
                "reply_to_msg_id": line_to,
                "mention_person_id": line_mention_pid,
                "meme_id": line_meme_id,
                "meme_query": line_meme_query,
                "reaction_emoji": line_react_emoji,
                "reaction_msg_id": line_react_msg_id,
            }
            plain_plans.append(cur_p)
        else:
            if line_to and not cur_p["reply_to_msg_id"]:
                cur_p["reply_to_msg_id"] = line_to
            if line_mention_pid and not cur_p["mention_person_id"]:
                cur_p["mention_person_id"] = line_mention_pid
            if line_meme_id and not cur_p["meme_id"]:
                cur_p["meme_id"] = line_meme_id
            if line_meme_query and not cur_p["meme_query"]:
                cur_p["meme_query"] = line_meme_query
            if line_react_emoji and not cur_p.get("reaction_emoji"):
                cur_p["reaction_emoji"] = line_react_emoji
                cur_p["reaction_msg_id"] = line_react_msg_id

        if ln and len(cur_p["bubbles"]) < 4:
            cur_p["bubbles"].append(ln[:320])

    built_plain: list[SpeechPlan] = []
    for p_idx, item in enumerate(plain_plans[:3]):
        b_list = list(item["bubbles"])
        m_id = item["meme_id"]
        m_query = item["meme_query"]
        m_only = bool((m_id or m_query) and not b_list)
        r_emoji = item.get("reaction_emoji")
        r_mid = item.get("reaction_msg_id")
        r_only = bool(r_emoji and not b_list and not m_only)
        if not b_list and not m_only and not r_only:
            continue
        rid = item["reply_to_msg_id"]
        if p_idx == 0 and not rid and env.auto_fallback_reply_id:
            rid = env.auto_fallback_reply_id
        if rid and rid.isdigit() and len(rid) >= 6 and env.platform == "qq":
            rid = f"ob_{rid}"
        if r_emoji and not r_mid:
            r_mid = rid or env.auto_fallback_reply_id
        built_plain.append(
            SpeechPlan(
                intent=(b_list[0] if b_list else (m_query or m_id or (f"[react:{r_emoji}]" if r_emoji else "")))[:400],
                bubbles=b_list,
                reply_to_msg_id=rid,
                target_person_id=env.fallback_target_pid if len(plain_plans) == 1 else None,
                mention_person_id=item["mention_person_id"],
                meme_query=m_query,
                meme_id=m_id,
                meme_only=m_only,
                reaction_emoji=r_emoji,
                reaction_msg_id=r_mid,
                privacy_checked=True,
            )
        )

    if not built_plain:
        return ParseResult(
            PlannerDecision(
                action="silent", thought=thought_txt, reason="planner_plain_empty_after_filter",
                used_memory_ids=plain_used_mems, used_self_note_ids=plain_used_notes, mood_delta=plain_md,
            ),
            txt[:300],
        )

    trace_obj: dict[str, Any] = {}
    if thought_txt:
        trace_obj["thought"] = thought_txt
    if len(built_plain) == 1:
        bp0 = built_plain[0]
        if bp0.reply_to_msg_id:
            trace_obj["to"] = bp0.reply_to_msg_id
        if bp0.mention_person_id:
            trace_obj["target_person_id"] = bp0.mention_person_id
        if bp0.bubbles:
            trace_obj["reply"] = bp0.bubbles
        if bp0.meme_id or bp0.meme_query:
            trace_obj["meme"] = bp0.meme_id or bp0.meme_query
        if bp0.reaction_emoji:
            trace_obj["react"] = bp0.reaction_emoji
    else:
        trace_obj["replies"] = [
            {
                **({"to": bp.reply_to_msg_id} if bp.reply_to_msg_id else {}),
                **({"target_person_id": bp.mention_person_id} if bp.mention_person_id else {}),
                **({"reply": bp.bubbles} if bp.bubbles else {}),
                **({"meme": bp.meme_id or bp.meme_query} if (bp.meme_id or bp.meme_query) else {}),
            }
            for bp in built_plain
        ]
    if mood_word:
        trace_obj["mood"] = mood_word
    if plain_used_mems:
        trace_obj["mem"] = plain_used_mems
    return ParseResult(
        PlannerDecision(
            action="speak",
            thought=thought_txt,
            reason=thought_txt[:80] or "direct_plain_text",
            used_memory_ids=plain_used_mems,
            used_self_note_ids=plain_used_notes,
            mood_delta=plain_md,
            speech_plan=built_plain[0],
            extra_plans=built_plain[1:],
        ),
        _dumps_capped_trace(trace_obj, max_chars=900),
    )


def _autonomy_blocked(thought: str, reason: str, raw: str) -> ParseResult:
    return ParseResult(
        PlannerDecision(action="silent", thought=thought, reason=reason),
        str(raw or "")[:300],
        retryable=True,
    )


def parse_autonomy_json_output(raw_text: str, env: ParseEnvironment) -> ParseResult:
    """Parse ONLY compact autonomy JSON. Legacy nested envelopes and plain text are rejected."""
    txt, rc_tail = _normalise_text(raw_text, env.reasoning_content)
    thought_fallback = (rc_tail[-220:] if rc_tail else "").strip()[:300]
    if not txt:
        return _autonomy_blocked(thought_fallback, "autonomy_json_empty", txt)
    try:
        parsed = json.loads(txt)
    except (TypeError, ValueError):
        return _autonomy_blocked(thought_fallback, "autonomy_json_invalid", txt)
    if not isinstance(parsed, dict):
        return _autonomy_blocked(thought_fallback, "autonomy_json_not_object", txt)
    if any(k in parsed for k in LEGACY_PROTOCOL_KEYS):
        return _autonomy_blocked(thought_fallback, "autonomy_legacy_json_rejected", txt)
    unknown = sorted(set(parsed) - AUTONOMY_JSON_KEYS)
    if unknown:
        return _autonomy_blocked(thought_fallback, "autonomy_json_unknown_keys:" + ",".join(unknown[:4]), txt)

    raw_silent = parsed.get("silent", False)
    if not isinstance(raw_silent, bool):
        return _autonomy_blocked(thought_fallback, "autonomy_json_bad_silent_type", txt)
    raw_reply = parsed.get("reply")
    bubbles: list[str] = []
    if raw_reply is not None:
        if isinstance(raw_reply, str):
            if raw_reply.strip():
                bubbles = [raw_reply.strip()[:320]]
        elif isinstance(raw_reply, list):
            if any(not isinstance(x, str) for x in raw_reply):
                return _autonomy_blocked(thought_fallback, "autonomy_json_bad_reply_type", txt)
            bubbles = [str(x).strip()[:320] for x in raw_reply if str(x).strip()][:4]
        else:
            return _autonomy_blocked(thought_fallback, "autonomy_json_bad_reply_type", txt)

    raw_to_stream = parsed.get("to_stream")
    if raw_to_stream is not None and not isinstance(raw_to_stream, str):
        return _autonomy_blocked(thought_fallback, "autonomy_json_bad_to_stream_type", txt)
    raw_mood = parsed.get("mood")
    if raw_mood is not None and not isinstance(raw_mood, str):
        return _autonomy_blocked(thought_fallback, "autonomy_json_bad_mood_type", txt)
    raw_mem = parsed.get("mem")
    if raw_mem is not None and not isinstance(raw_mem, (str, list)):
        return _autonomy_blocked(thought_fallback, "autonomy_json_bad_mem_type", txt)

    thought_txt = str(parsed.get("thought") or "").strip()[:300] or thought_fallback
    mood_word = str(raw_mood or "").strip()[:20] or None
    plain_md = MoodDelta(valence=0.0, arousal=0.0, label=mood_word) if mood_word else None
    used_mems = [
        m for m in (_map_mem_ref(x, env) for x in _as_list(raw_mem)) if m and m in env.injected_memory_ids
    ][:12]
    to_stream = str(raw_to_stream or "").strip() or None

    trace_obj = dict(parsed)
    if thought_txt and not str(trace_obj.get("thought") or "").strip():
        trace_obj["thought"] = thought_txt

    if raw_silent is True or not bubbles:
        return ParseResult(
            PlannerDecision(
                action="silent", thought=thought_txt, reason="autonomy_json_silent",
                used_memory_ids=used_mems, mood_delta=plain_md,
            ),
            _dumps_capped_trace(trace_obj, max_chars=900),
        )

    plan = SpeechPlan(
        intent=bubbles[0][:400],
        bubbles=bubbles,
        target_stream_id=to_stream,
        meme_only=False,
        privacy_checked=True,
    )
    return ParseResult(
        PlannerDecision(
            action="speak",
            thought=thought_txt,
            reason=thought_txt[:80] or "autonomy_json",
            used_memory_ids=used_mems,
            mood_delta=plain_md,
            speech_plan=plan,
        ),
        _dumps_capped_trace(trace_obj, max_chars=900),
    )
