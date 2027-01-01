"""认知瘦身 v2：客观对话行、跨轮 #N、人物/扁平协议、正面工具触发。"""
from __future__ import annotations

import json
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.brain.hot_session import HotSessionManager
from app.brain.person_ref import build_display_names, build_person_refs, resolve_person_ref
from app.brain.planner import CognitivePlanner, planner_step_effort
from app.brain.prompt_builder import PromptBuilder
from app.brain.thread_graph import format_causal_group_dialogue
from app.config import ConfigManager
from app.llm.gateway import LLMResponse
from app.memory.recall import RecallBundle
from app.plugins.registry import ToolContext, ToolRegistry
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, MoodDelta, SelfState, UnifiedMessageEvent
from app.server.api import create_app


def _ts(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi).timestamp() * 1000)


def test_dialogue_lines_are_plain_facts_with_stable_numbers():
    msgs = [
        {"msg_id": "m12", "person_id": "p1", "sender_name": "小博he", "is_self": False, "content_text": "没事", "created_at": _ts(2026, 12, 20, 14, 38)},
        {"msg_id": "m13", "person_id": "SELF", "sender_name": "我", "is_self": True, "content_text": "行", "created_at": _ts(2026, 12, 20, 14, 38)},
        {"msg_id": "m14", "person_id": "p2", "sender_name": "梅菲斯特", "is_self": False, "content_text": "猜错了哦", "created_at": _ts(2026, 12, 20, 14, 39)},
        {"msg_id": "m15", "person_id": "p1", "sender_name": "小博he", "is_self": False, "is_at_bot": True, "content_text": "[引用:m13 “行”] [@我] 你仔细看看图", "created_at": _ts(2026, 12, 20, 14, 39)},
        {"msg_id": "m16", "person_id": "p1", "sender_name": "小博he", "is_self": False, "content_text": "早", "created_at": _ts(2026, 12, 21, 9, 0)},
    ]
    idx: dict[int, str] = {}
    lines, _unread = format_causal_group_dialogue(msgs, bot_person_ids={"p2"}, msg_index_map=idx)
    assert lines == [
        "--- 2026-12-20 ---",
        "[#1 14:38] 小博he: 没事",
        "[#2 14:38] 我: 行",
        "[#3 14:39] 梅菲斯特[bot]: 猜错了哦",
        "[#4 14:39] 小博he [@我] [引用 #2 我: “行”]: 你仔细看看图",
        "--- 2026-12-21 ---",
        "[#5 09:00] 小博he: 早",
    ]
    assert idx == {1: "m12", 2: "m13", 3: "m14", 4: "m15", 5: "m16"}
    joined = "\n".join(lines)
    assert "[T" not in joined and " -> " not in joined, "线程号与 -> 目标猜测必须退场"


def test_duplicate_window_names_get_stable_suffix_and_resolve():
    msgs = [
        {"msg_id": "a1", "person_id": "p_aaa", "sender_name": "张三", "is_self": False, "content_text": "早"},
        {"msg_id": "b1", "person_id": "p_bbb", "sender_name": "张三", "is_self": False, "content_text": "早啊"},
    ]
    names = build_display_names(msgs)
    assert names["p_aaa"] != names["p_bbb"]
    refs = build_person_refs(msgs)
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="u", person_id="p_x", person_refs=refs)
    assert resolve_person_ref(names["p_aaa"], ctx) == "p_aaa"
    assert resolve_person_ref(names["p_bbb"], ctx) == "p_bbb"


def test_person_refs_include_historical_aliases():
    p = SimpleNamespace(person_id="p_hist", display_name="新名", canonical_name="", aliases=["name:旧名", "qq:123456"])
    refs = build_person_refs([], [p])
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="u", person_id="p_x", person_refs=refs)
    assert resolve_person_ref("旧名", ctx) == "p_hist"
    assert resolve_person_ref("新名", ctx) == "p_hist"
    assert resolve_person_ref("p_hist", ctx) == "p_hist"


def test_hot_delta_continues_message_numbers_from_previous_turn(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    mgr = HotSessionManager(cm)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")
    now = int(time.time() * 1000)

    def _m(mid: str, text: str, i: int, **kw):
        return {"msg_id": mid, "person_id": kw.pop("pid", "p1"), "sender_name": kw.pop("name", "甲"), "is_self": False, "content_text": text, "created_at": now + i * 1000, **kw}

    msgs = [_m("m1", "开一局", 0), _m("m2", "[@我] 你好", 1, is_at_bot=True)]
    meta: dict = {}
    out = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="at_mention", hot_meta_out=meta)
    assert meta["msg_index_map"] == {1: "m1", 2: "m2"}
    assert "[#1 " in str(out[1]["content"]) and "[#2 " in str(out[1]["content"])
    ok = mgr.commit_turn(
        "qq:group:1",
        chat_type="group",
        system_msg=meta["system_msg"],
        system_hash=meta["system_hash"],
        user_msg=out[1],
        turn_exchange=[{"role": "assistant", "content": "ok"}],
        last_msg_id=meta["last_msg_id"],
        seen_msg_ids=meta["seen_msg_ids"],
        msg_index_map=meta["msg_index_map"],
    )
    assert ok is True
    sess = mgr.get("qq:group:1")
    assert sess is not None and sess.msg_index_map == {1: "m1", 2: "m2"}

    msgs2 = msgs + [_m("m3", "继续", 2), _m("m4", "[@我] 再来一条", 3, is_at_bot=True)]
    sess, _handover = mgr.prepare_turn("qq:group:1", chat_type="group", system_hash="", recent_msg_ids=["m1", "m2", "m3", "m4"])
    assert sess is not None
    meta2: dict = {}
    out2 = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs2,
        trigger_type="at_mention",
        hot_since_msg_id=sess.last_msg_id,
        hot_msg_index_map=dict(sess.msg_index_map),
        skip_delta_msg_ids=sess.seen_msg_ids,
        hot_meta_out=meta2,
    )
    delta_txt = str(out2[1]["content"])
    assert "[#3 " in delta_txt and "[#4 " in delta_txt
    assert "[#1 " not in delta_txt, "热增量只发送新消息，旧编号不回滚重发"
    assert meta2["msg_index_map"] == {1: "m1", 2: "m2", 3: "m3", 4: "m4"}
    mgr.invalidate("qq:group:1")
    assert mgr.get("qq:group:1") is None


class _SeqRouter:
    def __init__(self, payloads):
        self.payloads = list(payloads)

    def is_ready(self, role: str) -> bool:
        return True

    def resolve_provider(self, role: str):
        return None

    async def complete(self, role, messages, **kwargs):
        return LLMResponse(content=self.payloads.pop(0))


def _ctx(**kw) -> ToolContext:
    base = dict(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="u1", person_id="p_self", trigger_type="at_mention", focus_msg_id="ob_b")
    base.update(kw)
    return ToolContext(**base)


async def test_planner_plain_protocol_maps_to_mention_mem_mood(tmp_path):
    cm = ConfigManager(tmp_path)
    router = _SeqRouter([
        "[to:#1] [@小博he] 嗯 [meme:m_abc123] [mem:1] [mood:有点烦]",
        "[SILENT]",
        "[to:#1] A\n[to:#2] B\nB2",
        "默认引用",
        "[meme:m_xyz12]",
        "[to:1] 旧式引用",
        "[to:99] 越界短号兜底",
    ])
    planner = CognitivePlanner(cm, router, ToolRegistry())
    ctx = _ctx(msg_index_map={1: "ob_a", 2: "ob_b"}, person_refs={"小博he": "p_x"}, injected_memory_ids=["mem_1"], injected_memory_index={1: "mem_1"})
    d1, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d1.action == "speak" and d1.speech_plan is not None
    assert d1.speech_plan.bubbles == ["嗯"]
    assert d1.speech_plan.reply_to_msg_id == "ob_a"
    assert d1.speech_plan.mention_person_id == "p_x"
    assert d1.speech_plan.meme_id == "m_abc123" and d1.speech_plan.meme_only is False
    assert d1.used_memory_ids == ["mem_1"]
    assert d1.mood_delta is not None and d1.mood_delta.label == "有点烦"

    d2, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d2.action == "silent"

    d3, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d3.action == "speak" and d3.speech_plan is not None
    assert d3.speech_plan.bubbles == ["A"] and d3.speech_plan.reply_to_msg_id == "ob_a"
    assert len(d3.extra_plans) == 1
    assert d3.extra_plans[0].bubbles == ["B", "B2"] and d3.extra_plans[0].reply_to_msg_id == "ob_b"

    d4, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d4.speech_plan is not None and d4.speech_plan.reply_to_msg_id == "ob_b", "to 省略时默认引用本轮目标消息"

    d5, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d5.action == "speak" and d5.speech_plan is not None
    assert d5.speech_plan.meme_id == "m_xyz12" and d5.speech_plan.meme_only is True

    d6, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d6.action == "speak" and d6.speech_plan is not None
    assert d6.speech_plan.reply_to_msg_id == "ob_a", "plain to:1 也应经 msg_index_map 还原"

    d7, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx)
    assert d7.action == "speak" and d7.speech_plan is not None
    assert d7.speech_plan.reply_to_msg_id == "ob_b", "越界短序号应回落焦点消息，绝不伪造 ob_99"


async def test_self_core_takes_natural_mood_word_without_numeric_scoring(tmp_path):
    from app.brain.self_core import SelfCore
    from app.db.sqlite import Database

    db = Database(tmp_path / "mood.sqlite")
    await db.connect()
    try:
        sc = SelfCore(db)
        await sc.load()
        st = await sc.apply_delta(MoodDelta(valence=0.0, arousal=0.0, label="乐了"))
        assert st.mood_label == "乐了", "模型自报的自然词直接成为 mood_label，不因数值没涨而被改写"
    finally:
        await db.close()


def test_prompt_has_no_removed_guessers_and_empty_turn(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="水群")
    now = int(time.time() * 1000)
    msgs = [
        {"msg_id": "m1", "person_id": "p1", "sender_name": "甲", "is_self": False, "content_text": "在吗", "created_at": now - 5000, "is_at_bot": True},
        {"msg_id": "m2", "person_id": "p1", "sender_name": "甲", "is_self": False, "content_text": "真的吗", "created_at": now, "is_at_bot": True},
    ]
    out = pb.build_planner_messages(self_state=SelfState(mood_label="平静"), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="followup", focus_msg_id="m2")
    user = str(out[1]["content"])
    for banned in ("焦点类型", "节奏自检", "水群短消息", "追问/质疑自检", "旁听兴趣度", "[T线", " -> "):
        assert banned not in user, f"应已拆除的硬编码猜测仍出现在提示词: {banned}"
    assert "<turn>" not in user, "常规空回合应彻底省略 <turn> 避免空标签噪声"
    assert "【群内黑话参考】" not in user, "动态语感/黑话注入已退役，只保留 channel_style_hint 的当前场合分寸"


def test_planner_effort_respects_user_config_without_guessing():
    ctx = _ctx(trigger_type="heartflow_tick", chat_type="group")
    q = [{"role": "user", "content": "【近期对话】\n[#1 14:00] 甲: 这张显卡怎么样？"}]
    # 默认不通过硬编码猜测降档或强覆写，None = 完全跟随 models.yaml 主脑配置
    assert planner_step_effort(ctx, 0, q) is None
    cfg_hi = SimpleNamespace(app=SimpleNamespace(heartflow=SimpleNamespace(planner_reasoning_effort="high"), autonomy=SimpleNamespace(explore_reasoning_effort="max")))
    assert planner_step_effort(ctx, 0, q, config=cfg_hi) == "high"
    auto_ctx = _ctx(stream_id="autonomy:self", trigger_type="proactive", chat_type="web")
    assert planner_step_effort(auto_ctx, 0, None, config=cfg_hi) == "max"
    assert planner_step_effort(auto_ctx, 2, None, config=cfg_hi) == "max"


# ---------------------------------------------------------------- runtime / API


@pytest.fixture
async def rt(tmp_path):
    runtime = SoulFlowRuntime(tmp_path)
    await runtime.start()
    try:
        yield runtime
    finally:
        await runtime.stop()


@pytest.fixture
async def client(rt):
    app = create_app(rt)
    headers = {"X-SF-Token": app.state.console_token}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as c:
        yield c


async def test_tool_layering_flags_and_schema_budget(rt):
    specs = {s.name: s for s in rt.tools.list_specs()}
    for name in ("person_note_update", "memory_correct", "qq_read_forward", "meme_search", "bili_open"):
        assert specs[name].deferred is True, f"{name} 应折叠进 tool_discover 减轻日常闲聊工具壳噪音"
    assert specs["verified_fact_save"].deferred is True and specs["verified_fact_save"].autonomy_core is True
    assert specs["memory_archive_note"].deferred is True
    assert specs["persona_evolve"].deferred is True
    # 精简后的聊天核心 schema 不应再膨胀
    def _chars(name: str) -> int:
        s = specs[name]
        return len(s.description) + len(json.dumps(s.parameters, ensure_ascii=False))

    assert _chars("person_note_update") < 641
    assert _chars("chat_history_read") < 789
    assert _chars("qq_read_forward") < 295
    assert _chars("memory_correct") < 386
    assert _chars("meme_search") <= 150
    assert "required" not in specs["meme_search"].parameters, "meme_search 允许空参浏览库内已有表情"


async def test_api_recent_thoughts_tool_rate_and_plugin_tiers(rt, client):
    await rt.streams.record_thought_trace(
        trace_id="tr_slim_1", stream_id="qq:group:77", trigger_type="at_mention", decision="spoke",
        planner_out=json.dumps({"reply": ["嗯"], "mood": "有点烦"}, ensure_ascii=False),
        tool_calls=[{"tool": "web_search", "ok": True}],
    )
    await rt.streams.record_thought_trace(
        trace_id="tr_slim_2", stream_id="qq:group:77", trigger_type="followup", decision="silent",
        planner_out=json.dumps({"silent": True}),
        tool_calls=[],
    )
    await rt.streams.record_thought_trace(
        trace_id="tr_slim_pro", stream_id="qq:group:77", trigger_type="proactive", decision="spoke",
        planner_out=json.dumps({"reply": ["主动分享"]}, ensure_ascii=False),
        tool_calls=[{"tool": "bili_trending", "ok": True}],
    )
    body = (await client.get("/api/brain/state")).json()
    thoughts = body["recent_thoughts"]
    hit = next(t for t in thoughts if t["trace_id"] == "tr_slim_1")
    assert hit["bubbles"] == ["嗯"] and hit["mood"] == "有点烦" and hit["tools"] == ["web_search"]
    silent = next(t for t in thoughts if t["trace_id"] == "tr_slim_2")
    assert silent["silent"] is True
    rate = body["qq_chat_tool_rate"]
    assert rate["sampled"] == 2 and rate["with_tools"] == 1 and rate["rate_pct"] == 50.0

    plugins = (await client.get("/api/plugins")).json()["plugins"]
    tools = {t["name"]: t for p in plugins for t in (p.get("tools") or [])}
    assert tools["meme_search"]["deferred"] is True and tools["meme_search"]["autonomy_core"] is False
    assert tools["remember"]["autonomy_core"] is True
    assert tools["persona_evolve"]["deferred"] is True
    assert "autonomy_core" in tools["person_note_update"]


async def test_api_timeline_uses_objective_numbered_lines(rt, client):
    sid = "qq:group:90001"
    await rt.streams.ensure_stream(sid, platform="qq", chat_type="group", chat_name="验收群")
    now = int(time.time() * 1000)
    for i, (mid, text, at) in enumerate([("ob_s1", "没事", False), ("ob_s2", "[@我] 看看图", True)]):
        await rt.streams.ingest_message(UnifiedMessageEvent(
            msg_id=mid, stream_id=sid, platform="qq", chat_type="group", chat_name="验收群",
            sender_uid="1", sender_name="甲", person_id="p_t", is_self=False, is_at_bot=at,
            content_text=text, created_at=now + i * 1000,
        ))
    r = await client.get(f"/api/streams/{sid}/timeline")
    assert r.status_code == 200
    lines = r.json()["thread_lines"]
    assert lines and any(ln.startswith("--- 20") for ln in lines)
    assert any("[#1 " in ln for ln in lines) and any("[#2 " in ln and "[@我]" in ln for ln in lines)
    assert not any(" -> " in ln or "[T" in ln for ln in lines)


def test_hot_delta_preserves_duplicate_name_suffix(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    stream = ChatStreamState(stream_id="qq:group:2", platform="qq", chat_type="group", chat_name="重名群")
    now = int(time.time() * 1000)
    msgs = [
        {"msg_id": "m1", "person_id": "p_1", "sender_name": "张三", "is_self": False, "content_text": "先说", "created_at": now},
        {"msg_id": "m2", "person_id": "p_2", "sender_name": "张三", "is_self": False, "content_text": "我也说", "created_at": now + 1000},
    ]
    meta: dict = {}
    out1 = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs, trigger_type="followup", hot_meta_out=meta)
    assert "张三#a1" in str(out1[1]["content"]) and "张三#a2" in str(out1[1]["content"])

    msgs2 = msgs + [{"msg_id": "m3", "person_id": "p_1", "sender_name": "张三", "is_self": False, "content_text": "增量再说", "created_at": now + 2000}]
    out2 = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs2,
        trigger_type="followup",
        hot_since_msg_id="m2",
        hot_msg_index_map=dict(meta["msg_index_map"]),
    )
    assert "张三#a1" in str(out2[1]["content"]), "热增量轮单人发言时仍应保留整窗重名后缀 #a1"


def test_hot_delta_resolves_self_quote_and_skips_same_day_divider(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    stream = ChatStreamState(stream_id="qq:group:3", platform="qq", chat_type="group", chat_name="引用群")
    t0 = _ts(2026, 12, 20, 16, 30)
    msgs1 = [
        {"msg_id": "m1", "person_id": "p_1", "sender_name": "小博he", "is_self": False, "content_text": "问个事", "created_at": t0},
    ]
    meta: dict = {}
    out1 = pb.build_planner_messages(self_state=SelfState(), stream=stream, recall=RecallBundle(), recent_messages=msgs1, trigger_type="at_mention", hot_meta_out=meta)
    assert "--- 2026-12-20 ---" in str(out1[1]["content"])

    msgs2 = msgs1 + [
        {"msg_id": "m_bot", "person_id": "SELF", "sender_name": "SoulBot", "is_self": True, "content_text": "这是我上一轮的回答", "created_at": t0 + 2000},
        {"msg_id": "m2", "person_id": "p_1", "sender_name": "小博he", "is_self": False, "is_at_bot": True, "content_text": '[引用:m_bot (SoulBot) “这是我上一轮的回答”] [@我] 记一下', "created_at": t0 + 5000},
    ]
    out2 = pb.build_planner_messages(
        self_state=SelfState(),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=msgs2,
        trigger_type="at_mention",
        hot_since_msg_id="m1",
        hot_msg_index_map=dict(meta["msg_index_map"]),
        skip_delta_msg_ids={"m_bot"},
    )
    delta_txt = str(out2[1]["content"])
    assert "[引用 我: “这是我上一轮的回答”]" in delta_txt, "热增量引用我方上一轮被跳过气泡时应识别为「我」"
    assert "--- 2026-12-20 ---" not in delta_txt, "同日热增量不应重复输出当天日期分隔行"


async def test_planner_backfills_thought_from_earlier_tool_step_cot(tmp_path):
    from app.plugins.registry import ToolSpec

    cm = ConfigManager(tmp_path)
    reg = ToolRegistry()

    async def _noop(args, ctx):
        return {"ok": True}

    reg.register(ToolSpec(name="dummy_tool", description="test", parameters={"type": "object", "properties": {}}, handler=_noop))

    class _ToolThenReplyRouter:
        def __init__(self):
            self.step = 0

        def is_ready(self, role: str) -> bool:
            return True

        def resolve_provider(self, role: str):
            return None

        async def complete(self, role, messages, **kwargs):
            self.step += 1
            if self.step == 1:
                return LLMResponse(
                    content="",
                    reasoning_content="对方提到了新偏好，我先调 dummy_tool 记下来再回复。",
                    tool_calls=[SimpleNamespace(id="tc_1", name="dummy_tool", arguments={}, raw_arguments="{}")],
                )
            return LLMResponse(content="记上了", reasoning_content="")

    planner = CognitivePlanner(cm, _ToolThenReplyRouter(), reg)
    dec, raw = await planner.decide([{"role": "user", "content": "hi"}], _ctx())
    assert dec.action == "speak"
    assert "dummy_tool" in dec.thought, "工具步后的收尾步若省略 thought 且无新 CoT，应回填工具步的思考链"
    assert "dummy_tool" in raw


async def test_plain_text_protocol_full_features_and_guards(tmp_path):
    """纯文本直出主协议：单/多气泡、[SILENT]、[to:#N] 多人分回、[@昵称]、[meme:...]、[mood/mem]、伪事件行过滤与近楼免引用。"""
    from app.brain.bubble_text import sanitize_bubbles

    cm = ConfigManager(tmp_path)
    reg = ToolRegistry()
    outputs = [
        # 1. 极短纯文本 + 近楼不强挂引用
        "真没事？",
        # 2. 纯表情包
        "[meme:猪头]",
        # 3. 多人分回 + mention + mood + mem + 过滤伪事件行
        "[Alice新发来的视频：两只猫搓手]\n[to:#1] [@张三] 哈哈收到了\n[to:#2] 等会看 [meme:m_abc123]\n[mood:有点乐] [mem:1]",
        # 4. 纯文本里包含花括号 JSON 片段，绝不能被误判为协议 JSON
        '他刚发了 {"x":1} 看着挺怪',
        # 5. [SILENT] 带心境
        "[SILENT]\n[mood:懒得理]",
        # 6. 近楼显式 [to:#1] 仍应生效
        "[to:#1] 对对对",
    ]
    planner = CognitivePlanner(cm, _SeqRouter(outputs), reg)

    ctx_adj = ToolContext(
        stream_id="qq:group:1",
        platform="qq",
        chat_type="group",
        sender_uid="1",
        person_id="p1",
        focus_msg_id="ob_b",
        focus_is_adjacent=True,
        msg_index_map={1: "ob_a", 2: "ob_b"},
        person_refs={"张三": "p_z3"},
        injected_memory_ids=["mem_1"],
        injected_memory_index={1: "mem_1"},
    )
    trace_out: list[dict] = []
    d1, raw1 = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj, trace_msgs_out=trace_out)
    assert d1.action == "speak"
    assert d1.speech_plan is not None and d1.speech_plan.bubbles == ["真没事？"]
    assert d1.speech_plan.reply_to_msg_id is None, "紧贴末尾且未显式 [to:#N] 时不应强挂引用框"
    assert trace_out[-1]["content"] == "真没事？", "热会话历史应保留原样纯文本而非 JSON"
    assert json.loads(raw1)["reply"] == ["真没事？"]

    d2, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj)
    assert d2.action == "speak"
    assert d2.speech_plan is not None and d2.speech_plan.meme_only is True
    assert d2.speech_plan.meme_query == "猪头" and d2.speech_plan.bubbles == []

    d3, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj)
    assert d3.action == "speak"
    assert d3.speech_plan is not None
    assert d3.speech_plan.reply_to_msg_id == "ob_a"
    assert d3.speech_plan.mention_person_id == "p_z3"
    assert d3.speech_plan.bubbles == ["哈哈收到了"]
    assert len(d3.extra_plans) == 1
    assert d3.extra_plans[0].reply_to_msg_id == "ob_b"
    assert d3.extra_plans[0].bubbles == ["等会看"]
    assert d3.extra_plans[0].meme_id == "m_abc123"
    assert d3.mood_delta is not None and d3.mood_delta.label == "有点乐"
    assert d3.used_memory_ids == ["mem_1"]

    d4, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj)
    assert d4.action == "speak"
    assert d4.speech_plan is not None and '{"x":1}' in d4.speech_plan.bubbles[0]

    d5, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj)
    assert d5.action == "silent"
    assert d5.mood_delta is not None and d5.mood_delta.label == "懒得理"

    d6, _ = await planner.decide([{"role": "user", "content": "hi"}], ctx_adj)
    assert d6.action == "speak"
    assert d6.speech_plan is not None and d6.speech_plan.reply_to_msg_id == "ob_a"

    # style_guide 不再把中文空格强改成逗号，也不误吞数字开头正文
    assert sanitize_bubbles(["在呢 啥事"]) == ["在呢 啥事"]
    assert sanitize_bubbles(["3 分钟就来"]) == ["3 分钟就来"]
    assert sanitize_bubbles(["1. 第一条"]) == ["第一条"]


def test_qq_group_filters_autonomy_self_notes(tmp_path):
    cm = ConfigManager(tmp_path)
    pb = PromptBuilder(cm)
    notes = [
        {"note_id": "sn_auto", "narrative": "刷到科普论文长反思", "source_stream": "autonomy:self"},
        {"note_id": "sn_chat", "narrative": "群里大家都爱玩抽猪", "source_stream": "qq:group:1"},
    ]
    g_out = pb.build_planner_messages(
        self_state=SelfState(),
        stream=ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="群"),
        recall=RecallBundle(self_notes=notes),
        recent_messages=[],
        trigger_type="at_mention",
    )
    w_out = pb.build_planner_messages(
        self_state=SelfState(),
        stream=ChatStreamState(stream_id="web:main", platform="web", chat_type="web", chat_name="网页"),
        recall=RecallBundle(self_notes=notes),
        recent_messages=[],
        trigger_type="web_chat",
    )
    assert "刷到科普论文长反思" in str(g_out[1]["content"])
    assert "群里大家都爱玩抽猪" in str(g_out[1]["content"])
    assert "刷到科普论文长反思" in str(w_out[1]["content"])
    cm.app.memory.strict_group_privacy = True
    g_strict = pb.build_planner_messages(
        self_state=SelfState(),
        stream=ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="群"),
        recall=RecallBundle(self_notes=notes),
        recent_messages=[],
        trigger_type="at_mention",
    )
    assert "刷到科普论文长反思" not in str(g_strict[1]["content"])
    assert "群里大家都爱玩抽猪" in str(g_strict[1]["content"])


async def test_closed_loop_autonomy_flat_json_curiosity_and_self_metabolism(tmp_path):
    """闭环重整：autonomy 扁平 to_stream、群聊余波好奇心桥接、SELF.md 精简代谢与史官提纯。"""
    from app.brain.prompt_overrides import DEFAULT_AUTONOMY_SYSTEM, DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS
    from app.brain.self_model import DEFAULT_CHAR_BUDGET, MAX_BELIEFS, SelfModelStore
    from app.memory.vault import MemoryVault

    assert DEFAULT_CHAR_BUDGET == 400 and MAX_BELIEFS == 8
    assert "优先看真正长见识" not in DEFAULT_AUTONOMY_SYSTEM
    assert "to_stream" in DEFAULT_AUTONOMY_SYSTEM
    assert "style_pairs" not in DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS
    assert "feedback_lesson" not in DEFAULT_CONSOLIDATOR_SIDE_PRODUCTS

    cm = ConfigManager(tmp_path)
    reg = ToolRegistry()
    planner = CognitivePlanner(
        cm,
        _SeqRouter([json.dumps({"to_stream": "web:main", "reply": ["刚刷到个笑死人的视频"], "thought": "摸鱼逛B站"}, ensure_ascii=False)]),
        reg,
    )
    auto_ctx = ToolContext(stream_id="autonomy:self", platform="web", chat_type="web", sender_uid="SELF", person_id="SELF")
    dec, _ = await planner.decide([{"role": "user", "content": "hi"}], auto_ctx)
    assert dec.action == "speak"
    assert dec.speech_plan is not None
    assert dec.speech_plan.target_stream_id == "web:main"
    assert dec.speech_plan.bubbles == ["刚刷到个笑死人的视频"]

    pb = PromptBuilder(cm)
    auto_msgs = pb.build_autonomy_messages(
        self_state=SelfState(),
        recall=RecallBundle(),
        intentions_snapshot="（暂无未完成念头）",
        candidate_streams=[{"stream_id": "web:main", "chat_name": "网页", "chat_type": "web"}],
        recent_traces=[],
        recent_chat_topics=["小博he: 边狱公司猜人格太上头了"],
    )
    auto_u = str(auto_msgs[1]["content"])
    assert "【近期群聊余波" in auto_u and "边狱公司猜人格" in auto_u
    assert "【今天记得】" not in auto_u

    # SelfModelStore 退任信念时同步清掉 sections 中残留正文，不留幽灵重复句
    sm = SelfModelStore(MemoryVault(tmp_path / "vault"))
    r_add = sm.apply_deltas(
        [{"op": "add", "section": "interests_and_life", "statement": "最近在追以撒实况"}],
        synthesis_sections={"interests_and_life": "最近在追以撒实况"},
    )
    bid = r_add["applied"][0].split(":", 1)[1]
    assert "最近在追以撒实况" in sm.render_markdown()
    sm.apply_deltas([{"op": "retire", "belief_id": bid, "section": "interests_and_life"}])
    assert "最近在追以撒实况" not in sm.render_markdown()
