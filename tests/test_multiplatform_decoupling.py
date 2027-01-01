"""多平台通道解耦：能力条件化提示词、出站清洗、跨平台身份与 bot_ids 作用域。

所有假平台统一用 acme，不包含任何真实平台/账号信息。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.brain.delivery import DeliveryContext, deliver_plans
from app.brain.prompt_builder import PromptBuilder
from app.brain.prompt_overrides import DEFAULT_PLANNER_RULES
from app.brain.prompt_static import build_planner_system_prompt
from app.brain.turn_context import compose_channel_style_hint
from app.channels.base import ChannelCapabilities
from app.config import ConfigManager
from app.memory.recall import RecallBundle
from app.plugins.registry import ToolContext
from app.policy import resolve_surface
from app.runtime import SolivagaRuntime
from app.schemas import ChatStreamState, DeliveryReceipt, SelfState, SpeechPlan, UnifiedMessageEvent


def _config(tmp_path: Path, name: str = "acme") -> ConfigManager:
    root = tmp_path / name
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "persona.md").write_text("你是 AcmeBot，一个简洁的测试人格。", encoding="utf-8")
    return ConfigManager(root)


@pytest.fixture
async def runtime(tmp_path: Path):
    rt = SolivagaRuntime(tmp_path)
    await rt.db.connect()
    try:
        yield rt
    finally:
        await rt.stop()


class _Palette:
    def render_palette_block(self, limit: int = 12) -> str:
        return "- [meme:m_001] 猫猫头\n- [meme:m_002] 狗头"

    def palette_meme_ids(self, limit: int = 12) -> list[str]:
        return ["m_001", "m_002"]


# ---------------------------------------------------------------------
# Batch 1: 能力条件化提示词 + KV 前缀 + 窗口头
# ---------------------------------------------------------------------
def test_text_only_channel_omits_meme_palette_and_keeps_kv_prefix(tmp_path: Path) -> None:
    cm = _config(tmp_path)
    self_model = SimpleNamespace(render_prompt_block=lambda: "【活体自我模型】\n- 测试用自我。")
    palette = _Palette().render_palette_block()
    full, _ = build_planner_system_prompt(cm, self_model=self_model, meme_vault=_Palette())
    lean, _ = build_planner_system_prompt(
        cm, self_model=self_model, meme_vault=_Palette(), include_meme_palette=False
    )
    assert palette in full
    assert palette not in lean
    assert "<identity>" in lean and "<self_model>" in lean
    assert DEFAULT_PLANNER_RULES in lean
    # identity + self_model + planner_rules 位于 meme_palette 之前，必须逐字节一致。
    assert full.split("\n\n<speaking_style>\n")[0] == lean.split("\n\n<speaking_style>\n")[0]
    assert full.replace("\n\n" + palette, "") == lean

    text_caps = ChannelCapabilities(
        supports_meme=False, supports_image_out=False, supports_multi_bubble=False, supports_group=True
    )
    hint = compose_channel_style_hint("acme", text_caps, "群聊：短句。", supports_react=False)
    assert hint == (
        "群聊：短句；当前通道仅支持纯文本回复，严禁输出 [meme:...]、[QQ表情:...]、[react:...]；"
        "只输出单条合并文本，不要拆多行气泡。"
    )
    qq_caps = ChannelCapabilities(supports_meme=True, supports_multi_bubble=True, supports_image_out=True)
    assert compose_channel_style_hint("qq", qq_caps, "", supports_react=True) == ""


async def test_external_image_in_text_out_hint_and_save_image_media_kind(tmp_path: Path) -> None:
    """能收图、只能发纯文本的外部通道：提示词说“纯文本回复”，图片缓存可标记 video。"""
    import io as _io
    from PIL import Image as _Image

    from app.plugins.loader import PluginAPI
    from app.sensory.image_cache import ImageCache

    caps = ChannelCapabilities(
        supports_image_in=True,
        supports_image_out=False,
        supports_meme=False,
        supports_multi_bubble=False,
        supports_group=True,
    )
    hint = compose_channel_style_hint("acme", caps, "", supports_react=False)
    assert "仅支持纯文本回复" in hint
    assert "仅支持纯文本，" not in hint

    buf = _io.BytesIO()
    _Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()
    cache = ImageCache(tmp_path / "acme_images")
    api = PluginAPI(SimpleNamespace(image_cache=cache, on_log=None), "acme", tmp_path / "acme_api")
    iid = await api.save_image_to_cache(
        jpeg_bytes,
        "image/jpeg",
        stream_id="acme:group:1",
        platform="acme",
        chat_type="group",
        msg_id="m_1",
        media_kind="video",
    )
    assert iid.startswith("img_")
    meta = cache.get_meta(iid)
    assert meta is not None and meta.media_kind == "video"
    # 非法 media_kind 静默归一为空串，不报错。
    iid2 = await api.save_image_to_cache(jpeg_bytes, "image/jpeg", stream_id="acme:group:1", media_kind="bogus")
    assert iid2 == iid


def _window_content(cm: ConfigManager, *, stream: ChatStreamState, label: str) -> str:
    pb = PromptBuilder(cm)
    out = pb.build_planner_messages(
        self_state=SelfState(mood_label="平静"),
        stream=stream,
        recall=RecallBundle(),
        recent_messages=[],
        trigger_type="at_mention",
        channel_label=label,
        include_meme_palette=False,
    )
    return str(out[-1]["content"])


def test_window_header_uses_channel_label_and_keeps_legacy_default(tmp_path: Path) -> None:
    cm = _config(tmp_path, "header")
    group = ChatStreamState(
        stream_id="acme:group:1", platform="acme", chat_type="group", chat_name="测试群"
    )
    assert "【窗口】测试群（Acme·群聊）" in _window_content(cm, stream=group, label="Acme")
    web = ChatStreamState(
        stream_id="web:main", platform="web", chat_type="web", chat_name="网页主窗口"
    )
    assert "【窗口】网页主窗口（网页直聊）" in _window_content(cm, stream=web, label="网页")
    assert "【窗口】测试群(group)" in _window_content(cm, stream=group, label="")


# ---------------------------------------------------------------------
# Batch 2: 出站兜底清洗（审阅箱 + 直发）
# ---------------------------------------------------------------------
class _Guard:
    def record_sent(self, *_a: Any, **_k: Any) -> None:
        return None

    def can_send_followup(self, *_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(allowed=True, reason="")


class _Ctx(DeliveryContext):
    async def _record_self_message(self, stream: Any, text: str, **kw: Any) -> Any:
        return SimpleNamespace(msg_id="sent_1")


class _Adapter:
    def __init__(self, caps: ChannelCapabilities, *, review: bool) -> None:
        self.capabilities = caps
        self._review = review

    def should_review_before_send(self, **_kwargs: Any) -> bool:
        return self._review


class _Manager:
    def __init__(self, adapter: _Adapter) -> None:
        self.adapter = adapter
        self.drafts: list[str] = []

    def get(self, platform: str) -> _Adapter:
        return self.adapter

    async def enqueue_review_draft(self, **kwargs: Any) -> Any:
        self.drafts.append(str(kwargs.get("draft_text") or ""))
        return SimpleNamespace(draft_id="dr_1")


async def _run_delivery(
    platform: str,
    *,
    review: bool,
    bubbles: list[str],
    multi_bubble: bool = False,
    reply_to_msg_id: str | None = None,
):
    sent: list[str] = []
    sent_reply_ids: list[str] = []

    async def _send(stream_id: str, text: str, reply_id: str = "", *_a: Any, **_k: Any) -> DeliveryReceipt:
        sent.append(text)
        sent_reply_ids.append(reply_id)
        return DeliveryReceipt(ok=True, message_id="ob_1")

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    caps = ChannelCapabilities(
        supports_meme=False,
        supports_image_out=False,
        supports_multi_bubble=multi_bubble,
        supports_group=True,
    )
    adapter = _Adapter(caps, review=review)
    manager = _Manager(adapter)
    gcfg = SimpleNamespace(
        typing_delay_min_ms=0,
        typing_delay_max_ms=0,
        split_delay_min_ms=0,
        split_delay_max_ms=0,
        plugins=SimpleNamespace(memes=SimpleNamespace(enabled=False)),
    )
    dctx = _Ctx(
        config=SimpleNamespace(app=SimpleNamespace(guard=gcfg, plugins=gcfg.plugins)),
        guard=_Guard(),
        streams=None,
        persons=None,
        self_core=SimpleNamespace(state=SimpleNamespace(mood_label="平静")),
        channel_manager=manager,
        send_handlers={platform: _send},
        meme_handlers={},
        meme_vault=None,
        _stream_send_locks={},
        _record_trace=_noop,
        _emit=_noop,
        _log=lambda *_a: None,
        react_handlers={},
    )
    stream = SimpleNamespace(
        stream_id=f"{platform}:group:1", platform=platform, chat_type="group", chat_name="Acme群"
    )
    delivered, err = await deliver_plans(
        dctx,
        stream_id=stream.stream_id,
        stream=stream,
        plans=[SpeechPlan(bubbles=bubbles, reply_to_msg_id=reply_to_msg_id)],
        recent=[],
        trace_id="tr_clean",
        trigger_type="at_mention",
        sensor_summary="",
        recalled_refs=[],
        tool_calls=[],
        planner_raw="",
        turn_started_at=time.monotonic(),
    )
    return delivered, err, sent, manager.drafts, sent_reply_ids


async def test_delivery_strips_qq_faces_and_stray_react_on_non_qq_both_paths() -> None:
    # 审阅箱路径：清洗后再入库，空气泡不入库。
    delivered, err, sent, drafts, _ = await _run_delivery(
        "acme", review=True, bubbles=["在呢 [QQ表情:微笑] 哈哈 [react:赞]"]
    )
    assert delivered == ["在呢 哈哈"] and err == "queued_for_review"
    assert drafts == ["在呢 哈哈"] and sent == []
    delivered, err, sent, drafts, _ = await _run_delivery("acme", review=True, bubbles=["[QQ表情:微笑]"])
    assert delivered == [] and err == "" and drafts == [] and sent == []

    # 直发路径：清洗后再发送，空气泡跳过。
    delivered, err, sent, drafts, _ = await _run_delivery(
        "acme", review=False, bubbles=["在呢 [QQ表情:微笑] 哈哈 [react:赞]"]
    )
    assert delivered == ["在呢 哈哈"] and err == "" and sent == ["在呢 哈哈"] and drafts == []
    delivered, err, sent, drafts, _ = await _run_delivery("acme", review=False, bubbles=["[QQ表情:微笑]"])
    assert delivered == [] and err == "" and sent == [] and drafts == []

    # 首条气泡被洗空后，下一条成为首气泡并保留 reply_to_msg_id。
    delivered, err, sent, drafts, reply_ids = await _run_delivery(
        "acme",
        review=False,
        bubbles=["[QQ表情:微笑]", "你好呀"],
        multi_bubble=True,
        reply_to_msg_id="m_99",
    )
    assert err == "" and sent == ["你好呀"] and reply_ids == ["m_99"]

    # QQ 保留原生表情标记，交给 OneBot 转表情段。
    delivered, err, sent, drafts, _ = await _run_delivery(
        "qq", review=False, bubbles=["在呢 [QQ表情:微笑]"]
    )
    assert err == "" and sent == ["在呢 [QQ表情:微笑]"] and delivered == ["在呢 [QQ表情:微笑]"]


# ---------------------------------------------------------------------
# Batch 3: 跨平台主人回认 + bot_ids 仅 QQ
# ---------------------------------------------------------------------
async def test_cross_platform_linked_owner_upgrade_respects_policy(runtime: SolivagaRuntime) -> None:
    rt = runtime
    owner = await rt.persons.upsert_seen("qq", "10001", "主人", is_owner=True)
    await rt.persons.update_impression(owner.person_id, relationship="owner")
    linked = await rt.persons.link_identity(owner.person_id, "acme", "u_owner", nickname="Acme主人")
    assert linked.get("ok") is True
    await rt.streams.ensure_stream(
        "acme:private:u_owner", platform="acme", chat_type="private", chat_name="Acme私聊"
    )
    await rt.streams.ensure_stream(
        "acme:group:g1", platform="acme", chat_type="group", chat_name="Acme群"
    )
    rt.config.app.heartflow.repeater_enabled = False

    ev_dm = UnifiedMessageEvent(
        msg_id="acme_dm_1",
        stream_id="acme:private:u_owner",
        platform="acme",
        chat_type="private",
        chat_name="Acme私聊",
        sender_uid="u_owner",
        sender_name="Acme主人",
        content_text="在吗",
        created_at=int(time.time() * 1000),
        is_owner=False,
    )
    await rt.heartflow.on_incoming_event(ev_dm, schedule_turn=False)
    assert ev_dm.is_owner is True and ev_dm.trust_tier == "owner_private"
    dm_ctx = ToolContext(
        stream_id=ev_dm.stream_id, platform="acme", chat_type="private", sender_uid="u_owner",
        person_id=ev_dm.person_id, is_owner=True, trust_tier=ev_dm.trust_tier,
    )
    assert resolve_surface(dm_ctx) == "owner_private"

    ev_group = UnifiedMessageEvent(
        msg_id="acme_g1",
        stream_id="acme:group:g1",
        platform="acme",
        chat_type="group",
        chat_name="Acme群",
        sender_uid="u_owner",
        sender_name="Acme主人",
        content_text="在吗",
        created_at=int(time.time() * 1000),
        is_owner=False,
    )
    await rt.heartflow.on_incoming_event(ev_group, schedule_turn=False)
    assert ev_group.is_owner is True
    assert ev_group.trust_tier == "group_social"
    group_ctx = ToolContext(
        stream_id=ev_group.stream_id, platform="acme", chat_type="group", sender_uid="u_owner",
        person_id=ev_group.person_id, is_owner=True, trust_tier=ev_group.trust_tier,
    )
    assert resolve_surface(group_ctx) == "group_social"


async def _cancel_debounce(rt: SolivagaRuntime, stream_id: str) -> None:
    task = rt.heartflow._debounce_tasks.pop(stream_id, None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_onebot_bot_ids_scoped_to_qq_only(runtime: SolivagaRuntime) -> None:
    rt = runtime
    rt.config.app.onebot.bot_ids = ["12345", "22222"]
    rt.config.app.persona.name = "AcmeBot"
    rt.config.app.heartflow.wake_on_name = True
    rt.config.app.heartflow.repeater_enabled = False

    p_acme_stranger = await rt.persons.upsert_seen("acme", "12345", "Acme路人", is_owner=False)
    p_acme_bot = await rt.persons.upsert_seen("acme", "77777", "Acme机器人", is_owner=False)
    await rt.persons.update_impression(p_acme_bot.person_id, relationship="bot")
    p_qq = await rt.persons.upsert_seen("qq", "22222", "QQ路人", is_owner=False)
    p_acme_linked = await rt.persons.upsert_seen("acme", "88888", "Acme合并", is_owner=False)
    linked = await rt.persons.link_identity(p_acme_linked.person_id, "qq", "12345", nickname="QQ合并")
    assert linked.get("ok") is True

    # 1) turn_ingress：非 QQ 同名陌生人不因 bot_ids 被当成机器人（会正常被名字唤醒）。
    await rt.streams.ensure_stream("acme:group:ing1", platform="acme", chat_type="group", chat_name="Acme群")
    await rt.streams.ensure_stream("acme:group:ing2", platform="acme", chat_type="group", chat_name="Acme群")
    await rt.streams.ensure_stream("qq:group:ing3", platform="qq", chat_type="group", chat_name="QQ群")
    for idx, (platform, uid) in enumerate((("acme", "12345"), ("acme", "77777"), ("qq", "22222"))):
        sid = f"{platform}:group:ing{idx + 1}"
        ev = UnifiedMessageEvent(
            msg_id=f"bot_scope_{idx}",
            stream_id=sid,
            platform=platform,
            chat_type="group",
            chat_name="测试群",
            sender_uid=uid,
            sender_name="测试者",
            content_text="AcmeBot 你好",
            created_at=int(time.time() * 1000) + idx,
            is_at_bot=False,
        )
        await rt.heartflow.on_incoming_event(ev)
        scheduled = sid in rt.heartflow._debounce_tasks
        if idx == 0:
            assert scheduled is True, "非 QQ 的普通用户不应因 bot_ids 被误判为机器人"
        else:
            assert scheduled is False, "非 QQ 的 bot 档案 / QQ 的 bot_ids 账号不应被名字唤醒"
        await _cancel_debounce(rt, sid)

    # 2) turn_context：bot_person_ids / focus_is_bot 只在 QQ 身份上匹配 bot_ids。
    async def _hints_for(person: Any, pid: str) -> tuple[set[str], bool]:
        stream = SimpleNamespace(
            stream_id="acme:group:hints", platform="acme", chat_type="group", chat_name="Acme群"
        )
        ctx = ToolContext(
            stream_id=stream.stream_id, platform="acme", chat_type="group", sender_uid="u",
            person_id=pid, is_owner=False, trust_tier="group_social",
        )
        res = await rt.heartflow._gather_turn_hints(
            stream.stream_id,
            stream=stream,
            trigger_type="followup",
            focus_msg_id="",
            direct_person_id=pid,
            direct_is_bot=False,
            is_public_thread=False,
            ch_caps=ChannelCapabilities(supports_meme=False),
            query_text="",
            ctx=ctx,
            recall_bundle=SimpleNamespace(persons=[person]),
            other_streams=[],
            recent=[],
        )
        return res[3], res[4]

    stranger_view = SimpleNamespace(
        person_id=p_acme_stranger.person_id, relationship="stranger", platform="acme", platform_uid="12345"
    )
    bot_view = SimpleNamespace(
        person_id=p_acme_bot.person_id, relationship="bot", platform="acme", platform_uid="77777"
    )
    qq_view = SimpleNamespace(
        person_id=p_qq.person_id, relationship="stranger", platform="qq", platform_uid="22222"
    )
    ids, is_bot = await _hints_for(stranger_view, p_acme_stranger.person_id)
    assert p_acme_stranger.person_id not in ids and is_bot is False
    ids, is_bot = await _hints_for(bot_view, p_acme_bot.person_id)
    assert p_acme_bot.person_id in ids and is_bot is True
    ids, is_bot = await _hints_for(qq_view, p_qq.person_id)
    assert p_qq.person_id in ids and is_bot is True

    # 3) compaction：转录里的机器人标记与计数。
    now_ms = int(time.time() * 1000)
    async def _compaction_sees_bot(pid: str) -> tuple[bool, int]:
        _roster, lines, stats = await rt.compaction._collect_diary_scaffolding(
            "acme:group:diary",
            [{
                "msg_id": f"m_{pid}", "person_id": pid, "sender_name": "测试者",
                "content_text": "hi", "created_at": now_ms, "is_self": False,
            }],
        )
        return any("[其他机器人:" in ln for ln in lines), int(stats.get("other_bot_count") or 0)

    assert await _compaction_sees_bot(p_acme_stranger.person_id) == (False, 0)
    assert await _compaction_sees_bot(p_acme_bot.person_id) == (True, 1)
    assert await _compaction_sees_bot(p_qq.person_id) == (True, 1)
    assert await _compaction_sees_bot(p_acme_linked.person_id) == (True, 1)

    # 4) consolidator：_bot_sets 同口径。
    bot_pids, _bot_names = await rt.consolidator._bot_sets()
    assert p_acme_stranger.person_id not in bot_pids
    assert p_acme_bot.person_id in bot_pids
    assert p_qq.person_id in bot_pids
    assert p_acme_linked.person_id in bot_pids
