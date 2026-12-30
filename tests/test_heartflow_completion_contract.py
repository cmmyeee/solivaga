from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.brain.turn_completion import TurnCompletionMixin
from app.memory.recall import RecallBundle
from app.schemas import PlannerDecision, SelfState


async def test_post_planner_locked_invokes_injected_mood_callback():
    calls: list[str] = []

    class Dummy(TurnCompletionMixin):
        def __init__(self) -> None:
            self.recall = SimpleNamespace(self_notes=None)
            self._state_lock = asyncio.Lock()
            self.self_core = SimpleNamespace(
                state=SelfState(),
                apply_delta=self._shadowed_delta,
            )
            self.streams = SimpleNamespace(mark_checked=self._mark)
            self.captured = {}

        async def _shadowed_delta(self, *_a, **_k):
            calls.append("shadowed_local")

        async def _mark(self, *_a, **_k):
            return None

        def _log(self, *_a, **_k):
            return None

        async def _emit(self, *_a, **_k):
            return None

        async def _record_trace(self, **kwargs):
            self.captured = kwargs

        def _commit(self):
            return None

        def _invalidate(self, *_a, **_k):
            return None

    dummy = Dummy()

    async def injected_mood() -> None:
        calls.append("injected")

    await dummy._post_planner_locked(
        "qq:group:1",
        stream=SimpleNamespace(chat_type="group", platform="qq"),
        trace_id="t1", trigger_type="at_mention",
        direct_person_id="", direct_is_owner=False, is_direct=False, must_reply=False,
        recent=[], ctx=SimpleNamespace(trace_calls=[]),
        decision=PlannerDecision(action="silent", reason="test"),
        planner_raw="", sensor_summary="",
        recall_bundle=RecallBundle(),
        planner_mem_out={}, hot_meta_out={},
        use_hot_session=False, hot_sess=None, planner_user_msg={},
        hot_expected_turns=0, hot_turn_exchange=[],
        commit_hot_turn=dummy._commit,
        apply_mood_now=injected_mood,
        invalidate_hot_on_abort=dummy._invalidate,
    )
    assert calls == ["injected"]
