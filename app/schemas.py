from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field


def format_msg_time(ts_ms: int, now_ms: int | None = None) -> str:
    """Formats a message timestamp with both calendar context and relative recency."""
    now_val = int(now_ms if now_ms is not None else time.time() * 1000)
    dt = datetime.fromtimestamp(int(ts_ms) / 1000)
    now_dt = datetime.fromtimestamp(now_val / 1000)
    diff_sec = max(0, (now_val - int(ts_ms)) // 1000)
    day_diff = (now_dt.date() - dt.date()).days

    if diff_sec < 60:
        rel = "刚刚"
    elif diff_sec < 3600:
        rel = f"{diff_sec // 60}分钟前"
    elif day_diff == 0:
        rel = f"{diff_sec // 3600}小时前"
    elif day_diff == 1:
        rel = "昨天"
    elif day_diff == 2:
        rel = "前天"
    else:
        rel = f"{day_diff}天前"

    if day_diff == 0:
        prefix = dt.strftime("%H:%M")
    elif day_diff in (1, 2):
        return f"{rel} {dt.strftime('%H:%M')}"
    else:
        prefix = dt.strftime("%m-%d %H:%M")
    return f"{prefix}·{rel}"


def format_time_gap(prev_ms: int, cur_ms: int) -> str:
    gap_sec = (int(cur_ms) - int(prev_ms)) // 1000
    if gap_sec < 1800:
        return ""
    if gap_sec < 3600:
        return f"--- 时间间隔 {gap_sec // 60} 分钟 ---"
    if gap_sec < 86400:
        return f"--- 时间间隔 {gap_sec // 3600} 小时 ---"
    return f"--- 跨越 {gap_sec // 86400} 天（以下为新一天，前面已是旧聊） ---"


VisibilityScope = Literal["public_shared", "group_context", "private_confidential"]
TrustTier = Literal["owner_private", "trusted_dm", "group_social", "public_square"]
ChatType = Literal["group", "private", "web", "public_thread"]
TriggerType = Literal[
    "at_mention",  # 这一条真的 @ 了我（唯一的「被直呼」依据）
    "name_mention",  # 正文里出现我的名字但没 @：可能是在叫我，也可能只是在聊我
    "poke",
    "private_dm",
    "followup",
    "heartflow_tick",
    "web_chat",
    "proactive",
    "bili_done",
    "comment_mention",  # 公开评论区被 @
    "comment_reply",    # 公开评论区收到回复
    "channel_dm",       # 非 QQ 通道私信（B站私信 / 未来微信等）
]
RoleName = Literal["sensor", "consolidator", "planner", "vision", "embedding"]


class UnifiedMessageEvent(BaseModel):
    msg_id: str
    stream_id: str
    platform: str
    chat_type: ChatType
    chat_name: str = ""
    sender_uid: str
    sender_name: str = ""
    person_id: str = ""
    is_self: bool = False
    is_owner: bool = False
    is_at_bot: bool = False
    is_poke: bool = False  # 戳一戳：只是碰你一下，不是提问，跟 @ 分开处理
    content_text: str
    raw_meta: dict[str, Any] = Field(default_factory=dict)
    trust_tier: str = ""  # owner_private | trusted_dm | group_social | public_square
    thread_context: dict[str, Any] = Field(default_factory=dict)  # 公开线索上下文（如B站视频标题/父子评论）
    created_at: int  # epoch ms


class PersonRecord(BaseModel):
    person_id: str
    platform: str
    platform_uid: str
    display_name: str
    aliases: list[str] = Field(default_factory=list)
    relationship: str = "stranger"
    short_gist: str = ""
    profile_ref: str
    last_seen_at: int
    updated_at: int
    canonical_name: str = ""
    group_cards: dict[str, str] = Field(default_factory=dict)

    def display_name_for_stream(self, stream_id: str = "") -> str:
        """当前流优先显示本群名片；绝不把某群名片提升成全局别名。"""
        sid = str(stream_id or "").strip()
        if sid and sid in self.group_cards and str(self.group_cards[sid] or "").strip():
            return str(self.group_cards[sid]).strip()
        return str(self.display_name or self.canonical_name or self.person_id).strip()


class ChatStreamState(BaseModel):
    stream_id: str
    platform: str
    chat_type: str
    chat_name: str
    enabled: bool = True
    vibe_summary: str = ""
    unread_count: int = 0
    last_msg_at: int = 0
    last_spoke_at: int = 0
    cooldown_until: int = 0
    config: dict[str, Any] = Field(default_factory=dict)


class HotEpisode(BaseModel):
    episode_id: str
    summary: str
    source_stream: str
    visibility_scope: VisibilityScope = "public_shared"
    participants: list[str] = Field(default_factory=list)
    emotion_tag: str = "neutral"
    importance: float = 0.5
    archived: bool = False
    created_at: int


class MemoryPointer(BaseModel):
    pointer_id: str
    fuzzy_label: str
    keywords: str
    file_ref: str
    source_stream: str
    visibility_scope: VisibilityScope = "public_shared"
    participants: list[str] = Field(default_factory=list)
    importance: float = 0.5
    strength: float = 1.0
    open_count: int = 0
    event_date: str
    created_at: int
    last_opened_at: int
    score: float = 0.0


class PersonFact(BaseModel):
    """V2 细粒度分槽事实（`person_facts` 一行）。"""

    fact_id: str
    person_id: str
    category: Literal["identity", "preference", "taboo", "temporary_state", "bot_meta", "personality"] = "preference"
    slot_key: str
    content: str
    visibility: str = "global"
    source_stream: str = ""
    addressee_scope: str = ""
    confidence: float = 0.6
    evidence_count: int = 1
    status: Literal["tentative", "confirmed", "superseded"] = "tentative"
    is_banter: bool = False
    valid_from: int = 0
    expires_at: int | None = None
    superseded_by: str | None = None
    source_msg_ids: list[str] = Field(default_factory=list)
    legacy: int = 0
    created_at: int = 0
    updated_at: int = 0


class MemoryUnit(BaseModel):
    """V2 统一原子事件（`memories` 一行）——可读摘要，不再是盲盒指针。"""

    memory_id: str
    summary: str
    entities: list[str] = Field(default_factory=list)
    keywords_aliases: str = ""
    category: Literal["episode", "stream_lore", "knowledge"] = "episode"
    source_scope: Literal["chat", "private", "autonomy", "stream_lore", "screen"] = "chat"
    visibility: str = "global"
    stream_id: str = ""
    thread_id: str = ""
    parent_memory_id: str | None = None
    participants: list[str] = Field(default_factory=list)
    addressee_ids: list[str] = Field(default_factory=list)
    source_msg_ids: list[str] = Field(default_factory=list)
    raw_ref: str = ""
    importance: float = 0.5
    strength: float = 1.0
    recall_count: int = 0
    status: Literal["active", "superseded", "archived"] = "active"
    superseded_by: str | None = None
    legacy: int = 0
    event_ts: int = 0
    created_at: int = 0
    updated_at: int = 0
    score: float = 0.0


class SelfState(BaseModel):
    mood_valence: float = 0.2
    mood_arousal: float = 0.4
    mood_label: str = "平静"
    current_focus: str = ""
    inner_monologue: str = ""
    paused_speaking: bool = False
    updated_at: int = 0


class MoodDelta(BaseModel):
    valence: float = 0.0
    arousal: float = 0.0
    label: str | None = None


class SpeechPlan(BaseModel):
    intent: str = ""
    bubbles: list[str] = Field(default_factory=list)
    reply_to_msg_id: str | None = None
    target_person_id: str | None = None
    mention_person_id: str | None = None
    target_stream_id: str | None = None
    meme_query: str | None = None
    meme_id: str | None = None
    meme_only: bool = False
    reaction_emoji: str | None = None
    reaction_msg_id: str | None = None
    privacy_checked: bool = True


class PlannerDecision(BaseModel):
    action: Literal["speak", "silent"] = "silent"
    thought: str = ""
    reason: str = ""
    mood_delta: MoodDelta | None = None
    speech_plan: SpeechPlan | None = None
    extra_plans: list[SpeechPlan] = Field(default_factory=list)
    used_memory_ids: list[str] = Field(default_factory=list)
    used_self_note_ids: list[str] = Field(default_factory=list)


class SensorCompressionResult(BaseModel):
    summary: str = ""
    topics: list[str] = Field(default_factory=list)
    should_wake_brain: bool = False
    reason: str = ""
    hint: str = ""
    mood_delta: MoodDelta | None = None


class DeliveryReceipt(BaseModel):
    ok: bool
    message_id: str | None = None
    error: str = ""
    retcode: int | None = None
