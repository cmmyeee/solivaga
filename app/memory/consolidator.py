from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from datetime import datetime
from typing import Any
from app.config import ConfigManager
from app.db.sqlite import Database
from app.llm.gateway import extract_json_object
from app.llm.router import BrainModelRouter
from app.schemas import VisibilityScope
from .bot_aliases import AliasRegex
from .indexer import MAX_MEMORY_SUMMARY_CHARS, MemoryIndexer, clip_memory_summary
from .person_store import PersonStore
from .scopes import scope_is_public_thread, stream_visibility
from .vault import MemoryVault
from app.memory.thread_cluster import (
    ThreadClusterMixin,
    _fold_consecutive as _fold_consecutive,  # noqa: F401
    _is_low_signal_text as _is_low_signal_text,  # noqa: F401
    _is_meaningful_batch as _is_meaningful_batch,  # noqa: F401
    _mentions_any_name as _mentions_any_name,  # noqa: F401
    _msg_key as _msg_key,  # noqa: F401
    _scrub_ghost_fields as _scrub_ghost_fields,  # noqa: F401
    _split_quote_prefix as _split_quote_prefix,  # noqa: F401
    _strip_pure_media_placeholders as _strip_pure_media_placeholders,  # noqa: F401
    _FILLER_MSG_RE as _FILLER_MSG_RE,  # noqa: F401
    _FOLD_MAX_CHARS as _FOLD_MAX_CHARS,  # noqa: F401
    _LOW_SIGNAL_MSG_RE as _LOW_SIGNAL_MSG_RE,  # noqa: F401
    _MEDIA_PLACEHOLDER_RE as _MEDIA_PLACEHOLDER_RE,  # noqa: F401
    _QUESTION_RE as _QUESTION_RE,  # noqa: F401
    _QUOTE_PREFIX_RE as _QUOTE_PREFIX_RE,  # noqa: F401
)


_BAD_EPISODE_SUMMARY_RE = re.compile(
    r"(?:未提供记忆|无法压缩|^\.\.\.$|^……$|^\[[^\]]+\]:|刚才让本地\s*DSH|自我进化|"
    r"(?:^|[，。\s])(?:我是)?(?:助手|SELF)(?:[，。\s]|$)|只发了?一张?图片.{0,8}无文字|未配文字|\.py\b|\.mjs\b|[A-Za-z]:\\|"
    r"测试重启|回复是否正常|代理是否)",
    re.IGNORECASE,
)
# `[引用:ob_xxx “原话”]` 常占 80~120 字，必须在截断前剥离，否则真正的新发言被截没。
# Consecutive same-person bursts up to this length collapse into one `×N` line (spam folding).
# 单人/私聊场景里模型常凭空编出“对 [群聊] 说了…”，这类摘要一律作废。
_FABRICATED_AUDIENCE_RE = re.compile(
    r"对\s*[\[【（(]?\s*(?:群聊|群里|群友|大家|网友|观众|所有人)\s*[\]】）)]?\s*(?:说|讲|问|聊|喊|道)"
)
# 纯水话（纯表情/单字敷衍）永远没有整编价值，直接标 consolidated=2 跳过
_BRACKET_AT_RE = re.compile(r"\[@([^\[\]]{1,24})\]")
_TRANSIENT_GIST_RE = re.compile(
    r"感到困惑并追问|询问.{1,8}是什么意思|是否记住当日|测试.{0,6}连通|查名册确认|发了张图片|刚测试"
)
_OTHER_BOT_CONTENT_RE = AliasRegex(r"{other}|其他机器人")

# ---------------------------------------------------------------------------
# Prompt 片段：V1 侧产（人物速写/语感/黑话/群梗/成长反馈/纠错）与 V2 抽取共用同一份调用，
# 避免 V1+V2 双跑带来的两倍 token 消耗。
# ---------------------------------------------------------------------------
def _default_side_product_rules() -> str:
    """Lazy import to avoid `app.memory -> app.brain -> app.memory` import cycle."""
    from app.brain.prompt_overrides import DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS

    return DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS
_V1_JSON_TAIL = (
    "严格输出 JSON：{\"skip\":false,\"summary\":\"...\",\"keywords\":\"词1 词2 词3\","
    "\"emotion\":\"neutral|happy|funny|tired|annoyed\",\"importance\":0.5,"
    "\"personality\":null,\"memory_corrections\":[],"
    "\"person_updates\":[{\"person_id\":\"...\",\"is_bot\":null,\"short_gist\":\"\",\"short_gist_update\":\"\",\"revise_reason\":\"\",\"fact\":\"\",\"fact_ops\":[]}]}"
)
_SKIP_RULE = (
    "宁空勿凑：大多数无新事实的闲聊拌嘴应直接跳过或让 `facts: []` / `person_updates: []`。\n"
    "若材料属于以下情况，请在 `skip` 字段填 true：\n"
    "- 纯打招呼/测试/单字刷屏/斗图（如“在吗”“e”“是。”“测试重启”）；\n"
    "- 机器人抽卡/签到/开播下播/早安晚安报时等模板刷屏（如 /今日猪猪、开播通知）；\n"
    "- 纯情绪互怼、调参修bug抱怨、吐槽人机/抢话/记错关系且无新客观事实（如“你怎么老骂我”“太敷衍了”“说话像人机/鱼八股/少记小事”）；\n"
    "- 群友让其他机器人胡编的虚构故事或整活段子（不要把虚构桥段存成真实经历）。\n"
    "反之，若出现新客观事实、明确约定、新偏好/禁忌或完整有趣事件（如“我不吃牛肉”“约好周末打以撒”），填 `skip: false`。\n"
)


def _normalize_mem_action(parsed: dict[str, Any]) -> str:
    """Normalize the V3 action; missing mem_action keeps legacy skip/ADD semantics."""
    raw = parsed.get("mem_action") if isinstance(parsed, dict) else None
    if raw is None or not str(raw).strip():
        return "NONE" if isinstance(parsed, dict) and parsed.get("skip") is True else "ADD"
    action = str(raw).strip().upper()
    return action if action in {"ADD", "UPDATE", "DELETE", "NONE"} else "INVALID"


# 承诺、禁忌、核心偏好：这些是"以后还会用到"的记忆，importance 必须被抬起来。
_IMPORTANT_MEMORY_RE = re.compile(
    r"答应|承诺|说好|约定|以后(?:都|别|要)|别再|不许|禁止|不能|禁忌|底线|过敏|讨厌|最(?:喜欢|爱)|"
    r"每天|每周|固定|习惯|叫我|称呼|生日|纪念|重要|必须|一定要"
)


def _boost_importance(base: float, text: str, *, bump: float = 0.18) -> float:
    """模型给的 importance 普遍虚低（实测 hot 均值 0.37），按内容特征兜底抬高。"""
    imp = max(0.0, min(1.0, float(base)))
    if _IMPORTANT_MEMORY_RE.search(str(text or "")):
        imp = min(1.0, imp + bump)
    return imp


_PUSHBACK_MSG_RE = re.compile(
    r"看不懂|没看懂|你在说什么|你在说些什么|说话有逻辑吗|走远点|别聊.{0,6}了|能不能不聊|"
    r"不要这么抽象|正常说|聊点现实|聊点别的|什么词啊|老是.{0,6}瞎编|老是集中"
)
_NEG_FEEDBACK_RE = re.compile(
    r"先停|收梗|别硬编|别瞎编|没逻辑|看不懂|换.{0,4}话题|别再聊|不要再|太抽象|胡说"
)


def batch_has_pushback(
    msgs: list[dict[str, Any]],
    parsed: dict[str, Any],
    *,
    bot_pids: set[str] | None = None,
    bot_names: set[str] | None = None,
) -> bool:
    """本批对话里如果真人群友表现出困惑、叫停或吐槽没逻辑，绝不能反向把同批台词封为高光或常驻群梗。"""
    fl = parsed.get("feedback_lesson")
    if isinstance(fl, dict):
        fl_txt = f"{fl.get('trait') or ''} {fl.get('reason') or ''}"
        if _NEG_FEEDBACK_RE.search(fl_txt):
            return True
    bpids = bot_pids or set()
    bnames = bot_names or set()
    for m in msgs:
        if m.get("is_self"):
            continue
        pid = str(m.get("person_id") or "")
        sname = str(m.get("sender_name") or "").strip()
        if pid in bpids or (sname and sname in bnames):
            continue
        txt = _split_quote_prefix(m.get("content_text"))[2]
        if _PUSHBACK_MSG_RE.search(txt):
            return True
    return False








def _batch_mode(chat_type: str, msgs: list[dict[str, Any]]) -> str:
    """Pick the summarization template: multi-person group / 1-on-1 / solo self-narration.

    `web:main` 与 `autonomy:*` 这类单人随想以前被硬套 `[谁] 对 [谁]` 三元组，模型只好凭空编出
    “对 [群聊] 说了…”。这里按本批是否真的存在其它发言人分流。
    """
    if chat_type == "group":
        return "group"
    for m in msgs:
        if m.get("is_self"):
            continue
        pid = str(m.get("person_id") or "").strip()
        if pid or str(m.get("sender_name") or "").strip():
            return "pair"
    return "solo"


_PID_LEAK_RE = re.compile(r"[（(]?\s*pid\s*=\s*p_[0-9a-f]{6,16}\s*[)）]?", re.IGNORECASE)


def _is_other_bot_only_batch(
    msgs: list[dict[str, Any]],
    bot_pids: set[str],
    bot_names: set[str],
) -> bool:
    """True when the batch contains no self messages and no substantive human text
    (only other bots, possibly mixed with stickers/emojis or <5-char fillers like '不晚/太早了')."""
    if not msgs or (not bot_pids and not bot_names):
        return False
    has_other_bot = False
    for m in msgs:
        if m.get("is_self"):
            return False
        pid = str(m.get("person_id") or "").strip()
        sname = str(m.get("sender_name") or "").strip()
        if pid in bot_pids or sname in bot_names:
            has_other_bot = True
            continue
        body = _strip_pure_media_placeholders(_split_quote_prefix(m.get("content_text"))[2])
        if body and not _is_low_signal_text(body) and len(body) >= 5:
            return False
    return has_other_bot


def _detect_ghost_entities(
    summary: str,
    *,
    msgs: list[dict[str, Any]],
    ancestors: list[dict[str, Any]],
    known_names: set[str],
    canon_names: dict[str, str],
    self_name: str,
    present_aliases: dict[str, list[str]] | None = None,
) -> list[str]:
    """Zero-hardcoding anti-hallucination check: flag any known entity name (or self_name)
    injected into `summary` even though it neither spoke nor appeared in any source text."""
    sum_low = str(summary or "").lower()
    if not sum_low:
        return []
    present_low: set[str] = set()
    corpus_parts: list[str] = []
    aliases_map = present_aliases or {}
    for m in [*(ancestors or []), *(msgs or [])]:
        if m.get("is_self") and self_name:
            present_low.add(self_name.lower())
        pid = str(m.get("person_id") or "").strip()
        sname = str(m.get("sender_name") or "").strip()
        if sname:
            present_low.add(sname.lower())
        if pid and pid in canon_names and canon_names[pid]:
            present_low.add(str(canon_names[pid]).strip().lower())
        if pid and pid in aliases_map:
            for al in aliases_map[pid]:
                if str(al or "").strip():
                    present_low.add(str(al).strip().lower())
        corpus_parts.append(str(m.get("content_text") or ""))
    corpus_low = "\n".join(corpus_parts).lower()

    candidates: set[str] = {str(n).strip() for n in (known_names or set()) if len(str(n).strip()) >= 2}
    if self_name and len(self_name.strip()) >= 2:
        candidates.add(self_name.strip())

    ghosts: list[str] = []
    for name in sorted(candidates):
        nlow = name.lower()
        if nlow in present_low:
            continue
        if nlow.isascii():
            pat = rf"(?<![a-z0-9_]){re.escape(nlow)}(?![a-z0-9_])"
            if re.search(pat, corpus_low):
                continue
            if re.search(pat, sum_low):
                ghosts.append(name)
        else:
            if nlow in corpus_low:
                continue
            if nlow in sum_low:
                ghosts.append(name)
    return ghosts















def _is_bad_summary(summary: str) -> bool:
    s = re.sub(r"\s+", " ", str(summary or "")).strip()
    if len(s) < 12:
        return True
    if _BAD_EPISODE_SUMMARY_RE.search(s):
        return True
    return False


def _safe_float(value: Any, default: float) -> float:
    """模型输出的 importance/valence 常混进 "high"/"0.7分" 这类字符串，一律降级默认值而不是崩整轮。"""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):  # NaN / inf
        return default
    return out


class ConsolidationError(RuntimeError):
    """整理模型调用本身失败（超时/限流/不可解析），与「这批没信息量」区分开：前者必须保持未巩固以便重试。"""


class MemoryConsolidator(ThreadClusterMixin):
    """Background sleep/daydream consolidator: raw -> hot (<=24h) -> fuzzy pointer + md archive (>24h).

    V2 模式下额外把每个话题线程解纠缠后写成统一 `memories` 原子事件与 `person_facts` 槽位，
    V1 的 hot_episode / 指针 / 群梗 / 速写等侧产仍由同一次模型调用产出（不双跑）。
    """

    def __init__(
        self,
        config: ConfigManager,
        db: Database,
        vault: MemoryVault,
        persons: PersonStore,
        indexer: MemoryIndexer,
        router: BrainModelRouter,
        self_notes: Any = None,
        persona_store: Any = None,
        self_model: Any = None,
        compaction: Any = None,
        proposal_store: Any = None,
    ) -> None:
        self.config = config
        self.db = db
        self.vault = vault
        self.persons = persons
        self.indexer = indexer
        self.router = router
        self.self_notes = self_notes
        self.persona_store = persona_store
        self.self_model = self_model
        self.compaction = compaction
        self.proposal_store = proposal_store
        self._cycle_lock = asyncio.Lock()
        # 每个流的整理模型连续失败计数（避免毒批无限重试，也避免一次性把消息当"无内容"丢掉）
        self._summarize_failures: dict[str, int] = {}
        self._summarize_max_retries = 3
        # Per-stream transient error backoff (ms epoch) to avoid hammering dead APIs 10x in 1s.
        self._stream_backoff_until: dict[str, int] = {}
        self._stream_backoff_sec = 600
        self._personality_review_at: dict[str, int] = {}
        self.last_failed_batches = 0
        self.last_extract_error = ""

    # ------------------------------------------------------------------
    # 通用小工具
    # ------------------------------------------------------------------
    @property
    def engine(self) -> str:
        return str(getattr(self.config.app.memory, "engine", "v2") or "v2").strip().lower()




    # ------------------------------------------------------------------
    # V2：线程解纠缠
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # V2：单簇抽取（一次调用同时产出事件、槽位事实与 V1 侧产）
    # ------------------------------------------------------------------
    def _cluster_scope(self, chat_type: str, stream_id: str) -> str:
        sid = str(stream_id or "")
        if sid.startswith("autonomy:"):
            return "autonomy"
        if chat_type == "private":
            return "private"
        return "chat"

    def _cluster_visibility(self, chat_type: str, stream_id: str, msgs: list[dict[str, Any]]) -> str:
        sid = str(stream_id or "")
        if sid.startswith("autonomy:"):
            return "global"
        if chat_type == "private":
            peer = next(
                (
                    str(m.get("person_id"))
                    for m in msgs
                    if not m.get("is_self") and str(m.get("person_id") or "") not in ("", "SELF", "UNKNOWN")
                ),
                "",
            )
            return f"private:{peer}" if peer else "owner_only"
        if chat_type == "web":
            return "owner_only"
        return stream_visibility(sid)

    @staticmethod
    def _render_similar_candidates(candidates: list[dict[str, Any]] | None) -> str:
        """Render only short aliases, never raw memory_id or arbitrary candidate fields."""
        out: list[str] = []
        for idx, cand in enumerate((candidates or [])[:5]):
            if not isinstance(cand, dict):
                continue
            alias = str(cand.get("alias") or f"M{idx}").strip().upper()
            if not re.fullmatch(r"M[0-4]", alias):
                alias = f"M{idx}"
            summary = re.sub(r"\s+", " ", str(cand.get("summary") or "")).strip()[:180]
            if not summary:
                continue
            ts = int(cand.get("event_ts") or cand.get("created_at") or 0)
            stamp = datetime.fromtimestamp(ts / 1000).strftime("%m-%d %H:%M") if ts > 0 else "--:--"
            out.append(f"- {alias} ({stamp}): {summary}")
        body = "\n".join(out) if out else "（无候选旧记忆；只能 ADD 或 NONE）"
        return (
            "【库里已有相似旧记忆（判断重复/更新/纠错用；只允许填 M0..M4，严禁自造编号）】\n"
            + body
        )

    def _owner_context(self, stream_id: str, chat_type: str) -> bool:
        ctype = str(chat_type or "").strip().lower()
        sid = str(stream_id or "").strip()
        if ctype == "web" or sid.startswith("web:"):
            return True
        if ctype != "private":
            return False
        try:
            owner_ids = {
                str(x).strip() for x in (getattr(self.config.app.onebot, "owner_ids", []) or []) if str(x).strip()
            }
        except Exception:
            owner_ids = set()
        return bool(sid.rsplit(":", 1)[-1] in owner_ids)

    def _candidate_allowed(self, unit: Any, *, stream_id: str, chat_type: str) -> bool:
        """Visibility/authorization gate for both prompt candidates and destructive actions."""
        ctype = str(chat_type or "").strip().lower()
        sid = str(stream_id or "").strip()
        if ctype == "public_thread" or scope_is_public_thread(sid):
            return False
        if str(getattr(unit, "status", "") or "") != "active":
            return False
        if int(getattr(unit, "legacy", 0) or 0) != 0:
            return False
        mem_cfg = getattr(getattr(self.config, "app", None), "memory", None)
        unified_open = bool(getattr(mem_cfg, "unified_memory_pool", True)) and not bool(
            getattr(mem_cfg, "strict_group_privacy", False)
        )
        if unified_open or self._owner_context(sid, ctype):
            return True
        vis = str(getattr(unit, "visibility", "") or "")
        src_scope = str(getattr(unit, "source_scope", "") or "")
        row_stream = str(getattr(unit, "stream_id", "") or "")
        if vis == "owner_only":
            return False
        if ctype == "group" and (vis == "owner_only" or vis.startswith("private:")):
            return False
        if row_stream and row_stream == sid:
            return True
        return vis == "global" and src_scope != "autonomy"

    async def _authorized_target(self, memory_id: str, *, stream_id: str, chat_type: str) -> Any | None:
        mid = str(memory_id or "").strip()
        if not mid:
            return None
        try:
            target = await self.indexer.get_memory(mid)
        except Exception:
            return None
        if target is None or not self._candidate_allowed(target, stream_id=stream_id, chat_type=chat_type):
            return None
        return target

    async def _collect_similar_candidates(
        self,
        msgs: list[dict[str, Any]],
        recent_active: list[dict[str, Any]],
        *,
        stream_id: str,
        chat_type: str,
    ) -> list[dict[str, Any]]:
        """Full-library vector candidates (or recent fallback), capped at 5 and visibility filtered."""
        probe_parts: list[str] = []
        for msg in list(msgs)[-24:]:
            try:
                body = _split_quote_prefix(str(msg.get("content_text") or ""))[2]
            except Exception:
                body = str(msg.get("content_text") or "")
            if body.strip():
                probe_parts.append(body.strip())
        probe = re.sub(r"\s+", " ", " ".join(probe_parts)).strip()[-1200:]
        out: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _add(unit: Any, score: float = 0.0) -> None:
            if len(out) >= 5:
                return
            mid = str(getattr(unit, "memory_id", "") or "")
            if not mid or mid in seen:
                return
            if not self._candidate_allowed(unit, stream_id=stream_id, chat_type=chat_type):
                return
            seen.add(mid)
            out.append(
                {
                    "alias": f"M{len(out)}",
                    "memory_id": mid,
                    "summary": str(getattr(unit, "summary", "") or ""),
                    "event_ts": int(getattr(unit, "event_ts", 0) or 0),
                    "score": round(float(score), 4),
                }
            )

        if probe:
            try:
                similar = await self.indexer.find_similar_memories(probe, top_k=5, min_cos=0.70)
            except Exception:
                similar = []
            for unit, score in similar or []:
                _add(unit, score)
        for row in recent_active or []:
            if len(out) >= 5:
                break
            mid = str((row or {}).get("memory_id") or "").strip() if isinstance(row, dict) else ""
            if not mid or mid in seen:
                continue
            try:
                unit = await self.indexer.get_memory(mid)
            except Exception:
                unit = None
            if unit is not None:
                _add(unit, 0.0)
        return out

    async def _plan_memory_arbitration(
        self,
        parsed: dict[str, Any],
        *,
        candidates: list[dict[str, Any]],
        stream_id: str,
        chat_type: str,
    ) -> tuple[str, Any | None, list[str], str]:
        """Resolve V3 action/target with alias-only target mapping and authorization checks.

        `target_alias` accepts exactly the M0..M4 aliases injected this round. Legacy
        `supersedes` entries may still be aliases, or a real id only when that exact id
        was injected as a candidate this round (old protocol compatibility); arbitrary
        model-invented ids are never actionable.
        """
        action = _normalize_mem_action(parsed)
        if action == "NONE":
            return "NONE", None, [], "none"
        if action == "INVALID":
            return "INVALID", None, [], "invalid_action"

        alias_map: dict[str, dict[str, Any]] = {}
        for idx, cand in enumerate((candidates or [])[:5]):
            if not isinstance(cand, dict):
                continue
            alias = str(cand.get("alias") or f"M{idx}").strip().upper()
            if re.fullmatch(r"M[0-4]", alias) and str(cand.get("memory_id") or "").strip():
                alias_map[alias] = cand
        candidate_ids = {str(c.get("memory_id") or "") for c in alias_map.values()}

        target: Any | None = None
        reason = ""
        if action in ("UPDATE", "DELETE"):
            raw_alias = str(parsed.get("target_alias") or "").strip().upper()
            if raw_alias in alias_map:
                target = await self._authorized_target(
                    str(alias_map[raw_alias].get("memory_id") or ""),
                    stream_id=stream_id,
                    chat_type=chat_type,
                )
                if target is None:
                    reason = "target_unavailable_or_unauthorized"
            else:
                reason = "invalid_target_alias"
            if action == "DELETE" and target is None:
                return "NOOP", None, [], reason or "invalid_target_alias"
            if action == "UPDATE" and target is None:
                # 新增一条是安全的；绝不把无效/越权 alias 当成覆盖旧条。
                action = "ADD"

        supersede_ids: list[str] = []
        if action in ("ADD", "UPDATE"):
            raw_refs = parsed.get("supersedes")
            if isinstance(raw_refs, list):
                for raw_ref in raw_refs[:5]:
                    s = str(raw_ref or "").strip()
                    if not s:
                        continue
                    rid = ""
                    m_alias = re.match(r"(?i)^(M[0-4])\b", s)
                    if m_alias:
                        alias_cand = alias_map.get(m_alias.group(1).upper())
                        if alias_cand:
                            rid = str(alias_cand.get("memory_id") or "")
                    else:
                        m_id = re.search(r"mem_[0-9a-zA-Z]{6,}", s)
                        if m_id:
                            candidate_rid = m_id.group(0)
                            # Legacy protocol accepts a raw id only when it was one of
                            # this round's injected candidates; never an arbitrary id.
                            if candidate_rid in candidate_ids:
                                rid = candidate_rid
                    if not rid or rid in supersede_ids:
                        continue
                    if target is not None and rid == str(getattr(target, "memory_id", "") or ""):
                        continue
                    checked = await self._authorized_target(rid, stream_id=stream_id, chat_type=chat_type)
                    if checked is not None:
                        supersede_ids.append(rid)
            if action == "UPDATE" and target is not None:
                tid = str(getattr(target, "memory_id", "") or "")
                if tid and tid not in supersede_ids:
                    supersede_ids.append(tid)
        return action, target, supersede_ids, reason

    def build_cluster_prompt(
        self,
        *,
        cluster: dict[str, Any],
        msgs: list[dict[str, Any]],
        mode: str,
        bot_pids: set[str],
        bot_names: set[str],
        canon_names: dict[str, str],
        quote_map: dict[str, dict[str, Any]],
        recent_active: list[dict[str, Any]],
        similar_candidates: list[dict[str, Any]] | None = None,
        existing_facts: list[dict[str, Any]],
        self_name: str,
        parent_summary: str = "",
        owner_names: list[str] | None = None,
    ) -> tuple[str, str]:
        """只渲染提示词、不调用模型（供离线回填/影子验收复用同一套排版）。"""
        anc_lines = [
            f"[只读前情 {a['msg_id']}] {a.get('sender_name') or a.get('person_id') or '网友'}: "
            f"{_split_quote_prefix(a.get('content_text'))[2][:120]}"
            for a in (cluster.get("ancestors") or [])
        ]
        lines = [
            self._render_msg_line(
                m,
                repeats=1,
                bot_pids=bot_pids,
                bot_names=bot_names,
                canon_names=canon_names,
                quote_map=quote_map,
                self_name=self_name,
                with_id=True,
            )
            for m in msgs[-40:]
        ]
        if mode == "group":
            summary_rule = (
                "你是 SoulFlow 记忆整编器。把下面【同一线程】的对话整理成一条可独立阅读的原子事件。\n"
                "`[pid|消息号]` 前缀是发言人身份锚点；`名字[=规范名]` 里的规范名是该群友档案名（换群名片时请统一用规范名）；\n"
                "`〔回应 X:“…”〕` 与【只读前情】是背景，不是本轮新动作，绝不能把被引用的旧话记成本轮发生的事。\n"
            )
        elif mode == "pair":
            summary_rule = (
                "你是 SoulFlow 记忆整编器。把下面这段一对一对话整理成一条可独立阅读的原子事件。\n"
                f"`[pid|消息号]` 前缀是发言人身份锚点；只有两方：我({self_name}) 与对方，必须点明对方名字；\n"
                "`〔回应 X:“…”〕` 与【只读前情】是被引用的旧话，不是本轮新内容，严禁把私聊写成多人群聊。\n"
            )
        else:
            summary_rule = (
                f"你是 SoulFlow 记忆整编器。把下面这段我({self_name})独处时的记录整理成一条可独立阅读的原子事件。\n"
                f"以“我({self_name})”为主语写自己看了/想了/做了什么；严禁编造“对 [群聊]/对 [某人] 说了”这种不存在的对象，也不要虚构听众。\n"
            )

        sys_prompt = (
            summary_rule
            + "字段要求：\n"
            "1. summary：45~150 字忠实摘要，只陈述本段原文明确发生的事与具体发言人；"
            "**严禁猜测或补全原文未出现的人名**，原文使用模糊指代（如“他/那个人/主人/主人大人”）时原样保留（例如“某机器人称其主人开播”），绝不脑补归属。\n"
            "2. entities：字符串数组，仅含关键人名/物品/食物/地点/专有名词（禁含“已核实/meme/日常”等废标签）。\n"
            "3. keywords_aliases：字符串，补充 4~8 个口语近义/同义搜索词（空格分隔，例如“理了光头”补“秃头 没头发 剃光”）。\n"
            "4. category：'episode' | 'stream_lore' | 'knowledge'。\n"
            "5. mem_action：'ADD' | 'UPDATE' | 'DELETE' | 'NONE' 四选一。"
            "NONE=本段核心信息已有 M* 完整涵盖，或纯水聊拌嘴/斗图/发呆，跳过；"
            "UPDATE=对某条 M* 有新进展/补充/更正，填 target_alias 并给出合并后的完整 summary；"
            "DELETE=有人明确否认/指出某条 M* 记错了，填 target_alias（不新写垃圾条）；"
            "ADD=确属库里没有的新事件/新知识。"
            "target_alias 只允许填本轮【库里已有相似旧记忆】列出的 M0..M4；严禁填真实 memory_id 或自造编号。\n"
            "6. supersedes：兼容旧协议的数组，只允许填本轮列出的 M0..M4；绝不能填真实 memory_id。\n"
            "7. facts：数组，仅提取跨天有用事实，每项 {person_id, category('identity'|'preference'|'taboo'|'temporary_state'|'bot_meta'), "
            "slot_key, content, addressee_target('SELF'|'OTHER_BOT'|'PEER'), is_banter(bool), confidence(0~1), ttl_days(int|null)}。\n"
            "   - 单值槽不加后缀（如 nickname_for_bot）；多值偏好/禁忌槽**必须带子实体后缀**（如 diet_dislike:香菜, game_fav:以撒, drink_fav:美式咖啡）；\n"
            "   - 若【已有槽位】中已有同语义事实，**必须沿用其完全相同的 slot_key**；\n"
            "   - slot_key 只写**属性名**，不写具体值、更不写整句：写 `reply_length_pref`，不要写 `reply_length_pref:嫌机器人回消息字数太多`；"
            "写 `taboo_video_stats`，不要写 `taboo_video_stats:爱听人提自己视频播放量`；写 `game_fav:以撒`，不要写 `game_fav:卡关时会开以撒控制台作弊`；\n"
            "   - slot_key 标识部分 ≤ 24 字符，冒号后的后缀只放**子实体名**且 ≤ 8 字；\n"
            "   - 这几个常用单值键固定用现成的，别自造同义变体：`nickname_for_bot`(对我的称呼)、`speech_style`(说话风格)、"
            "`student_status`(学生身份)、`qq_number`、`bilibili_up`、`relation_to_bot`；\n"
            "   - **一个键只装一条规则**：同一个键第二次写入会覆盖上一次。意思不同的要求必须另起更具体的键"
            "（“别每条都回长段”用 `reply_length_pref`、“别把一句拆成两条发”用 `reply_split_pref`、"
            "“别抬杠反问”用 `taboo_contest`），严禁把两件事塞进同一个键；\n"
            "   - **绝对禁止**为群内其他机器人（如 `[其他机器人:某某]` 及其名字本身）建立任何规则或槽位（不要用 `:某某` 之类的机器人名后缀）；"
            "凡针对 `[其他机器人:...]` 说的称呼/回复字数/闭嘴/态度要求，addressee_target 必须标 'OTHER_BOT'，且不得提取进任何人的事实；\n"
            "   - **绝对禁止**提取针对机器人调试/运维的临时抱怨（例如“太人机/话多/出bug重启/热记忆只有几条/默认表情包/少刷屏”）；\n"
            "   - 发言人陈述自身客观偏好/禁忌/饮食习惯（即使是对其他机器人或群友说的，如不吃香菜/玩某款游戏），仍正常提取为该发言人事实；\n"
            "   - 明显玩笑起哄/夸张反话/斗图斗嘴不要提取为人格事实；确需记录时必须标 is_banter: true、confidence <= 0.45。\n"
            + _SKIP_RULE
            + (
                self.config.get_prompt("consolidator_side_products", _default_side_product_rules())
                if hasattr(self.config, "get_prompt")
                else _default_side_product_rules()
            )
            + "严格输出单个 JSON：{\"skip\":false,\"mem_action\":\"ADD|UPDATE|DELETE|NONE\",\"target_alias\":\"M0\","
            "\"summary\":\"...\",\"entities\":[],\"keywords_aliases\":\"...\","
            "\"category\":\"episode\",\"supersedes\":[],\"facts\":[],"
            "\"emotion\":\"neutral|happy|funny|tired|annoyed\",\"importance\":0.5,"
            "\"personality\":null,\"memory_corrections\":[],"
            "\"person_updates\":[{\"person_id\":\"...\",\"is_bot\":null,\"short_gist\":\"\",\"short_gist_update\":\"\",\"revise_reason\":\"\",\"fact\":\"\",\"fact_ops\":[]}]}"
        )
        grounding_lines: list[str] = [f"- 我（本系统自身）= {self_name}"]
        clean_owners = [str(o).strip() for o in (owner_names or []) if str(o).strip() and str(o).strip() != "主人"]
        if clean_owners:
            grounding_lines.append(
                f"- 已确认的主人 = {' / '.join(dict.fromkeys(clean_owners))}（系统硬配置确认，记录时勿写成“自称”，也绝不是 {self_name} 本人）"
            )
        clean_bots = sorted({str(b).strip() for b in (bot_names or set()) if str(b).strip()})
        if clean_bots:
            grounding_lines.append(
                f"- 已知其他机器人 = {' / '.join(clean_bots)}（其他机器人提到的“主人/主人大人”均指其各自的主人，严禁归属到 {self_name}）"
            )
        grounding_block = "【确定身份锚定（硬事实，严禁违背或脑补）】\n" + "\n".join(grounding_lines) + "\n\n"
        user_prompt = (
            grounding_block
            + (("【只读上游引用前情】\n" + "\n".join(anc_lines) + "\n\n") if anc_lines else "")
            + (("【本线程前情摘要（上一段落盘，仅作背景，不是本轮新内容）】\n" + parent_summary + "\n\n")
               if parent_summary else "")
            + "【本线程对话消息】\n"
            + "\n".join(lines)
            + "\n\n【已有槽位（防键名漂移，同义请复用）】\n"
            + json.dumps(existing_facts, ensure_ascii=False)
            + "\n\n" + self._render_similar_candidates(similar_candidates if similar_candidates is not None else recent_active)
        )
        return sys_prompt, user_prompt

    async def _extract_cluster(
        self,
        *,
        stream_id: str,
        chat_type: str,
        cluster: dict[str, Any],
        bot_pids: set[str],
        bot_names: set[str],
        canon_names: dict[str, str],
        quote_map: dict[str, dict[str, Any]],
        recent_active: list[dict[str, Any]],
        similar_candidates: list[dict[str, Any]] | None = None,
        existing_facts: list[dict[str, Any]],
        self_name: str,
        parent_summary: str = "",
    ) -> dict[str, Any] | None:
        msgs: list[dict[str, Any]] = list(cluster["msgs"])
        if not _is_meaningful_batch(msgs):
            return None
        # 纯 bot 自言自语（如 web:main / 群聊里自主冒泡发出后无人回应）不再二次整编成 chat 记忆，
        # 彻底消灭自主分享回声重复注水；原文仍完整保留在 raw_messages。
        if msgs and all(bool(m.get("is_self")) for m in msgs) and str(stream_id or "") != "autonomy:self":
            return None
        mode = _batch_mode(chat_type, msgs)
        if mode == "group" and _is_other_bot_only_batch(msgs, bot_pids, bot_names):
            return None
        part_pids: list[str] = []
        detected_addressees: list[str] = []
        for m in msgs:
            pid = str(m.get("person_id") or "")
            if pid and pid not in ("SELF", "UNKNOWN") and pid not in part_pids:
                part_pids.append(pid)
            for a in _BRACKET_AT_RE.findall(str(m.get("content_text") or "")):
                if a == "我" or a == self_name:
                    detected_addressees.append("SELF")
                elif a in bot_names or _OTHER_BOT_CONTENT_RE.search(a):
                    detected_addressees.append(f"bot:{a}")

        if not self.router.is_ready("consolidator"):
            # 没配模型 / 离线：用确定性摘要兜底，保证线程状态机与 V1 侧产仍然前进
            parts: list[str] = []
            for m, repeats in _fold_consecutive(msgs[-10:]):
                who = "我" if m.get("is_self") else (m.get("sender_name") or "网友")
                txt = _split_quote_prefix(m.get("content_text"))[2][:80]
                if txt and not _LOW_SIGNAL_MSG_RE.match(txt):
                    tag = f"(×{repeats})" if repeats > 1 else ""
                    parts.append(f"{who}聊到{tag}{txt}")
            if not parts:
                return None
            return {
                "summary": "；".join(parts[:3])[:220],
                "entities": [],
                "keywords_aliases": "",
                "category": "episode",
                "importance": 0.45,
                "person_updates": [],
                "_part_pids": part_pids,
                "_addressees": detected_addressees,
            }

        owner_names: list[str] = []
        known_entity_names: set[str] = set(bot_names)
        known_entity_names.update(v for v in canon_names.values() if v)
        present_aliases: dict[str, list[str]] = {}
        try:
            p_meta_rows = await self.db.fetchall("SELECT person_id, display_name, relationship, aliases_json FROM persons")
            for pr in p_meta_rows:
                dn = str(pr.get("display_name") or "").strip()
                pid_r = str(pr.get("person_id") or "").strip()
                if len(dn) >= 2:
                    known_entity_names.add(dn)
                if str(pr.get("relationship") or "") == "owner" and dn:
                    owner_names.append(dn)
                if pid_r and pr.get("aliases_json"):
                    try:
                        als = json.loads(str(pr.get("aliases_json") or "[]"))
                        if isinstance(als, list):
                            present_aliases[pid_r] = [str(a).strip() for a in als if str(a or "").strip()]
                    except Exception:
                        pass
        except Exception:
            pass

        if similar_candidates is None:
            similar_candidates = await self._collect_similar_candidates(
                msgs, recent_active, stream_id=stream_id, chat_type=chat_type
            )

        sys_prompt, user_prompt = self.build_cluster_prompt(
            cluster=cluster,
            msgs=msgs,
            mode=mode,
            bot_pids=bot_pids,
            bot_names=bot_names,
            canon_names=canon_names,
            quote_map=quote_map,
            recent_active=recent_active,
            similar_candidates=similar_candidates,
            existing_facts=existing_facts,
            self_name=self_name,
            parent_summary=parent_summary,
            owner_names=owner_names,
        )

        parsed: dict[str, Any] = {}
        last_err = ""
        ghost_retry_note = ""
        ancestors = list(cluster.get("ancestors") or [])
        raw_ce = str(getattr(self.config.app.memory, "consolidator_reasoning_effort", "high") or "").strip().lower()
        cons_effort: str | None = raw_ce if raw_ce in ("none", "low", "high", "max") else None
        for attempt in range(2):
            cur_user = user_prompt if not ghost_retry_note else f"{user_prompt}\n\n{ghost_retry_note}"
            try:
                resp = await self.router.complete(
                    "consolidator",
                    [{"role": "system", "content": sys_prompt}, {"role": "user", "content": cur_user}],
                    temperature=0.1,
                    max_tokens=4096,
                    reasoning_effort=cons_effort,
                )
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"[:160]
                continue
            cand = extract_json_object(resp.content)
            if not isinstance(cand, dict):
                last_err = "整理模型返回无法解析的 JSON"
                continue
            if cand.get("skip") is True:
                parsed = cand
                break
            _action_hint = _normalize_mem_action(cand)
            if _action_hint in ("NONE", "DELETE", "INVALID"):
                # DELETE/NONE 不需要 summary；未知 action 也不能因为“没有摘要”被误重试。
                parsed = cand
                break
            cand_sum = _PID_LEAK_RE.sub("", re.sub(r"\s+", " ", str(cand.get("summary") or ""))).strip()
            if len(cand_sum) >= 8 and not (set(cand_sum) <= {".", "…", " "}):
                cand["summary"] = cand_sum
                ghosts = _detect_ghost_entities(
                    cand_sum,
                    msgs=msgs,
                    ancestors=ancestors,
                    known_names=known_entity_names,
                    canon_names=canon_names,
                    self_name=self_name,
                    present_aliases=present_aliases,
                )
                if ghosts:
                    if attempt == 0:
                        ghost_retry_note = (
                            f"【纠偏重试】你刚才的摘要凭空提到了本段原文与发言人中从未出现过的对象（{'、'.join(ghosts)}）。"
                            "请严格仅根据原文明确出现的内容重写 summary，未知指代原样保留，不要猜测人名。"
                        )
                        last_err = f"摘要出现幽灵实体: {ghosts}"
                        continue
                    # 第二次仍出现幽灵实体：退回纯原文客观摘录，绝不让脑补人名或原始图片占位符入库
                    raw_parts: list[str] = []
                    for m, _rep in _fold_consecutive(msgs[-6:]):
                        who = self_name if m.get("is_self") else (m.get("sender_name") or "群友")
                        txt = _strip_pure_media_placeholders(_split_quote_prefix(m.get("content_text"))[2])[:70]
                        if txt and not _is_low_signal_text(txt):
                            raw_parts.append(f"{who}：{txt}")
                    if raw_parts:
                        cand["summary"] = "；".join(raw_parts[:3])[:180]
                        cand["entities"] = [e for e in (cand.get("entities") or []) if str(e) not in ghosts]
                        _scrub_ghost_fields(cand, ghosts)
                        parsed = cand
                        break
                    # 无可读纯文本时宁可跳过，也绝不把图片占位符拼成坏摘要
                    return None
                parsed = cand
                break
            last_err = "整理模型返回空摘要"
        if not parsed:
            self.last_extract_error = last_err or "整理模型两次均无有效输出"
            raise ConsolidationError(self.last_extract_error)
        if parsed.get("skip") is True:
            return None
        summary = _PID_LEAK_RE.sub("", re.sub(r"\s+", " ", str(parsed.get("summary") or ""))).strip()
        if mode != "group" and _FABRICATED_AUDIENCE_RE.search(summary):
            return None
        parsed["summary"] = summary
        parsed["_memory_candidates"] = list(similar_candidates or [])
        parsed["_part_pids"] = part_pids
        parsed["_addressees"] = detected_addressees
        return parsed

    async def _write_cluster_facts(
        self,
        parsed: dict[str, Any],
        *,
        stream_id: str,
        visibility: str,
        msg_ids: list[str],
        name_to_pid: dict[str, str],
        now: int,
        authors: set[str] | None = None,
    ) -> list[str]:
        """双层归因门禁：对别的机器人的称呼规则、以及"某机器人该叫什么"这类内容绝不落进真人档案。

        `authors` 是本段真正发过言的人。抽取模型很喜欢把"A 转述的 C 的喜好"当成 C 的事实，
        这种第三方转述不能直接升格成 `confirmed`——降级为 `tentative`（保留信息但不算定论），
        本人亲口说的才允许 confirmed。这是对"甲口中的乙"这类造梗/起哄的确定性兜底。
        """
        part_pids = [str(p) for p in parsed.get("_part_pids") or []]
        addressees = set(parsed.get("_addressees") or [])
        # 本段真正开过口的人（`_part_pids` 本身就是从发言人身上收集的，这里允许调用方传更准的集合）
        spoke = set(authors) if authors is not None else set(part_pids)
        fact_ids: list[str] = []
        raw_facts = parsed.get("facts") if isinstance(parsed.get("facts"), list) else []
        for f in raw_facts[:12]:
            if not isinstance(f, dict):
                continue
            raw_pid = str(f.get("person_id") or "").strip()
            f_pid = raw_pid if raw_pid in part_pids else name_to_pid.get(raw_pid, "")
            if not f_pid:
                # 完全无法归属到任何真人（模型瞎编的 id/名字）→ 丢弃
                continue
            # 本人本段没开过口 = 这是"甲转述的乙"，最多算 tentative，不许升格成定论
            is_third_party = f_pid not in spoke
            f_cat = str(f.get("category") or "preference").strip().lower()
            if f_cat not in ("identity", "preference", "taboo", "temporary_state", "bot_meta", "personality"):
                continue
            addr = str(f.get("addressee_target") or "").strip().upper()
            from .person_store import is_polluted_person_fact

            slot_key = str(f.get("slot_key") or f_cat).strip()
            f_content = str(f.get("content") or "")
            if is_polluted_person_fact(
                f_cat,
                slot_key,
                f_content,
                addr,
                addressees=addressees,
                require_self_for_bot_meta=True,
            ):
                continue
            ttl_days = f.get("ttl_days")
            exp_at = None
            if f_cat == "temporary_state":
                try:
                    days = max(1, min(30, int(ttl_days))) if ttl_days else 7
                except (TypeError, ValueError):
                    days = 7
                exp_at = now + days * 86_400_000
            conf = _safe_float(f.get("confidence"), 0.75)
            banter = bool(f.get("is_banter"))
            if is_third_party:
                # 当事人本段根本没说话：只能是转述，不许升格成 confirmed
                conf = min(conf, 0.45)
                banter = True
            # 群聊防玩梗污染：公开群聊里单次/中置信推断的长期人物槽位（identity/preference/taboo/personality）
            # 不靠“群里多刷两遍梗”就自动转正，而是落 tentative 等待主人 WebUI 一键确认；
            # 私聊/主人直说（非群聊）或极高置信(>=0.90)明确自述仍正常直通 confirmed。
            is_group_surface = bool(visibility.startswith("stream:") and ":group:" in visibility)
            manual_gate = bool(
                is_group_surface
                and f_cat in ("identity", "preference", "taboo", "personality")
                and (banter or is_third_party or conf < 0.90)
            )
            need_corrob = (
                (f_cat == "personality" and conf < 0.88)
                or (f_cat in ("taboo", "bot_meta") and (banter or conf < 0.72))
            )
            fid = await self.persons.upsert_fact(
                person_id=f_pid,
                category=f_cat,
                slot_key=slot_key,
                content=f_content,
                visibility=visibility,
                source_stream=stream_id,
                addressee_scope=addr,
                confidence=conf,
                is_banter=banter,
                source_msg_ids=msg_ids,
                expires_at=exp_at,
                now_ms=now,
                require_corroboration=need_corrob,
                require_manual_confirm=manual_gate,
            )
            if fid:
                fact_ids.append(fid)
        return fact_ids

    # ------------------------------------------------------------------
    # V1 侧产落盘（人物速写/成长反馈/纠错）
    # ------------------------------------------------------------------
    async def _apply_side_effects(
        self,
        parsed: dict[str, Any],
        *,
        sid: str,
        chat_type: str,
        msgs: list[dict[str, Any]],
        bot_pids: set[str],
        bot_names: set[str],
        name_to_pid: dict[str, str],
        recent_eps: list[dict[str, Any]],
        write_hot_episode: bool = True,
    ) -> dict[str, Any]:
        """把一次模型输出里的所有 V1 侧产落盘；V2 主写也复用这一段，保证人设与语感不退化。"""
        # Apply any explicit memory_corrections detected from human denials/corrections
        for corr in (parsed.get("memory_corrections") or [])[:2]:
            if not isinstance(corr, dict):
                continue
            c_type = str(corr.get("target_type") or "").strip().lower()
            c_id = str(corr.get("target_id") or "").strip()
            c_act = str(corr.get("action") or "delete").strip().lower()
            c_txt = str(corr.get("corrected_text") or "").strip()
            if not c_id:
                continue
            # 模型经常把 memory_id 标成 hot_episode，按 ID 前缀纠回来
            if c_id.startswith("mem_") and c_type != "memory":
                c_type = "memory"
            if c_type == "memory":
                target = await self._authorized_target(c_id, stream_id=sid, chat_type=chat_type)
                if target is not None:
                    # 只纠正还活着的事件：本轮 supersedes 已经把它软失效的话，
                    # 再把状态翻回 active 会制造"active 但 superseded_by 指向新事件"的矛盾行。
                    if c_act == "delete":
                        await self.indexer.update_memory_status(c_id, "archived")
                    elif c_act == "replace" and c_txt:
                        await self.indexer.update_memory_status(c_id, "active", summary=clip_memory_summary(c_txt, MAX_MEMORY_SUMMARY_CHARS))
        summary_txt = str(parsed.get("summary") or "").strip()
        if summary_txt:
            # 同步刷新滚动 L1 vibe_summary，保证【刚聊到哪】不陈旧
            await self.db.execute(
                "UPDATE chat_streams SET vibe_summary = ? WHERE stream_id = ?",
                (summary_txt[:600], sid),
            )

        from .person_store import is_polluted_short_gist

        self_texts = [str(m.get("content_text") or "") for m in msgs if m.get("is_self")]
        bot_texts = [
            str(m.get("content_text") or "")
            for m in msgs
            if str(m.get("person_id") or "") in bot_pids or str(m.get("sender_name") or "").strip() in bot_names
        ]
        human_texts = [
            _split_quote_prefix(m.get("content_text"))[2]
            for m in msgs
            if not m.get("is_self")
            and str(m.get("person_id") or "") not in bot_pids
            and str(m.get("sender_name") or "").strip() not in bot_names
        ]
        pushback = batch_has_pushback(msgs, parsed, bot_pids=bot_pids, bot_names=bot_names)

        for upd in parsed.get("person_updates") or []:
            if not isinstance(upd, dict) or not upd.get("person_id"):
                continue
            raw_target = str(upd["person_id"]).strip()
            target_pid = name_to_pid.get(raw_target, raw_target)
            existing_person = await self.persons.get(target_pid)
            if not existing_person:
                continue
            cur_rel = str(existing_person.relationship or "").strip().lower()
            new_rel: str | None = None
            raw_is_bot = upd.get("is_bot")
            if isinstance(raw_is_bot, bool):
                # 自动识别机器人绝不覆盖主人或已确认熟人；误标成机器人时允许改回普通人
                if raw_is_bot and cur_rel in ("", "stranger", "acquaintance"):
                    new_rel = "bot"
                elif (not raw_is_bot) and cur_rel == "bot":
                    new_rel = "stranger"

            new_gist = None
            old_gist = (existing_person.short_gist or "").strip()
            old_is_transient = bool(old_gist and _TRANSIENT_GIST_RE.search(old_gist))
            old_is_polluted = bool(old_gist and is_polluted_short_gist(old_gist))
            old_is_stub = bool(old_gist and len(old_gist) < 6)
            _now_ms = int(time.time() * 1000)
            old_is_stale = bool(
                old_gist
                and int(existing_person.updated_at or 0) > 0
                and (_now_ms - int(existing_person.updated_at or 0)) > 14 * 86_400_000
            )
            cand_gist = str(upd.get("short_gist") or "").strip()
            cand_upd = str(upd.get("short_gist_update") or "").strip()
            _mem_cfg = getattr(getattr(getattr(self, "config", None), "app", None), "memory", None)
            strict_priv = bool(getattr(_mem_cfg, "strict_group_privacy", False)) if _mem_cfg is not None else False
            if strict_priv and chat_type in ("private", "web"):
                # 严格群隐私模式下，short_gist 作为跨窗口共享的轨 A 关系底色，不接收私聊/Web 私域细节；
                # 关闭严格群隐私时放行更新，避免长期只用私聊或网页端时人物印象永久空白不同步。
                cand_gist = ""
                cand_upd = ""
            revise_reason = str(upd.get("revise_reason") or "").strip()
            explicit_doubt = bool(revise_reason and cand_upd and not pushback)
            if not old_gist:
                if (
                    len(cand_gist) >= 6
                    and "测试" not in cand_gist
                    and not _TRANSIENT_GIST_RE.search(cand_gist)
                    and not is_polluted_short_gist(cand_gist)
                ):
                    new_gist = cand_gist
            elif old_is_transient or old_is_polluted or old_is_stale or old_is_stub or explicit_doubt or new_rel == "bot":
                # 除陈旧/污点外，当整理器给出明确 revise_reason（非单轮摩擦）或刚识别出机器人身份时，允许修订旧总印象。
                chosen_upd = cand_upd or cand_gist
                if (
                    len(chosen_upd) >= 6
                    and chosen_upd != old_gist
                    and "测试" not in chosen_upd
                    and not _TRANSIENT_GIST_RE.search(chosen_upd)
                    and not is_polluted_short_gist(chosen_upd)
                ):
                    new_gist = chosen_upd
            if new_gist is not None or new_rel is not None:
                await self.persons.update_impression(target_pid, relationship=new_rel, short_gist=new_gist)
            ops_to_apply: list[dict[str, Any]] = [
                op_item for op_item in (upd.get("fact_ops") or []) if isinstance(op_item, dict)
            ]
            if ops_to_apply:
                fact_vis = self._cluster_visibility(chat_type, sid, msgs)
                # V1 legacy profile.md is never written anymore. Only sync replace/delete
                # revisions into scoped V2 person_facts (the single source of truth).
                if hasattr(self.persons, "revise_v2_fact"):
                    for op_item in ops_to_apply:
                        op_kind = str(op_item.get("op") or "").strip().lower()
                        if op_kind in ("replace", "delete"):
                            try:
                                await self.persons.revise_v2_fact(
                                    target_pid,
                                    action=op_kind,
                                    fact_tag=str(op_item.get("tag") or "").strip(),
                                    old_match=str(op_item.get("match") or op_item.get("target") or "").strip(),
                                    new_text=str(op_item.get("fact") or "").strip(),
                                    visibility=fact_vis,
                                    source_stream=sid,
                                )
                            except Exception:
                                pass

        # 性格复盘（低频）：只在同一个人的 12 小时内第一次出现时写，且必须是本段实际发言的真人
        part_pids = {
            str(m.get("person_id") or "").strip()
            for m in msgs
            if not m.get("is_self") and str(m.get("person_id") or "").strip() not in ("", "SELF", "UNKNOWN")
        }
        pers = parsed.get("personality")
        if isinstance(pers, dict) and pers.get("person_id") and pers.get("content"):
            pid_p = str(pers["person_id"]).strip()
            pid_p = name_to_pid.get(pid_p, pid_p)
            pers_now_ms = int(time.time() * 1000)
            last_at = self._personality_review_at.get(pid_p, 0)
            if pid_p and pid_p in part_pids and pid_p not in bot_pids and (pers_now_ms - last_at) >= 12 * 3600 * 1000:
                try:
                    # 性格事实的可见域跟着素材来源走：私聊里提炼的不能挂 global，
                    # 否则陌生人私聊里的"这个人什么样"会出现在任意群聊的人物块里。
                    await self.persons.upsert_fact(
                        person_id=pid_p,
                        category="personality",
                        slot_key=str(pers.get("slot_key") or "trait"),
                        content=str(pers["content"]).strip(),
                        visibility=self._cluster_visibility(chat_type, sid, msgs),
                        source_stream=sid,
                        confidence=0.8,
                        is_banter=False,
                        now_ms=pers_now_ms,
                        require_corroboration=True,
                        require_manual_confirm=(chat_type == "group"),
                    )
                    self._personality_review_at[pid_p] = pers_now_ms
                except Exception:
                    pass

        # Reflect concrete conversational style/interests into SELF.md through the unified PR path.
        # persona_store is a read-only legacy bootstrap source, never an automatic writer here.
        fl = parsed.get("feedback_lesson")
        if isinstance(fl, dict) and fl.get("trait") and self.self_model is not None:
            fl_cat = str(fl.get("category") or "speaking_habits").strip()
            fl_trait = str(fl.get("trait") or "").strip()
            is_meta_lecture = bool(
                fl_cat in ("speaking_habits", "attitude_notes")
                and re.search(
                    r"^(?:别|不要|少用|正常提问|回答前|回消息前|接话前|回复前|被追问时|接梗时|看梗图时|说话随口)|正面回答|汇报式|阅读理解|拆解|先看清图",
                    fl_trait,
                )
            )
            if not is_meta_lecture:
                owner_in_batch = False
                if chat_type in ("group", "private"):
                    try:
                        owner_uids = set(getattr(getattr(self.config.app, "onebot", None), "owner_ids", None) or [])
                        owner_rows = await self.db.fetchall(
                            "SELECT person_id, platform_uid FROM persons WHERE relationship = 'owner'"
                        )
                        owner_pids = {str(r["person_id"]) for r in owner_rows if r.get("person_id")}
                        owner_uids |= {str(r["platform_uid"]) for r in owner_rows if r.get("platform_uid")}
                        human_msgs = [m for m in msgs if not m.get("is_self")]
                        # 严禁用可随意修改的群名片 sender_name 判定主人身份；
                        # 群聊批次若夹杂非主人发言，不能仅因主人同批说过话就把整批反馈当作可信主人反馈。
                        def _is_owner_msg(m: dict[str, Any]) -> bool:
                            return (
                                str(m.get("person_id") or "") in owner_pids
                                or str(m.get("sender_uid") or "") in owner_uids
                            )
                        if human_msgs:
                            if chat_type == "group":
                                owner_in_batch = all(_is_owner_msg(m) for m in human_msgs)
                            else:
                                owner_in_batch = any(_is_owner_msg(m) for m in human_msgs)
                    except Exception:
                        owner_in_batch = False
                try:
                    # SELF.md 是全局自我层（会注入每个群聊的静态前缀）：只有主人本人在场
                    # （或控制台直聊）才允许把反馈沉淀成全局自我信念；且开启 PR 提案审阅制时严禁直写。
                    trusted_feedback = bool(owner_in_batch) or chat_type == "web"
                    if trusted_feedback and self.self_model is not None and fl_trait:
                        _sec_map = {
                            "self_understanding": "identity",
                            "attitude_notes": "identity",
                            "interests": "interests_and_life",
                            "self_boundaries": "social_resonance",
                            "speaking_habits": "voice_awareness",
                        }
                        delta_fb = {
                            "op": "add",
                            "section": _sec_map.get(fl_cat, "identity"),
                            "statement": fl_trait,
                            "trigger": str(fl.get("reason") or "对话反馈反思").strip(),
                        }
                        pr_req = bool(
                            getattr(getattr(self.config.app, "growth", None), "proposal_review_required", True)
                        )
                        if pr_req:
                            if self.proposal_store is not None:
                                ev_ids = [
                                    str(m.get("msg_id") or "")
                                    for m in msgs
                                    if not m.get("is_self") and m.get("msg_id")
                                ][:8]
                                await self.proposal_store.submit_proposal(
                                    kind="self_belief",
                                    title=f"整编反馈提案 ({fl_cat})：{fl_trait[:40]}",
                                    summary=str(fl.get("reason") or "对话反馈反思")[:200],
                                    payload={"deltas": [delta_fb]},
                                    evidence_msg_ids=ev_ids,
                                    source="consolidator_reflection",
                                    source_scope=str(sid),
                                    current_self_md=self.self_model.render_markdown(),
                                )
                        else:
                            known_names: set[str] = set()
                            try:
                                for pr in (await self.persons.list_all(limit=150)) or []:
                                    for nm in (
                                        getattr(pr, "display_name", "") or "",
                                        getattr(pr, "canonical_name", "") or "",
                                    ):
                                        s_nm = str(nm).strip()
                                        if len(s_nm) >= 2:
                                            known_names.add(s_nm)
                                    for al in (getattr(pr, "aliases", None) or []):
                                        s_al = str(al).split(":")[-1].strip()
                                        if len(s_al) >= 2:
                                            known_names.add(s_al)
                                    for card in (getattr(pr, "group_cards", None) or {}).values():
                                        s_cd = str(card or "").strip()
                                        if len(s_cd) >= 2:
                                            known_names.add(s_cd)
                            except Exception:
                                pass
                            self_name = str(getattr(getattr(self.config.app, "persona", None), "name", "") or "")
                            self.self_model.apply_deltas(
                                [delta_fb],
                                summary=f"整编反馈同步 ({fl_cat})",
                                source="consolidator_reflection",
                                source_scope=str(sid),
                                private_self_policy=str(
                                    getattr(self.config.app.memory, "private_self_policy", "abstracted") or "abstracted"
                                ),
                                known_names=known_names,
                                self_name=self_name,
                                trusted_private=bool(owner_in_batch),
                            )
                except Exception:
                    pass

        return {"is_dup_ep": False, "hot_episode": None}

    # ------------------------------------------------------------------
    # 批次上下文准备
    # ------------------------------------------------------------------
    async def _stream_context(
        self,
        sid: str,
        msgs: list[dict[str, Any]],
        bot_pids: set[str],
        bot_names: set[str],
    ) -> dict[str, Any]:
        batch_pids = list(
            dict.fromkeys(
                str(m.get("person_id") or "")
                for m in msgs
                if str(m.get("person_id") or "") not in ("SELF", "UNKNOWN", "")
            )
        )
        person_ctx_lines: list[str] = []
        name_to_pid: dict[str, str] = {}
        # 本批出现的群名片 -> person_id，避免模型用临时群名片当 person_id 时写错档案
        for m in msgs:
            m_pid = str(m.get("person_id") or "").strip()
            m_card = str(m.get("sender_name") or "").strip()
            if m_pid and m_pid not in ("SELF", "UNKNOWN") and m_card:
                name_to_pid.setdefault(m_card, m_pid)
        # 档案规范名锚点（同一个人改群名片时也能对上号）
        canon_names: dict[str, str] = {}
        if batch_pids:
            placeholders = ",".join("?" for _ in batch_pids[:24])
            canon_rows = await self.db.fetchall(
                f"SELECT person_id, display_name FROM persons WHERE person_id IN ({placeholders})",
                tuple(batch_pids[:24]),
            )
            for cr in canon_rows:
                c_name = str(cr.get("display_name") or "").strip()
                if c_name:
                    canon_names[str(cr["person_id"])] = c_name
                    name_to_pid.setdefault(c_name, str(cr["person_id"]))
        for pid in batch_pids[:6]:
            prec = await self.persons.get(pid)
            if not prec:
                continue
            if prec.relationship == "bot":
                bot_pids.add(prec.person_id)
                if prec.display_name:
                    bot_names.add(prec.display_name.strip())
            if prec.display_name:
                name_to_pid[prec.display_name.strip()] = prec.person_id
            facts_txt = ""
            if hasattr(self.persons, "list_profile_facts_indexed"):
                indexed = self.persons.list_profile_facts_indexed(prec.profile_ref)
                if indexed:
                    shown_idx = indexed[:8]
                    facts_txt = " | 已有记录: " + "；".join(
                        f"[{e['idx']}]{('[' + e['tag'] + ']') if e['tag'] else ''}{e['body']}"
                        for e in shown_idx
                    )
            elif hasattr(self.persons, "read_profile_facts"):
                pf = self.persons.read_profile_facts(prec.profile_ref, limit=3)
                if pf:
                    facts_txt = " | 已有记录: " + "；".join(pf)
            person_ctx_lines.append(
                f"- {prec.display_name}(id={prec.person_id}, {prec.relationship}): {prec.short_gist or '暂无'}{facts_txt}"
            )
        # 优先读统一活体自我模型 SELF.md，不再看已退居兼容层的旧 7 抽屉 persona_store
        if self.self_model is not None and hasattr(self.self_model, "render_prompt_block"):
            trait_ctx = str(self.self_model.render_prompt_block() or "")
        elif self.persona_store is not None:
            trait_ctx = self.persona_store.render_prompt_block()
        else:
            trait_ctx = ""
        six_hours_ago = int(time.time() * 1000) - 6 * 3600 * 1000
        recent_eps = await self.db.fetchall(
            "SELECT memory_id AS episode_id, summary FROM memories "
            "WHERE stream_id = ? AND status = 'active' AND legacy = 0 AND event_ts >= ? "
            "ORDER BY event_ts DESC LIMIT 8",
            (sid, six_hours_ago),
        )
        return {
            "batch_pids": batch_pids,
            "name_to_pid": name_to_pid,
            "canon_names": canon_names,
            "person_context": "\n".join(person_ctx_lines),
            "trait_context": trait_ctx,
            "recent_eps": recent_eps,
            "ep_context": "\n".join(f"- {r['episode_id']}: {str(r['summary'] or '')[:90]}" for r in recent_eps[:6]),
        }

    async def _bot_sets(self) -> tuple[set[str], set[str]]:
        bot_rows = await self.db.fetchall(
            "SELECT person_id, platform_uid, display_name FROM persons WHERE relationship = 'bot'"
        )
        cfg_bot_uids = {str(u).strip() for u in (self.config.app.onebot.bot_ids or []) if str(u).strip()}
        bot_pids: set[str] = {str(r["person_id"]) for r in bot_rows if r.get("person_id")}
        bot_names: set[str] = {
            str(r["display_name"]).strip() for r in bot_rows if str(r.get("display_name") or "").strip()
        }
        if cfg_bot_uids:
            all_p_rows = await self.db.fetchall("SELECT person_id, platform_uid, display_name FROM persons")
            for pr in all_p_rows:
                if str(pr.get("platform_uid") or "") in cfg_bot_uids and pr.get("person_id"):
                    bot_pids.add(str(pr["person_id"]))
                    if str(pr.get("display_name") or "").strip():
                        bot_names.add(str(pr["display_name"]).strip())
        return bot_pids, bot_names

    # ------------------------------------------------------------------
    # V2 主流程
    # ------------------------------------------------------------------
    async def consolidate_threads_v2(self, min_idle_sec: int = 300) -> dict[str, int]:
        """按话题线程整编：静默 8 分钟收口，40 条 / 30 分钟硬上限强制落盘并原地续接。"""
        cfg = self.config.app.memory
        now = int(time.time() * 1000)
        cutoff = now - max(0, min_idle_sec) * 1000
        idle_ms = max(1, int(cfg.thread_idle_close_sec)) * 1000
        max_pending = max(4, int(cfg.thread_max_pending))
        max_span_ms = max(60, int(cfg.thread_max_span_sec)) * 1000
        settle_ms = int(cfg.supersede_window_sec) * 1000

        streams = await self.db.fetchall(
            """
            SELECT DISTINCT r.stream_id, COALESCE(s.chat_type, 'group') AS chat_type
            FROM raw_messages r
            LEFT JOIN chat_streams s ON s.stream_id = r.stream_id
            WHERE r.consolidated = 0 AND r.created_at <= ?
            """,
            (cutoff,),
        )
        bot_pids, bot_names = await self._bot_sets()
        self_name = str(getattr(getattr(self.config.app, "persona", None), "name", "") or "我")
        stats = {
            "memories": 0,
            "merged_into_existing": 0,
            "facts": 0,
            "threads_flushed": 0,
            "threads_open": 0,
            "skipped": 0,
            "failed": 0,
            "mem_updates": 0,
            "mem_deletes": 0,
            "mem_none": 0,
            "arbitration_rejected": 0,
        }

        for st in streams:
            sid = st["stream_id"]
            chat_type = str(st.get("chat_type") or "group")
            if chat_type == "public_thread" or scope_is_public_thread(sid):
                await self.db.execute(
                    "UPDATE raw_messages SET consolidated = 2 WHERE stream_id = ? AND consolidated = 0 AND created_at <= ?",
                    (sid, cutoff),
                )
                stats["skipped"] += 1
                continue
            if int(self._stream_backoff_until.get(sid) or 0) > now:
                continue
            max_batches_per_stream = 3
            stream_aborted = False
            for _batch_idx in range(max_batches_per_stream):
                if stream_aborted:
                    break
                msgs = await self.db.fetchall(
                    "SELECT * FROM raw_messages WHERE stream_id = ? AND consolidated = 0 AND created_at <= ? "
                    "ORDER BY created_at ASC, message_seq ASC, rowid ASC LIMIT 80",
                    (sid, cutoff),
                )
                if not msgs:
                    break
                batch_progressed = False
                batch_had_open = False
                clusters, filler_ids = await self.disentangle_for_consolidation(sid, msgs)
                if filler_ids:
                    await self.db.executemany(
                        "UPDATE raw_messages SET consolidated = 2 WHERE msg_id = ?",
                        [(mid,) for mid in filler_ids],
                    )
                    batch_progressed = True
                if not clusters:
                    if len(msgs) < 80:
                        break
                    continue

                quote_map = await self._load_quote_map(sid, msgs)
                visibility = self._cluster_visibility(chat_type, sid, msgs)
                scope = self._cluster_scope(chat_type, sid)
                # 硬上限切段长度：单次喂给模型的段不超过 40 条（与 prompt 渲染窗口一致）
                seg_size = max(4, min(max_pending, 40))
                # 被硬上限复位过（first_msg_ts=0）的线程，若新簇没有引用锚点，按**时间邻近**认领：
                # 水位线里只存消息号不存发言人，所以这里只按时间判定，不做"人"的猜测。
                open_wms = await self.indexer.list_open_watermarks(sid)
                reset_threads = [w for w in open_wms if int(w.get("first_msg_ts") or 0) == 0]
                reset_thread_ids = {str(w.get("thread_id") or "") for w in reset_threads}

                for cluster in clusters:
                    if stream_aborted:
                        break
                    c_msgs: list[dict[str, Any]] = list(cluster["msgs"])
                    c_msgs.sort(key=lambda m: int(m.get("created_at") or 0))
                    if not c_msgs:
                        continue
                    thread_id = str(cluster["thread_id"])
                    if not cluster.get("ancestors") and reset_threads and thread_id not in reset_thread_ids:
                        first_ts_of_cluster = int(c_msgs[0].get("created_at") or 0)
                        hits = sorted(
                            (
                                (abs(first_ts_of_cluster - int(w.get("last_msg_ts") or 0)),
                                 int(w.get("last_msg_ts") or 0),
                                 str(w.get("thread_id") or ""))
                                for w in reset_threads
                                if w.get("last_msg_ts")
                                and abs(first_ts_of_cluster - int(w.get("last_msg_ts") or 0)) <= max_span_ms
                            ),
                            key=lambda x: x[0],
                        )
                        if len(hits) == 1:
                            thread_id = hits[0][2]
                        elif len(hits) > 1 and (hits[1][0] - hits[0][0]) >= 60_000:
                            thread_id = hits[0][2]
                    segments = [c_msgs[i : i + seg_size] for i in range(0, len(c_msgs), seg_size)]
                    prior = await self.indexer.get_thread_watermark(sid, thread_id)
                    last_mem_id = (prior or {}).get("last_memory_id")
                    wm_first = int((prior or {}).get("first_msg_ts") or 0)

                    for seg_idx, seg in enumerate(segments):
                        seg_first = int(seg[0].get("created_at") or now)
                        seg_last = int(seg[-1].get("created_at") or now)
                        pending_ids = [str(m["msg_id"]) for m in seg]
                        first_ts = wm_first or seg_first
                        is_last_seg = seg_idx == len(segments) - 1
                        hard_cap = (
                            (not is_last_seg)
                            or len(seg) >= max_pending
                            or (now - first_ts) >= max_span_ms
                        )
                        idle_closed = (now - seg_last) >= idle_ms
                        # Only reset first_msg_ts=0 / keep state='open' when a long thread is STILL active.
                        # If the thread has already gone idle (idle_closed=True), close it cleanly instead
                        # of leaving zombie open watermarks behind (consolidate_interval == max_span_sec).
                        hard_cap_reset = bool(hard_cap and not idle_closed)
                        if is_last_seg and not (hard_cap or idle_closed):
                            # 线程还热着，先落水位线，等下一轮再收口
                            await self.indexer.upsert_thread_watermark(
                                stream_id=sid,
                                thread_id=thread_id,
                                root_msg_id=str(cluster["root_msg_id"]),
                                last_msg_id=pending_ids[-1],
                                last_memory_id=last_mem_id,
                                first_msg_ts=first_ts,
                                last_msg_ts=seg_last,
                                pending_count=len(seg),
                                pending_msg_ids=pending_ids,
                                state="open",
                                now_ms=now,
                            )
                            stats["threads_open"] += 1
                            batch_had_open = True
                            break

                        seg_cluster = {
                            **cluster,
                            "thread_id": thread_id,
                            "msgs": seg,
                            # 前情只在第一段给：后续段的上下文已经在 parent memory 里
                            "ancestors": (cluster.get("ancestors") or []) if seg_idx == 0 else [],
                        }
                        ctx = await self._stream_context(sid, seg, bot_pids, bot_names)
                        peer_pid_vis = ""
                        if chat_type == "private":
                            priv_vis = self._cluster_visibility(chat_type, sid, seg)
                            if priv_vis.startswith("private:"):
                                peer_pid_vis = priv_vis.split(":", 1)[1]
                        existing_facts = await self.persons.list_active_slots(
                            ctx["batch_pids"],
                            chat_type=chat_type,
                            stream_id=sid,
                            peer_pid=peer_pid_vis,
                            is_owner=(chat_type == "web"),
                            strict_group=bool(getattr(self.config.app.memory, "strict_group_privacy", False)),
                            unified=bool(getattr(self.config.app.memory, "unified_memory_pool", True)),
                            now_ms=now,
                        )
                        recent_active = [
                            {"memory_id": r["memory_id"], "thread_id": r["thread_id"], "summary": str(r["summary"])[:120]}
                            for r in await self.db.fetchall(
                                "SELECT memory_id, thread_id, summary FROM memories "
                                "WHERE stream_id = ? AND status = 'active' AND legacy = 0 AND event_ts >= ? "
                                "ORDER BY event_ts DESC LIMIT 8",
                                (sid, now - settle_ms),
                            )
                        ]
                        memory_candidates = await self._collect_similar_candidates(
                            seg, recent_active, stream_id=sid, chat_type=chat_type
                        )

                        # 第 2 段起没有 ancestors（前情已在前一段落盘），把上一段摘要当上下文补回来，
                        # 否则"关键假设在第 1~40 条、反转发生在第 45 条"这种长线程会被模型判错。
                        parent_summary = ""
                        if seg_idx > 0 and last_mem_id:
                            try:
                                prev_mem = await self.indexer.get_memory(str(last_mem_id))
                            except Exception:
                                prev_mem = None
                            if prev_mem is not None:
                                parent_summary = str(prev_mem.summary)[:220]

                        try:
                            parsed = await self._extract_cluster(
                                stream_id=sid,
                                chat_type=chat_type,
                                cluster=seg_cluster,
                                parent_summary=parent_summary,
                                bot_pids=bot_pids,
                                bot_names=bot_names,
                                canon_names=ctx["canon_names"],
                                quote_map=quote_map,
                                recent_active=recent_active,
                                similar_candidates=memory_candidates,
                                existing_facts=existing_facts,
                                self_name=self_name,
                            )
                        except ConsolidationError as exc:
                            stats["failed"] += 1
                            # 失败计数按 (流, 线程) 记：按流记的话，同流里"好簇 + 毒簇"并存时
                            # 每个好簇都会把计数清零，毒簇永远到不了上限 → 无限重试。
                            fail_key = f"{sid}::{thread_id}"
                            fails = self._summarize_failures.get(fail_key, 0) + 1
                            self._summarize_failures[fail_key] = fails
                            self.last_failed_batches += 1
                            err_s = str(exc or "").lower()
                            is_transient = any(
                                k in err_s
                                for k in ("connect", "timeout", "timed out", "429", "502", "503", "504", "network", "unreachable")
                            )
                            if fails >= self._summarize_max_retries:
                                # 毒批：标掉免得每轮都烧一次模型调用
                                self._summarize_failures.pop(fail_key, None)
                                await self.db.executemany(
                                    "UPDATE raw_messages SET consolidated = 1 WHERE msg_id = ?",
                                    [(mid,) for mid in pending_ids],
                                )
                                await self.indexer.upsert_thread_watermark(
                                    stream_id=sid,
                                    thread_id=thread_id,
                                    root_msg_id=str(cluster["root_msg_id"]),
                                    last_msg_id=pending_ids[-1],
                                    last_memory_id=last_mem_id,
                                    first_msg_ts=first_ts,
                                    last_msg_ts=seg_last,
                                    pending_count=0,
                                    pending_msg_ids=[],
                                    state="closed",
                                    now_ms=now,
                                )
                                batch_progressed = True
                            if is_transient:
                                self._stream_backoff_until[sid] = now + self._stream_backoff_sec * 1000
                                stream_aborted = True
                            break
                        self._summarize_failures.pop(f"{sid}::{thread_id}", None)
                        self._stream_backoff_until.pop(sid, None)
                        batch_progressed = True
                        action = "ADD"
                        target = None
                        supersede_ids: list[str] = []
                        arb_reason = ""
                        if parsed is not None:
                            action, target, supersede_ids, arb_reason = await self._plan_memory_arbitration(
                                parsed,
                                candidates=memory_candidates,
                                stream_id=sid,
                                chat_type=chat_type,
                            )
                        if parsed is None or action in ("NONE", "INVALID", "NOOP"):
                            # 无信息量、整编判 NONE、未知动作或越权 DELETE：消息都必须消费并推进水位线，
                            # 否则同一批会永远占着 pending、反复烧模型。
                            if action == "NONE":
                                stats["mem_none"] += 1
                            elif action in ("INVALID", "NOOP"):
                                stats["arbitration_rejected"] += 1
                            stats["skipped"] += 1
                            async with self.db.transaction():
                                await self.db.executemany(
                                    "UPDATE raw_messages SET consolidated = 1 WHERE msg_id = ?",
                                    [(mid,) for mid in pending_ids],
                                )
                                await self.indexer.upsert_thread_watermark(
                                    stream_id=sid,
                                    thread_id=thread_id,
                                    root_msg_id=str(cluster["root_msg_id"]),
                                    last_msg_id=pending_ids[-1],
                                    last_memory_id=last_mem_id,
                                    first_msg_ts=0 if hard_cap_reset else first_ts,
                                    last_msg_ts=seg_last,
                                    pending_count=0,
                                    pending_msg_ids=[],
                                    state="open" if hard_cap_reset else "closed",
                                    now_ms=now,
                                    conn=self.db.conn,
                                )
                                await self.indexer.upsert_consolidation_checkpoint(
                                    sid, last_ts=seg_last, last_id=pending_ids[-1], conn=self.db.conn
                                )
                            wm_first = 0 if hard_cap_reset else first_ts
                            continue
                        if action == "ADD" and arb_reason:
                            # UPDATE 因别名无效/越权而降级为 ADD：安全新增，但记一次拒绝统计。
                            stats["arbitration_rejected"] += 1

                        # 一次事务内：事件/归档 + 槽位事实 + 水位线 + 已整编标记 + checkpoint
                        async with self.db.transaction():
                            ent_list = [str(e) for e in (parsed.get("entities") or []) if str(e).strip()]
                            imp_value = _boost_importance(
                                _safe_float(parsed.get("importance"), 0.6),
                                " ".join([str(parsed.get("summary") or ""), str(parsed.get("keywords_aliases") or "")]),
                            )
                            fact_ids: list[str] = []
                            if action == "DELETE":
                                target_id = str(getattr(target, "memory_id", "") or "")
                                # 从 prompt 到落库之间可能被人工修改/归档：事务内再校验一次。
                                checked = await self._authorized_target(target_id, stream_id=sid, chat_type=chat_type)
                                if checked is None:
                                    stats["arbitration_rejected"] += 1
                                    action = "NOOP"
                                    mem_id = str(last_mem_id or target_id or "")
                                else:
                                    await self.indexer.update_memory_status(target_id, "archived")
                                    mem_id = target_id
                                    await self._log_route(
                                        pool="episode",
                                        reason="DELETE",
                                        content=clip_memory_summary(getattr(checked, "summary", ""), 400),
                                        source_stream=sid,
                                        target_ref=target_id,
                                        evidence_ids=pending_ids,
                                        now=now,
                                    )
                            else:
                                # 知识池（自主上网见闻）同题材去重：只对 ADD 做原地合并；
                                # UPDATE 必须走 write_memory 的 supersedes 状态机，否则旧条不会被软失效。
                                merge_id = ""
                                if action == "ADD" and scope == "autonomy" and ent_list:
                                    merge_id = await self._find_autonomy_topic_match(ent_list, now=now)
                                if merge_id:
                                    await self.indexer.merge_autonomy_memory(
                                        memory_id=merge_id,
                                        importance=imp_value,
                                        event_ts=seg_last,
                                        source_msg_ids=pending_ids,
                                    )
                                    mem_id = merge_id
                                    stats["merged_into_existing"] += 1
                                    await self._log_route(
                                        pool="knowledge",
                                        reason="autonomy_topic_merge",
                                        content=clip_memory_summary(parsed.get("summary") or "", 400),
                                        source_stream=sid,
                                        target_ref=mem_id,
                                        evidence_ids=pending_ids,
                                        now=now,
                                    )
                                else:
                                    mem_id = await self.indexer.write_memory(
                                        summary=str(parsed["summary"]),
                                        entities=ent_list,
                                        keywords_aliases=str(parsed.get("keywords_aliases") or ""),
                                        category=str(parsed.get("category") or "episode"),
                                        source_scope=scope,
                                        visibility=visibility,
                                        stream_id=sid,
                                        thread_id=thread_id,
                                        participants=[str(p) for p in (parsed.get("_part_pids") or [])],
                                        addressee_ids=[str(a) for a in (parsed.get("_addressees") or [])],
                                        source_msg_ids=pending_ids,
                                        importance=imp_value,
                                        parent_memory_id=last_mem_id,
                                        # 只传本轮解析/授权过的真实 ID；模型原始字符串绝不直接落库。
                                        supersedes=supersede_ids,
                                        allow_cross_stream_supersede=True,
                                        event_ts=seg_last,
                                        now_ms=now,
                                    )
                                    await self._log_route(
                                        pool="knowledge" if str(parsed.get("category") or "") == "knowledge" else "episode",
                                        reason="UPDATE" if action == "UPDATE" else str(parsed.get("category") or "episode"),
                                        content=clip_memory_summary(parsed.get("summary") or "", 400),
                                        source_stream=sid,
                                        target_ref=mem_id,
                                        evidence_ids=pending_ids,
                                        now=now,
                                    )
                                fact_ids = await self._write_cluster_facts(
                                    parsed,
                                    stream_id=sid,
                                    visibility=visibility,
                                    msg_ids=pending_ids,
                                    name_to_pid=ctx["name_to_pid"],
                                    now=now,
                                    authors={
                                        str(m.get("person_id") or "")
                                        for m in seg
                                        if not m.get("is_self")
                                        and str(m.get("person_id") or "") not in ("", "SELF", "UNKNOWN")
                                    },
                                )
                            await self.db.executemany(
                                "UPDATE raw_messages SET consolidated = 1 WHERE msg_id = ?",
                                [(mid,) for mid in pending_ids],
                            )
                            await self.indexer.upsert_thread_watermark(
                                stream_id=sid,
                                thread_id=thread_id,
                                root_msg_id=str(cluster["root_msg_id"]),
                                last_msg_id=pending_ids[-1],
                                last_memory_id=mem_id,
                                first_msg_ts=0 if hard_cap_reset else first_ts,
                                last_msg_ts=seg_last,
                                pending_count=0,
                                pending_msg_ids=[],
                                state="open" if hard_cap_reset else "closed",
                                now_ms=now,
                                conn=self.db.conn,
                            )
                            await self.indexer.upsert_consolidation_checkpoint(
                                sid, last_ts=seg_last, last_id=pending_ids[-1], conn=self.db.conn
                            )
                        if action in ("ADD", "UPDATE"):
                            # Side effects invoke nested transactions (revise_v2_fact / personality upsert_fact)
                            # and intentionally swallow soft errors; run AFTER outer commit so a soft failure
                            # cannot poison `_tx_failed` and roll back the entire cluster + consolidation cycle.
                            try:
                                await self._apply_side_effects(
                                    parsed,
                                    sid=sid,
                                    chat_type=chat_type,
                                    msgs=seg,
                                    bot_pids=bot_pids,
                                    bot_names=bot_names,
                                    name_to_pid=ctx["name_to_pid"],
                                    recent_eps=ctx["recent_eps"],
                                    write_hot_episode=True,
                                )
                            except Exception as se_exc:
                                self._log("warn", f"整编副作用应用失败（主记忆已落盘）：{type(se_exc).__name__}: {se_exc}")
                            stats["memories"] += 1
                            if action == "UPDATE":
                                stats["mem_updates"] += 1
                        elif action == "DELETE":
                            stats["mem_deletes"] += 1
                        elif action == "NOOP":
                            stats["skipped"] += 1
                        stats["facts"] += len(fact_ids)
                        stats["threads_flushed"] += 1
                        last_mem_id = mem_id
                        wm_first = 0 if hard_cap_reset else first_ts
                if not batch_progressed or batch_had_open or len(msgs) < 80:
                    break
            # 本流处理完毕
        return stats

    async def _find_autonomy_topic_match(self, entities: list[str], *, now: int) -> str:
        """找近 24 小时内共享实体的自主知识条目（同题材判定，纯 SQL，不调模型）。"""
        ents = [str(e).strip() for e in (entities or []) if str(e).strip()][:4]
        if not ents:
            return ""
        since = int(now) - 24 * 3600 * 1000
        likes = " OR ".join("entities_json LIKE ?" for _ in ents)
        params = [f'%"{e}"%' for e in ents]
        try:
            rows = await self.db.fetchall(
                f"SELECT memory_id, entities_json FROM memories "
                f"WHERE source_scope = 'autonomy' AND status = 'active' AND event_ts >= ? AND ({likes}) "
                f"ORDER BY event_ts DESC LIMIT 5",
                (since, *params),
            )
        except Exception:
            return ""
        best_id, best_overlap = "", 0
        want = {e.lower() for e in ents}
        for r in rows:
            try:
                have = {str(x).lower() for x in json.loads(r.get("entities_json") or "[]")}
            except Exception:
                have = set()
            overlap = len(want & have)
            if overlap > best_overlap:
                best_id, best_overlap = str(r["memory_id"]), overlap
        return best_id if best_overlap >= 1 else ""

    async def _log_route(
        self, *, pool: str, reason: str, content: str, source_stream: str, target_ref: str, evidence_ids: list[str], now: int
    ) -> None:
        """把整编的分池决策写进 memory_routes，让审计表反映真实写入分布。"""
        try:
            await self.db.execute(
                "INSERT INTO memory_routes(trace_id,pool,reason,content,source_stream,target_ref,evidence_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    "",
                    str(pool or "")[:24],
                    str(reason or "")[:120],
                    str(content or "")[:400],
                    str(source_stream or "")[:80],
                    str(target_ref or "")[:80],
                    json.dumps([str(x) for x in (evidence_ids or [])][:8], ensure_ascii=False),
                    int(now),
                ),
            )
        except Exception:
            pass

    async def prune_raw_messages(self) -> dict[str, int]:
        """清理过期原话。只删「已被压缩日记覆盖」的：以前只看 consolidated 标记，
        安静群从不触发压缩 → 原话删了、日记也没生成，回忆只剩摘要、原话永久丢失。"""
        keep_days = max(3, int(self.config.app.memory.raw_retention_days or 30))
        now_prune_ms = int(time.time() * 1000)
        prune_before = now_prune_ms - keep_days * 86400 * 1000
        # 判据用「这条 msg_id 真的被某篇日记收进去过」（source_msg_ids_json），
        # 不再只看时间窗 —— 时间窗会把事后回填的历史原话一起删掉。
        # 少数老日记没记 source_msg_ids_json，对这种日记才退回时间窗。
        cur = await self.db.execute(
            """
            DELETE FROM raw_messages
             WHERE consolidated >= 1 AND created_at < ?
               AND EXISTS (
                   SELECT 1 FROM context_diaries d
                    WHERE d.stream_id = raw_messages.stream_id
                      AND (
                           (d.source_msg_ids_json IS NOT NULL AND d.source_msg_ids_json <> '[]'
                            AND d.source_msg_ids_json LIKE '%"' || raw_messages.msg_id || '"%')
                           OR ((d.source_msg_ids_json IS NULL OR d.source_msg_ids_json = '[]')
                               AND raw_messages.created_at BETWEEN d.start_ts AND d.end_ts)
                      )
               )
            """,
            (prune_before,),
        )
        covered = int(getattr(cur, "rowcount", 0) or 0)
        uncons_days = max(90, keep_days * 3)
        uncons_before = now_prune_ms - uncons_days * 86400 * 1000
        cur2 = await self.db.execute(
            "DELETE FROM raw_messages WHERE consolidated = 0 AND created_at < ?",
            (uncons_before,),
        )
        # 兜底上限：已压缩但日记始终没覆盖到的行（停止压缩/压缩连续失败的流）不能无限涨
        hard_days = max(180, keep_days * 6)
        hard_before = now_prune_ms - hard_days * 86400 * 1000
        stale = await self.db.fetchone(
            "SELECT COUNT(*) AS c FROM raw_messages WHERE consolidated >= 1 AND created_at < ?",
            (hard_before,),
        )
        cur3 = await self.db.execute(
            "DELETE FROM raw_messages WHERE consolidated >= 1 AND created_at < ?",
            (hard_before,),
        )
        return {
            "pruned_covered": covered,
            "pruned_unconsolidated": int(getattr(cur2, "rowcount", 0) or 0),
            "pruned_hard_cap": int(getattr(cur3, "rowcount", 0) or 0),
            "stale_uncovered_before": int((stale or {}).get("c") or 0) if isinstance(stale, dict) else 0,
        }

    async def run_cycle(self, min_idle_sec: int = 300) -> dict[str, Any]:
        async with self._cycle_lock:
            # V1 engine rollback was retired. Legacy pointer/hot tables stay readable but are
            # never written or archived from the live V2 cycle anymore.
            v2_stats: dict[str, int] = await self.consolidate_threads_v2(min_idle_sec=min_idle_sec)
            hot_added = int(v2_stats.get("memories", 0))
            archived = 0
            decay = await self.indexer.apply_forgetting_decay(
                half_life_hours=self.config.app.memory.half_life_hours,
                min_strength=self.config.app.memory.min_strength_prune,
                decay_pointers=False,
            )
            fact_decay: dict[str, int] = {}
            if hasattr(self.persons, "apply_forgetting_decay"):
                fact_decay = await self.persons.apply_forgetting_decay()
            diaries_written = 0
            if self.compaction is not None:
                compacted_res = await self.compaction.run_watermark_pass()
                diaries_written = len(compacted_res)
            prune_stats = await self.prune_raw_messages()
            return {
                "hot_added": hot_added,
                "archived": archived,
                "diaries_written": diaries_written,
                "summarize_failures": self.last_failed_batches,
                **prune_stats,
                **v2_stats,
                **decay,
                **fact_decay,
            }
