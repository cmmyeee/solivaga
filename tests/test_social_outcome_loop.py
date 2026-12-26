"""Phase 1A：社交预测误差闭环（turn_outcomes）的端到端回归。

覆盖四件事，全部用真实 SQLite + 真实模块，不 mock 核心逻辑：
1. 纯函数打分器对 5 类典型社交结局的判定；
2. 补评器只评「说满 3 分钟」的发言、跳过 autonomy、重复调用幂等；
3. 睡眠复盘优先带出高预测误差回合，并把社交反馈写进素材；
4. 只读 API 的返回结构。
"""

from __future__ import annotations

import json
import time

from starlette.testclient import TestClient

from app.brain.reflection import SelfReflectionEngine
from app.brain.social_outcome import evaluate_pending_outcomes, score_followup_window
from app.db.sqlite import Database
from app.runtime import SoulFlowRuntime
from app.schemas import UnifiedMessageEvent
from app.sensory.stream_manager import StreamManager
from app.server.api import create_app

GROUP = "qq:group:100001"


def _m(text: str, *, is_self: bool = False, ts: int = 0, person: str = "p1") -> dict:
    return {"content_text": text, "is_self": is_self, "created_at": ts, "person_id": person}


# ---------------------------------------------------------------- 1. 纯函数

async def test_score_followup_window_signals():
    push = score_followup_window(bot_text="今天天气不错", followups=[_m("你这也太人机了")], trigger_type="at_mention")
    assert push["outcome_label"] == "friction" and push["outcome_score"] <= -0.45
    assert "ai_pushback" in push["signals"]

    corr = score_followup_window(bot_text="你上周说要去爬山", followups=[_m("你错了，我没说过")], trigger_type="at_mention")
    assert corr["outcome_label"] == "friction" and "correction" in corr["signals"]

    conf = score_followup_window(bot_text="那我先睡了", followups=[_m("？")], trigger_type="at_mention")
    assert conf["outcome_label"] == "confused"

    cold = score_followup_window(bot_text="有人打游戏吗", followups=[], trigger_type="heartflow_tick")
    assert cold["outcome_label"] == "cold_drop" and cold["followup_count"] == 0

    # 道别/收尾没人接话是正常的，不能判冷场
    bye = score_followup_window(bot_text="那我先睡了，晚安", followups=[], trigger_type="heartflow_tick")
    assert bye["outcome_label"] == "neutral" and "cold_drop" not in bye["signals"]

    warm = score_followup_window(
        bot_text="今天真是累麻了",
        followups=[_m("哈哈哈哈笑死"), _m("确实，我也是"), _m("贴贴")],
        trigger_type="at_mention",
    )
    assert warm["outcome_label"] == "warm" and warm["outcome_score"] >= 0.50
    assert warm["followup_count"] == 3

    # 只有我自己说的、或只有图片标记没有正文，都不算「有人接话」
    only_self = score_followup_window(bot_text="在吗", followups=[_m("我也在", is_self=True)], trigger_type="at_mention")
    assert only_self["followup_count"] == 0

    # 「摇滚/滚动」不能被「滚」误伤为 ai_pushback
    rock = score_followup_window(bot_text="听啥歌", followups=[_m("听点摇滚乐，滚动播放")], trigger_type="at_mention")
    assert "ai_pushback" not in rock["signals"] and rock["outcome_label"] != "friction"


# ---------------------------------------------------------------- 2. 补评 + 幂等

async def _streams(tmp_path):
    db = Database(tmp_path / "brain.sqlite")
    await db.connect()
    return db, StreamManager(db)


async def _ingest(streams: StreamManager, *, msg_id: str, sid: str, text: str, ts: int, person: str, is_self: bool = False):
    await streams.ingest_message(
        UnifiedMessageEvent(
            msg_id=msg_id,
            stream_id=sid,
            platform="qq",  # type: ignore[arg-type]
            chat_type="group",
            chat_name="测试群",
            sender_uid=person,
            sender_name=person,
            person_id=person,
            is_self=is_self,
            is_at_bot=False,
            content_text=text,
            created_at=ts,
        )
    )


async def _trace(db: Database, *, trace_id: str, sid: str, ts: int, bot_text: str, trigger: str = "at_mention", decision: str = "spoke"):
    await db.execute(
        """INSERT INTO thought_traces
           (trace_id, stream_id, trigger_type, decision, planner_out, expressor_out, used_refs, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (trace_id, sid, trigger, decision, "{}", bot_text, json.dumps(["mem:1"]), ts),
    )


async def test_evaluate_pending_outcomes_db_and_idempotency(tmp_path):
    db, streams = await _streams(tmp_path)
    try:
        now = int(time.time() * 1000)
        # 成熟回合：5 分钟前说过，之后被人骂人机
        await _ingest(streams, msg_id="m_ask", sid=GROUP, text="在吗", ts=now - 310_000, person="p_ask")
        await _trace(db, trace_id="tr_mature", sid=GROUP, ts=now - 300_000, bot_text="今天天气不错")
        await _ingest(streams, msg_id="m_r1", sid=GROUP, text="你这也太人机了", ts=now - 250_000, person="p_ask")

        # 未成熟回合：1 分钟前刚说，3 分钟窗口还没走完
        await _trace(db, trace_id="tr_fresh", sid=GROUP, ts=now - 60_000, bot_text="刚说完")

        # autonomy 回合永不评分
        await _trace(db, trace_id="tr_auto", sid="autonomy:self", ts=now - 300_000, bot_text="自言自语")

        written = await evaluate_pending_outcomes(db, now_ms=now)
        assert [w["trace_id"] for w in written] == ["tr_mature"], "只应评成熟且非 autonomy 的回合"
        assert written[0]["outcome_label"] == "friction"
        assert written[0]["target_person_id"] == "p_ask", "目标人物应取发言前最近的人类发言人"

        row = await db.fetchone("SELECT * FROM turn_outcomes WHERE trace_id = 'tr_mature'")
        assert row is not None and row["outcome_score"] <= -0.45
        assert json.loads(row["used_refs_json"]) == ["mem:1"]
        assert int(row["created_at"]) == now - 300_000

        # 200 秒后 tr_fresh 也走满 3 分钟，该补评；但 tr_mature 不许被重写
        again = await evaluate_pending_outcomes(db, now_ms=now + 200_000)
        assert [w["trace_id"] for w in again] == ["tr_fresh"]
        # 同口径再跑一次必须一条都不写（幂等）
        assert await evaluate_pending_outcomes(db, now_ms=now + 200_000) == []
        total = await db.fetchone("SELECT COUNT(*) AS c FROM turn_outcomes")
        assert int(total["c"]) == 2
        dup = await db.fetchone("SELECT COUNT(*) AS c FROM turn_outcomes WHERE trace_id = 'tr_mature'")
        assert int(dup["c"]) == 1
    finally:
        await db.close()


# ---------------------------------------------------------------- 3. 复盘优先高误差

async def test_reflection_prioritizes_high_prediction_error_turns(tmp_path):
    db, streams = await _streams(tmp_path)
    try:
        now = int(time.time() * 1000)
        await _trace(db, trace_id="tr_old", sid=GROUP, ts=now - 900_000, bot_text="你上周明明说要去爬山", trigger="at_mention")
        await _ingest(streams, msg_id="m_old_after", sid=GROUP, text="你错了，我没说过", ts=now - 870_000, person="p1")
        await _trace(db, trace_id="tr_new", sid=GROUP, ts=now - 120_000, bot_text="今天好热啊", trigger="at_mention")
        await _ingest(streams, msg_id="m_new_after", sid=GROUP, text="是啊，热死了", ts=now - 90_000, person="p2")

        await db.execute(
            """INSERT INTO turn_outcomes
               (trace_id, stream_id, target_person_id, trigger_type, outcome_score, outcome_label,
                signals_json, followup_count, used_refs_json, evaluated_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("tr_old", GROUP, "p1", "at_mention", -0.55, "friction", json.dumps(["correction"]), 1, "[]", now, now - 900_000),
        )
        await db.execute(
            """INSERT INTO turn_outcomes
               (trace_id, stream_id, target_person_id, trigger_type, outcome_score, outcome_label,
                signals_json, followup_count, used_refs_json, evaluated_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("tr_new", GROUP, "p2", "at_mention", 0.0, "neutral", "[]", 1, "[]", now, now - 120_000),
        )

        eng = SelfReflectionEngine(streams=None, db=db, router=None, planner=None, tools=None)
        turns = await eng._recent_review_turns(limit=4)
        assert [t["trace"]["trace_id"] for t in turns][:2] == ["tr_old", "tr_new"], "高预测误差回合必须排在最前"

        material = await eng._render_review_material(turns, [])
        assert "本轮社交反馈：friction" in material
        assert "correction" in material
        assert "本轮社交反馈：neutral" in material
    finally:
        await db.close()


# ---------------------------------------------------------------- 4. 只读 API

async def test_api_social_outcomes_endpoint(tmp_path):
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    try:
        now = int(time.time() * 1000)
        for tid, score, label, sid in (
            ("tr_1", -0.65, "friction", GROUP),
            ("tr_2", 0.85, "warm", GROUP),
            ("tr_3", 0.0, "neutral", "qq:private:900009"),
        ):
            await rt.db.execute(
                """INSERT INTO turn_outcomes
                   (trace_id, stream_id, target_person_id, trigger_type, outcome_score, outcome_label,
                    signals_json, followup_count, used_refs_json, evaluated_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tid, sid, "p1", "at_mention", score, label, json.dumps([label]), 1, "[]", now, now),
            )

        app = create_app(rt)
        tok = app.state.console_token
        with TestClient(app, base_url="http://127.0.0.1:9300") as client:
            r = client.get("/api/brain/social_outcomes", headers={"X-SF-Token": tok})
            assert r.status_code == 200
            body = r.json()
            assert body["ok"] is True and body["days"] == 7
            s = body["summary"]
            assert s["total"] == 3
            assert s["friction"] == 1 and s["positive"] == 1 and s["neutral"] == 1
            assert abs(s["avg_score"] - 0.067) < 0.01
            assert len(body["items"]) == 3
            assert {i["label"] for i in body["items"]} == {"friction", "warm", "neutral"}

            # 只读接口必须受令牌保护（未带令牌 401）
            assert client.get("/api/brain/social_outcomes").status_code == 401
    finally:
        await rt.stop()
