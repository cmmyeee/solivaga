"""Thin PromptBuilder facade over prompt_types/static/dialogue/context/autonomy."""
from __future__ import annotations

from typing import Any

from app.config import ConfigManager
from app.memory.recall import RecallBundle
from app.schemas import ChatStreamState, SelfState

from .prompt_autonomy import _render_v2_today_memories, build_autonomy_messages as _build_autonomy_messages
from .prompt_context import build_planner_messages as _build_planner_messages
from .prompt_dialogue import (
    _BOT_CMD_RE,
    _BOT_TEMPLATE_CARD_RE,
    _IMG_TOKEN_RE,
    _TRIGGER_LABELS,
    _collapse_bot_template_spam,
    _collapse_consecutive_sticker_spam,
    _looks_tall_screenshot,
    trigger_label,
)
from .prompt_static import (
    day_stream_block,
    render_self_existence_block,
    resolve_planner_model_name,
    self_days_online_hint,
    v1_memory_enabled,
)
from .prompt_types import PromptRuntimeEnv, TurnPromptInput


class PromptBuilder:
    """Builds planner/autonomy prompts; implementation lives in prompt_* modules."""

    def __init__(
        self,
        config: ConfigManager,
        image_cache: Any = None,
        visual_entities: Any = None,
        self_timeline: Any = None,
        self_model: Any = None,
        day_stream: Any = None,
        meme_vault: Any = None,
    ) -> None:
        self.config = config
        self.image_cache = image_cache
        self.visual_entities = visual_entities
        self.self_timeline = self_timeline
        self.self_model = self_model
        self.day_stream = day_stream
        self.meme_vault = meme_vault

    def _runtime_env(self) -> PromptRuntimeEnv:
        return PromptRuntimeEnv(
            config=self.config,
            image_cache=self.image_cache,
            visual_entities=self.visual_entities,
            self_timeline=self.self_timeline,
            self_model=self.self_model,
            day_stream=self.day_stream,
            meme_vault=self.meme_vault,
        )

    # Compatibility helpers used by older callers/tests; real work lives in prompt_static.
    def _day_stream_block(self) -> str:
        return day_stream_block(self.day_stream)

    def _resolve_planner_model_name(self) -> str:
        return resolve_planner_model_name(self.config)

    def _self_days_online_hint(self) -> str:
        return self_days_online_hint(self.config, self.self_timeline)

    def _render_self_existence_block(self) -> str:
        return render_self_existence_block(self.config, self.self_timeline)

    def _v1_memory_enabled(self) -> bool:
        return v1_memory_enabled(self.config)

    def build_planner_messages(
        self,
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
    ) -> list[dict[str, Any]]:

        return self.build_planner_messages_from_input(
            TurnPromptInput.from_kwargs(
                self_state=self_state, stream=stream, recall=recall,
                recent_messages=recent_messages, trigger_type=trigger_type,
                sensor_summary=sensor_summary, sensor_hint=sensor_hint, compacted_diaries=compacted_diaries,
                memewiki_hint=memewiki_hint,
                sticker_hint=sticker_hint, intentions_snapshot=intentions_snapshot, quote_map=quote_map,
                bot_person_ids=bot_person_ids, image_cache=image_cache,
                focus_person_id=focus_person_id, focus_msg_id=focus_msg_id, mem_index_out=mem_index_out,
                focus_msg_ids=focus_msg_ids, focus_addressee=focus_addressee,
                other_streams=other_streams, global_recent_notes=global_recent_notes, local_prefetch_note=local_prefetch_note,
                focus_out=focus_out, skip_memory_ids=skip_memory_ids,
                mem_index_start=mem_index_start, hot_since_msg_id=hot_since_msg_id, skip_delta_msg_ids=skip_delta_msg_ids,
                hot_handover_note=hot_handover_note, hot_meta_out=hot_meta_out,
                hot_visual_cheatsheet_sent=hot_visual_cheatsheet_sent, hot_seen_image_ids=hot_seen_image_ids, hot_last_global_notes_sig=hot_last_global_notes_sig,
                hot_last_mood_sig=hot_last_mood_sig, focus_is_bot=focus_is_bot,
                bot_exchange_turns=bot_exchange_turns, hot_msg_index_map=hot_msg_index_map, channel_style_hint=channel_style_hint,
                hot_retained_image_ids=hot_retained_image_ids,
                planner_supports_vision=planner_supports_vision,
                is_owner_context=is_owner_context,
                thread_context=thread_context, skill_index=skill_index,
            )
        )

    def build_planner_messages_from_input(self, prompt_input: TurnPromptInput) -> list[dict[str, Any]]:
        """Typed-input entry (preferred for new call sites; same semantics as the legacy facade)."""
        return _build_planner_messages(self._runtime_env(), prompt_input)

    def build_autonomy_messages(
        self,
        *,
        self_state: SelfState,
        recall: RecallBundle,
        intentions_snapshot: str,
        candidate_streams: list[dict[str, Any]],
        recent_traces: list[dict[str, Any]],
        mode_hint: str = "auto",
        quiet_hours_active: bool = False,
        recent_proactive_lines: list[str] | None = None,
        day_stream_block: str = "",
        recent_outcomes_block: str = "",
        incubate_digest: str = "",
        recent_chat_topics: list[str] | None = None,
    ) -> list[dict[str, Any]]:

        return _build_autonomy_messages(
            self._runtime_env(),
            self_state=self_state,
            recall=recall,
            intentions_snapshot=intentions_snapshot,
            candidate_streams=candidate_streams,
            recent_traces=recent_traces,
            mode_hint=mode_hint,
            quiet_hours_active=quiet_hours_active,
            recent_proactive_lines=recent_proactive_lines,
            day_stream_block=day_stream_block,
            recent_outcomes_block=recent_outcomes_block,
            incubate_digest=incubate_digest,
            recent_chat_topics=recent_chat_topics,
        )
