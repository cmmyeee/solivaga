"""轻量关系态：按 (person_id, stream_id) 记 warmth / friction，给提示词补一句「当前分寸」。

动机
----
P1 的 turn_outcomes 只回答「我上一句说得准不准」，它是一次性的分数，没人记得
「这个人在这个窗口里已经被我惹毛三次了」。于是同一个人反复踩同一个雷，提示词里
却永远只有中性的【认得的人】一行。

这个模块把逐次反馈累积成**轻量关系态**：warmth（亲疏）慢慢攒、friction（摩擦）
快速退（12h 半衰期 → 不记隔夜仇），再把结果压成 <=45 字的一句分寸提示，
挂在 <context> 的【认得的人】行尾。

设计红线
--------
* 零 LLM、纯 SQL + 纯函数，同样输入永远同样输出（可单测、可重放）。
* **严格按窗口隔离**：任何读写都同时带 person_id 和 stream_id；私聊里攒的 warmth
  绝不会因为同一个人进了群聊就被群聊读到。
* 只影响 <context>（易变段），不碰 <history>（KV-Cache 前缀一个字节都不动）。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from app.db.sqlite import Database
    from app.schemas import PersonRecord

# 亲疏攒得慢、掉得也慢（48h 半衰）；摩擦掉得快（12h），保证“不记隔夜仇”。
WARMTH_HALF_LIFE_HOURS = 48.0
FRICTION_HALF_LIFE_HOURS = 12.0

# 摩擦跨过这条线才值得在提示词里提一句，否则纯属占 token。
FRICTION_HINT_THRESHOLD = 0.30
# 前端徽章的阈值（比提示词更宽一点：0.25 起就让人看到颜色变化）
FRICTION_BADGE_THRESHOLD = 0.25

# 单条提示硬上限：超过就不是“分寸”而是说教了。
MAX_HINT_CHARS = 45

# 这些不是“人”：机器人自己、未登记实体、空 id。
_SKIP_PERSON_IDS = frozenset({"", "SELF", "UNKNOWN"})

__all__ = [
    "FRICTION_BADGE_THRESHOLD",
    "FRICTION_HALF_LIFE_HOURS",
    "FRICTION_HINT_THRESHOLD",
    "MAX_HINT_CHARS",
    "WARMTH_HALF_LIFE_HOURS",
    "decay_rel_values",
    "load_rel_hints_for_stream",
    "render_rel_stance_hint",
    "update_person_rel_state",
]


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _hours_since(last_interaction_at: int, now_ms: int) -> float:
    try:
        last = int(last_interaction_at or 0)
    except (TypeError, ValueError):
        last = 0
    if last <= 0:
        return 0.0
    return max(0.0, (int(now_ms) - last) / 3_600_000.0)


def _decay(value: float, dt_hours: float, half_life_hours: float) -> float:
    if half_life_hours <= 0:
        return value
    return value * (0.5 ** (dt_hours / half_life_hours))


def decay_rel_values(
    *,
    warmth: float,
    friction: float,
    last_interaction_at: int,
    now_ms: int | None = None,
) -> tuple[float, float]:
    """把库里存的原始值按「距今多久」即时衰减一次，返回 (warmth, friction)。

    读取路径也必须走这里：否则「三天没说话」的关系态会一直保持上次写入时的样子，
    只是一个没人再更新的陈旧快照。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    dt_hours = _hours_since(last_interaction_at, now)
    try:
        w = float(warmth or 0.0)
    except (TypeError, ValueError):
        w = 0.0
    try:
        f = float(friction or 0.0)
    except (TypeError, ValueError):
        f = 0.0
    return (
        _clamp(_decay(w, dt_hours, WARMTH_HALF_LIFE_HOURS), -1.0, 1.0),
        _clamp(_decay(f, dt_hours, FRICTION_HALF_LIFE_HOURS), 0.0, 1.0),
    )


def render_rel_stance_hint(
    *,
    relationship: str,
    warmth: float,
    friction: float,
    recent_turns: int,
    last_outcome_label: str = "neutral",
) -> str:
    """确定性生成 <=45 字的「近期关系态」，没实质区分度就返回空串（不占 token）。

    判定顺序即优先级：同类损友 > 刚有小摩擦 > 主人熟稔 > 初次接触 > 熟络好聊 > 常规静默。
    last_outcome_label 只作调用方审计用，不改变判定——否则一次 warm 就能把摩擦提示顶掉，
    刚被惹毛就立刻换回亲热口吻。
    """
    rel = str(relationship or "").strip().lower()
    try:
        w = float(warmth or 0.0)
    except (TypeError, ValueError):
        w = 0.0
    try:
        f = float(friction or 0.0)
    except (TypeError, ValueError):
        f = 0.0
    try:
        turns = int(recent_turns or 0)
    except (TypeError, ValueError):
        turns = 0

    hint = ""
    if rel == "bot":
        hint = "同类损友(轻松搭台接一两句就行,别被带偏腔调)"
    elif f >= FRICTION_HINT_THRESHOLD:
        if rel == "owner":
            hint = "刚有小摩擦(别再硬顶嘴或端水,收收锋芒自然接)"
        else:
            hint = "刚有小摩擦(语气收软一点,别继续顶嘴或复读)"
    elif rel == "owner":
        if w >= 0.25:
            hint = "熟稔松弛(亲近人,可自然偏着点开玩笑)"
        else:
            hint = "熟稔亲近(平时随和带点偏心,别当冷面裁判)"
    elif turns <= 2 and rel == "stranger":
        hint = "初次接触(友好自然,别一上来就拿损友口吻怼)"
    elif w >= 0.35:
        hint = "熟络好聊(近期互动顺畅,轻松接梗即可)"
    return hint[:MAX_HINT_CHARS]


async def _relationship_of(db: "Database", person_id: str) -> str:
    """写关系态时顺手取一次 relationship（owner/bot/stranger…），取不到就当常规人。"""
    try:
        row = await db.fetchone("SELECT relationship FROM persons WHERE person_id = ?", (person_id,))
    except Exception:
        return ""
    if not row:
        return ""
    return str(row.get("relationship") or "")


async def update_person_rel_state(
    db: "Database",
    *,
    person_id: str,
    stream_id: str,
    outcome_score: float,
    outcome_label: str = "neutral",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """把一次社交反馈分合进 (person_id, stream_id) 的关系态，幂等落库。

    返回更新后的行（含跳过的情形，skipped=True）。跳过条件：空 person_id / SELF /
    UNKNOWN / 空 stream_id —— 这些不是「和某个真人在某个窗口」的关系。
    """
    pid = str(person_id or "").strip()
    sid = str(stream_id or "").strip()
    if pid in _SKIP_PERSON_IDS or not sid:
        return {"skipped": True, "person_id": pid, "stream_id": sid}

    now = int(now_ms if now_ms is not None else time.time() * 1000)
    try:
        score = _clamp(float(outcome_score or 0.0), -1.0, 1.0)
    except (TypeError, ValueError):
        score = 0.0
    label = str(outcome_label or "neutral").strip() or "neutral"

    async with db.transaction():
        row = await db.fetchone(
            """SELECT warmth, friction, recent_turns, last_interaction_at
               FROM person_rel_state WHERE person_id = ? AND stream_id = ?""",
            (pid, sid),
        )
        if row:
            try:
                old_warmth = float(row.get("warmth") or 0.0)
            except (TypeError, ValueError):
                old_warmth = 0.0
            try:
                old_friction = float(row.get("friction") or 0.0)
            except (TypeError, ValueError):
                old_friction = 0.0
            try:
                old_turns = int(row.get("recent_turns") or 0)
            except (TypeError, ValueError):
                old_turns = 0
            warmth_decayed, friction_decayed = decay_rel_values(
                warmth=old_warmth,
                friction=old_friction,
                last_interaction_at=int(row.get("last_interaction_at") or 0),
                now_ms=now,
            )
        else:
            old_turns = 0
            warmth_decayed, friction_decayed = 0.0, 0.0

        new_warmth = _clamp(0.70 * warmth_decayed + 0.30 * score, -1.0, 1.0)
        # 无人接话 (cold_drop) 不代表对方对我产生摩擦，避免主动发言冷场误伤最后一位发言人
        if score < -0.15 and label != "cold_drop":
            new_friction = _clamp(friction_decayed + min(0.65, abs(score) * 0.75), 0.0, 1.0)
        else:
            new_friction = _clamp(friction_decayed * 0.65, 0.0, 1.0)
        new_turns = old_turns + 1

        relationship = await _relationship_of(db, pid)
        hint = render_rel_stance_hint(
            relationship=relationship,
            warmth=new_warmth,
            friction=new_friction,
            recent_turns=new_turns,
            last_outcome_label=label,
        )

        out_warmth = round(new_warmth, 4)
        out_friction = round(new_friction, 4)
        await db.execute(
            """INSERT INTO person_rel_state
               (person_id, stream_id, warmth, friction, stance_hint, recent_turns,
                last_outcome_label, last_interaction_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(person_id, stream_id) DO UPDATE SET
                 warmth = excluded.warmth,
                 friction = excluded.friction,
                 stance_hint = excluded.stance_hint,
                 recent_turns = excluded.recent_turns,
                 last_outcome_label = excluded.last_outcome_label,
                 last_interaction_at = MAX(person_rel_state.last_interaction_at, excluded.last_interaction_at),
                 updated_at = MAX(person_rel_state.updated_at, excluded.updated_at)""",
            (pid, sid, out_warmth, out_friction, hint, new_turns, label, now, now),
        )
    return {
        "skipped": False,
        "person_id": pid,
        "stream_id": sid,
        "warmth": out_warmth,
        "friction": out_friction,
        "stance_hint": hint,
        "recent_turns": new_turns,
        "last_outcome_label": label,
    }


async def load_rel_hints_for_stream(
    db: "Database",
    *,
    stream_id: str,
    persons: list["PersonRecord"],
    now_ms: int | None = None,
) -> dict[str, str]:
    """当前窗口的关系态提示：{person_id: stance_hint}，只读本窗口的行。

    隐私硬红线：SQL 里 WHERE stream_id = ? AND person_id IN (...)，公开群聊绝不可能
    读到 qq:private:* 的行——即使同一个人在私聊里亲密度很高。

    没有任何记录的人也会按默认 (0,0,0) 走一遍渲染：owner / bot / 初次见面本来就该有
    一句默认分寸，不必等攒出第一条反馈。
    """
    sid = str(stream_id or "").strip()
    if not sid or not persons:
        return {}
    now = int(now_ms if now_ms is not None else time.time() * 1000)

    by_pid: dict[str, "PersonRecord"] = {}
    for p in persons:
        pid = str(getattr(p, "person_id", "") or "").strip()
        if pid in _SKIP_PERSON_IDS or pid in by_pid:
            continue
        by_pid[pid] = p
    if not by_pid:
        return {}

    wanted = list(by_pid)
    placeholders = ",".join("?" for _ in wanted)
    try:
        rows = await db.fetchall(
            f"""SELECT person_id, warmth, friction, recent_turns, last_interaction_at, last_outcome_label
                FROM person_rel_state
                WHERE stream_id = ? AND person_id IN ({placeholders})""",
            (sid, *wanted),
        )
    except Exception:
        return {}
    state_by_pid = {str(r.get("person_id") or ""): r for r in rows}

    hints: dict[str, str] = {}
    for pid, rec in by_pid.items():
        row = state_by_pid.get(pid)
        if row:
            warmth, friction = decay_rel_values(
                warmth=row.get("warmth") or 0.0,
                friction=row.get("friction") or 0.0,
                last_interaction_at=int(row.get("last_interaction_at") or 0),
                now_ms=now,
            )
            try:
                turns = int(row.get("recent_turns") or 0)
            except (TypeError, ValueError):
                turns = 0
            label = str(row.get("last_outcome_label") or "neutral")
        else:
            warmth, friction, turns, label = 0.0, 0.0, 0, "neutral"
        hint = render_rel_stance_hint(
            relationship=str(getattr(rec, "relationship", "") or ""),
            warmth=warmth,
            friction=friction,
            recent_turns=turns,
            last_outcome_label=label,
        )
        if hint:
            hints[pid] = hint
    return hints
