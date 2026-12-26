from __future__ import annotations

import math
import time

from app.db.sqlite import Database
from app.schemas import MoodDelta, SelfState

# 心理静息基线（清醒正常态）与时间半衰期（分钟）
VALENCE_BASELINE = 0.08
AROUSAL_BASELINE = 0.36
VALENCE_HALF_LIFE_MIN = 45.0
AROUSAL_HALF_LIFE_MIN = 25.0
# 心境自然词衰减阈值：effective_state() 与 apply_delta(None) 共用同一口径，
# 且仅在出现显式新心境词或非零情绪波动时刷新，避免后续空 delta 回合把旧标签锁死（P2-01）。
MOOD_LABEL_DECAY_MIN = VALENCE_HALF_LIFE_MIN

# 不同来源事件的情绪权重：独处看新闻/旁听巡检不该像真人直接互动那样把效价推爆
_SOURCE_WEIGHTS: dict[str, float] = {
    "chat": 1.0,
    "sensor": 0.45,
    "autonomy": 0.35,
}

_CALM_LABEL_CUES = ("平静", "淡定", "懒散", "犯懒", "放松", "安静", "看戏", "摸鱼", "松弛", "无所谓")
_NEG_LABEL_CUES = ("烦", "气", "嫌", "郁闷", "难受", "委屈", "低落", "无语", "不爽", "火大")
_POS_LABEL_CUES = ("开心", "兴奋", "狂喜", "贼好", "起劲", "乐坏", "大笑", "爽")


def _infer_mood_label(valence: float, arousal: float) -> str:
    # 只有效价/唤醒参与心境推导（旧的精力数值已整体移除，避免模型表演低电量/躺平套话）
    if valence >= 0.45:
        return "心情贼好 有精神" if arousal >= 0.55 else "挺开心 比较松弛"
    if valence <= -0.35:
        return "有点烦躁" if arousal >= 0.55 else "略微低落"
    if valence >= 0.15:
        return "挺精神 正常冲浪" if arousal >= 0.52 else "轻松 平静"
    return "挺精神 正常冲浪" if arousal >= 0.55 else "平静 摸鱼中"


def _label_matches_state(label: str, valence: float, arousal: float) -> bool:
    """校验模型给出的瞬时情绪词与数值极性是否明显打架，避免出现「平静(+1.00)」这类分裂信号。"""
    s = str(label or "").strip()
    if not s:
        return False
    if any(k in s for k in _CALM_LABEL_CUES) and (valence > 0.72 or valence < -0.55 or arousal > 0.82):
        return False
    if any(k in s for k in _NEG_LABEL_CUES) and valence > 0.30:
        return False
    if any(k in s for k in _POS_LABEL_CUES) and valence < -0.20:
        return False
    return True


def _soft_saturate_step(current: float, delta: float, *, low: float, high: float, exponent: float = 1.15) -> float:
    """边界软饱和阻尼：越贴近上限/下限，同向边际增量越小，彻底消除线性叠加顶死 +1.0 的漂移。"""
    if delta == 0.0:
        return current
    span = max(1e-6, high - low)
    if delta > 0.0:
        headroom = max(0.0, (high - current) / span)
        # 在正半区（或靠近上界）逐渐衰减边际增益；从负区回正时不压制恢复速度
        damping = max(0.08, headroom ** exponent) if current > (low + high) * 0.5 else 1.0
        eff = delta * damping
    else:
        headroom = max(0.0, (current - low) / span)
        damping = max(0.08, headroom ** exponent) if current < (low + high) * 0.5 else 1.0
        eff = delta * damping
    return max(low, min(high, current + eff))


class SelfCore:
    """Single-ego global psychological state shared across all groups and private chats."""

    def __init__(self, db: Database) -> None:
        self.db = db
        now = int(time.time() * 1000)
        self.state = SelfState(updated_at=now)
        self._label_updated_at_ms: int = now

    async def load(self) -> SelfState:
        row = await self.db.fetchone("SELECT * FROM self_state WHERE id = 1")
        if row is None:
            now = int(time.time() * 1000)
            await self.db.execute(
                """
                INSERT INTO self_state (
                    id, mood_valence, mood_arousal, mood_label,
                    current_focus, inner_monologue, paused_speaking, updated_at
                ) VALUES (1, 0.12, 0.38, '平静', '', '', 0, ?)
                """,
                (now,),
            )
            self.state = SelfState(mood_valence=0.12, mood_arousal=0.38, updated_at=now)
        else:
            self.state = SelfState(
                mood_valence=float(row["mood_valence"]),
                mood_arousal=float(row["mood_arousal"]),
                mood_label=str(row["mood_label"]),
                current_focus=str(row["current_focus"]),
                inner_monologue=str(row["inner_monologue"]),
                paused_speaking=bool(row["paused_speaking"]),
                updated_at=int(row["updated_at"]),
            )
        self._label_updated_at_ms = int(self.state.updated_at or time.time() * 1000)
        return self.state

    def _effective_label_ts(self, prev_ts: int) -> int:
        lbl_ts = int(self._label_updated_at_ms or 0)
        if lbl_ts <= 0 or prev_ts < lbl_ts:
            return prev_ts
        return lbl_ts

    def effective_state(self, now_ms: int | None = None) -> SelfState:
        """返回按真实流逝时间做过指数半衰期回归后的当前心理快照（只读、不改库）。"""
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        prev_ts = int(self.state.updated_at or now)
        dt_min = max(0.0, min(720.0, (now - prev_ts) / 60_000.0))
        label_ts = self._effective_label_ts(prev_ts)
        label_dt_min = max(0.0, min(720.0, (now - label_ts) / 60_000.0))
        if dt_min < 0.5 and label_dt_min < MOOD_LABEL_DECAY_MIN:
            return self.state.model_copy()

        kv = math.pow(0.5, dt_min / VALENCE_HALF_LIFE_MIN)
        ka = math.pow(0.5, dt_min / AROUSAL_HALF_LIFE_MIN)

        v = round(self.state.mood_valence * kv + VALENCE_BASELINE * (1.0 - kv), 3)
        a = round(self.state.mood_arousal * ka + AROUSAL_BASELINE * (1.0 - ka), 3)
        lbl = self.state.mood_label
        if label_dt_min >= MOOD_LABEL_DECAY_MIN or not _label_matches_state(lbl, v, a):
            lbl = _infer_mood_label(v, a)
        return self.state.model_copy(
            update={
                "mood_valence": v,
                "mood_arousal": a,
                "mood_label": lbl,
            }
        )

    async def save(self, *, now_ms: int | None = None) -> None:
        self.state.updated_at = int(now_ms if now_ms is not None else time.time() * 1000)
        await self.db.execute(
            """
            UPDATE self_state
            SET mood_valence = ?, mood_arousal = ?, mood_label = ?,
                current_focus = ?, inner_monologue = ?, paused_speaking = ?, updated_at = ?
            WHERE id = 1
            """,
            (
                self.state.mood_valence,
                self.state.mood_arousal,
                self.state.mood_label,
                self.state.current_focus,
                self.state.inner_monologue,
                1 if self.state.paused_speaking else 0,
                self.state.updated_at,
            ),
        )

    async def apply_delta(
        self,
        delta: MoodDelta | None = None,
        *,
        focus_stream: str | None = None,
        monologue: str | None = None,
        source: str = "chat",
        now_ms: int | None = None,
    ) -> SelfState:
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        prev_ts = int(self.state.updated_at or now)
        dt_min = max(0.0, min(720.0, (now - prev_ts) / 60_000.0))
        label_ts = self._effective_label_ts(prev_ts)
        label_dt_min = max(0.0, min(720.0, (now - label_ts) / 60_000.0))

        # 1. 连续时间指数半衰期回归（按真实经过的分钟数自然回稳）
        if dt_min >= 0.25:
            kv = math.pow(0.5, dt_min / VALENCE_HALF_LIFE_MIN)
            ka = math.pow(0.5, dt_min / AROUSAL_HALF_LIFE_MIN)
            v = self.state.mood_valence * kv + VALENCE_BASELINE * (1.0 - kv)
            a = self.state.mood_arousal * ka + AROUSAL_BASELINE * (1.0 - ka)
        else:
            v = float(self.state.mood_valence)
            a = float(self.state.mood_arousal)

        src_weight = _SOURCE_WEIGHTS.get(str(source or "chat").strip().lower(), 1.0)
        label_refreshed = False

        if delta is not None:
            dv = max(-0.28, min(0.28, float(delta.valence or 0.0))) * src_weight
            da = max(-0.25, min(0.25, float(delta.arousal or 0.0))) * src_weight

            # 单回合微稳态回归：负面情绪遇到缓和/正面输入时更快回稳，防止单次摩擦长期外溢
            if v < 0.0 and dv >= 0.0:
                v = v * 0.78 + VALENCE_BASELINE * 0.22
            else:
                v = v * 0.90 + VALENCE_BASELINE * 0.10
            v = _soft_saturate_step(v, dv, low=-1.0, high=1.0, exponent=1.15)

            decay_a = 0.82 if (a > 0.55 and da <= 0.0) else 0.88
            a = a * decay_a + AROUSAL_BASELINE * (1.0 - decay_a)
            a = _soft_saturate_step(a, da, low=0.05, high=0.95, exponent=1.15)

            raw_label = str(delta.label or "").strip()[:24]
            # 新版极简协议只给自然词 "mood"（valence/arousal 为 0）：直接采用为 mood_label，
            # 不再用数值打分表制造「数值与文字打架」。旧版带数值的 mood_delta 仍强制一致。
            _word_only = bool(raw_label) and abs(float(delta.valence or 0.0)) < 1e-9 and abs(float(delta.arousal or 0.0)) < 1e-9
            if raw_label and (_word_only or _label_matches_state(raw_label, v, a)):
                new_label = raw_label
                label_refreshed = True
            elif abs(dv) > 1e-9 or abs(da) > 1e-9 or label_dt_min >= MOOD_LABEL_DECAY_MIN or not _label_matches_state(self.state.mood_label, v, a):
                new_label = _infer_mood_label(v, a)
                label_refreshed = True
            else:
                new_label = str(self.state.mood_label or "").strip() or _infer_mood_label(v, a)
        else:
            # 没有新心境：保留模型最近自报的自然词，且不刷新标签衰减时钟；
            # 超过统一阈值 MOOD_LABEL_DECAY_MIN 后自然回到基线标签。
            cur_label = str(self.state.mood_label or "").strip()
            if label_dt_min >= MOOD_LABEL_DECAY_MIN or not cur_label or not _label_matches_state(cur_label, v, a):
                new_label = _infer_mood_label(v, a)
                label_refreshed = True
            else:
                new_label = cur_label

        self.state.mood_valence = round(max(-1.0, min(1.0, v)), 3)
        self.state.mood_arousal = round(max(0.05, min(0.95, a)), 3)
        self.state.mood_label = new_label
        if label_refreshed:
            self._label_updated_at_ms = now

        if focus_stream is not None:
            self.state.current_focus = focus_stream
        if monologue is not None:
            self.state.inner_monologue = monologue.strip()[:240]

        await self.save(now_ms=now)
        return self.state

    async def set_paused(self, paused: bool) -> SelfState:
        self.state.paused_speaking = paused
        # 只更新暂停标志，不刷新 updated_at，避免清零静置期间积累的情绪时间衰减时钟
        await self.db.execute(
            "UPDATE self_state SET paused_speaking = ? WHERE id = 1",
            (1 if paused else 0,),
        )
        return self.state
