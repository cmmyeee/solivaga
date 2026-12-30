from __future__ import annotations

import base64
import io
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from app.brain.planner_tools import resolve_tool_schemas
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager, ProviderConfig
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.recall import MemoryRecall, rewrite_cross_thread_query
from app.memory.vault import MemoryVault
from app.plugins.registry import ToolContext, ToolRegistry
from app.plugins.surf_tools import register_surf_tools
from app.plugins.vision_tools import register_vision_tools
from app.plugins.visual_entities import VisualEntityStore
from app.schemas import ChatStreamState, SelfState
from app.sensory.image_cache import ImageCache


def _png_bytes(color: tuple[int, int, int] = (240, 200, 40), size: tuple[int, int] = (48, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_cfg(tmp_path: Path, *, with_deepseek: bool = True) -> ConfigManager:
    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.surf.enabled = True
    cfg.app.memory.strict_group_privacy = False
    if with_deepseek:
        cfg.models.providers = [
            ProviderConfig(
                id="ds-main",
                name="DeepSeek",
                base_url="https://api.deepseek.com/v1",
                api_key="dummy-ds-key",
                model="deepseek-chat",
            )
        ]
        cfg.models.roles.planner = "ds-main"
    else:
        cfg.models.providers = []
        cfg.app.plugins.surf.deepseek_api_key = ""
    return cfg


async def test_image_search_local_id_privacy_and_deepseek_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = _make_cfg(tmp_path, with_deepseek=True)
    fw = ContentFirewall(cfg)
    cache = ImageCache(tmp_path / "images")
    rec = cache.save(_png_bytes(), "image/png", stream_id="qq:group:100")

    reg = ToolRegistry()
    register_surf_tools(reg, config=cfg, firewall=fw, image_cache=cache)

    # search_image stays available even when use_deepseek_native_search=True (and never uses DeepSeek's reserved name `image_search`)
    cfg.app.plugins.surf.use_deepseek_native_search = True
    fake_router = SimpleNamespace(resolve_provider=lambda _r: cfg.models.providers[0])
    ctx_g1 = ToolContext(stream_id="qq:group:100", platform="qq", chat_type="group", sender_uid="1001", person_id="p_1", trust_tier="group_social")
    schemas = resolve_tool_schemas(reg, ctx_g1, config=cfg, router=fake_router, unlocked_tools=set())
    fn_names = {s["function"]["name"] for s in schemas if s.get("type") == "function"}
    assert "search_image" in fn_names
    assert "web_search" not in fn_names
    assert not (fn_names & {"image_search", "deepseek_web_search", "deepseek_read_url", "safety_check", "title"})

    # Defense-in-depth: even if a third-party plugin registers a DeepSeek-reserved name, native search strips it
    from app.plugins.registry import ToolSpec

    async def _noop_handler(_a: dict[str, Any], _c: ToolContext) -> dict[str, Any]:
        return {"ok": True}

    reg.register(ToolSpec(name="image_search", description="conflict", parameters={"type": "object", "properties": {}}, handler=_noop_handler, read_only=True))
    reg.register(ToolSpec(name="title", description="conflict", parameters={"type": "object", "properties": {}}, handler=_noop_handler, read_only=True))
    guarded = resolve_tool_schemas(reg, ctx_g1, config=cfg, router=fake_router, unlocked_tools=set())
    guarded_fn = {s["function"]["name"] for s in guarded if s.get("type") == "function"}
    assert "search_image" in guarded_fn
    assert "image_search" not in guarded_fn and "title" not in guarded_fn

    # Privacy isolation: group 200 and public_thread cannot reverse-search an image cached from group 100
    ctx_g2 = ToolContext(stream_id="qq:group:200", platform="qq", chat_type="group", sender_uid="1002", person_id="p_2", trust_tier="group_social")
    denied = await reg.execute("search_image", {"image_id": rec.image_id}, ctx_g2)
    assert denied["ok"] is False
    assert "隐私保护" in denied["error"]

    ctx_pub = ToolContext(stream_id="bilibili:comment:bv1", platform="bilibili", chat_type="public_thread", sender_uid="999", person_id="p_pub", trust_tier="public_square")
    denied_pub = await reg.execute("search_image", {"image_id": rec.image_id}, ctx_pub)
    assert denied_pub["ok"] is False
    assert "隐私保护" in denied_pub["error"]

    # Base URL without /v1 is normalized to https://api.deepseek.com/v1
    cfg.models.providers[0].base_url = "https://api.deepseek.com"

    captured: list[dict[str, Any]] = []

    class _FakeResp:
        status_code = 200

        def __init__(self, payload: dict[str, Any]):
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, **_kw: Any):
            pass

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> _FakeResp:
            captured.append({"url": url, "json": json, "auth": headers.get("Authorization", "")})
            if json.get("type") == "image_to_image":
                return _FakeResp(
                    {
                        "type": "image_to_image",
                        "results": [
                            {
                                "title": "奶龙官方设定",
                                "site_name": "测试百科",
                                "date": "2026-12-20T00:00:00+08:00",
                                "url": "https://example.com/nailong",
                                "snippet": "黄色圆肚子的外星幼龙角色",
                                "image": {"originurl": "https://example.com/img.jpg", "image_alt": "奶龙"},
                            }
                        ],
                    }
                )
            return _FakeResp(
                {
                    "type": "text_to_image",
                    "results": [
                        {
                            "title": "奶龙表情包合集",
                            "url": "https://example.com/memes",
                            "summary": "热门搞笑表情包",
                            "image": {"url": "https://search-image.deepseeksvc.com/image/demo"},
                        }
                    ],
                }
            )

    import app.plugins.surf_tools as surf_mod

    monkeypatch.setattr(surf_mod.httpx, "AsyncClient", _FakeAsyncClient)

    # 1) image_to_image with local image_id + region + query
    res1 = await reg.execute(
        "search_image",
        {"image_id": f"#{rec.image_id}", "query": "这是什么角色", "region": "0.1,0.2,0.8,0.9", "limit": 3},
        ctx_g1,
    )
    assert res1["ok"] is True
    assert res1["search_type"] == "image_to_image"
    assert res1["results"][0]["title"] == "奶龙官方设定"
    assert res1["results"][0]["image_url"] == "https://example.com/img.jpg"
    req1 = captured[0]
    assert req1["url"] == "https://api.deepseek.com/v1/tools/search"
    assert req1["json"]["type"] == "image_to_image"
    assert req1["json"]["query"] == "这是什么角色"
    assert req1["json"]["region"] == {"x_min": 0.1, "y_min": 0.2, "x_max": 0.8, "y_max": 0.9}
    raw_b64 = req1["json"]["image"]["base64"]
    assert not raw_b64.startswith("data:")
    decoded = base64.b64decode(raw_b64)
    assert decoded[:2] == b"\xff\xd8"  # normalized JPEG

    # 2) text_to_image with query only
    res2 = await reg.execute("search_image", {"query": "奶龙 表情包"}, ctx_g1)
    assert res2["ok"] is True
    assert res2["search_type"] == "text_to_image"
    assert captured[1]["json"]["type"] == "text_to_image"
    assert res2["results"][0]["image_url"] == "https://search-image.deepseeksvc.com/image/demo"


def test_visual_cheatsheet_removed_from_prompts_and_tools(tmp_path: Path):
    cfg = _make_cfg(tmp_path, with_deepseek=True)
    cache = ImageCache(tmp_path / "images")
    raw = _png_bytes()
    rec = cache.save(raw, "image/png", stream_id="qq:group:1")
    store = VisualEntityStore(tmp_path / "ve")
    store.learn("示例龙", appearance="黄色大肚子", image_bytes=raw)

    # vision_tools no longer registers visual_entity_learn
    reg = ToolRegistry()
    register_vision_tools(reg, config=cfg, cache=cache, router=SimpleNamespace(is_ready=lambda _r: False), entities=store)
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1001", person_id="p_1", trust_tier="group_social")
    tool_names = {s["function"]["name"] for s in reg.openai_tools_for(ctx, unlocked={"visual_entity_learn"})}
    assert "visual_entity_learn" not in tool_names
    assert "vision_read" in tool_names

    # PromptBuilder does not inject 【视觉角色图鉴】 or 图鉴指纹命中
    pb = PromptBuilder(cfg, image_cache=cache, visual_entities=store)
    stream = ChatStreamState(stream_id="qq:group:1", platform="qq", chat_type="group", chat_name="测试群")
    msgs = [
        {
            "msg_id": "m1",
            "person_id": "p1",
            "sender_name": "群友",
            "is_self": False,
            "is_at_bot": True,
            "content_text": f"[图片#{rec.image_id}] 这是谁？",
            "created_at": int(time.time() * 1000),
        }
    ]
    built = pb.build_planner_messages(
        self_state=SelfState(mood_label="平静"),
        stream=stream,
        recall=SimpleNamespace(persons=[], person_facts={}, person_bot_rules={}, self_notes=[], memories=[], memory_evidence={}),
        recent_messages=msgs,
        trigger_type="at_mention",
        focus_person_id="p1",
        focus_msg_id="m1",
        focus_msg_ids=["m1"],
    )
    user_parts = built[-1]["content"]
    joined = "\n".join(p.get("text", "") for p in user_parts if isinstance(p, dict) and p.get("type") == "text") if isinstance(user_parts, list) else str(user_parts)
    assert "【视觉角色图鉴】" not in joined
    assert "图鉴指纹命中" not in joined


async def test_hot_delta_recall_blocks_cross_group_hyw_snowball(tmp_path: Path):
    cfg = _make_cfg(tmp_path, with_deepseek=True)
    db = Database(tmp_path / "b.sqlite")
    await db.connect()
    try:
        persons = PersonStore(db, MemoryVault(tmp_path / "vault_a"))
        indexer = MemoryIndexer(db)
        recall = MemoryRecall(cfg, persons, indexer)
        p = await persons.upsert_seen("qq", "10001", "阿明")
        now = int(time.time() * 1000)
        old_ts = now - 28 * 86_400_000

        # Stale cross-group banter in another group
        hyw_mid = await indexer.write_memory(
            summary="阿明追问 hyw 什么意思，机器人解释是何意味，跟鲸鱼没关系。",
            category="episode",
            importance=0.45,
            visibility="stream:qq:group:other",
            stream_id="qq:group:other",
            participants=[p.person_id],
            entities=["阿明", "hyw", "何意味"],
            keywords_aliases="hyw 何意味 鲸鱼",
            event_ts=old_ts,
        )
        await indexer.write_memory(
            summary="有人问 p=np 是什么意思，机器人用约分梗答 n=1。",
            category="episode",
            importance=0.45,
            visibility="stream:qq:group:other",
            stream_id="qq:group:other",
            entities=["p=np"],
            keywords_aliases="什么意思 数学梗",
            event_ts=old_ts,
        )

        # V3.1: bare short chatter stays clean (no splicing); real pronoun back-references still borrow.
        window = [
            {"content_text": "这是创世神给你的仓库焚诀"},
            {"content_text": "我内裤挂仓库上不太合适吧"},
            {"content_text": "hyw"},
        ]
        rewritten = rewrite_cross_thread_query("hyw", window)
        assert rewritten == "hyw"
        assert rewrite_cross_thread_query("哦", window) == "哦"
        assert rewrite_cross_thread_query("马上说", window) == "马上说"
        ref = rewrite_cross_thread_query("刚才那个店几点关门", window)
        assert "焚诀" in ref or "仓库" in ref

        # 1) Cold-start passive recall on pure chatter never drags in stale other-group banter
        cold = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="仓库 焚诀 哦",
            focus_text="哦",
            focus_pids=[p.person_id],
            recent_window_msgs=window,
            stream_id="qq:group:current",
            is_hot_delta=False,
        )
        assert all(m.memory_id != hyw_mid for m in cold.memories)

        # 2) Hot-delta turn on "我没问你hyw是什么意思" must NOT snowball cross-group / loose OR memories
        hot = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="我没问你hyw是什么意思",
            focus_text="我没问你hyw是什么意思",
            focus_pids=[p.person_id],
            recent_window_msgs=window,
            stream_id="qq:group:current",
            is_hot_delta=True,
        )
        assert hot.memories == []

        # 3) Explicit memory_search (min_rrf_score=0.0) still finds the old cross-group memory on demand
        explicit_hits = await indexer.search_memories(
            "hyw",
            chat_type="group",
            stream_id="qq:group:current",
            strict_group=False,
            min_rrf_score=0.0,
        )
        assert any(m.memory_id == hyw_mid for m in explicit_hits)
    finally:
        await db.close()


async def test_memory_evidence_picks_query_aligned_quotes_beyond_first_three(tmp_path: Path):
    cfg = _make_cfg(tmp_path, with_deepseek=True)
    db = Database(tmp_path / "ev.sqlite")
    await db.connect()
    try:
        persons = PersonStore(db, MemoryVault(tmp_path / "vault_b"))
        indexer = MemoryIndexer(db)
        recall = MemoryRecall(cfg, persons, indexer)
        p = await persons.upsert_seen("qq", "10002", "阿岚")
        now = int(time.time() * 1000)

        msg_ids: list[str] = []
        raw_texts = [
            "今天午饭吃啥",
            "刚睡醒好困",
            "外面下雨了",
            "随便聊两句",
            "哈哈哈哈",
            "对了说回刚才",
            "神鲸病归鲸鱼科",
            "hyw和鲸鱼有毛关系啊",
            "hyw就是何意味，跟鲸鱼没关系",
            "行吧散了",
        ]
        for i, txt in enumerate(raw_texts, start=1):
            mid = f"ob_ev_{i}"
            msg_ids.append(mid)
            await db.execute(
                """INSERT INTO raw_messages
                   (msg_id, stream_id, person_id, sender_name, is_self, is_at_bot, content_text, raw_meta_json, consolidated, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?, '{}', 1, ?)""",
                (mid, "qq:group:cur", p.person_id, "阿岚", 1 if i == 9 else 0, txt, now - (20 - i) * 1000),
            )

        mem_id = await indexer.write_memory(
            summary="阿岚聊午饭和神鲸病，后面提到 hyw 和鲸鱼。",
            category="episode",
            importance=0.7,
            visibility="stream:qq:group:cur",
            stream_id="qq:group:cur",
            participants=[p.person_id],
            entities=["阿岚", "hyw", "鲸鱼"],
            keywords_aliases="hyw 鲸鱼 何意味",
            source_msg_ids=msg_ids,
            event_ts=now - 60_000,
        )

        bundle = await recall.gather(
            chat_type="group",
            participant_ids=[p.person_id],
            query_text="hyw 鲸鱼",
            focus_text="hyw 鲸鱼",
            focus_pids=[p.person_id],
            stream_id="qq:group:cur",
        )
        ev = bundle.memory_evidence.get(mem_id) or []
        ev_texts = " ".join(e.get("text", "") for e in ev)
        assert "hyw" in ev_texts.lower()
        assert "午饭" not in ev_texts
        # Raw-First contiguous window includes surrounding context lines around pivot
        assert len(ev) >= 3
        assert "神鲸病" in ev_texts

        # PromptBuilder renders Raw-First verbatim dialogue block instead of 420-char summary domination
        pb = PromptBuilder(cfg)
        stream = ChatStreamState(stream_id="qq:group:cur", platform="qq", chat_type="group", chat_name="测试群")
        msgs = [
            {
                "msg_id": "new_1",
                "person_id": p.person_id,
                "sender_name": "阿岚",
                "is_self": False,
                "is_at_bot": True,
                "content_text": "hyw 鲸鱼啥意思",
                "created_at": now,
            }
        ]
        built = pb.build_planner_messages(
            self_state=SelfState(mood_label="平静"),
            stream=stream,
            recall=bundle,
            recent_messages=msgs,
            trigger_type="at_mention",
            focus_person_id=p.person_id,
            focus_msg_id="new_1",
            focus_msg_ids=["new_1"],
        )
        user_txt = str(built[-1]["content"])
        assert "原话片段" in user_txt
        assert "> 阿岚: hyw和鲸鱼有毛关系啊" in user_txt
    finally:
        await db.close()


async def test_consolidator_skips_self_monologue_and_other_bot_sticker_spam(tmp_path: Path):
    from app.memory.consolidator import MemoryConsolidator, _detect_ghost_entities, _is_other_bot_only_batch
    from app.memory.thread_cluster import _strip_pure_media_placeholders

    # Nested QQ media placeholders strip cleanly without leaving stray brackets
    assert _strip_pure_media_placeholders("[图片:[动画表情]] [图片#img_15fdb6767efc]") == ""
    assert _strip_pure_media_placeholders("[图片:[动画表情]] [图片#img_cc77daed92cd|GIF动图·50帧·3.0秒]") == ""

    # Other-bot broadcast mixed with stickers & 2-char human fillers counts as bot-only spam
    bot_spam_msgs = [
        {"person_id": "p_h1", "sender_name": "群友A", "is_self": False, "content_text": "不晚"},
        {"person_id": "p_h2", "sender_name": "群友B", "is_self": False, "content_text": "[图片:[动画表情]] [图片#img_cc77daed92cd|GIF动图·50帧·3.0秒]"},
        {"person_id": "p_bot", "sender_name": "友方Bot", "is_self": False, "content_text": "哦哦——！主人大人开播了！"},
    ]
    assert _is_other_bot_only_batch(bot_spam_msgs, {"p_bot"}, {"友方Bot"}) is True

    # Present participant alias does NOT trigger false ghost-entity detection
    ghosts = _detect_ghost_entities(
        "大明在群里分享了红石视频",
        msgs=[{"person_id": "p_1", "sender_name": "阿明", "is_self": False, "content_text": "我做了个红石视频"}],
        ancestors=[],
        known_names={"大明", "路人甲"},
        canon_names={"p_1": "阿明"},
        self_name="SoulBot",
        present_aliases={"p_1": ["大明"]},
    )
    assert ghosts == []

    # Pure self-monologue echoes in web:main are NOT double-consolidated as chat episodes
    cfg = _make_cfg(tmp_path, with_deepseek=True)
    db = Database(tmp_path / "echo.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "v_echo")
        persons = PersonStore(db, vault)
        indexer = MemoryIndexer(db)
        called = False

        class _BoomRouter:
            def is_ready(self, _r: str) -> bool:
                return True

            async def complete(self, *_a: Any, **_kw: Any) -> Any:
                nonlocal called
                called = True
                raise AssertionError("should not invoke LLM on pure-self echo batch")

        cons = MemoryConsolidator(cfg, db, vault, persons, indexer, _BoomRouter())
        res = await cons._extract_cluster(
            stream_id="web:main",
            chat_type="web",
            cluster={
                "thread_id": "th_1",
                "msgs": [
                    {"msg_id": "s1", "person_id": "SELF", "sender_name": "SoulBot", "is_self": True, "content_text": "刚刷到一个AI角斗场视频挺好笑"},
                    {"msg_id": "s2", "person_id": "SELF", "sender_name": "SoulBot", "is_self": True, "content_text": "评论区全在歪楼吵架笑死我了"},
                ],
                "ancestors": [],
            },
            bot_pids=set(),
            bot_names=set(),
            canon_names={},
            quote_map={},
            recent_active=[],
            existing_facts=[],
            self_name="SoulBot",
        )
        assert res is None
        assert called is False
    finally:
        await db.close()


async def test_group_inferred_person_facts_stay_tentative_until_owner_confirm(tmp_path: Path):
    from app.memory.consolidator import MemoryConsolidator

    cfg = _make_cfg(tmp_path, with_deepseek=True)
    db = Database(tmp_path / "pf.sqlite")
    await db.connect()
    try:
        vault = MemoryVault(tmp_path / "v_pf")
        persons = PersonStore(db, vault)
        indexer = MemoryIndexer(db)
        cons = MemoryConsolidator(cfg, db, vault, persons, indexer, SimpleNamespace(is_ready=lambda _r: False))
        p = await persons.upsert_seen("qq", "20001", "群友甲")
        now = int(time.time() * 1000)

        parsed = {
            "summary": "群友甲在群里随口说自己在美国圣地亚哥、绰号猪神",
            "facts": [
                {
                    "person_id": p.person_id,
                    "category": "identity",
                    "slot_key": "location",
                    "content": "在美国圣地亚哥",
                    "addressee_target": "PEER",
                    "confidence": 0.75,
                }
            ],
            "_part_pids": [p.person_id],
            "_addressees": [],
        }

        # Repeated group banter MUST NOT auto-promote mid-confidence group fact to confirmed
        for turn in range(3):
            fids = await cons._write_cluster_facts(
                parsed,
                stream_id="qq:group:99",
                visibility="stream:qq:group:99",
                msg_ids=[f"gm_{turn}"],
                name_to_pid={},
                now=now + turn * 60_000,
                authors={p.person_id},
            )
            assert len(fids) == 1

        row = await db.fetchone("SELECT fact_id, status, evidence_count FROM person_facts WHERE person_id = ? AND legacy = 0", (p.person_id,))
        assert row is not None
        assert row["status"] == "tentative"
        assert int(row["evidence_count"]) >= 3

        # Private DM fact from same speaker confirms directly on 1st mention
        priv_parsed = {
            "summary": "群友甲私聊说自己对花生过敏",
            "facts": [
                {
                    "person_id": p.person_id,
                    "category": "taboo",
                    "slot_key": "diet_allergy:花生",
                    "content": "对花生过敏",
                    "addressee_target": "SELF",
                    "confidence": 0.80,
                }
            ],
            "_part_pids": [p.person_id],
            "_addressees": ["SELF"],
        }
        pfids = await cons._write_cluster_facts(
            priv_parsed,
            stream_id=f"qq:private:20001",
            visibility=f"private:{p.person_id}",
            msg_ids=["pm_1"],
            name_to_pid={},
            now=now + 300_000,
            authors={p.person_id},
        )
        assert len(pfids) == 1
        prow = await db.fetchone("SELECT status FROM person_facts WHERE fact_id = ?", (pfids[0],))
        assert prow["status"] == "confirmed"

        # Owner 1-click confirm promotes tentative group fact to confirmed
        promoted = await persons.confirm_fact(str(row["fact_id"]))
        assert promoted is not None
        assert promoted["status"] == "confirmed"

        # Forgotten/superseded facts MUST NOT be resurrected by confirm_fact
        assert await persons.forget_fact(str(row["fact_id"])) is True
        assert await persons.confirm_fact(str(row["fact_id"])) is None
    finally:
        await db.close()


def test_will_continue_hot_parity_with_prepare_turn(tmp_path: Path):
    """L1: will_continue_hot() must agree with prepare_turn() on system_hash, stale-cache rollover, cursor, and TTL."""
    from app.brain.hot_session import HotSessionManager

    cfg = _make_cfg(tmp_path, with_deepseek=False)
    cfg.app.heartflow.hot_session_enabled = True
    cfg.app.heartflow.hot_session_ttl_sec = 7200
    cfg.app.heartflow.hot_session_stale_cache_idle_sec = 300
    cfg.app.heartflow.hot_session_stale_cache_min_tokens = 10

    hm = HotSessionManager(cfg)
    now = int(time.time() * 1000)
    big_text = "x" * 200
    hm.commit_turn(
        "qq:group:77",
        chat_type="group",
        system_hash="hash_v1",
        system_msg={"role": "system", "content": big_text},
        user_msg={"role": "user", "content": big_text},
        turn_exchange=[{"role": "assistant", "content": big_text}],
        last_msg_id="m_10",
        seen_msg_ids=["m_9", "m_10"],
        thought_summary="刚刚在聊测试话题",
        now_ms=now,
    )

    # 1) Normal live continuation -> True
    assert hm.will_continue_hot("qq:group:77", chat_type="group", recent_msg_ids=["m_9", "m_10"], system_hash="hash_v1", now_ms=now + 60_000) is True
    # 2) system_hash changed -> False
    assert hm.will_continue_hot("qq:group:77", chat_type="group", recent_msg_ids=["m_9", "m_10"], system_hash="hash_v2", now_ms=now + 60_000) is False
    # 3) Missing cursor -> False
    assert hm.will_continue_hot("qq:group:77", chat_type="group", recent_msg_ids=["m_11", "m_12"], system_hash="hash_v1", now_ms=now + 60_000) is False
    # 4) Stale-cache rollover window exceeded (>300s idle with tokens >= min) -> False, matching prepare_turn()
    stale_ts = now + 360_000
    assert hm.will_continue_hot("qq:group:77", chat_type="group", recent_msg_ids=["m_10"], system_hash="hash_v1", now_ms=stale_ts) is False
    sess, handover = hm.prepare_turn("qq:group:77", chat_type="group", system_hash="hash_v1", recent_msg_ids=["m_10"], now_ms=stale_ts)
    assert sess is None
    assert handover != ""


async def test_vision_read_returns_search_image_hint_on_direct_attach_and_vlm(tmp_path: Path):
    from app.plugins.vision_tools import register_vision_tools

    cfg = _make_cfg(tmp_path, with_deepseek=True)
    cfg.app.plugins.vision.enabled = True
    cfg.app.plugins.vision.windows_ocr_fallback = False
    cfg.app.plugins.vision.multimodal_tool_output = True
    cache = ImageCache(tmp_path / "ivcache")
    rec = cache.save(_png_bytes(), "image/png", stream_id="qq:group:1", summary="蓝色方块测试图")

    class _VisionRouter:
        def __init__(self) -> None:
            self.calls = 0

        def is_ready(self, role: str) -> bool:
            return True

        async def complete(self, role: str, messages: list[dict[str, Any]], **kwargs: Any):
            self.calls += 1
            return SimpleNamespace(content="图里是一张蓝色方块，写着测试文字")

    router = _VisionRouter()
    reg = ToolRegistry()
    vr = register_vision_tools(reg, config=cfg, cache=cache, router=router)
    register_surf_tools(reg, config=cfg, firewall=ContentFirewall(cfg), image_cache=cache)
    vctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p1")

    direct = await vr.read(rec.image_id, ctx=vctx)
    assert direct["ok"] is True and direct["mode"] == "direct_attach"
    assert "search_image" in direct["hint"] and "query=''" in direct["hint"] and "vision_read" in direct["hint"]

    attached = await vr.read(
        rec.image_id,
        ctx=ToolContext(
            stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p1",
            attached_image_ids=[rec.image_id],
        ),
    )
    assert attached["ok"] is True and attached["mode"] == "already_attached"
    assert "search_image" in attached["hint"]

    rec2 = cache.save(_png_bytes((20, 20, 20)), "image/png", stream_id="qq:group:1")
    assert cache.summary_for(rec2.image_id) == ""
    vlm = await vr.read(rec2.image_id, ctx=vctx)
    assert vlm["ok"] is True and vlm["mode"] == "vlm"
    assert "search_image" in vlm["hint"] and "vision_read" in vlm["hint"]
    assert router.calls == 1

    ocr = await vr.read(rec2.image_id, ctx=vctx, text_only=True)
    assert ocr["ok"] is True and "hint" not in ocr
    assert router.calls == 2

    specs = {s.name: s for s in reg.list_specs()}
    sd = specs["search_image"].description
    vd = specs["vision_read"].description
    assert "无字表情包" in sd and "抽象梗图" in sd and "认脸" in sd and "出处" in sd
    assert "尽量留空最准" in sd
    qdesc = specs["search_image"].parameters["properties"]["query"]["description"]
    assert "留空" in qdesc and "带偏" in qdesc
    assert "search_image" in vd and "细节" in vd and "OCR" in vd
