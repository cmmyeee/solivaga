from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from app.config import ConfigManager
from app.db.sqlite import to_search_tokens
from app.schemas import MemoryUnit, PersonRecord
from .indexer import MemoryIndexer, strip_chat_noise_tags
from .person_store import PersonStore
from .scopes import is_owner_surface, scope_is_public_thread
from .self_note_store import SelfNoteStore

# 焦点句里出现这些词，说明说话人在用代词回指上文，需要从邻近窗口借名词补全
_PRONOUN_CUE_RE = re.compile(r"(?:刚才|刚刚|前面|那家|那个|那位|这事|他们说|他刚才|她刚才|它)")
# 长句按口语动词/助词切段，避免把动词短语当成实体一起拼进检索词
_CLAUSE_SPLIT_RE = re.compile(
    r"昨天|今天|刚才|刚刚|前面|又去|去了|去|那家|这家|那个|这个|说了|安利|自己|笑死|扑空|了|的"
)
_BORROW_STOP = {"笑死", "记不住", "日子", "自己"}
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


@dataclass
class RecallBundle:
    persons: list[PersonRecord] = field(default_factory=list)
    self_notes: list[dict[str, Any]] = field(default_factory=list)       # L4 evolving self-narrative
    recalled_refs: list[str] = field(default_factory=list)
    person_facts: dict[str, list[str]] = field(default_factory=dict)     # L1/L2 curated stable per-person facts
    # ---- V2 ----
    memories: list[MemoryUnit] = field(default_factory=list)             # 统一原子事件池（可读摘要）
    memory_evidence: dict[str, list[dict[str, str]]] = field(default_factory=dict)  # 原话铁证（防整编摘要幻觉）
    person_bot_rules: dict[str, list[str]] = field(default_factory=dict)  # `bot_meta` 槽位，与人物生平分离
    effective_query: str = ""                                            # 指代消解后的真实检索词（审计用）


_CORE_CHARS_RE = re.compile(r"[a-zA-Z0-9\u4e00-\u9fff]+")
_LOW_SIGNAL_GREETINGS = frozenset({
    "在不", "在吗", "在么", "在不在", "在", "早", "早安", "晚安", "午安",
    "哈喽", "你好", "嗨", "嗨喽", "hi", "hello", "hey",
    "1", "2", "哦", "嗯", "啊", "唔", "额", "哈哈", "哈哈哈", "呵呵",
    "好的", "好", "行", "ok", "okk", "收到", "人呢", "睡了吗", "起床了吗",
})
_FILLER_ONLY_RE = re.compile(r"^[0-9哦嗯啊唔额哈呵呀呢吧啦哇哦喔诶唉?？。！!]+$")


def _is_low_signal_greeting(text: str) -> bool:
    """Skip fuzzy cold-start recall for empty or ultra-short topic-less greetings."""
    cleaned = strip_chat_noise_tags(text)
    core = "".join(_CORE_CHARS_RE.findall(cleaned))
    if not core:
        return True
    low = core.lower()
    if low in _LOW_SIGNAL_GREETINGS:
        return True
    if len(low) <= 4 and _FILLER_ONLY_RE.match(low):
        return True
    return False


def rewrite_cross_thread_query(focus_text: str, recent_window_msgs: list[dict[str, Any]] | None) -> str:
    """仅在焦点句含回指代词时，从邻近 5 条消息借名词实体补全检索词。

    `他刚才说那家店周几关门来着？` 这类回指句单独检索零命中，需要借词；
    但 `哦` / `不是` / `马上说` / `hyw` 这类无回指的水词绝不拼接前文——
    拼接会把陈年旧账硬拽进热聊（V3.1 起只认真正的回指信号，干净原句直接走向量峰值判断）。
    """
    text = strip_chat_noise_tags(focus_text)
    if not text:
        return text
    if not _PRONOUN_CUE_RE.search(text):
        return text
    borrowed: list[str] = []
    for m in (recent_window_msgs or [])[-5:]:
        other = strip_chat_noise_tags(m.get("content_text") or "")
        if not other or other == text or text in other:
            continue
        for seg in _CLAUSE_SPLIT_RE.split(other):
            for run in _CJK_RUN_RE.findall(seg):
                if (
                    2 <= len(run) <= 8
                    and not _PRONOUN_CUE_RE.search(run)
                    and run not in _BORROW_STOP
                    and run not in borrowed
                ):
                    borrowed.append(run)
    if not borrowed:
        return text
    return f"{text} {' '.join(borrowed[:6])}".strip()


class MemoryRecall:
    """Unified single-ego memory recall over the V2 unified event pool.

    V1 pointer/hot tables are retained for read-only compatibility and migration only;
    this class no longer switches to the retired V1 recall engine."""

    def __init__(
        self,
        config: ConfigManager,
        persons: PersonStore,
        indexer: MemoryIndexer,
        self_notes: SelfNoteStore | None = None,
    ) -> None:
        self.config = config
        self.persons = persons
        self.indexer = indexer
        self.self_notes = self_notes

    @property
    def engine(self) -> str:
        return str(getattr(self.config.app.memory, "engine", "v2") or "v2").strip().lower()

    async def gather(
        self,
        *,
        chat_type: str,
        participant_ids: list[str],
        query_text: str,
        is_owner_context: bool = False,
        focus_text: str = "",
        focus_pids: list[str] | None = None,
        recent_window_msgs: list[dict[str, Any]] | None = None,
        stream_id: str = "",
        peer_pid: str = "",
        is_hot_delta: bool = False,
        hot_delta_budget_exhausted: bool = False,
    ) -> RecallBundle:
        person_records: list[PersonRecord] = []
        person_facts_map: dict[str, list[str]] = {}
        for pid in list(dict.fromkeys(participant_ids))[:4]:
            rec = await self.persons.get(pid)
            if rec:
                person_records.append(rec)

        is_public_square = chat_type == "public_thread" or scope_is_public_thread(stream_id)
        if is_public_square:
            # 公开广场（轨 A）：仅保留认得熟人/主人的称呼与关系定位，strip 掉无可见域标签的 short_gist 与别名
            person_records = [
                rec.model_copy(update={"short_gist": "", "aliases": []})
                for rec in person_records
            ]
        # 单一自我不分窗口，但按当前处境召回：
        # 公开广场（B站评论/未来X）不注入可能带私聊/群聊痕迹的 self_notes，仅靠核心 persona + SELF.md + 轨A熟人底色。
        notes_out: list[dict[str, Any]] = []
        if self.self_notes is not None and not is_public_square:
            notes_out = await self.self_notes.select_relevant(
                f"{focus_text} {query_text}",
                limit=self.config.app.memory.max_active_self_notes,
            )

        return await self._gather_v2(
            chat_type=chat_type,
            participant_ids=participant_ids,
            query_text=query_text,
            focus_text=focus_text,
            focus_pids=focus_pids,
            recent_window_msgs=recent_window_msgs,
            stream_id=stream_id,
            peer_pid=peer_pid,
            is_owner_context=is_owner_context,
            person_records=person_records,
            notes_out=notes_out,
            is_hot_delta=is_hot_delta,
            hot_delta_budget_exhausted=hot_delta_budget_exhausted,
        )

    async def _gather_v2(
        self,
        *,
        chat_type: str,
        participant_ids: list[str],
        query_text: str,
        focus_text: str,
        focus_pids: list[str] | None,
        recent_window_msgs: list[dict[str, Any]] | None,
        stream_id: str,
        peer_pid: str,
        is_owner_context: bool,
        person_records: list[PersonRecord],
        notes_out: list[dict[str, Any]],
        is_hot_delta: bool = False,
        hot_delta_budget_exhausted: bool = False,
    ) -> RecallBundle:
        cfg = self.config.app.memory
        # 严格隐私模式 = 配置开关本身（与 chat_type 无关）：私聊也要靠它决定能否回忆公开群
        strict_group = bool(cfg.strict_group_privacy)
        unified = bool(getattr(cfg, "unified_memory_pool", True))
        is_public_square = chat_type == "public_thread" or scope_is_public_thread(stream_id)
        if is_public_square:
            # 公开广场（轨 A）：仅保留认得熟人/主人的称呼与关系定位，strip 掉无可见域标签的 short_gist 与别名
            person_records = [
                rec.model_copy(update={"short_gist": "", "aliases": []})
                for rec in person_records
            ]
        owner_ctx = (
            False
            if is_public_square
            else is_owner_surface(chat_type=chat_type, is_owner=is_owner_context, stream_id=stream_id)
        )

        # 活跃发言人排最前（谁刚说话，谁的事实最该先入上下文）
        ordered_pids: list[str] = []
        for pid in [*(focus_pids or []), *participant_ids]:
            s = str(pid or "").strip()
            if s and s not in ordered_pids:
                ordered_pids.append(s)

        person_facts_map: dict[str, list[str]] = {}
        bot_rules: dict[str, list[str]] = {}
        person_by_id = {p.person_id: p for p in person_records}
        # 公开广场（B站评论/未来X）严格执行双轨隔离：
        # 保留轨 A（person_records：称呼与关系定位，认得出熟人/主人、不变脸），
        # 但屏蔽轨 B 人物细粒度事实与私域/群聊历史事件，防止即使误标 global 的群聊细节外泄。
        if not is_public_square:
            for pid in ordered_pids[:4]:
                try:
                    facts = await self.persons.recall_facts_for_context(
                        pid,
                        chat_type=chat_type,
                        stream_id=stream_id,
                        # 私聊必须凭"真实对方"判定可见域；不知道对方是谁就 fail-closed（看不到任何 private:*），
                        # 绝不能用 pid 顶替——那会把当前发言人自己的私密事实漏进别人的窗口。
                        peer_pid=peer_pid,
                        is_owner=owner_ctx,
                        strict_group=strict_group,
                        unified=unified,
                    )
                except Exception:
                    facts = []
                plain: list[str] = []
                meta: list[str] = []
                for f in facts:
                    line = f"{f.content}"
                    if f.category == "temporary_state":
                        line = f"{line}（短期）"
                    if f.category == "bot_meta":
                        meta.append(line)
                    else:
                        plain.append(line)
                # 性格槽单独补进来：这是"这个人是什么样"，不是"他喜欢什么"。
                # 私聊里提炼的性格事实只挂 private:<peer>，这里必须带上同样的可见域上下文。
                try:
                    personality = await self.persons.read_personality_facts(
                        pid,
                        limit=2,
                        chat_type=chat_type,
                        stream_id=stream_id,
                        peer_pid=peer_pid,
                        is_owner=owner_ctx,
                        strict_group=strict_group,
                        unified=unified,
                    )
                except Exception:
                    personality = []
                if personality:
                    plain = [*personality, *plain]
                if plain:
                    person_facts_map[pid] = plain
                if meta:
                    bot_rules[pid] = meta

        eff_query = rewrite_cross_thread_query(focus_text or query_text, recent_window_msgs)
        # 冷启动按配置上限；热增量轮（连聊中途）只允许干净原句的高置信向量峰值直觉闪回 1 条，
        # 由 HotSession 累计封顶（默认 4 条），复杂回忆交给主脑按需主动调 memory_search。
        base_limit = max(1, min(8, int(getattr(cfg, "max_v2_recall", 5) or 5)))
        limit = 1 if is_hot_delta else base_limit

        memories: list[MemoryUnit] = []
        seen: set[str] = set()
        recent: list[MemoryUnit] = []
        if not is_public_square and not is_hot_delta:
            try:
                # 无条件近期事件严格限制在最近 6 小时内、最多 2 条；绝不把几天前无关旧梗当成近期事件硬塞
                recent = await self.indexer.list_recent_memories(
                    stream_id=stream_id,
                    chat_type=chat_type,
                    peer_pid=peer_pid,
                    is_owner=owner_ctx,
                    strict_group=strict_group,
                    unified=unified,
                    limit=2,
                    max_age_hours=6.0,
                )
            except Exception:
                recent = []
        for m in recent:
            if m.memory_id not in seen:
                seen.add(m.memory_id)
                memories.append(m)
        try:
            from app.policy import resolve_privacy_mode

            is_unified_mode = (
                resolve_privacy_mode(unified_memory_pool=unified, strict_group_privacy=strict_group) == "unified"
            )
            if is_hot_delta and (hot_delta_budget_exhausted or is_public_square):
                # 热会话累计被动闪回额度已用完：跳过记忆搜索，人物画像/关系仍照常读取。
                hits = []
            elif not is_hot_delta and _is_low_signal_greeting(eff_query):
                # 无主题短寒暄（在不/早/1 等）不瞎凑低分旧记忆；保留本流近期事件即可。
                hits = []
            else:
                hits = await self.indexer.search_memories(
                    eff_query,
                    chat_type=chat_type,
                    stream_id=stream_id,
                    peer_pid=peer_pid,
                    is_owner=owner_ctx,
                    strict_group=strict_group,
                    unified=unified,
                    focus_pids=[] if is_public_square else ordered_pids[:4],
                    limit=limit,
                    min_rrf_score=0.02 if is_hot_delta else 0.015,
                    cos_floor=(0.58 if is_unified_mode else 0.65) if is_hot_delta else 0.56,
                    cross_stream_requires_and=(not is_unified_mode) if is_hot_delta else False,
                    allow_single_char=False,
                    strip_tags=True,
                    peak_only=is_hot_delta,
                    w_relevance=float(getattr(cfg, "rank_w_relevance", 0.50) or 0.50),
                    w_importance=float(getattr(cfg, "rank_w_importance", 0.25) or 0.25),
                    w_strength=float(getattr(cfg, "rank_w_strength", 0.15) or 0.15),
                    w_recency=float(getattr(cfg, "rank_w_recency", 0.10) or 0.10),
                    topic_cap=int(getattr(cfg, "recall_topic_cap", 2) or 2),
                )
        except Exception:
            hits = []
        if is_public_square:
            # 公开广场只放行纯公开知识 / 自主冲浪见闻，绝不把群聊或私聊事件带入全网评论区
            hits = [
                m for m in hits
                if m.visibility == "global" and (m.source_scope == "autonomy" or m.category == "knowledge")
            ]
        for m in hits:
            if m.memory_id not in seen:
                seen.add(m.memory_id)
                memories.append(m)

        # 排序只做一次：近期同流事件（6h 内最多 2 条）优先占位，其余沿用 indexer 已算好的
        # 归一化分数次序。这里不再二次叠加 importance/recency 权重——同一因子被算两遍，
        # 会把 indexer 的排序结论推翻（实测 Top6 与纯相关性只有 44% 重合，一部分来自这层）。
        picked_memories: list[MemoryUnit] = []
        taken: set[str] = set()
        for m in [*recent[:2], *hits, *memories]:
            if m.memory_id in taken:
                continue
            taken.add(m.memory_id)
            picked_memories.append(m)
            if len(picked_memories) >= limit:
                break

        # Raw-First Evidence Recall：用一次批量 SQLite 查询把命中记忆里最贴合当前 query 的
        # 连续 3~4 句原始对话片段带给主脑（主脑直接读原话上下文，整编摘要只退居短索引，彻底切断二手改写失真）。
        memory_evidence: dict[str, list[dict[str, str]]] = {}
        wanted_mids: list[str] = []
        for m in picked_memories:
            for mid in (getattr(m, "source_msg_ids", None) or [])[:40]:
                ms = str(mid or "").strip()
                if ms and ms not in wanted_mids:
                    wanted_mids.append(ms)
        if wanted_mids and getattr(self.indexer, "db", None) is not None:
            try:
                raw_q_toks = [t for t in to_search_tokens(eff_query).split() if t]
                q_toks = {t for t in raw_q_toks if len(t) >= 2} or set(raw_q_toks)
                ph = ",".join("?" for _ in wanted_mids)
                raw_rows = await self.indexer.db.fetchall(
                    f"SELECT msg_id, sender_name, person_id, is_self, content_text FROM raw_messages WHERE msg_id IN ({ph})",
                    tuple(wanted_mids),
                )
                by_mid = {str(r["msg_id"]): r for r in raw_rows if r.get("msg_id")}
                for m in picked_memories:
                    # 保留消息原始时序列表：(idx, overlap, is_human, len_sig, item)
                    # 纯图片/动画表情占位消息跳过，绝不占用 4 句宝贵原话名额
                    ordered: list[tuple[int, int, int, int, dict[str, str]]] = []
                    for mid in (getattr(m, "source_msg_ids", None) or [])[:40]:
                        rr = by_mid.get(str(mid or ""))
                        if not rr:
                            continue
                        raw_txt = re.sub(r"\s+", " ", str(rr.get("content_text") or "")).strip()
                        if not raw_txt or raw_txt.startswith("[已撤回]"):
                            continue
                        clean_txt = strip_chat_noise_tags(raw_txt)
                        if not clean_txt:
                            continue
                        who = "我" if rr.get("is_self") else str(rr.get("sender_name") or rr.get("person_id") or "群友")
                        overlap = 0
                        if q_toks:
                            m_toks = set(to_search_tokens(clean_txt).split())
                            overlap = len(q_toks & m_toks)
                        ordered.append((
                            len(ordered),
                            overlap,
                            0 if rr.get("is_self") else 1,
                            min(len(clean_txt), 40),
                            {"who": who[:20], "text": clean_txt[:110]},
                        ))
                    if not ordered:
                        continue
                    win_size = 4
                    if len(ordered) <= win_size:
                        chosen = ordered
                    elif any(c[1] > 0 for c in ordered):
                        pivot = max(ordered, key=lambda c: (c[1], c[2], c[3], -c[0]))[0]
                        start = max(0, pivot - 1)
                        end = min(len(ordered), start + win_size)
                        start = max(0, end - win_size)
                        chosen = ordered[start:end]
                    else:
                        chosen = ordered[-min(3, len(ordered)) :]
                    memory_evidence[m.memory_id] = [c[4] for c in chosen]
            except Exception:
                memory_evidence = {}

        bundle = RecallBundle(
            persons=person_records,
            self_notes=notes_out,
            recalled_refs=[m.memory_id for m in picked_memories],
            person_facts=person_facts_map,
            memories=picked_memories,
            memory_evidence=memory_evidence,
            person_bot_rules=bot_rules,
            effective_query=eff_query,
        )
        return bundle
