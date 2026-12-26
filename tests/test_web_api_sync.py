from __future__ import annotations

import io
import re

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.runtime import SoulFlowRuntime
from app.server.api import create_app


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
    # 控制台有令牌中间件：测试里带上 console_token 才通
    headers = {"X-SF-Token": app.state.console_token}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:9300", headers=headers) as c:
        yield c


async def test_visual_entities_crud(client):
    got = await client.get("/api/visual_entities")
    assert got.status_code == 200
    body = got.json()
    names = {it.get("name") for it in body["items"]}
    assert {"奶龙", "玉米头", "还行兔"} <= names
    assert "奶龙" in body["cheatsheet"]

    created = await client.post(
        "/api/visual_entities",
        json={"name": "测试角色", "appearance": "黄色圆脑袋、红围巾", "meme": "群里测试用"},
    )
    assert created.status_code == 200
    ent = created.json()["entity"]
    assert ent["name"] == "测试角色"

    listed = (await client.get("/api/visual_entities")).json()["items"]
    assert any(i.get("name") == "测试角色" for i in listed)

    deleted = await client.delete("/api/visual_entities/" + ent["entity_id"])
    assert deleted.status_code == 200 and deleted.json()["ok"] is True
    listed2 = (await client.get("/api/visual_entities")).json()["items"]
    assert all(i.get("name") != "测试角色" for i in listed2)
    assert (await client.delete("/api/visual_entities/nope")).status_code == 404


async def test_persons_exposes_personality_and_single_endpoint(rt, client):
    rec = await rt.persons.upsert_seen("qq", "10086", "阿性格")
    await rt.persons.upsert_fact(
        person_id=rec.person_id,
        category="personality",
        slot_key="trait",
        content="嘴上嫌弃但会记住你说过的事",
        visibility="global",
    )
    body = (await client.get("/api/persons")).json()
    assert body["items"], "至少要有人物"
    target = next(i for i in body["items"] if i["person_id"] == rec.person_id)
    assert target["personality_facts"], "性格槽必须出现在 /api/persons"
    assert any("记住你说过的事" in str(f.get("content")) for f in target["personality_facts"])
    assert "facts_long_term" in target

    one = await client.get("/api/persons/" + rec.person_id)
    assert one.status_code == 200 and one.json()["person_id"] == rec.person_id
    assert (await client.get("/api/persons/nope_xxx")).status_code == 404


async def test_person_facts_forgetting_decay_and_web_delete(rt, client):
    import time as _time

    now = int(_time.time() * 1000)
    rec = await rt.persons.upsert_seen("qq", "20086", "忘却测试")
    # 1) 8 天前的一次性 tentative 猜测：应被自然遗忘
    fid_tent = await rt.persons.upsert_fact(
        person_id=rec.person_id,
        category="preference",
        slot_key="guess_food",
        content="猜他喜欢吃香菜",
        visibility="global",
        confidence=0.45,
        now_ms=now - 8 * 86_400_000,
    )
    # 2) 25 天前的单次低权重 preference：应淡出
    fid_stale = await rt.persons.upsert_fact(
        person_id=rec.person_id,
        category="preference",
        slot_key="old_pref",
        content="以前说过喜欢某冷门梗",
        visibility="global",
        confidence=0.72,
        now_ms=now - 25 * 86_400_000,
    )
    # 3) 25 天前的 identity 硬关系：必须保留
    fid_id = await rt.persons.upsert_fact(
        person_id=rec.person_id,
        category="identity",
        slot_key="relation_to:友方Bot",
        content="是友方Bot的主人",
        visibility="global",
        confidence=0.75,
        now_ms=now - 25 * 86_400_000,
    )
    # 4) 已过期 temporary_state：应正式标失效
    fid_exp = await rt.persons.upsert_fact(
        person_id=rec.person_id,
        category="temporary_state",
        slot_key="status_tmp",
        content="正在等外卖",
        visibility="global",
        confidence=0.8,
        expires_at=now - 1000,
        now_ms=now - 3600_000,
    )
    assert fid_tent and fid_stale and fid_id and fid_exp

    decay_res = (await client.post("/api/persons/forget_decay")).json()
    assert decay_res["ok"] is True
    assert decay_res["facts_expired"] >= 1
    assert decay_res["facts_tentative_forgotten"] >= 1
    assert decay_res["facts_stale_forgotten"] >= 1

    recalled = await rt.persons.recall_facts_for_context(
        rec.person_id, chat_type="group", stream_id="qq:group:1", now_ms=now
    )
    recalled_ids = {f.fact_id for f in recalled}
    assert fid_id in recalled_ids
    assert fid_stale not in recalled_ids
    assert fid_exp not in recalled_ids

    # 5) Web 单条手动遗忘接口：确认有效的 identity 也可由主人显式删掉
    del_res = await client.delete(f"/api/persons/facts/{fid_id}")
    assert del_res.status_code == 200 and del_res.json()["ok"] is True
    assert (await client.delete("/api/persons/facts/pf_missing")).status_code == 404
    recalled_after = await rt.persons.recall_facts_for_context(
        rec.person_id, chat_type="group", stream_id="qq:group:1", now_ms=now
    )
    assert fid_id not in {f.fact_id for f in recalled_after}


async def test_brain_state_masks_focus_and_reports_real_planner(client):
    body = (await client.get("/api/brain/state")).json()
    assert "mood_valence" in body["self_state"]
    assert "mood_arousal" in body["self_state"]
    assert "energy" not in body["self_state"], "精力值已整体移除，不该再出现在自我状态里"
    assert "planner" in body and "max_tool_steps" in body["planner"]
    assert "memory" in body and "max_v2_recall" in body["memory"]
    assert "talker" not in body, "Talker 已移除，/api/brain/state 不应再暴露该槽位"
    assert "repeater_count" in body["heartflow"]
    assert "focus_followup_sec" in body["heartflow"] and "repeater_probability" in body["heartflow"]
    for retired_field in ("fast_lane_count", "semantic_router_enabled", "analyst_enabled", "fast_lane_enabled", "expression_patterns_enabled"):
        assert retired_field not in body["heartflow"]
        assert retired_field not in body["planner"]

    # Unused embedding role should return a friendly non-500 explanation on test endpoint
    emb_res = (await client.post("/api/config/models/test", json={"role": "embedding"})).json()
    assert emb_res["ok"] is False and "FTS5" in emb_res["error"]

    # Web frontend modules should stay aligned: no dead embedding/Sensor roles or legacy Analyst/semantic-router toggles,
    # parses [引用:ob_xxx (sender)] quotes, renders GIF/QQ表情/群动态/focused_imgs cleanly, and drops the removed DSH bridge.
    from pathlib import Path as _P
    web_root = _P(__file__).resolve().parents[1] / "web"
    app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(web_root.rglob("*.js")))
    assert '["embedding",' not in app_js
    assert "hf-semantic-router" not in app_js and "hf-analyst" not in app_js
    assert "hf-enabled" not in app_js  # periodic patrol gone; enabled flag had no remaining runtime effect
    assert '["sensor",' not in app_js and 'embedding: ""' not in app_js
    assert "RETIRED_LLM_STAGES" not in app_js and "RETIRED_PROMPT_KEYS" not in app_js
    assert 'sensor_periodic: "①' not in app_js and 'analyst: "③' not in app_js
    for stale in ("4a.", "4b.", "8a.", "8b.", "8c.", "上游深思", "感官巡检", "提示词工坊"):
        assert stale not in app_js, f"WebUI 仍残留旧阶段/旧页面文案: {stale}"
    assert r"(?:\s*\(([^)\]]+)\))?" in app_js
    assert "QQ表情:" in app_js and "群动态" in app_js and "focused_imgs" in app_js
    assert 'id="hf-followup-gap"' in app_js and 'next.heartflow.followup_min_gap_sec' in app_js
    assert "dshCfg" not in app_js and "/api/dsh/" not in app_js, "DSH 桥接已下线，前端不该再留着入口"
    # M2 regression guard: Napuketto doctor button must stay read-only and saveAllSettings must preserve activeMode by default
    qq_js = (web_root / "js" / "pages" / "qq.js").read_text(encoding="utf-8")
    assert "next.onebot.engine_mode = overrideMode || activeMode;" in qq_js
    doctor_block = qq_js.split('$("npk-doctor-btn").onclick', 1)[1].split('$("npk-connect-btn")', 1)[0]
    assert "saveAllSettings(" not in doctor_block, "Napuketto 环境体检按钮必须是只读的，不能顺带切换当前 QQ 引擎"

    import json as _json

    import re as _re

    def _strings(obj):
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from _strings(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from _strings(v)

    # 只检查字符串字段：updated_at 这类时间戳是整数，不该被误判成 QQ 号
    for s in _strings(body["self_state"]):
        assert not _re.search(r"\d{6,}", s), f"self_state 字符串里仍有长数字：{s}"


async def test_static_assets_served(tmp_path):
    dst = tmp_path / "web" / "assets"
    dst.mkdir(parents=True, exist_ok=True)
    tiny_jpg = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")
    for name in ("demo-portrait.jpg", "demo-avatar.jpg"):
        (dst / name).write_bytes(tiny_jpg)

    runtime = SoulFlowRuntime(tmp_path)
    await runtime.start()
    try:
        app = create_app(runtime)
        headers = {"X-SF-Token": app.state.console_token}
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://127.0.0.1:9300", headers=headers) as c:
            for name in ("demo-portrait.jpg", "demo-avatar.jpg"):
                r = await c.get("/static/assets/" + name)
                assert r.status_code == 200, name
                assert r.headers.get("content-type", "").startswith("image/")
    finally:
        await runtime.stop()


async def test_branding_customization_and_avatar_upload(client):
    import base64
    from pathlib import Path as _Path

    # 1. Default branding payload
    r0 = await client.get("/api/branding")
    assert r0.status_code == 200
    b0 = r0.json()
    assert b0["ok"] is True
    assert b0["branding"]["accent_preset"] == "starlit"

    # 2. Customize bot name, console title, accent, and verify javascript: URL is sanitized out
    r1 = await client.put(
        "/api/branding",
        json={
            "bot_name": "Nova",
            "branding": {
                "console_title": "Nova Studio",
                "subtitle": "Custom Companion Console",
                "accent_preset": "aurora",
                "avatar_url": "javascript:alert(1)",
            },
        },
    )
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["bot_name"] == "Nova"
    assert b1["branding"]["console_title"] == "Nova Studio"
    assert b1["branding"]["accent_preset"] == "aurora"
    assert b1["branding"]["avatar_url"] == ""

    # 3. Upload custom avatar PNG & serve it
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(75, 137, 232)).save(buf, format="PNG")
    b64 = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    r_up = await client.post("/api/branding/asset/avatar", json={"content_base64": b64})
    assert r_up.status_code == 200
    b_up = r_up.json()
    assert b_up["has_custom_avatar"] is True
    assert b_up["resolved_avatar_url"].startswith("/api/branding/asset/avatar")

    r_img = await client.get("/api/branding/asset/avatar")
    assert r_img.status_code == 200
    assert r_img.headers.get("content-type", "").startswith("image/png")

    # 4. Delete custom avatar
    r_del = await client.delete("/api/branding/asset/avatar")
    assert r_del.status_code == 200 and r_del.json()["has_custom_avatar"] is False
    assert (await client.get("/api/branding/asset/avatar")).status_code == 404

    # 5. HTML shell must not hardcode character name or fixed avatar image
    html_txt = (_Path(__file__).resolve().parents[1] / "web" / "index.html").read_text(encoding="utf-8")
    assert "SoulBot" not in html_txt.lower()
    # 版本号具体值会随前端改动递增，这里只校验带 ?v= 的缓存击穿参数存在
    assert re.search(r"styles\.css\?v=\d+", html_txt) and re.search(r"app\.js\?v=\d+", html_txt)




async def test_memory_units_expose_ranking_and_receipt_fields(rt, client):
    """前端「事件池」卡片要展示强度/被引用次数：接口必须把这些字段吐出来。"""
    now = 1_700_000_000_000
    mid = await rt.indexer.write_memory(
        summary="群里约了周六联机打游戏，都带手柄",
        category="episode", importance=0.7, visibility="global",
        stream_id="qq:group:1", event_ts=now,
    )
    await rt.db.execute(
        "UPDATE memories SET recall_count = 4, cited_count = 2, strength = 0.66 WHERE memory_id = ?", (mid,)
    )
    res = await client.get("/api/memory/units?limit=10")
    assert res.status_code == 200
    items = res.json()["items"]
    hit = next((x for x in items if x["memory_id"] == mid), None)
    assert hit is not None
    for key in ("strength", "recall_count", "cited_count", "last_cited_at"):
        assert key in hit, f"前端字段缺失: {key}"
    assert hit["cited_count"] == 2 and hit["recall_count"] == 4
    assert abs(float(hit["strength"]) - 0.66) < 1e-6


async def test_branding_upload_rejects_oversized_payload_before_decode(client):
    """超大 base64 必须在解码前被拒：否则 6MB 上限等于先白白吃掉一整份解码内存。"""
    huge = "A" * (9 * 1024 * 1024)
    r = await client.post("/api/branding/asset/avatar", json={"content_base64": huge})
    assert r.status_code == 400
    assert "过大" in r.json()["detail"]


def test_light_theme_declares_chat_bubble_and_terminal_palette():
    """浅色主题 (:root) 必须自带气泡/终端配色，否则白字会落在白底上不可读。"""
    from pathlib import Path as _Path

    css = (_Path(__file__).resolve().parents[1] / "web" / "styles.css").read_text(encoding="utf-8")
    root_match = re.search(r":root\s*\{(.*?)\}", css, flags=re.S)
    assert root_match, "styles.css 缺少 :root 基础主题块"
    root_vars = set(re.findall(r"(--[a-zA-Z0-9-]+)\s*:", root_match.group(1)))
    required = {
        "--bubble-self-bg", "--bubble-self-ink", "--bubble-self-muted", "--bubble-self-shadow",
        "--bubble-other-bg", "--bubble-other-shadow",
        "--term-bg", "--term-ink", "--term-line",
    }
    assert required <= root_vars, f"浅色主题缺少配色变量: {sorted(required - root_vars)}"
