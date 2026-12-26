"""Structural guards for the Phase 3 heartflow extraction (no reflection glue)."""
from __future__ import annotations

from pathlib import Path
import re

from app.brain import delivery, global_glance, heartflow, quote_resolver, turn_context


HEARTFLOW = Path(heartflow.__file__).with_name("heartflow.py")


def test_heartflow_uses_typed_prompt_input_and_direct_planner_trace():
    ctx_src = Path(turn_context.__file__).read_text(encoding="utf-8")
    src = HEARTFLOW.read_text(encoding="utf-8")
    assert "inspect.signature" not in src
    assert "inspect.signature" not in ctx_src
    assert "TurnPromptInput.from_kwargs(" in ctx_src
    assert "build_planner_messages_from_input(" in ctx_src
    assert "trace_msgs_out=hot_turn_exchange" in ctx_src


def test_heartflow_has_no_literal_swallowed_exception():
    src = HEARTFLOW.read_text(encoding="utf-8")
    assert re.search(r"except[^\n]*:\s*\n\s*pass\s*(?:\n|$)", src) is None


def test_moved_helpers_remain_import_compatible_from_heartflow():
    assert heartflow._fallback_resolve_quotes is quote_resolver._fallback_resolve_quotes
    assert heartflow.extend_quote_map_with_nested is quote_resolver.extend_quote_map_with_nested
    assert heartflow.build_global_recent_notes is global_glance.build_global_recent_notes
    assert heartflow.typing_sleep_remaining is delivery.typing_sleep_remaining
    assert heartflow._strip_ai_corner_brackets is delivery._strip_ai_corner_brackets
