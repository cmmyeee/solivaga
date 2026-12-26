from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest

from app.brain.hot_session import HotSessionManager, hash_system_prompt
from app.brain.planner_tools import resolve_tool_schemas
from app.brain.prompt_builder import PromptBuilder
from app.config import ConfigManager, ModelsConfig, ProviderConfig, RolesConfig
from app.plugins.meme_vault import MemeVault
from app.plugins.registry import ToolContext, ToolRegistry, ToolSpec
from app.plugins.vision_tools import VisionReader
from app.sensory.image_cache import ImageCache


def _png_bytes(w: int = 64, h: int = 64, color=(120, 180, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def test_meme_palette_is_kv_stable_and_diversity_balanced(tmp_path: Path) -> None:
    cfg = ConfigManager(tmp_path)
    mv = MemeVault(tmp_path / "memes", config=cfg)
    assert mv.render_palette_block() == ""

    r1, _ = mv.save_meme_bytes(_png_bytes(64, 64, (200, 10, 10)), description="竖中指回怼", tags=["回怼", "嘲讽"], source="uploaded")
    r2, _ = mv.save_meme_bytes(_png_bytes(64, 64, (10, 200, 10)), description="流汗无语", tags=["无语", "流汗"], source="stolen_qq")
    p1 = mv.render_palette_block(limit=16)
    assert r1.meme_id in p1 and r2.meme_id in p1

    # mark_used and background auto-steal must NOT churn cached palette immediately (locks KV-Cache!)
    mv.mark_used(r2.meme_id)
    r3, _ = mv.save_meme_bytes(_png_bytes(64, 64, (10, 10, 200)), description="震惊狗狗", tags=["震惊"], source="stolen_qq")
    p2 = mv.render_palette_block(limit=16)
    assert p2 == p1
    assert r3.meme_id not in p2

    # Explicit manual upload or delete refreshes palette immediately
    r4, _ = mv.save_meme_bytes(_png_bytes(64, 64, (100, 100, 10)), description="大笑好耶", tags=["大笑"], source="uploaded")
    p3 = mv.render_palette_block(limit=16)
    assert r4.meme_id in p3
    assert mv.delete(r1.meme_id) is True
    p4 = mv.render_palette_block(limit=16)
    assert r1.meme_id not in p4


def test_prompt_builder_injects_meme_palette_only_when_vault_has_items(tmp_path: Path) -> None:
    cfg = ConfigManager(tmp_path)
    pb_none = PromptBuilder(cfg)
    mv_empty = MemeVault(tmp_path / "m_empty", config=cfg)
    pb_empty = PromptBuilder(cfg, meme_vault=mv_empty)
    from app.brain.prompt_static import build_planner_system_prompt

    s_none, h_none = build_planner_system_prompt(cfg)
    s_empty, h_empty = build_planner_system_prompt(cfg, meme_vault=mv_empty)
    assert s_none == s_empty and h_none == h_empty
    assert pb_none._runtime_env().meme_vault is None
    assert pb_empty._runtime_env().meme_vault is mv_empty

    rec, _ = mv_empty.save_meme_bytes(_png_bytes(), description="墨镜何意味", tags=["何意味"], source="uploaded")
    s_with, h_with = build_planner_system_prompt(cfg, meme_vault=mv_empty)
    assert rec.meme_id in s_with
    assert h_with != h_none


def test_resolve_tool_schemas_keeps_fixed_prefix_before_unlocked_tools(tmp_path: Path) -> None:
    cfg = ConfigManager(tmp_path)
    cfg.app.plugins.surf.enabled = True
    cfg.app.plugins.surf.use_deepseek_native_search = True
    cfg.app.plugins.surf.allow_web_read = True
    cfg.models = ModelsConfig(
        providers=[ProviderConfig(id="ds", base_url="https://api.deepseek.com/v1", api_key="k", model="deepseek-flash")],
        roles=RolesConfig(planner="ds"),
    )

    async def _noop(args, ctx):
        return {"ok": True}

    reg = ToolRegistry()
    reg.register(ToolSpec("memory_search", "mem", {"type": "object", "properties": {}}, _noop, deferred=False))
    reg.register(ToolSpec("bili_open", "bili", {"type": "object", "properties": {}}, _noop, category="bilibili", deferred=True))
    reg.register(ToolSpec("person_note_update", "pn", {"type": "object", "properties": {}}, _noop, category="memory", deferred=True))

    router = SimpleNamespace(resolve_provider=lambda _r: cfg.models.providers[0])
    ctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="u1", person_id="p1")

    base_schemas = resolve_tool_schemas(reg, ctx, config=cfg, router=router, unlocked_tools=set())
    after_unlock = resolve_tool_schemas(reg, ctx, config=cfg, router=router, unlocked_tools={"bili_open"})

    # Every item of base_schemas (including deepseek_web_search & deepseek_read_url) must remain
    # byte-identical at the exact front of after_unlock, with newly unlocked tools appended at the tail!
    assert after_unlock[: len(base_schemas)] == base_schemas
    assert after_unlock[-1]["function"]["name"] == "bili_open"


def test_hot_session_stale_cache_rollover_and_commit_time_tool_compaction() -> None:
    cfg = SimpleNamespace(
        app=SimpleNamespace(
            heartflow=SimpleNamespace(
                hot_session_enabled=True,
                hot_session_ttl_sec=1800,
                hot_session_max_turns=0,
                hot_session_max_tokens=50000,
                hot_session_stale_cache_idle_sec=360,
                hot_session_stale_cache_min_tokens=16000,
                hot_session_tool_commit_max_chars=3200,
            )
        )
    )
    mgr = HotSessionManager(cfg)
    sys_msg = {"role": "system", "content": "sys"}
    sys_hash = hash_system_prompt("sys")
    now = 1_700_000_000_000

    # 1. Commit-time oversized tool compaction (> 3200 chars compacted immediately on commit)
    huge_tool = "<<UNTRUSTED_TOOL_DATA name=bili_open>>\n" + ("视频热评与简介内容" * 500) + "\n<<END_UNTRUSTED_TOOL_DATA>>"
    assert len(huge_tool) > 3200
    ok = mgr.commit_turn(
        "qq:group:1",
        chat_type="group",
        system_msg=sys_msg,
        system_hash=sys_hash,
        user_msg={"role": "user", "content": "看看这个视频"},
        turn_exchange=[
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bili_open", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": huge_tool},
            {"role": "assistant", "content": "挺好看的"},
        ],
        last_msg_id="m1",
        seen_msg_ids=["m1"],
        thought_summary="看完视频评价了一句",
        now_ms=now,
    )
    assert ok is True
    sess = mgr.get("qq:group:1")
    assert sess is not None
    committed_tool = next(m for m in sess.messages if m.get("role") == "tool")
    assert committed_tool["content"].startswith("[旧工具结果已微压缩: bili_open")
    assert len(committed_tool["content"]) < 1500

    # 2. Small session after 7 min idle stays hot (no unnecessary rollover!)
    s_small, h_small = mgr.prepare_turn(
        "qq:group:1", chat_type="group", system_hash=sys_hash, recent_msg_ids=["m1"], now_ms=now + 420_000
    )
    assert s_small is not None and h_small == ""

    # 3. Bloated session (>= 16k tokens) after > 6 min idle rolls over cleanly with handover note!
    sess.messages.append({"role": "user", "content": "长段聊天记录内容测试" * 2600})
    sess.messages.append({"role": "assistant", "content": "嗯"})
    assert sess.approx_tokens() >= 16000
    s_stale, h_stale = mgr.prepare_turn(
        "qq:group:1", chat_type="group", system_hash=sys_hash, recent_msg_ids=["m1"], now_ms=now + 420_000
    )
    assert s_stale is None
    assert "刚滚动换窗" in h_stale


@pytest.mark.asyncio
async def test_vision_read_caps_reattached_tool_image_pixels(tmp_path: Path) -> None:
    cfg = ConfigManager(tmp_path)
    icache = ImageCache(tmp_path / "img_cache")
    # Save a giant 2600x1600 image (would cost ~25k tokens if re-attached uncapped)
    rec = icache.save(_png_bytes(2600, 1600, (90, 130, 170)), "image/png", stream_id="qq:group:1", summary="测试大图")

    class _StubRouter:
        def is_ready(self, role: str) -> bool:
            return True

        def supports_multimodal_tool_output(self, role: str):
            return True

    vr = VisionReader(cfg, icache, _StubRouter())
    vctx = ToolContext(stream_id="qq:group:1", platform="qq", chat_type="group", sender_uid="1", person_id="p1")
    vres = await vr.read(rec.image_id, ctx=vctx)
    assert vres["ok"] is True
    assert vres.get("_attach_images")
    import base64

    b64_data = vres["_attach_images"][0].split(",", 1)[1]
    with Image.open(io.BytesIO(base64.b64decode(b64_data))) as im:
        assert max(im.size) <= 1280
