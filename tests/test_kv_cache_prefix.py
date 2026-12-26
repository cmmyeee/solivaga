from __future__ import annotations

from pathlib import Path
from typing import Any

from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager
from app.memory.compaction import select_kv_stable_tail_start
from app.memory.recall import RecallBundle
from app.schemas import ChatStreamState, SelfState


def _mk_msg(idx: int, text: str) -> dict[str, Any]:
    return {
        "msg_id": f"m_{idx}",
        "stream_id": "qq:group:10001",
        "person_id": f"p_{idx % 3}",
        "sender_name": f"群友{idx % 3}",
        "is_self": False,
        "is_at_bot": False,
        "content_text": text,
        "created_at": 1_795_000_000_000 + idx * 10_000,
    }


def test_select_kv_stable_tail_start_locks_prefix_across_block():
    assert select_kv_stable_tail_start(50, 0, block=16, min_keep=12) == 0
    starts = [select_kv_stable_tail_start(100 + k, 1 + k, block=16, min_keep=12) for k in range(16)]
    assert starts == [16] * 16
    assert select_kv_stable_tail_start(116, 17, block=16, min_keep=12) == 32
    assert select_kv_stable_tail_start(10, 3, block=16, min_keep=12) == 3


def test_prompt_builder_over_budget_keeps_stable_chat_prefix(tmp_path: Path):
    cfg = ConfigManager(tmp_path)
    cfg.app.memory.context_budget_tokens = 2000
    pb = PromptBuilder(cfg)
    stream = ChatStreamState(stream_id="qq:group:10001", platform="qq", chat_type="group", chat_name="测试群")
    msgs = [_mk_msg(i, f"第{i}条消息：" + ("聊点日常内容" * 60)) for i in range(52)]
    rendered = [
        pb.build_planner_messages(
            self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs[:n],
            trigger_type="at_mention",
        )[1]["content"]
        for n in (45, 46, 47)
    ]
    prefix45 = str(rendered[0]).split("\n</history>")[0]
    assert str(rendered[1]).startswith(prefix45)
    assert str(rendered[2]).startswith(prefix45)

