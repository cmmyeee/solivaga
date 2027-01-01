"""Typed inputs and dependency groups for prompt construction."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.config import ConfigManager
from app.memory.recall import RecallBundle
from app.schemas import ChatStreamState, SelfState

__all__ = [
    "ChannelHints",
    "HotWindow",
    "PromptOutputs",
    "PromptRuntimeEnv",
    "RecallHints",
    "StreamWindow",
    "TurnPromptInput",
]


@dataclass(slots=True)
class StreamWindow:
    """Current stream window / trigger / focus selection (all references stay shared)."""

    stream: ChatStreamState
    recent_messages: list[dict[str, Any]]
    trigger_type: str
    compacted_diaries: list[dict[str, Any]] | None = None
    quote_map: dict[str, dict[str, Any]] | None = None
    bot_person_ids: set[str] | None = None
    focus_person_id: str = ""
    focus_msg_id: str = ""
    focus_msg_ids: list[str] | None = None
    focus_addressee: str = ""
    focus_is_bot: bool = False
    bot_exchange_turns: int = 0
    thread_context: dict[str, Any] | None = None


@dataclass(slots=True)
class RecallHints:
    """Memory recall payloads plus per-turn textual/visual hints."""

    recall: RecallBundle
    sensor_summary: str = ""
    sensor_hint: str = ""
    memewiki_hint: str = ""
    sticker_hint: str = ""
    intentions_snapshot: str = ""
    other_streams: list[Any] | None = None
    global_recent_notes: list[str] | None = None
    local_prefetch_note: str = ""
    image_cache: Any = None
    skip_memory_ids: set[str] | None = None
    mem_index_start: int = 1


@dataclass(slots=True)
class HotWindow:
    """Hot-session delta cursor and the signals used to suppress repeated blocks."""

    hot_since_msg_id: str = ""
    skip_delta_msg_ids: set[str] | None = None
    hot_handover_note: str = ""
    hot_visual_cheatsheet_sent: bool = False
    hot_seen_image_ids: set[str] | None = None
    hot_last_global_notes_sig: str = ""
    hot_last_mood_sig: str = ""
    hot_msg_index_map: dict[int, str] | None = None
    hot_retained_image_ids: set[str] | None = None


@dataclass(slots=True)
class ChannelHints:
    """Channel-specific style + progressive skill catalogue hints."""

    channel_style_hint: str = ""
    skill_index: str = ""
    channel_label: str = ""
    include_meme_palette: bool = True


@dataclass(slots=True)
class PromptOutputs:
    """Mutable caller-owned dicts that the builder writes in place (same references)."""

    mem_index_out: dict[str, Any] | None = None
    focus_out: dict[str, Any] | None = None
    hot_meta_out: dict[str, Any] | None = None


@dataclass(slots=True)
class PromptRuntimeEnv:
    """Long-lived PromptBuilder dependencies; captured per call so later attribute changes apply."""

    config: ConfigManager
    image_cache: Any = None
    visual_entities: Any = None
    self_timeline: Any = None
    self_model: Any = None
    meme_vault: Any = None


@dataclass(slots=True)
class TurnPromptInput:
    """All planner inputs, grouped by responsibility.

    ``from_kwargs`` mirrors the legacy ``build_planner_messages`` keyword list one-for-one
    (including optional keyword names that are currently compatibility-only).
    """

    self_state: SelfState
    window: StreamWindow
    recall_hints: RecallHints
    hot: HotWindow = field(default_factory=HotWindow)
    channel_hints: ChannelHints = field(default_factory=ChannelHints)
    outputs: PromptOutputs = field(default_factory=PromptOutputs)
    planner_supports_vision: bool = True
    is_owner_context: bool = False

    @classmethod
    def from_kwargs(
        cls,
        *,
        self_state: SelfState,
        stream: ChatStreamState,
        recall: RecallBundle,
        recent_messages: list[dict[str, Any]],
        trigger_type: str,
        sensor_summary: str = "",
        sensor_hint: str = "",
        compacted_diaries: list[dict[str, Any]] | None = None,
        memewiki_hint: str = "",
        sticker_hint: str = "",
        intentions_snapshot: str = "",
        quote_map: dict[str, dict[str, Any]] | None = None,
        bot_person_ids: set[str] | None = None,
        image_cache: Any = None,
        focus_person_id: str = "",
        focus_msg_id: str = "",
        mem_index_out: dict[str, Any] | None = None,
        focus_msg_ids: list[str] | None = None,
        focus_addressee: str = "",
        other_streams: list[Any] | None = None,
        global_recent_notes: list[str] | None = None,
        local_prefetch_note: str = "",
        focus_out: dict[str, Any] | None = None,
        skip_memory_ids: set[str] | None = None,
        mem_index_start: int = 1,
        hot_since_msg_id: str = "",
        skip_delta_msg_ids: set[str] | None = None,
        hot_handover_note: str = "",
        hot_meta_out: dict[str, Any] | None = None,
        hot_visual_cheatsheet_sent: bool = False,
        hot_seen_image_ids: set[str] | None = None,
        hot_last_global_notes_sig: str = "",
        hot_last_mood_sig: str = "",
        focus_is_bot: bool = False,
        bot_exchange_turns: int = 0,
        hot_msg_index_map: dict[int, str] | None = None,
        hot_retained_image_ids: set[str] | None = None,
        planner_supports_vision: bool = True,
        is_owner_context: bool = False,
        channel_style_hint: str = "",
        thread_context: dict[str, Any] | None = None,
        skill_index: str = "",
        channel_label: str = "",
        include_meme_palette: bool = True,
    ) -> "TurnPromptInput":
        return cls(
            self_state=self_state,
            window=StreamWindow(
                stream=stream,
                recent_messages=recent_messages,
                trigger_type=trigger_type,
                compacted_diaries=compacted_diaries,
                quote_map=quote_map,
                bot_person_ids=bot_person_ids,
                focus_person_id=focus_person_id,
                focus_msg_id=focus_msg_id,
                focus_msg_ids=focus_msg_ids,
                focus_addressee=focus_addressee,
                focus_is_bot=focus_is_bot,
                bot_exchange_turns=bot_exchange_turns,
                thread_context=thread_context,
            ),
            recall_hints=RecallHints(
                recall=recall,
                sensor_summary=sensor_summary,
                sensor_hint=sensor_hint,
                memewiki_hint=memewiki_hint,
                sticker_hint=sticker_hint,
                intentions_snapshot=intentions_snapshot,
                other_streams=other_streams,
                global_recent_notes=global_recent_notes,
                local_prefetch_note=local_prefetch_note,
                image_cache=image_cache,
                skip_memory_ids=skip_memory_ids,
                mem_index_start=mem_index_start,
            ),
            hot=HotWindow(
                hot_since_msg_id=hot_since_msg_id,
                skip_delta_msg_ids=skip_delta_msg_ids,
                hot_handover_note=hot_handover_note,
                hot_visual_cheatsheet_sent=hot_visual_cheatsheet_sent,
                hot_seen_image_ids=hot_seen_image_ids,
                hot_last_global_notes_sig=hot_last_global_notes_sig,
                hot_last_mood_sig=hot_last_mood_sig,
                hot_msg_index_map=hot_msg_index_map,
                hot_retained_image_ids=hot_retained_image_ids,
            ),
            channel_hints=ChannelHints(
                channel_style_hint=channel_style_hint,
                skill_index=skill_index,
                channel_label=channel_label,
                include_meme_palette=include_meme_palette,
            ),
            outputs=PromptOutputs(
                mem_index_out=mem_index_out,
                focus_out=focus_out,
                hot_meta_out=hot_meta_out,
            ),
            planner_supports_vision=planner_supports_vision,
            is_owner_context=is_owner_context,
        )
