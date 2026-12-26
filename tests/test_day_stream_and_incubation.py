"""P2A：连续内在意识流（day_stream）+ 离线余温反刍（incubate）+ 选择性兴趣共鸣。

七个用例全部用真实临时目录 / 真实 SQLite / 真实对象，不 mock 被测逻辑本身：
1. 落盘、重读、24h TTL、6 条上限、相似文本去重刷新、删除；
2. 硬隐私防火墙（私聊来源 / 非 public_safe / 私聊措辞 / 密钥 / 裸长数字）；
3. day_stream 只进 <context>，<history> 字节完全不变（KV-Cache 铁律）；
4. 群聊旁听的「旁听兴趣度: 高/低」；
5. 静默期 incubate 0-token 跳过且根本不叫 planner；
6. _build_incubate_digest 绝不读私聊/网页；
7. 只读 GET / 可写 DELETE 的 day_stream API（含脱敏）。
"""

from __future__ import annotations

import json
import re
import time

import httpx

from app.brain.day_stream import DayStreamStore, is_public_safe_entry
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager
from app.memory.recall import RecallBundle
from app.runtime import SoulFlowRuntime
from app.schemas import ChatStreamState, PlannerDecision, SelfState
from app.server.api import create_app

BASE_MS = 1764670000000  # 固定时刻：TTL / 去重 / 排序的确定性用例用它
NOW_MS = int(time.time() * 1000)  # 「渲染进提示词」的用例必须落在真实 now 的 24h 内
GROUP = "qq:group:10002"
PRIVATE = "qq:private:10001"


# ---------------------------------------------------------------- 1. 持久化 / TTL / 去重 / 删除


async def test_day_stream_persistence_ttl_and_dedup(tmp_path):
    store = DayStreamStore(tmp_path / "vault")
    assert store.list_active(now_ms=BASE_MS) == []
    assert store.render_prompt_block(now_ms=BASE_MS) == ""

    texts = [
        "刷到AI短剧成本砍九成却九成亏损，挺魔幻的",
        "楼下咖啡店换了新豆子，酸味比上周明显",
        "看别人拆解量化策略，回撤控制得真漂亮",
        "菜市场那条路的梧桐叶落了一地",
        "有人把老式收音机修好了，声音沙沙的",
        "凌晨的雨把窗台淋湿了一片",
        "地铁上听到两个学生在争论显卡性价比",
    ]
    ids: list[str] = []
    for i, t in enumerate(texts):
        entry = store.append(kind="explore", text=t, now_ms=BASE_MS + i * 1000)
        assert entry is not None
        ids.append(entry["id"])

    # 6 条上限：写 7 条后只留最新的 6 条，且最老那条被挤出去
    active = store.list_active(now_ms=BASE_MS + 7000)
    assert len(active) == 6
    assert ids[0] not in {e["id"] for e in active}
    assert active[0]["text"] == texts[-1], "list_active 必须按 ts 降序"

    # 重读：新实例从同一个文件里恢复
    again = DayStreamStore(tmp_path / "vault")
    assert [e["id"] for e in again.list_active(now_ms=BASE_MS + 7000)] == [e["id"] for e in active]
    payload = json.loads((tmp_path / "vault" / "self" / "day_stream.json").read_text(encoding="utf-8"))
    assert payload["version"] == 1 and len(payload["entries"]) == 6

    # 24h TTL：同一批条目在 25 小时后全部失效
    assert again.list_active(now_ms=BASE_MS + 25 * 3_600_000) == []
    assert again.render_prompt_block(now_ms=BASE_MS + 25 * 3_600_000) == ""

    # 相似文本去重：Jaccard >= 0.55 就原地刷新 ts/text，不新增一条
    before = again.list_active(now_ms=BASE_MS + 7000)
    target = before[-1]  # 留下来最老的那条
    near = target["text"].replace("，", " ").replace("的", "")
    same = again.append(kind="explore", text=near, tags=["显卡"], now_ms=BASE_MS + 8_000)
    assert same is not None and same["id"] == target["id"], "相似文本必须刷新原条目而不是新增"
    assert len(again.list_active(now_ms=BASE_MS + 8000)) == len(before)
    refreshed = next(e for e in again.list_active(now_ms=BASE_MS + 8000) if e["id"] == target["id"])
    assert refreshed["ts"] == BASE_MS + 8_000 and refreshed["tags"] == ["显卡"]

    # 删除
    assert again.delete(target["id"]) is True
    assert all(e["id"] != target["id"] for e in again.list_active(now_ms=BASE_MS + 8000))
    assert again.delete(target["id"]) is False
    reloaded = DayStreamStore(tmp_path / "vault")
    assert all(e["id"] != target["id"] for e in reloaded.list_active(now_ms=BASE_MS + 8000))


# ---------------------------------------------------------------- 2. 隐私防火墙


async def test_day_stream_privacy_firewall(tmp_path):
    store = DayStreamStore(tmp_path / "vault")

    # 来源是私聊：绝不进
    assert store.append(kind="social", text="刚才聊得挺投机", source_stream=PRIVATE, now_ms=BASE_MS) is None
    # visibility 不是 public_safe：绝不进
    assert (
        store.append(
            kind="social", text="刚才聊得挺投机", source_stream=GROUP,
            visibility="private_confidential", now_ms=BASE_MS,
        )
        is None
    )
    # 网页主窗口的私下对话：只有独处探索（explore）才允许
    assert store.append(kind="social", text="在网页里聊了很久", source_stream="web:main", now_ms=BASE_MS) is None
    # 私聊措辞
    for bad in ("这事我私聊跟你说", "悄悄告诉你的别外传", "主人私下交代过的事", "保密啊兄弟"):
        assert store.append(kind="thought", text=bad, now_ms=BASE_MS) is None, bad
    # 疑似密钥/令牌
    assert store.append(kind="explore", text="key 是 sk-abcdefghijklmnop", now_ms=BASE_MS) is None
    assert store.append(kind="explore", text="Authorization: Bearer abcdefghijklmnop", now_ms=BASE_MS) is None
    # 裸 8 位以上纯数字（QQ 号 / 手机号）
    assert store.append(kind="explore", text="这人的号是 13800138000", now_ms=BASE_MS) is None
    assert store.append(kind="explore", text="群号 10002 也行", now_ms=BASE_MS) is not None, "5 位短数字不该被误杀"

    kept = store.list_active(now_ms=BASE_MS, limit=50)
    assert len(kept) == 1 and "群号 10002" in kept[0]["text"], "除了白名单那条，被拦截的条目一条都不许落库"

    # 纯函数口径
    assert is_public_safe_entry("刷到AI短剧挺魔幻", source_stream=GROUP) is True
    assert is_public_safe_entry("刷到AI短剧", source_stream=PRIVATE) is False
    assert is_public_safe_entry("赚了86亿，只花了54秒，2026年5块钱") is True, "正常短数字必须放行"
    assert is_public_safe_entry("", source_stream=GROUP) is False
    assert is_public_safe_entry("刷到AI短剧", source_stream="web:main", kind="explore") is True
    assert is_public_safe_entry("刷到AI短剧", source_stream="web:main", kind="social") is False


# ---------------------------------------------------------------- 3. 只进 <context>


def _planner_user_text(
    pb: PromptBuilder,
    *,
    trigger: str = "at_mention",
    text: str = "在吗",
    chat_type: str = "group",
) -> str:
    sid = "web:main" if chat_type == "web" else (PRIVATE if chat_type == "private" else GROUP)
    plat = "web" if chat_type == "web" else "qq"
    msgs = pb.build_planner_messages(
        self_state=SelfState(),
        stream=ChatStreamState(stream_id=sid, platform=plat, chat_type=chat_type, chat_name="测试窗"),
        recall=RecallBundle(),
        recent_messages=[
            {
                "msg_id": "m1",
                "person_id": "p1",
                "sender_name": "群友A",
                "content_text": text,
                "is_self": False,
                "created_at": 1,
            }
        ],
        trigger_type=trigger,
    )
    return str(msgs[1]["content"])


def _section(user_text: str, tag: str) -> str:
    m = re.search("<" + tag + ">(.*?)</" + tag + ">", user_text, re.S)
    return m.group(0) if m else ""


def test_prompt_builder_injects_day_stream_in_context_not_history(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)

    store = DayStreamStore(tmp_path / "vault")
    marker = "刷到AI短剧成本砍九成却九成亏损"
    assert store.append(kind="explore", text=marker, tags=["AI短剧"], now_ms=NOW_MS) is not None

    with_ds = _planner_user_text(PromptBuilder(cm, day_stream=store), chat_type="web", trigger="web_chat")
    without_ds = _planner_user_text(PromptBuilder(cm), chat_type="web", trigger="web_chat")

    assert _section(with_ds, "history") and _section(without_ds, "history")
    assert _section(with_ds, "history") == _section(without_ds, "history"), "<history> 必须一个字节都不变"
    assert marker not in _section(with_ds, "history"), "意识流绝不许进 <history>"
    assert marker in _section(with_ds, "context"), "网页/私聊意识流要落在 <context>"
    assert marker not in _section(without_ds, "context")
    # QQ 群聊不灌入独处科普播报流，避免把群聊拉偏成早报腔
    group_with_ds = _planner_user_text(PromptBuilder(cm, day_stream=store), chat_type="group")
    assert marker not in _section(group_with_ds, "context"), "QQ 群聊不应默认灌入独处科普 day_stream"
    # <context> 是唯一被改动的段落：结构完整、其余段落顺序不变
    ctx_with = _section(with_ds, "context")
    ctx_without = _section(without_ds, "context")
    assert ctx_with.startswith("<context>") and ctx_with.endswith("</context>")
    assert ctx_without != ctx_with
    blk = store.render_prompt_block()
    assert blk and blk in ctx_with
    assert ctx_with.replace("\n\n" + blk, "", 1) == ctx_without


def test_prompt_builder_day_stream_block_shape(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    store = DayStreamStore(tmp_path / "vault")
    store.append(kind="incubate", text="刚才那话题其实还能再聊两句", now_ms=NOW_MS)
    pb = PromptBuilder(cm, day_stream=store)
    block = store.render_prompt_block(now_ms=None)
    assert block.startswith("【今天挂在心上的事")
    assert "静心想到" in block
    # 自主提示词也要能看到它
    auto = pb.build_autonomy_messages(
        self_state=SelfState(),
        recall=RecallBundle(),
        intentions_snapshot="（暂无未完成念头）",
        candidate_streams=[],
        recent_traces=[],
    )
    assert "【今天挂在心上的事" in str(auto[1]["content"])


# ---------------------------------------------------------------- 4. 选择性无聊 / 兴趣共鸣


def test_selective_boredom_guesser_removed(tmp_path):
    """认知瘦身：兴趣度子串匹配器整段删除；旁听只客观注明触发标签。"""
    import app.brain.prompt_builder as pbmod

    assert not hasattr(pbmod, "score_interest_resonance")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "persona.md").write_text("你是SoulBot。", encoding="utf-8")
    cm = ConfigManager(tmp_path)
    store = DayStreamStore(tmp_path / "vault")
    store.append(
        kind="explore",
        text="刷到AI短剧成本砍九成却九成亏损",
        tags=["AI短剧", "万播收益"],
        now_ms=NOW_MS,
    )
    pb = PromptBuilder(cm, day_stream=store)
    hot = _planner_user_text(pb, trigger="heartflow_tick", text="这波AI短剧是不是全靠投流砸出来的")
    assert "旁听兴趣度" not in hot
    assert "触发:旁听巡检(无人点名你)" in hot
    plain = _planner_user_text(PromptBuilder(cm), trigger="heartflow_tick", text="这波AI短剧是不是全靠投流砸出来的")
    assert "旁听兴趣度" not in plain


# ---------------------------------------------------------------- 5. 静默期 0-token 跳过


async def _runtime(tmp_path) -> SoulFlowRuntime:
    rt = SoulFlowRuntime(tmp_path)
    await rt.start()
    return rt


async def test_incubate_zero_token_skip_when_quiet(tmp_path, monkeypatch):
    rt = await _runtime(tmp_path)
    try:
        rt.config.app.guard.quiet_hours_enabled = False  # 别让「现在几点」决定测试结果
        calls = {"n": 0}

        async def _should_not_run(*a, **kw):
            calls["n"] += 1
            return (PlannerDecision(action="silent", reason="静一静"), "{}")

        monkeypatch.setattr(rt.planner, "decide", _should_not_run)

        res = await rt.heartflow.run_autonomy_tick_once(mode="incubate")
        assert res["decision"] == "skipped"
        assert res["reason"] == "nothing_to_incubate"
        assert res.get("zero_token") is True
        assert res["mode"] == "incubate"
        assert calls["n"] == 0, "没有可反刍的公开对话时，incubate 绝不能叫 planner"
    finally:
        await rt.stop()


async def test_incubate_positive_path_writes_day_stream(tmp_path, monkeypatch):
    """有公开群余温时 incubate 会真的走一轮，并把那句体会沉淀成一条 day_stream。"""
    rt = await _runtime(tmp_path)
    try:
        rt.config.app.guard.quiet_hours_enabled = False
        now = int(time.time() * 1000)
        inside = now - 30 * 60_000
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("tr_inc", GROUP, "at_mention", "spoke", json.dumps(["那我觉得还行吧"], ensure_ascii=False), inside),
        )
        await rt.db.execute(
            "INSERT INTO turn_outcomes (trace_id, stream_id, target_person_id, trigger_type, outcome_score, "
            "outcome_label, signals_json, followup_count, evaluated_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tr_inc", GROUP, "p_g", "at_mention", -0.7, "friction", '["ai_pushback"]', 1, inside, inside),
        )
        seen: dict[str, str] = {}

        async def _decide(msgs, ctx, *, force_must_reply=False):
            seen["prompt"] = str(msgs[1]["content"])
            return (
                PlannerDecision(
                    action="silent",
                    thought="刚才群里那句「那我觉得还行吧」其实没接住，下次顺着对方的话聊更自然",
                ),
                "{}",
            )

        monkeypatch.setattr(rt.planner, "decide", _decide)
        res = await rt.heartflow.run_autonomy_tick_once(mode="incubate")

        assert "【刚散场的公开对话余温" in seen["prompt"], "incubate 必须带上刚散场的公开对话素材"
        assert "【近24小时社交体感反馈】" in seen["prompt"]
        assert res["decision"] == "silent"
        kinds = [e["kind"] for e in rt.day_stream.list_active()]
        assert kinds == ["incubate"], kinds
        assert "没接住" in rt.day_stream.list_active()[0]["text"]
    finally:
        await rt.stop()


# ---------------------------------------------------------------- 6. 只读公开群


async def test_incubate_digest_excludes_private_streams(tmp_path):
    rt = await _runtime(tmp_path)
    try:
        now = int(time.time() * 1000)
        inside = now - 30 * 60_000  # 落在 15 分钟 ~ 6 小时窗口里

        await rt.db.execute(
            "INSERT INTO chat_streams (stream_id, platform, chat_type, chat_name) VALUES (?,?,?,?)",
            (GROUP, "qq", "group", "公开群"),
        )
        # 私聊里的一次高误差回合 + 私聊原话
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("tr_priv", PRIVATE, "private_dm", "spoke", json.dumps(["这事我只跟你说"], ensure_ascii=False), inside),
        )
        await rt.db.execute(
            "INSERT INTO turn_outcomes (trace_id, stream_id, target_person_id, trigger_type, outcome_score, "
            "outcome_label, signals_json, followup_count, evaluated_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tr_priv", PRIVATE, "p_p", "private_dm", -0.9, "friction", '["ai_pushback"]', 1, inside, inside),
        )
        await rt.db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("m_priv", PRIVATE, "p_p", "甲", "私聊里的秘密原话", inside),
        )
        # 公开群里的一次高误差回合 + 群原话
        await rt.db.execute(
            "INSERT INTO thought_traces (trace_id, stream_id, trigger_type, decision, expressor_out, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("tr_grp", GROUP, "at_mention", "spoke", json.dumps(["群里的这句接偏了"], ensure_ascii=False), inside),
        )
        await rt.db.execute(
            "INSERT INTO turn_outcomes (trace_id, stream_id, target_person_id, trigger_type, outcome_score, "
            "outcome_label, signals_json, followup_count, evaluated_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("tr_grp", GROUP, "p_g", "at_mention", -0.8, "friction", '["correction"]', 2, inside, inside),
        )
        await rt.db.execute(
            "INSERT INTO raw_messages (msg_id, stream_id, person_id, sender_name, content_text, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("m_grp", GROUP, "p_g", "乙", "群里聊到显卡价格", inside),
        )

        digest, stat_line = await rt.heartflow._build_incubate_digest(now)
        assert digest, "公开群有高误差回合时，反刍素材不该是空的"
        assert "群里的这句接偏了" in digest
        assert "私聊里的秘密原话" not in digest
        assert "这事我只跟你说" not in digest
        assert "qq:private:" not in digest
        assert "私聊" not in digest, "私聊/网页内容一个字都不能进反刍素材"
        # 近 24h 统计只数公开群：私聊那条不许被算进平均分
        assert stat_line and "friction 1" in stat_line, stat_line
        assert "平均 -0.80" in stat_line, stat_line
    finally:
        await rt.stop()


# ---------------------------------------------------------------- 7. API


async def test_day_stream_api_endpoints(tmp_path):
    rt = await _runtime(tmp_path)
    try:
        assert rt.day_stream.append(
            kind="social",
            text="刚才群里聊得挺投机（+0.70），气氛不错",
            source_stream=GROUP,
        ) is not None
        entry_id = rt.day_stream.list_active()[0]["id"]

        app = create_app(rt)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:9300",
            headers={"X-SF-Token": app.state.console_token},
        ) as client:
            got = await client.get("/api/brain/day_stream")
            assert got.status_code == 200
            payload = got.json()
            assert payload["count"] == 1
            item = payload["entries"][0]
            assert item["kind"] == "social" and "投机" in item["text"]
            assert item["source_stream"] == "qq:group:***", "群号必须脱敏"
            assert "【今天挂在心上的事" in payload["preview"]
            assert "10002" not in payload["preview"]

            bad = await client.delete("/api/brain/day_stream/ds_不存在")
            assert bad.status_code == 200 and bad.json()["ok"] is False

            gone = await client.delete("/api/brain/day_stream/" + entry_id)
            assert gone.status_code == 200 and gone.json()["ok"] is True
            assert gone.json()["id"] == entry_id

            after = await client.get("/api/brain/day_stream")
            assert after.json()["count"] == 0
            assert rt.day_stream.list_active() == [], "删除必须真正落盘"
    finally:
        await rt.stop()
