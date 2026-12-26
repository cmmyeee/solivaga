"""Golden snapshots for the Phase 4 prompt-builder split (captured before the move)."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager, ProviderConfig, RolesConfig
from app.memory.recall import RecallBundle
from app.schemas import ChatStreamState, SelfState

GOLDEN_PATH = Path(__file__).with_name("prompt_refactor_golden.json")


def _ts(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi).timestamp() * 1000)


BASE = _ts(2026, 12, 20, 14, 38)


def _cm(base: Path, name: str, *, engine: str = "v2") -> ConfigManager:
    root = base / name
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "persona.md").write_text("你是 SoulBot，一个简洁的测试人格。", encoding="utf-8")
    cm = ConfigManager(root)
    cm.app.persona.born_date = "2026-01-01"
    cm.app.memory.engine = engine
    cm.models.providers = [
        ProviderConfig(id="mock-main", name="测试主脑", base_url="http://mock.invalid/v1", api_key="", model="mock-model")
    ]
    cm.models.roles = RolesConfig(planner="mock-main", sensor="mock-main", consolidator="mock-main")
    return cm


def _stream(**kw):
    return ChatStreamState(
        stream_id="qq:group:10001",
        platform="qq",
        chat_type="group",
        chat_name="测试群",
        last_spoke_at=BASE - 60_000,
        **kw,
    )


def _messages():
    specs = [
        ("m1", "p_alan", "阿岚", "今天降温了，咖啡也凉得快", False, False),
        ("m2", "p_bei", "小北", "哈哈，摄影群也没人出门", False, False),
        ("m3", "p_alan", "阿岚", "[@我] 你看这个：咖啡器材怎么选", False, True),
        ("m4", "SELF", "SoulBot", "我看看，我比较喜欢轻一点的器材", True, False),
        ("m5", "p_ye", "叶叶", "摄影和咖啡都聊上了，哈", False, False),
        ("m6", "p_bei", "小北", "[@我] 真有意思", False, True),
    ]
    out = []
    for i, (mid, pid, name, text, is_self, at_bot) in enumerate(specs):
        out.append({
            "msg_id": mid, "person_id": pid, "sender_name": name, "is_self": is_self,
            "is_at_bot": at_bot, "content_text": text, "created_at": BASE + i * 3_000,
        })
    return out


def _recall(*, v1: bool = False):
    persons = [
        SimpleNamespace(person_id="p_alan", display_name="阿岚", relationship="close_friend",
                        platform_uid="u_alan", aliases=["岚岚", "摄影佬"], short_gist="群里的老朋友，喜欢摄影"),
        SimpleNamespace(person_id="p_bei", display_name="小北", relationship="stranger",
                        platform_uid="u_bei", aliases=[], short_gist="", canonical_name=""),
    ]
    facts = {
        "p_alan": ["[性格] 说话直接", "喜欢拍夜景", "[临时] 刚下班"],
        "p_bei": ["口头禅：真的假的"],
    }
    memories = [
        SimpleNamespace(memory_id="mem_1", summary="阿岚在测试群里聊了咖啡器材，喜欢轻便的摄影设备。",
                        event_ts=BASE - 3_600_000, visibility="stream:qq:group:10001", source_scope="chat",
                        source_msg_ids=["m0"]),
        SimpleNamespace(memory_id="mem_2", summary="阿岚私下说想买一台相机。",
                        event_ts=BASE - 7_200_000, visibility="private:p_alan", source_scope="chat",
                        source_msg_ids=["m_old"]),
        SimpleNamespace(memory_id="mem_3", summary="自己独处时查到摄影包选购清单。",
                        event_ts=BASE - 10_800_000, visibility="global", source_scope="autonomy",
                        source_msg_ids=["m_auto"]),
        SimpleNamespace(memory_id="mem_4", summary="这是一条原话已经在窗口里的记忆，不应再次出现。",
                        event_ts=BASE - 20_000, visibility="stream:qq:group:10001", source_scope="chat",
                        source_msg_ids=["m1"]),
        SimpleNamespace(memory_id="mem_5", summary="私下嘱咐过的一件小事。",
                        event_ts=BASE - 12_000_000, visibility="owner_only", source_scope="chat",
                        source_msg_ids=["m_owner"]),
    ]
    evidence = {
        "mem_1": [{"who": "阿岚", "text": "我最近想换轻一点的咖啡器材"}, {"who": "阿岚", "text": "摄影包也一并换了"}],
        "mem_2": [{"who": "阿岚", "text": "别在群里说我想买相机"}],
    }
    core = []
    fuzzy = []
    hot = []
    if v1:
        core = [
            SimpleNamespace(fuzzy_label="摄影构图笔记", keywords="摄影 咖啡", file_ref="memories/photo.md",
                            event_date="2026-12-18", visibility_scope="public_shared", pointer_id="pt1"),
        ]
        fuzzy = [
            SimpleNamespace(fuzzy_label="咖啡器材备忘", keywords="咖啡 器材", file_ref="memories/coffee.md",
                            event_date="2026-12-19", visibility_scope="public_shared", pointer_id="pt2"),
            SimpleNamespace(fuzzy_label="没有命中话题的另一条", keywords="天气 降温", file_ref="memories/weather.md",
                            event_date="2026-12-17", visibility_scope="public_shared", pointer_id="pt3"),
        ]
        hot = [
            SimpleNamespace(created_at=_ts(2026, 12, 20, 15, 0), summary="昨天群里聊过摄影构图",
                            source_stream="qq:group:10002", visibility_scope="public_shared",
                            participants=["p_alan"], episode_id="h1"),
            SimpleNamespace(created_at=_ts(2026, 12, 20, 15, 1), summary="私密禁群内提：阿岚的秘密",
                            source_stream="qq:private:1", visibility_scope="private_confidential",
                            participants=["p_alan"], episode_id="h2"),
            SimpleNamespace(created_at=BASE + 1_000, summary="同窗口已呈现过的热记忆",
                            source_stream="qq:group:10001", visibility_scope="public_shared",
                            participants=["p_alan"], episode_id="h3"),
        ]
    return RecallBundle(
        persons=persons,
        hot_episodes=hot,
        core_highlights=core,
        fuzzy_pointers=fuzzy,
        self_notes=[
            {"note_id": "sn1", "narrative": "最近在学做手冲咖啡。", "trigger_text": "聊起咖啡",
             "source_stream": "qq:group:10001", "origin_scope": "group:qq:group:10001"},
            {"note_id": "sn2", "narrative": "深夜独处时的一篇长反思不灌群。", "trigger_text": "独处",
             "source_stream": "autonomy:self", "origin_scope": "autonomy:self"},
        ],
        recalled_refs=["mem_1", "mem_2", "mem_3"],
        person_facts=facts,
        memories=memories,
        memory_evidence=evidence,
        person_bot_rules={"p_alan": ["别叫他大佬"]},
    )


class _Rec:
    stream_id = "qq:group:10001"
    media_kind = "image"
    n_frames = 1
    duration_sec = 0.0

    def visible_in_stream(self, stream_id: str) -> bool:
        return stream_id == "qq:group:10001"


class _Cache:
    def __init__(self, iid: str, raw: bytes):
        self.iid = iid
        self.raw = raw
        self.rec = _Rec()

    def get(self, iid: str):
        if iid != self.iid:
            return None
        return self.rec, self.raw


class _Visual:
    def lookup_by_hash(self, raw: bytes):
        return {"name": "示例角色"}

    def render_cheatsheet(self, limit: int = 16):
        return "- 示例角色：测试用视觉图鉴"


def _tiny_image() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 80, 160)).save(buf, format="PNG")
    return buf.getvalue()


def _focus_case():
    raw = _tiny_image()
    iid = "img_deadbeef12345678"
    cache = _Cache(iid, raw)
    msgs = [
        {"msg_id": "fm1", "person_id": "p_alan", "sender_name": "阿岚", "is_self": False,
         "is_at_bot": True, "content_text": f"[图片#{iid}] 这张图里是什么？", "created_at": BASE},
    ]
    return cache, iid, msgs


def _self_model():
    return SimpleNamespace(render_prompt_block=lambda: "【活体自我模型】\n- 我更喜欢把话说短。\n- 我最近在观察咖啡和摄影。")


def _timeline():
    return SimpleNamespace(born_date="2026-01-01", render_prompt_lines=lambda limit=4: "- 2026-01-01 醒来，开始记东西。")


def _day_stream():
    return SimpleNamespace(render_prompt_block=lambda: "【今天挂在心上的事】\n- [12-20 15:02 · 随想] 今天风很大，适合在家看片。")


def _other_streams():
    return [
        SimpleNamespace(stream_id="qq:group:10002", chat_name="摸鱼群", chat_type="group",
                        last_msg_at=BASE - 120_000, unread_count=2),
        SimpleNamespace(stream_id="web:main", chat_name="网页主窗口", chat_type="web", last_msg_at=0, unread_count=0),
    ]


def _planner_kwargs(msgs=None):
    return dict(
        self_state=SelfState(mood_label="平静"),
        stream=_stream(),
        recall=_recall(),
        recent_messages=msgs if msgs is not None else _messages(),
        trigger_type="at_mention",
        sensor_summary="阿岚在问咖啡器材。",
        sensor_hint="对方在群里 @ 了你。",
        compacted_diaries=[{"diary_id": "d1", "time_range_label": "12-19", "source_count": 5,
                             "diary_text": "昨天他们聊了咖啡和摄影。", "start_ts": BASE - 90_000_000, "end_ts": BASE - 80_000_000}],
        memewiki_hint="【梗百科】冷=降温。",
        sticker_hint="可用: 猫猫头",
        intentions_snapshot="想把摄影画册看完",
        quote_map={},
        bot_person_ids={"p_bot"},
        image_cache=None,
        focus_person_id="p_bei",
        focus_msg_id="m6",
        mem_index_out={},
        focus_msg_ids=["m3", "m6"],
        focus_addressee="",
        other_streams=_other_streams(),
        global_recent_notes=["群里在聊摄影。", "朋友分享了咖啡店。"],
        local_prefetch_note="预解析：晴天，适合出门拍照。",
        focus_out={},
        skip_memory_ids=set(),
        mem_index_start=3,
        hot_since_msg_id="",
        skip_delta_msg_ids=None,
        hot_handover_note="",
        hot_meta_out={},
        hot_visual_cheatsheet_sent=False,
        hot_seen_image_ids=None,
        hot_last_global_notes_sig="",
        hot_last_mood_sig="",
        focus_is_bot=False,
        bot_exchange_turns=0,
        hot_msg_index_map=None,
        channel_style_hint="群聊，短句，不刷屏。",
        thread_context={"title": "只在 public_thread 使用的现场说明"},
        skill_index="【软技能】摄影比价三步法。",
    )


def _normalize(text: str) -> str:
    text = re.sub(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]+", "data:image/<mime>;base64,<B64>", text)
    text = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} \([^)]+\)", "<NOW>", text)
    text = re.sub(r"已在线生活第 \d+ 天", "已在线生活第 <DAY> 天", text)
    text = re.sub(r"\d{2}-\d{2} \d{2}:\d{2}", "<SHORT_DT>", text)
    text = re.sub(r"\d{4}-\d{2}-\d{2}", "<DATE>", text)
    text = re.sub(r"(?<!\d)\d{2}:\d{2}(?!\d)", "<TIME>", text)
    return text


def _norm_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _normalize(obj)
    if isinstance(obj, list):
        return [_norm_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _norm_obj(v) for k, v in obj.items()}
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return _normalize(str(obj))


def _snap(out, *, mem_index_out=None, focus_out=None, hot_meta_out=None):
    snap = {"messages": _norm_obj(out)}
    if mem_index_out is not None:
        snap["mem_index_out"] = _norm_obj(mem_index_out)
    if focus_out is not None:
        snap["focus_out"] = _norm_obj(focus_out)
    if hot_meta_out is not None:
        snap["hot_meta_out"] = _norm_obj(hot_meta_out)
    return snap


def collect_snapshots(tmp_path: Path) -> dict[str, Any]:
    cases: dict[str, Any] = {}

    # 1) cold plain: all common context blocks, memory map, focus output, hot metadata
    cm = _cm(tmp_path, "cold")
    pb = PromptBuilder(cm)
    kw = _planner_kwargs()
    out = pb.build_planner_messages(**kw)
    cases["cold_plain"] = _snap(out, mem_index_out=kw["mem_index_out"], focus_out=kw["focus_out"], hot_meta_out=kw["hot_meta_out"])
    cases["cold_plain"]["_state"] = _norm_obj(kw["hot_meta_out"])

    # 2) hot delta cursor + continuation index map + suppression
    cm = _cm(tmp_path, "hot")
    pb = PromptBuilder(cm)
    kw = _planner_kwargs()
    kw["recent_messages"] = _messages()
    kw["hot_since_msg_id"] = "m2"
    kw["hot_msg_index_map"] = {1: "m1", 2: "m2"}
    kw["skip_delta_msg_ids"] = {"m4"}
    kw["hot_handover_note"] = "旧热窗交接说明"
    kw["hot_last_mood_sig"] = "开心"
    kw["hot_last_global_notes_sig"] = "never-match"
    kw["hot_visual_cheatsheet_sent"] = True
    kw["hot_seen_image_ids"] = {"img_deadbeef12345678"}
    kw["mem_index_out"] = {}
    kw["focus_out"] = {}
    kw["hot_meta_out"] = {}
    out = pb.build_planner_messages(**kw)
    cases["hot_delta"] = _snap(out, mem_index_out=kw["mem_index_out"], focus_out=kw["focus_out"], hot_meta_out=kw["hot_meta_out"])

    # 3) self_model + timeline + day_stream + V1 recall/person/hot pointers
    cm = _cm(tmp_path, "self_model", engine="v1")
    pb = PromptBuilder(cm, self_model=_self_model(), self_timeline=_timeline(), day_stream=_day_stream())
    kw = _planner_kwargs()
    kw["recall"] = _recall(v1=True)
    out = pb.build_planner_messages(**kw)
    cases["self_model_day_stream_recall"] = _snap(out, mem_index_out=kw["mem_index_out"], focus_out=kw["focus_out"], hot_meta_out=kw["hot_meta_out"])

    # 4) focus images with multimodal content
    cm = _cm(tmp_path, "focus")
    cache, _iid, focus_msgs = _focus_case()
    pb = PromptBuilder(cm, image_cache=cache, visual_entities=_Visual())
    kw = _planner_kwargs(focus_msgs)
    kw["focus_person_id"] = "p_alan"
    kw["focus_msg_id"] = "fm1"
    kw["focus_msg_ids"] = ["fm1"]
    out = pb.build_planner_messages(**kw)
    cases["focus_images"] = _snap(out, mem_index_out=kw["mem_index_out"], focus_out=kw["focus_out"], hot_meta_out=kw["hot_meta_out"])

    # 5) autonomy messages (day_stream block supplied through builder, V2 memory fallback)
    cm = _cm(tmp_path, "autonomy")
    pb = PromptBuilder(cm, day_stream=_day_stream())
    now_ms = int(time.time() * 1000)
    recall = RecallBundle(
        self_notes=[{"narrative": "最近在学做手冲咖啡。", "source_stream": "qq:group:10001"},
                    {"narrative": "私聊里的一句话不该灌进群。", "source_stream": "qq:private:1", "origin_scope": "private:p"}],
        memories=[SimpleNamespace(memory_id="auto_mem_1", summary="今天看到了关于咖啡萃取的新方法。",
                                  event_ts=now_ms - 3_600_000, status="active", created_at=now_ms - 3_600_000)],
    )
    auto = pb.build_autonomy_messages(
        self_state=SelfState(mood_label="安静"),
        recall=recall,
        intentions_snapshot="想把摄影包整理一遍",
        candidate_streams=[
            {"stream_id": "qq:group:10001", "chat_name": "测试群", "chat_type": "group", "last_spoke_rel": "3分钟前"},
            {"stream_id": "web:main", "chat_name": "网页主窗口", "chat_type": "web", "last_spoke_rel": "无"},
        ],
        recent_traces=[
            {"decision": "speak", "stream_id": "qq:group:10001", "expressor_out": "旧字段回退内容", "planner_out": "新字段"},
            {"decision": "silent", "stream_id": "web:main", "planner_out": "只是看了看"},
        ],
        mode_hint="incubate",
        quiet_hours_active=True,
        recent_proactive_lines=["昨天说过咖啡豆的事", "上周发过一张摄影图"],
        day_stream_block="",
        recent_outcomes_block="最近一次主动发言反响不错。",
        incubate_digest="群里在聊摄影和咖啡。",
        recent_chat_topics=["摄影器材", "咖啡豆"],
    )
    cases["autonomy"] = {"messages": _norm_obj(auto)}
    return cases


def test_golden_outputs_match_captured_before_refactor(tmp_path: Path):
    snapshots = collect_snapshots(tmp_path)
    canon = json.dumps(snapshots, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_PROMPT_REFACTOR_GOLDENS") == "1":
        GOLDEN_PATH.write_text(canon, encoding="utf-8")
    expected_raw = GOLDEN_PATH.read_text(encoding="utf-8")
    expected = json.loads(expected_raw)
    got = json.loads(canon)
    assert got == expected


def test_system_hash_stable_for_hot_delta_and_mood_change(tmp_path: Path):
    cm = _cm(tmp_path, "hash")
    pb = PromptBuilder(cm)
    kw1 = _planner_kwargs()
    out1 = pb.build_planner_messages(**kw1)
    hash1 = kw1["hot_meta_out"]["system_hash"]
    assert hash1 and hash1 == str(__import__("hashlib").sha256(str(out1[0]["content"]).encode("utf-8")).hexdigest()[:16])
    kw2 = _planner_kwargs()
    kw2["hot_since_msg_id"] = "m2"
    kw2["hot_msg_index_map"] = {1: "m1", 2: "m2"}
    kw2["self_state"] = SelfState(mood_label="开心")
    kw2["sensor_summary"] = "另一段完全不同的即时摘要"
    out2 = pb.build_planner_messages(**kw2)
    assert out2[0]["content"] == out1[0]["content"]
    assert kw2["hot_meta_out"]["system_hash"] == hash1


def test_turn_prompt_input_matches_kwargs_signature_and_mutations(tmp_path: Path):
    from app.brain.prompt_types import TurnPromptInput
    import inspect

    cm = _cm(tmp_path, "typed")
    pb = PromptBuilder(cm)
    kw1 = _planner_kwargs()
    kw2 = _planner_kwargs()
    out_kw = pb.build_planner_messages(**kw1)
    typed = TurnPromptInput.from_kwargs(**kw2)
    assert typed.outputs.mem_index_out is kw2["mem_index_out"]
    assert typed.outputs.focus_out is kw2["focus_out"]
    assert typed.outputs.hot_meta_out is kw2["hot_meta_out"]
    assert typed.window.recent_messages is kw2["recent_messages"]
    assert typed.window.stream is kw2["stream"]
    assert typed.recall_hints.recall is kw2["recall"]
    out_typed = pb.build_planner_messages_from_input(typed)
    assert out_kw == out_typed
    assert kw1["mem_index_out"] == kw2["mem_index_out"]
    assert kw1["focus_out"] == kw2["focus_out"]
    assert kw1["hot_meta_out"] == kw2["hot_meta_out"]
    sig = inspect.signature(PromptBuilder.build_planner_messages)
    old_params = [p for p in sig.parameters.values() if p.name != "self"]
    new_params = list(inspect.signature(TurnPromptInput.from_kwargs).parameters.values())
    assert old_params == new_params


def test_turn_prompt_input_required_fields_and_unknown_kwargs(tmp_path: Path):
    from app.brain.prompt_types import TurnPromptInput

    kw = _planner_kwargs()
    for missing in ("self_state", "stream", "recall", "recent_messages", "trigger_type"):
        bad = {k: v for k, v in kw.items() if k != missing}
        with pytest.raises(TypeError):
            TurnPromptInput.from_kwargs(**bad)
    with pytest.raises(TypeError):
        TurnPromptInput.from_kwargs(**kw, not_a_real_prompt_kwarg=1)
    # dataclasses require the three top-level contribution groups at construction time
    typed = TurnPromptInput.from_kwargs(**kw)
    with pytest.raises(TypeError):
        TurnPromptInput(self_state=typed.self_state)



def test_system_hash_stable_across_wall_clock_change(tmp_path: Path, monkeypatch):
    from datetime import datetime as real_datetime
    import app.brain.prompt_context as prompt_context
    import app.brain.prompt_static as prompt_static

    cm = _cm(tmp_path, "clock")
    pb = PromptBuilder(cm)
    kw1 = _planner_kwargs()
    out1 = pb.build_planner_messages(**kw1)
    hash1 = kw1["hot_meta_out"]["system_hash"]

    class LaterDatetime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime(2031, 5, 6, 23, 12)

    monkeypatch.setattr(prompt_context, "datetime", LaterDatetime)
    monkeypatch.setattr(prompt_static, "datetime", LaterDatetime)
    kw2 = _planner_kwargs()
    out2 = pb.build_planner_messages(**kw2)
    assert out2[0]["content"] == out1[0]["content"]
    assert kw2["hot_meta_out"]["system_hash"] == hash1
    # The volatile part does move: prove the monkeypatch actually changed the observed clock.
    assert out2[1]["content"] != out1[1]["content"]
