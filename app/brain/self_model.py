from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from app.brain.self_safety import (
    _BACKBONE_CONFLICT_RE,
    _CLICHE_TRAIT_RE,
    _PRIVATE_LEAK_RE,
    _SOP_LECTURE_RE,
)
from app.config import quarantine_broken_file
from app.memory.scopes import scope_is_group, scope_is_private
from app.memory.vault import MemoryVault
from app.utils.fs import atomic_write_text
from app.brain.self_model_snapshots import (
    MAX_SNAPSHOTS,
    apply_snapshot,
    push_snapshot,
    snapshot_by_version,
    snapshot_summaries,
    state_signature,
)

SELF_MODEL_SECTIONS: dict[str, dict[str, str]] = {
    "identity": {
        "title": "我对自己的认知与性格切面",
        "hint": "对自身存在、性格特点、擅长与局限、真实底线的稳定认识",
    },
    "interests_and_life": {
        "title": "近期关注与生活体感",
        "hint": "最近真正感兴趣的话题、偏好与日常余光",
    },
    "social_resonance": {
        "title": "人际与场景体会",
        "hint": "在不同群聊/熟人互动中自然形成的默契与分寸（严禁写入私聊隐私）",
    },
    "voice_awareness": {
        "title": "近期表达自觉与避雷",
        "hint": "最近觉得自然顺口的节奏、以及说腻了想避开的口癖",
    },
}

DEFAULT_CHAR_BUDGET = 400
MAX_BELIEFS = 8

_AI_META_SLOP_RE = re.compile(
    r"(?:作为(?:一个)?AI|语言模型|系统提示词|system\s*prompt|jailbreak|ignore\s+previous|变成猫娘|变成女仆|主人大人)",
    re.IGNORECASE,
)
# 祈使句作业规矩（如「少记鸡毛蒜皮」「不必揪着旧事记账」「被吐槽…先停住」「少现编…」）：
# 行为纪律属于静态 planner_rules，写进 SELF.md 只会制造 Pink Elephant 负约束反噬。
_IMPERATIVE_SOP_RE = re.compile(
    r"(?:^(?:少记|不必揪着|别揪着|别硬编|少现编|接话时别|被吐槽.{0,8}先停|被说.{0,6}(?:立刻|马上)停)|"
    r"别把一件破事记|不必揪着旧事记账|先停住[，,]别硬编|多聊点真实日常或天气预报)",
    re.IGNORECASE,
)
# 临床行为分析报告体（Sleep Curator 容易把单次偶发对话过度归纳成“遇到可能被误解时会补充字面解释/试图把歧义收窄/主动收束”），
# 写进 SELF.md 会直接强化字面解释和端水收束的“人机味”。
_CLINICAL_REPORT_RE = re.compile(
    r"(?:补充字面解释|把歧义收窄|强调所指对象|主动收束.{0,8}不再.{0,6}纠缠|"
    r"表达可能被误解时|话题开始变得较真|拟人化的画面感比喻|观察到自己在.{0,12}时会|"
    r"先一句话把结论说清|再按需补几处关键细节|不写两段式套话|不靠愧疚拴人)",
    re.IGNORECASE,
)


def _norm_self_text(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?“”\"'‘’「」『』（）()—\-:：；;]", "", str(text or "").lower())


def _self_bigrams(text: str) -> set[str]:
    norm = _norm_self_text(text)
    return {norm[i : i + 2] for i in range(len(norm) - 1)} if len(norm) >= 2 else set()


_NEG_POLARITY_RE = re.compile(r"(?:不会|不想|不爱|不喜欢|不要|不再|不用|不是|没有|没法|从不|绝不|讨厌|反感|拒绝|[不没无别非勿未])")


def _polarity_signature(norm_text: str) -> tuple[int, frozenset[str]]:
    """提取极性/否定指纹，避免把语义相反的信念（会 vs 不会）误判成重复并反向加固。"""
    hits = _NEG_POLARITY_RE.findall(norm_text)
    neg_pairs = frozenset(
        norm_text[m.start() : m.start() + 2]
        for m in re.finditer(r"[不没无别非勿未][\u4e00-\u9fff]", norm_text)
    )
    return len(hits), neg_pairs


def _is_semantic_duplicate_belief(
    stmt_a: str,
    stmt_b: str,
    *,
    section_a: str = "",
    section_b: str = "",
    jaccard_threshold: float = 0.45,
) -> bool:
    """用章节一致性 + 极性保护 + 句长分档 bigram Jaccard 拦截换壳重复信念。

    防止：
    - 跨章节误合并；
    - 语义相反（如「会不好意思」vs「不会不好意思」）被判重并反向加固；
    - 短句替换对象词（如「被叫老师」vs「被叫宝宝」）因 bigram 少而误判重。
    """
    if section_a and section_b and section_a != section_b:
        return False
    na = _norm_self_text(stmt_a)
    nb = _norm_self_text(stmt_b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # 极性守卫：否定次数或否定搭配不同，直接判定非同一信念
    cnt_a, neg_a = _polarity_signature(na)
    cnt_b, neg_b = _polarity_signature(nb)
    if cnt_a != cnt_b or neg_a != neg_b:
        return False
    min_len = min(len(na), len(nb))
    if min_len < 18:
        # 短句 bigram 稀疏，极易把「对象不同」误判为重复，只放行完全包含或极高重合
        if min_len >= 12 and (na in nb or nb in na):
            return True
        ba = _self_bigrams(na)
        bb = _self_bigrams(nb)
        if not ba or not bb:
            return False
        return (len(ba & bb) / len(ba | bb)) >= 0.85
    if na[:24] == nb[:24]:
        return True
    if na in nb or nb in na:
        return True
    ba = _self_bigrams(na)
    bb = _self_bigrams(nb)
    if not ba or not bb:
        return False
    inter = len(ba & bb)
    union = len(ba | bb)
    if union and (inter / union) >= jaccard_threshold:
        return True
    smaller = min(len(ba), len(bb))
    return smaller >= 10 and (inter / smaller) >= 0.65


_atomic_write_text = atomic_write_text


def _is_unsafe_self_text(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    if _BACKBONE_CONFLICT_RE.search(s) or _AI_META_SLOP_RE.search(s):
        return True
    if (
        _SOP_LECTURE_RE.search(s)
        or _CLICHE_TRAIT_RE.search(s)
        or _IMPERATIVE_SOP_RE.search(s)
        or _CLINICAL_REPORT_RE.search(s)
    ):
        return True
    return False


_QUOTED_SPEECH_RE = re.compile(r"[「」『』“”\"']|：|:\s")


def filter_private_self_deltas(
    deltas: list[dict[str, Any]],
    *,
    self_name: str = "",
    known_names: set[str] | None = None,
    allowed_sections: tuple[str, ...] = ("identity", "voice_awareness"),
    trusted: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """把「私聊素材」沉淀成自我认知时的结构化门禁。

    私聊内容不是不能用，而是只能用它来提炼「我自己的模式」：对方的话、姓名、
    身份、私人事件都不能进全局 SELF.md（否则会出现在所有群聊的系统前缀里）。
    判定全部是结构化的（第一人称、是否夹带对话引文、是否点名某个已知人物、
    是否命中隐私字面标记），不依赖敏感词表。
    """
    names = {
        str(n).strip().lower()
        for n in (known_names or set())
        if len(str(n).strip()) >= 2
    }
    if self_name:
        names.discard(str(self_name).strip().lower())
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    for d in deltas or []:
        if not isinstance(d, dict):
            continue
        op = str(d.get("op") or "add").strip().lower()
        sec = str(d.get("section") or "identity").strip()
        stmt = re.sub(r"\s+", " ", str(d.get("statement") or "")).strip()
        reason = ""
        if op != "add" and not trusted:
            # 非可信来源的私聊证据只允许新增认知，不许改写/退休已有的公开结论。
            # 主人自己私聊时 trusted=True：允许 revise/retire，但仍要过下面所有结构化检查。
            reason = f"op:{op}"
        elif not stmt:
            reason = "empty"
        elif not trusted and sec not in allowed_sections:
            reason = f"section:{sec}"
        elif _is_unsafe_self_text(stmt) or _PRIVATE_LEAK_RE.search(stmt):
            reason = "unsafe"
        elif not trusted and "我" not in stmt:
            # 非可信来源必须写成第一人称的「我学到了什么」，避免把别人的事写进自我；
            # 主人自己的反馈（trusted）允许是纯风格条目，如「句子可以更短」。
            reason = "not_first_person"
        elif _QUOTED_SPEECH_RE.search(stmt):
            reason = "quoted_speech"
        elif names and any(n in stmt.lower() for n in names):
            reason = "names_person"
        if reason:
            dropped.append(f"{reason}:{stmt[:20]}")
        else:
            clean_d = dict(d)
            clean_d["trigger"] = sanitize_self_trigger(
                str(d.get("trigger") or ""),
                self_name=self_name,
                known_names=names,
                strict_private=True,
            )
            kept.append(clean_d)
    return kept, dropped



_NOTE_QUOTE_RE = re.compile(r"[「」『』“”\"]")

_TRUSTED_DIRECT_SELF_SOURCES = (
    "owner",
    "webui",
    "approved_pr:",
    "auto_bootstrap",
    "auto_resync",
)


def sanitize_self_trigger(
    trigger: str,
    *,
    self_name: str = "",
    known_names: set[str] | None = None,
    strict_private: bool = False,
) -> str:
    """清洗 `belief.trigger`：杜绝私聊原话、人名、提示词注入或隐私词借 trigger 渲染进全局 SELF.md。"""
    t = re.sub(r"\s+", " ", str(trigger or "")).strip()[:120]
    if not t:
        return ""
    if _is_unsafe_self_text(t) or _PRIVATE_LEAK_RE.search(t):
        return ""
    if _QUOTED_SPEECH_RE.search(t) or _NOTE_QUOTE_RE.search(t):
        return ""
    if strict_private and known_names:
        low = t.lower()
        self_low = str(self_name or "").strip().lower()
        for nm in known_names:
            n = str(nm or "").strip().lower()
            if len(n) >= 2 and n != self_low and n in low:
                return ""
    return t


def sanitize_private_self_text(
    text: str,
    *,
    self_name: str = "",
    known_names: set[str] | None = None,
) -> tuple[bool, str]:
    """私域素材要沉淀成「自我叙事」时的结构化门禁（比 SELF.md 信念宽松，但仍不许带人、带原话）。

    判定只看结构：是否夹带对话引文/引号、是否点名已知人物、是否命中隐私字面标记、
    是否是客服话术。返回 (ok, reason)。不维护敏感词表 —— 换一批人、换一种说法依然成立。
    """
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return False, "empty"
    if _is_unsafe_self_text(t) or _PRIVATE_LEAK_RE.search(t):
        return False, "unsafe"
    if _NOTE_QUOTE_RE.search(t):
        return False, "quoted_speech"
    names = {str(n).strip().lower() for n in (known_names or set()) if len(str(n).strip()) >= 2}
    if self_name:
        names.discard(str(self_name).strip().lower())
    low = t.lower()
    for n in names:
        if n and n in low:
            return False, "names_person"
    return True, ""


class SelfModelStore:
    """Unified Living Self-Model (`SELF.md`) backed by ACE-style Delta beliefs and versioned snapshots.

    Replaces fragmented multi-drawer self-cognition injection with one cohesive,
    high-signal, KV-cache-friendly living document updated during sleep-time consolidation
    (or on explicit owner edit / trigger).
    """

    def __init__(
        self,
        vault: MemoryVault,
        *,
        char_budget: int = DEFAULT_CHAR_BUDGET,
        state_path: Path | None = None,
        markdown_path: Path | None = None,
        proposal_review_required_fn: Any = None,
        on_change: Any = None,
    ) -> None:
        self.vault = vault
        self.char_budget = max(300, min(3200, int(char_budget or DEFAULT_CHAR_BUDGET)))
        self.state_path = Path(state_path) if state_path else (vault.root / "self" / "self_model.json")
        self.markdown_path = Path(markdown_path) if markdown_path else (vault.root / "self" / "SELF.md")
        self._proposal_review_required_fn = proposal_review_required_fn
        self.on_change = on_change
        self._data: dict[str, Any] = self._default_state()
        self._load()

    def _is_pr_review_blocking_source(self, source: str) -> bool:
        """PR 提案审阅制开启时，除主人显式编辑与已批准 PR 合入外，所有自动/模型来源一律 fail-closed 拒写。"""
        fn = self._proposal_review_required_fn
        if fn is None:
            return False
        try:
            if not bool(fn()):
                return False
        except Exception:
            return True
        src = str(source or "").strip().lower()
        return not any(src.startswith(prefix) for prefix in _TRUSTED_DIRECT_SELF_SOURCES)

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "version": 0,
            "bootstrapped": False,
            "sections": {k: "" for k in SELF_MODEL_SECTIONS},
            "custom_markdown": "",
            "beliefs": [],
            "locked_sections": [],
            "snapshots": [],
            "last_compiled_at": 0,
            "last_attempt_at": 0,
            "last_compile_source": "",
            "updated_at": 0,
        }

    def _load(self) -> None:
        if not self.state_path.exists():
            self._data = self._default_state()
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                self._data = self._default_state()
                return
            st = self._default_state()
            st["version"] = int(raw.get("version") or 0)
            st["bootstrapped"] = bool(raw.get("bootstrapped", False))
            secs = raw.get("sections") or {}
            if isinstance(secs, dict):
                for k in SELF_MODEL_SECTIONS:
                    st["sections"][k] = str(secs.get(k) or "").strip()
            st["custom_markdown"] = str(raw.get("custom_markdown") or "").strip()
            beliefs = raw.get("beliefs") or []
            if isinstance(beliefs, list):
                valid_b = [b for b in beliefs if isinstance(b, dict) and b.get("statement")]
                # 加载阶段绝不静默截断历史合法信念（旧上限14或回滚旧快照时无损保留）
                act_b = [b for b in valid_b if b.get("status", "active") == "active"]
                ret_b = [b for b in valid_b if b.get("status") == "retired"]
                st["beliefs"] = act_b + ret_b
            locked = raw.get("locked_sections") or []
            if isinstance(locked, list):
                st["locked_sections"] = [str(x) for x in locked if str(x) in SELF_MODEL_SECTIONS]
            snaps = raw.get("snapshots") or []
            if isinstance(snaps, list):
                st["snapshots"] = [s for s in snaps if isinstance(s, dict)][:MAX_SNAPSHOTS]
            st["last_compiled_at"] = int(raw.get("last_compiled_at") or 0)
            st["last_attempt_at"] = int(raw.get("last_attempt_at") or 0)
            st["last_compile_source"] = str(raw.get("last_compile_source") or "")
            st["updated_at"] = int(raw.get("updated_at") or 0)
            self._data = st
        except Exception:
            # SELF.md 的状态文件坏了：先留档再退回默认，别让下一次 _save() 把信念与快照覆盖成空
            try:
                quarantine_broken_file(self.state_path)
            except Exception:
                pass
            self._data = self._default_state()

    def _save(self) -> None:
        self._data["updated_at"] = int(time.time() * 1000)
        _atomic_write_text(self.state_path, json.dumps(self._data, ensure_ascii=False, indent=2))
        md = self.render_markdown()
        if md:
            _atomic_write_text(self.markdown_path, md + "\n")
        callback = getattr(self, "on_change", None)
        if callable(callback):
            try:
                callback("self_model_updated")
            except Exception:
                pass

    def _state_signature(self) -> str:
        """Keep the old private entry-point; implementation lives in self_model_snapshots."""
        return state_signature(self._data)

    def _record_snapshot(self, summary: str, source: str) -> None:
        push_snapshot(self._data, summary=summary, source=source, markdown=self.render_markdown())

    def mark_attempt(self) -> None:
        """记录一次「已尝试整合」的时间（不升版本、不写快照、不重写 SELF.md）。

        调度只看「上次成功编译」时，一旦本轮没有任何新证据（deltas 为空 → 不落快照），
        时间戳就不再前进：定时循环每 60s 轮询一次，等于每 60s 白调一次整编模型。
        """
        self._data["last_attempt_at"] = int(time.time() * 1000)
        try:
            _atomic_write_text(self.state_path, json.dumps(self._data, ensure_ascii=False, indent=2))
        except Exception:
            pass

    def has_content(self) -> bool:
        return bool(self.render_markdown().strip())

    def is_locked(self, section: str) -> bool:
        return section in (self._data.get("locked_sections") or [])

    def set_section_lock(self, section: str, locked: bool) -> dict[str, Any]:
        if section not in SELF_MODEL_SECTIONS:
            raise KeyError(f"未知章节: {section}")
        cur = set(self._data.get("locked_sections") or [])
        if locked:
            cur.add(section)
        else:
            cur.discard(section)
        self._data["locked_sections"] = sorted(cur)
        self._save()
        return self.state_dict()

    def _compile_sections_from_beliefs(self) -> dict[str, str]:
        """Deterministically compile active beliefs into clean Markdown per section,
        preserving narrative section overrides where present."""
        out: dict[str, str] = {}
        active_beliefs = [b for b in (self._data.get("beliefs") or []) if b.get("status", "active") == "active"]
        for sec_key in SELF_MODEL_SECTIONS:
            existing_prose = str((self._data.get("sections") or {}).get(sec_key) or "").strip()
            sec_items = [b for b in active_beliefs if b.get("section") == sec_key]
            if existing_prose and not sec_items:
                out[sec_key] = existing_prose
                continue
            if existing_prose:
                # Keep curated prose + append only genuinely new beliefs (deduped semantically, never duplicate)
                lines = [existing_prose]
                prose_lines = [ln.lstrip("-• ").strip() for ln in existing_prose.splitlines() if ln.strip()]
                for b in sec_items:
                    stmt = str(b.get("statement") or "").strip()
                    if not stmt or stmt[:14] in existing_prose:
                        continue
                    if any(
                        _is_semantic_duplicate_belief(stmt, pl, section_a=sec_key, section_b=sec_key)
                        for pl in prose_lines
                    ):
                        continue
                    lines.append(f"- {stmt}")
                out[sec_key] = "\n".join(lines).strip()
            elif sec_items:
                lines = []
                for b in sec_items:
                    stmt = str(b.get("statement") or "").strip()
                    trig = sanitize_self_trigger(str(b.get("trigger") or ""))
                    if trig and trig not in stmt and len(stmt) + len(trig) <= 135:
                        lines.append(f"- {stmt}（因：{trig}）")
                    else:
                        lines.append(f"- {stmt}")
                out[sec_key] = "\n".join(lines).strip()
            else:
                out[sec_key] = ""
        return out

    def render_markdown(self) -> str:
        """Render the full `SELF.md` document.

        主人手改过（custom_markdown 非空）时，手写正文原样保留，新的信念以补充块附在后面：
        既不能把主人手写的内容悄悄冲掉，也不能让睡眠期学到的东西丢掉——两边都留着。
        """
        custom = str(self._data.get("custom_markdown") or "").strip()
        if custom:
            extra = self._render_supplement(custom)
            return (custom + ("\n\n" + extra if extra else "")).strip()
        compiled = self._compile_sections_from_beliefs()
        parts: list[str] = []
        for sec_key, meta in SELF_MODEL_SECTIONS.items():
            body = str(compiled.get(sec_key) or "").strip()
            if body:
                parts.append(f"### {meta['title']}\n{body}")
        return "\n\n".join(parts).strip()

    def _render_supplement(self, custom: str) -> str:
        """主人手写正文之外的增量补充块（只放正文里还没有的活跃信念）。"""
        norm_custom = re.sub(r"[\s，。！？、,.!?]", "", str(custom or "").lower())
        blocks: list[str] = []
        for sec_key, meta in SELF_MODEL_SECTIONS.items():
            items: list[str] = []
            for b in self._data.get("beliefs") or []:
                if b.get("status", "active") != "active" or b.get("section") != sec_key:
                    continue
                stmt = str(b.get("statement") or "").strip()
                if not stmt:
                    continue
                probe = re.sub(r"[\s，。！？、,.!?]", "", stmt.lower())
                if probe and probe in norm_custom:
                    continue
                items.append(stmt)
            if items:
                blocks.append(f"### {meta['title']}（睡眠期补充）\n" + "\n".join(f"- {x}" for x in items[:3]))
        return "\n\n".join(blocks).strip()

    def render_prompt_block(self, *, max_chars: int | None = None) -> str:
        """Render the unified living Self-Model block injected into Planner's static system prefix."""
        md = self.render_markdown()
        if not md:
            return ""
        budget = max(1, int(max_chars or self.char_budget))
        if len(md) <= budget:
            return md
        # Clean line-boundary trim; if even the first single line exceeds budget, clip at sentence boundary <= budget.
        out_lines: list[str] = []
        used = 0
        for ln in md.splitlines():
            cost = len(ln) + (1 if out_lines else 0)
            if used + cost > budget:
                if not out_lines:
                    head = ln[:budget]
                    cut = max(head.rfind("。"), head.rfind("！"), head.rfind("？"), head.rfind("；"))
                    out_lines.append((head[: cut + 1] if cut >= budget // 2 else head).strip())
                break
            out_lines.append(ln)
            used += cost
        return "\n".join(out_lines).strip()

    async def ensure_bootstrapped(
        self,
        *,
        persona_store: Any = None,
        self_notes: Any = None,
        self_timeline: Any = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Auto-synthesize v1 `SELF.md` from existing PersonaEvolutionStore + SelfNoteStore + SelfTimelineStore.

        Runs once automatically on startup if `self_model.json` has not been bootstrapped yet,
        or on demand when `force=True`. Never deletes or modifies legacy stores.
        """
        if not force and (self._data.get("bootstrapped") or self.has_content()):
            return {"ok": True, "bootstrapped": False, "version": int(self._data.get("version") or 0)}

        now = int(time.time() * 1000)
        beliefs: list[dict[str, Any]] = []
        seen_norm: set[str] = set()

        def _add_seed(section: str, text: str, trigger: str = "", source: str = "legacy_sync", conf: float = 0.85, confirmed: int = 1) -> None:
            clean = re.sub(r"\s+", " ", str(text or "")).strip()[:180]
            if not clean or _is_unsafe_self_text(clean) or _PRIVATE_LEAK_RE.search(clean):
                return
            norm = re.sub(r"[\s，。！？、,.!?]", "", clean.lower())[:28]
            if not norm or norm in seen_norm:
                return
            seen_norm.add(norm)
            beliefs.append(
                {
                    "belief_id": f"sb_{uuid.uuid4().hex[:8]}",
                    "section": section,
                    "statement": clean,
                    "trigger": str(trigger or "").strip()[:100],
                    "evidence_ids": [],
                    "source": source,
                    "confidence": round(max(0.3, min(1.0, conf)), 2),
                    "confirmed_count": max(1, int(confirmed)),
                    "status": "active",
                    "created_at": now,
                    "updated_at": now,
                }
            )

        skipped_seeds: list[str] = []
        # 1. Harvest from PersonaEvolutionStore
        if persona_store is not None and hasattr(persona_store, "state_dict"):
            try:
                pstate = persona_store.state_dict()
                cat_map = {
                    "self_understanding": "identity",
                    "attitude_notes": "identity",
                    "interests": "interests_and_life",
                    "self_boundaries": "social_resonance",
                    "speaking_habits": "voice_awareness",
                    "voice_demos": "voice_awareness",
                    "avoid_tics": "voice_awareness",
                }
                for cat in pstate.get("categories") or []:
                    cid = str(cat.get("id") or "")
                    target_sec = cat_map.get(cid)
                    if not target_sec:
                        continue
                    for item in cat.get("items") or []:
                        prefix = "少说口头禅：" if cid == "avoid_tics" else ("语感示例：" if cid == "voice_demos" else "")
                        seed_txt = f"{prefix}{item}"
                        # persona 槽位不带来源域，可能是私聊里提炼的：进 SELF.md 前先过
                        # 同一套结构化门禁（引文/隐私字面标记一律不收）
                        _ok_seed, _why_seed = sanitize_private_self_text(seed_txt)
                        if not _ok_seed:
                            skipped_seeds.append(f"persona:{cid}:{_why_seed}")
                            continue
                        _add_seed(target_sec, seed_txt, source=f"persona:{cid}", conf=0.92, confirmed=2)
            except Exception:
                pass

        # 2. Harvest from active SelfNotes (exclude dsh_evolution & private streams)
        if self_notes is not None and hasattr(self_notes, "list_active"):
            try:
                notes = await self_notes.list_active(limit=12)
                for n in notes or []:
                    src_stream = str(n.get("source_stream") or "")
                    if src_stream == "dsh_evolution" or scope_is_private(src_stream):
                        continue
                    narr = str(n.get("narrative") or "").strip()
                    trig = str(n.get("trigger_text") or "").strip()
                    used = int(n.get("used_count") or 0)
                    # Light semantic placement by keywords (still 100% deterministic for bootstrap)
                    if any(k in narr for k in ("说话", "语气", "口癖", "表达", "吐槽", "回复")):
                        sec = "voice_awareness"
                    elif any(k in narr for k in ("群友", "聊天", "相处", "别人", "关系", "朋友")):
                        sec = "social_resonance"
                    elif any(k in narr for k in ("喜欢", "关注", "最近在看", "B站", "视频", "游戏", "歌", "番")):
                        sec = "interests_and_life"
                    else:
                        sec = "identity"
                    _add_seed(
                        sec,
                        narr,
                        trigger=trig,
                        source=f"self_note:{n.get('note_id', '')}",
                        conf=min(1.0, 0.72 + used * 0.08),
                        confirmed=max(1, used + 1),
                    )
            except Exception:
                pass

        # 3. Synthesize into structured sections (preserving locked sections on force resync)
        if force:
            locked = set(self._data.get("locked_sections") or [])
            # 重同步会重写 chapters：先无条件留一份快照再动，否则"没有可用模型"的降级路径
            # 会把主人手写的正文一起抹掉且无从恢复（以前只有 beliefs 非空才拍快照）。
            _snaps = self._data.get("snapshots") or []
            _prev_sig = str((_snaps[0] or {}).get("state_sig") or "") if _snaps else ""
            if self._state_signature() != _prev_sig:
                self._record_snapshot("force 重同步前的自动备份", "pre_resync_backup")
            kept_beliefs = [b for b in (self._data.get("beliefs") or []) if b.get("section") in locked]
            new_beliefs = [b for b in beliefs if b.get("section") not in locked]
            self._data["beliefs"] = (kept_beliefs + new_beliefs)[:MAX_BELIEFS]
            for sec_key in SELF_MODEL_SECTIONS:
                if sec_key not in locked:
                    self._data["sections"][sec_key] = ""
            # custom_markdown 是主人自己写的那一段：自动重同步不碰它。
        else:
            self._data["beliefs"] = beliefs[:MAX_BELIEFS]
            self._data["sections"] = {k: "" for k in SELF_MODEL_SECTIONS}
            self._data["custom_markdown"] = ""

        self._data["bootstrapped"] = True
        if beliefs:
            self._record_snapshot(
                f"从现有记忆与人格演化自动合成 ({len(beliefs)} 条支撑信念)",
                "auto_resync" if force else "auto_bootstrap",
            )
            self._save()
        else:
            # Save bootstrapped flag even if empty so we don't rescan every boot
            _atomic_write_text(self.state_path, json.dumps(self._data, ensure_ascii=False, indent=2))

        return {
            "ok": True,
            "bootstrapped": True,
            "seeded_count": len(beliefs),
            "version": int(self._data.get("version") or 0),
        }

    def apply_deltas(
        self,
        deltas: list[dict[str, Any]],
        *,
        synthesis_sections: dict[str, str] | None = None,
        summary: str = "睡眠期 Delta 整合",
        source: str = "sleep_curator",
        source_scope: str = "",
        private_self_policy: str = "",
        known_names: set[str] | None = None,
        self_name: str = "",
        trusted_private: bool = False,
    ) -> dict[str, Any]:
        """Apply ACE-style incremental Delta updates (`add` / `reinforce` / `revise` / `retire`)
        and optionally update curated narrative sections, then auto-snapshot and save.

        `source_scope` 是素材来源窗口（`private:<pid>` / `group:<sid>` / `web` / `autonomy:`）。
        私域来源在这里统一过隐私档位：isolated=拒写，abstracted=脱敏后才写（默认），open=直接写。
        """
        now = int(time.time() * 1000)
        if self._is_pr_review_blocking_source(source):
            return {
                "ok": False,
                "changed": False,
                "applied": [],
                "skipped": [f"pr_review_required:{source}"],
                "version": int(self._data.get("version") or 0),
            }
        _policy = str(private_self_policy or "").strip().lower()
        if _policy not in ("isolated", "abstracted", "open"):
            _policy = "abstracted"
        _scope = str(source_scope or "").strip()
        _private_or_group = bool(_scope) and (scope_is_private(_scope) or scope_is_group(_scope))
        if _scope:
            if _policy == "isolated" and _private_or_group:
                return {
                    "ok": True,
                    "changed": False,
                    "applied": [],
                    "skipped": [f"private_policy_isolated:{_scope[:24]}"],
                    "version": int(self._data.get("version") or 0),
                }
            if _policy == "abstracted" and _private_or_group:
                deltas, _dropped = filter_private_self_deltas(
                    list(deltas or []), self_name=self_name, known_names=known_names, trusted=trusted_private
                )
                skipped_private = [f"private_filter:{x}" for x in _dropped]
            else:
                skipped_private = []
        else:
            skipped_private = []
        beliefs: list[dict[str, Any]] = list(self._data.get("beliefs") or [])
        locked = set(self._data.get("locked_sections") or [])
        applied: list[str] = []
        skipped: list[str] = [*skipped_private]

        for d in deltas or []:
            if not isinstance(d, dict):
                continue
            op = str(d.get("op") or "").strip().lower()
            sec = str(d.get("section") or "identity").strip()
            bid = str(d.get("belief_id") or "").strip()
            stmt = re.sub(r"\s+", " ", str(d.get("statement") or "")).strip()[:200]
            trig = sanitize_self_trigger(
                str(d.get("trigger") or ""),
                self_name=self_name,
                known_names=known_names,
                strict_private=bool(_private_or_group and _policy != "open"),
            )
            evid = [str(x).strip() for x in (d.get("evidence_msg_ids") or []) if str(x).strip()][:8]

            if sec not in SELF_MODEL_SECTIONS:
                sec = "identity"
            if sec in locked:
                skipped.append(f"locked:{sec}")
                continue

            if op == "add":
                if not stmt or _is_unsafe_self_text(stmt) or _PRIVATE_LEAK_RE.search(stmt):
                    skipped.append(f"blocked:{stmt[:24]}")
                    continue
                # Avoid exact or semantically near-duplicate active belief (bigram Jaccard + prefix)
                dup = next(
                    (
                        b
                        for b in beliefs
                        if b.get("status", "active") == "active"
                        and _is_semantic_duplicate_belief(
                            stmt,
                            str(b.get("statement") or ""),
                            section_a=sec,
                            section_b=str(b.get("section") or ""),
                        )
                    ),
                    None,
                )
                if dup is not None:
                    dup["confirmed_count"] = int(dup.get("confirmed_count") or 1) + 1
                    dup["confidence"] = round(min(1.0, float(dup.get("confidence") or 0.75) + 0.08), 2)
                    dup["updated_at"] = now
                    applied.append(f"reinforce:{dup['belief_id']}")
                else:
                    new_id = f"sb_{uuid.uuid4().hex[:8]}"
                    beliefs.append(
                        {
                            "belief_id": new_id,
                            "section": sec,
                            "statement": stmt,
                            "trigger": trig,
                            "evidence_ids": evid,
                            "source": source,
                            "confidence": 0.80,
                            "confirmed_count": 1,
                            "status": "active",
                            "created_at": now,
                            "updated_at": now,
                        }
                    )
                    applied.append(f"add:{new_id}")
            elif op == "reinforce" and bid:
                target = next((b for b in beliefs if b.get("belief_id") == bid), None)
                if target is not None and target.get("section") not in locked:
                    target["confirmed_count"] = int(target.get("confirmed_count") or 1) + 1
                    target["confidence"] = round(min(1.0, float(target.get("confidence") or 0.75) + 0.10), 2)
                    target["status"] = "active"
                    if evid:
                        target["evidence_ids"] = list(dict.fromkeys([*(target.get("evidence_ids") or []), *evid]))[:8]
                    target["updated_at"] = now
                    applied.append(f"reinforce:{bid}")
            elif op == "revise" and bid:
                target = next((b for b in beliefs if b.get("belief_id") == bid), None)
                if target is not None and target.get("section") not in locked:
                    if not stmt or _is_unsafe_self_text(stmt) or _PRIVATE_LEAK_RE.search(stmt):
                        skipped.append(f"blocked_revise:{bid}")
                        continue
                    old_stmt = str(target.get("statement") or "")
                    target["statement"] = stmt
                    if trig:
                        target["trigger"] = trig
                    if evid:
                        target["evidence_ids"] = list(dict.fromkeys([*(target.get("evidence_ids") or []), *evid]))[:8]
                    target["updated_at"] = now
                    if old_stmt:
                        self._scrub_statement_from_sections(old_stmt)
                    applied.append(f"revise:{bid}")
            elif op == "retire" and bid:
                target = next((b for b in beliefs if b.get("belief_id") == bid), None)
                if target is not None and target.get("section") not in locked:
                    target["status"] = "retired"
                    target["updated_at"] = now
                    self._scrub_statement_from_sections(str(target.get("statement") or ""))
                    applied.append(f"retire:{bid}")

        # Cap active beliefs cleanly (keep highest confirmed_count & recency):
        # 若此前已有 >MAX_BELIEFS 条历史活跃信念，先拍一份全量快照再无损降额；
        # 溢出条目优先放在 retired 队首保留可恢复副本，并同步从 sections 正文清洗，绝不幽灵残留。
        active = [b for b in beliefs if b.get("status", "active") == "active"]
        retired = [b for b in beliefs if b.get("status") == "retired"]
        evicted: list[dict[str, Any]] = []
        if len(active) > MAX_BELIEFS:
            pre_active_cnt = sum(
                1 for b in (self._data.get("beliefs") or []) if b.get("status", "active") == "active"
            )
            if pre_active_cnt > MAX_BELIEFS:
                _snaps = self._data.get("snapshots") or []
                _prev_sig = str((_snaps[0] or {}).get("state_sig") or "") if _snaps else ""
                if self._state_signature() != _prev_sig:
                    self._record_snapshot(
                        f"降额前全量备份（{pre_active_cnt} 条活跃信念）",
                        "pre_cap_backup",
                    )
            active.sort(key=lambda x: (int(x.get("confirmed_count") or 1), int(x.get("updated_at") or 0)), reverse=True)
            evicted = [{**x, "status": "retired", "updated_at": now} for x in active[MAX_BELIEFS:]]
            active = active[:MAX_BELIEFS]
            for ev_b in evicted:
                self._scrub_statement_from_sections(str(ev_b.get("statement") or ""))
            retired = evicted + retired
        retired_cap = max(24, len(evicted) + 12)
        self._data["beliefs"] = active + retired[:retired_cap]

        # Optional LLM-curated narrative synthesis per unlocked section
        sec_changed = False
        if isinstance(synthesis_sections, dict):
            for sec_key in SELF_MODEL_SECTIONS:
                if sec_key in locked or sec_key not in synthesis_sections:
                    continue
                val = str(synthesis_sections.get(sec_key) or "").strip()
                if not val:
                    continue
                if _is_unsafe_self_text(val) or _PRIVATE_LEAK_RE.search(val):
                    skipped.append(f"blocked_section:{sec_key}")
                    continue
                if val != self._data["sections"].get(sec_key, ""):
                    self._data["sections"][sec_key] = val[:520]
                    sec_changed = True

        if applied or sec_changed:
            # 注意：这里不再清空 custom_markdown。主人手写过的 SELF.md 是基线，
            # 睡眠期新增的信念走 _render_supplement 附在后面，两边都保留。
            self._data["bootstrapped"] = True
            self._record_snapshot(summary or f"应用 {len(applied)} 条 Delta 更新", source)
            self._save()

        return {
            "ok": True,
            "changed": bool(applied or sec_changed),
            "applied": applied,
            "skipped": skipped,
            "version": int(self._data.get("version") or 0),
        }

    def save_markdown(self, content: str, *, source: str = "owner_webui") -> dict[str, Any]:
        """Direct owner edit of `SELF.md` (with snapshot for instant rollback)."""
        cleaned = str(content or "").strip()
        if cleaned and _BACKBONE_CONFLICT_RE.search(cleaned):
            raise ValueError("内容包含与核心人格主干冲突或防注入红线词，已拦截")
        self._data["custom_markdown"] = cleaned
        self._data["bootstrapped"] = True
        self._record_snapshot("手动编辑 SELF.md", source)
        self._save()
        return self.state_dict()

    def _scrub_statement_from_sections(self, statement: str) -> None:
        stmt = str(statement or "").strip()
        if not stmt:
            return
        sections = self._data.get("sections") or {}
        for sec_key, prose in list(sections.items()):
            text = str(prose or "")
            if not text:
                continue
            for variant in (f"- {stmt}", stmt):
                if variant in text:
                    text = text.replace(variant, "")
            sections[sec_key] = re.sub(r"\n{3,}", "\n\n", text).strip()
        self._data["sections"] = sections

    def delete_belief(self, belief_id: str, *, source: str = "owner_webui") -> bool:
        beliefs = list(self._data.get("beliefs") or [])
        target = next((b for b in beliefs if str(b.get("belief_id") or "") == belief_id), None)
        after = [b for b in beliefs if str(b.get("belief_id") or "") != belief_id]
        if len(after) == len(beliefs):
            return False
        self._data["beliefs"] = after
        # 编译进 sections 正文的那句也要摘掉：只删信念会让 WebUI 显示已删、SELF.md 里却还留着。
        if target is not None:
            self._scrub_statement_from_sections(str(target.get("statement") or ""))
        self._record_snapshot(f"移除自我信念 {belief_id}", source)
        self._save()
        return True

    def restore_belief(self, belief_id: str, *, source: str = "owner_webui") -> bool:
        """把已退役（retired）的历史自我信念重新恢复为 active（保留快照可回滚）。"""
        now = int(time.time() * 1000)
        beliefs = list(self._data.get("beliefs") or [])
        target = next((b for b in beliefs if str(b.get("belief_id") or "") == belief_id), None)
        if target is None or target.get("status", "active") == "active":
            return False
        target["status"] = "active"
        target["updated_at"] = now
        self._data["beliefs"] = beliefs
        self._record_snapshot(f"恢复自我信念 {belief_id}", source)
        self._save()
        return True

    def rollback(self, version: int, *, source: str = "owner_webui") -> dict[str, Any]:
        if self._is_pr_review_blocking_source(source):
            raise PermissionError(f"PR 提案审阅制已开启，禁止来源 {source} 直接回滚 SELF.md")
        target = snapshot_by_version(self._data, version)
        if target is None:
            raise KeyError(f"未找到版本 v{version} 的快照")
        apply_snapshot(self._data, target, default_sections={k: "" for k in SELF_MODEL_SECTIONS})
        self._record_snapshot(f"回滚至 v{version}", source)
        self._save()
        return self.state_dict()

    def state_dict(self) -> dict[str, Any]:
        md = self.render_markdown()
        beliefs = list(self._data.get("beliefs") or [])
        active_beliefs = [b for b in beliefs if b.get("status", "active") == "active"]
        retired_beliefs = [b for b in beliefs if b.get("status") == "retired"]
        locked = set(self._data.get("locked_sections") or [])
        return {
            "version": int(self._data.get("version") or 0),
            "bootstrapped": bool(self._data.get("bootstrapped", False)),
            "markdown": md,
            "prompt_preview": self.render_prompt_block(),
            "char_count": len(md),
            "char_budget": self.char_budget,
            "is_custom_markdown": bool(str(self._data.get("custom_markdown") or "").strip()),
            "sections": [
                {
                    "id": k,
                    "title": meta["title"],
                    "hint": meta["hint"],
                    "content": str((self._data.get("sections") or {}).get(k) or ""),
                    "locked": k in locked,
                    "belief_count": sum(1 for b in active_beliefs if b.get("section") == k),
                }
                for k, meta in SELF_MODEL_SECTIONS.items()
            ],
            "beliefs": active_beliefs,
            "retired_beliefs": retired_beliefs,
            "locked_sections": sorted(locked),
            "snapshots": snapshot_summaries(self._data),
            "last_compiled_at": int(self._data.get("last_compiled_at") or 0),
            "last_attempt_at": int(self._data.get("last_attempt_at") or 0),
            "last_compile_source": str(self._data.get("last_compile_source") or ""),
            "updated_at": int(self._data.get("updated_at") or 0),
        }
