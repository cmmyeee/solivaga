from __future__ import annotations

import asyncio
from collections import deque
import json
import os
from pathlib import Path
import time
from typing import Any
from app.adapters.qq_onebot.client import QQOneBotAdapter
from app.adapters.napuketto import NapukettoService
from app.adapters.web_chat import WebChatAdapter
from app.channels import (
    BilibiliChannelAdapter,
    ChannelManager,
    QQOneBotChannelAdapter,
    WebChannelAdapter,
)
from app.brain.growth_proposals import GrowthProposalStore
from app.brain.heartflow import HeartFlowEngine
from app.brain.persona_store import PersonaEvolutionStore
from app.brain.autonomy import IntentionStore, register_autonomy_tools
from app.brain.planner import CognitivePlanner
from app.brain.prompt_builder import PromptBuilder
from app.brain.prompt_overrides import DEFAULT_VISION_BATCH_SYSTEM
from app.brain.self_core import SelfCore
from app.config import ConfigManager
from app import runtime_plugins
from app.db.sqlite import Database
from app.guard.content_firewall import ContentFirewall
from app.guard.delivery_guard import DeliveryGuard
from app.guard.rate_limiter import RateLimiter
from app.guard.risk_breaker import RiskBreaker
from app.llm.gateway import LLMGateway
from app.llm.router import BrainModelRouter
from app.llm.usage import UsageTracker
from app.memory.compaction import ContextCompactionEngine
from app.memory.consolidator import MemoryConsolidator
from app.memory.embeddings import MemoryVectorIndex, build_embedding_provider
from app.memory.indexer import MemoryIndexer
from app.memory.person_store import PersonStore
from app.memory.recall import MemoryRecall
from app.memory.self_note_store import SelfNoteStore
from app.memory.vault import MemoryVault
from app.bilibili.auth import BilibiliAuthManager
from app.bilibili.session import BilibiliSession
from app.plugins.bilibili_tools import register_bilibili_tools
from app.plugins.mcp_client import MCPClientManager
from app.plugins.meme_tools import register_meme_tools
from app.plugins.meme_vault import MemeVault
from app.plugins.memewiki import MemeWikiService, register_memewiki_tools
from app.plugins.memory_tools import register_memory_tools
from app.plugins.qq_tools import register_qq_tools
from app.plugins.registry import ToolRegistry
from app.skills import SkillStore, register_skill_tools
from app.plugins.surf_tools import register_surf_tools
from app.plugins.vision_tools import register_vision_tools
from app.sensory.image_cache import ImageCache
from app.sensory.stream_manager import StreamManager
from app.sensory.vision_clean import clean_screenshot_text, clean_vision_description
from app.server.ws_hub import WSHub


# 视觉批量速记系统提示词：单一真相源在 app.brain.prompt_overrides（可在「系统提示词」页热编辑）。
_VISION_BATCH_SYSTEM_PROMPT = DEFAULT_VISION_BATCH_SYSTEM

# Embedding maintenance timing stays in one place so event wakeups remain
# low-priority and coalesce bursts without changing the 15-minute idle cadence.
EMBEDDING_INITIAL_DELAY_SEC = 5.0
EMBEDDING_WAIT_TIMEOUT_SEC = 900.0
EMBEDDING_WAKE_COOLDOWN_SEC = 5.0


class SoulFlowRuntime:
    """Assembles the unified single-ego SoulFlow runtime."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.config = ConfigManager(root_dir, on_change=self.invalidate_hot_sessions)
        data_dir = self.config.data_dir
        data_dir.mkdir(parents=True, exist_ok=True)
        self._qq_engine_launched_by_us: str = ""
        self._qq_autostart_task: asyncio.Task[None] | None = None
        self._embedding_task: asyncio.Task[None] | None = None
        self._embedding_wake = asyncio.Event()

        self.db = Database(data_dir / "brain.sqlite")
        self.ws_hub = WSHub()
        self.logs: deque[dict[str, Any]] = deque(maxlen=300)

        # LLM layer
        self.gateway = LLMGateway()
        self.usage = UsageTracker(self.db)
        self.router = BrainModelRouter(self.config, self.gateway, self.usage)
        self.router.on_llm_call = self._on_llm_call

        # Memory vault & unified 5-layer index
        mem_root = self.config.resolve_path(self.config.app.memory.root_dir)
        self.vault = MemoryVault(mem_root)
        self.persona_store = PersonaEvolutionStore(self.vault)
        from app.brain.self_model import SelfModelStore
        self.self_model = SelfModelStore(
            self.vault,
            proposal_review_required_fn=lambda: bool(self.config.app.growth.proposal_review_required),
            on_change=self.invalidate_hot_sessions,
        )
        self.config.persona_extension_fn = self.persona_store.render_prompt_block
        self.config.voice_style_extension_fn = self.persona_store.render_voice_style_block
        self.persons = PersonStore(self.db, self.vault)
        # V3: single physical event/person pool + optional local/API vectors.
        # Construction is offline: fastembed is imported and weights downloaded only by the
        # background warmup loop, so a cold model never blocks the first chat turn.
        self.embedding_provider = build_embedding_provider(self.config.app.memory, data_dir)
        self.vector_index = MemoryVectorIndex(self.db, self.embedding_provider)
        self.indexer = MemoryIndexer(self.db, vector_index=self.vector_index)
        self.self_notes = SelfNoteStore(self.db, self.vault, max_active=self.config.app.memory.max_active_self_notes)
        self.compaction = ContextCompactionEngine(self.config, self.db, self.vault, self.router, persons=self.persons)
        self.recall = MemoryRecall(self.config, self.persons, self.indexer, self_notes=self.self_notes)
        self.consolidator = MemoryConsolidator(
            self.config,
            self.db,
            self.vault,
            self.persons,
            self.indexer,
            self.router,
            self_notes=self.self_notes,
            persona_store=self.persona_store,
            self_model=self.self_model,
            compaction=self.compaction,
        )

        # Guard layer
        self.firewall = ContentFirewall(self.config)
        self.breaker = RiskBreaker()
        self.limiter = RateLimiter()
        self.guard = DeliveryGuard(self.config, self.breaker, self.limiter)

        # Sensory layer
        self.streams = StreamManager(self.db, self.config)

        # Tool plugins
        self.tools = ToolRegistry()
        self.recent_mentions: dict[str, float] = {}
        self.pending_profile_approvals: dict[str, dict[str, Any]] = {}

        # 视觉角色图鉴：以图搜图无 Key 全废（A010），认脸只能靠外貌速查表 + 外貌词反搜
        from app.plugins.visual_entities import VisualEntityStore

        self.visual_entities = VisualEntityStore(data_dir / "visual_entities", config=self.config)

        # 入站图片短期缓存：让 Planner 同窗直接看近期图，也能用 vision_read 回看老图
        vcfg = self.config.app.plugins.vision
        self.image_cache = ImageCache(
            data_dir / "images",
            max_files=int(vcfg.cache_max_files),
            max_mb=int(vcfg.cache_max_mb),
        )

        # Brain layer
        from app.memory.self_timeline import SelfTimelineStore

        self.self_timeline = SelfTimelineStore(
            self.vault,
            born_date=str(getattr(self.config.app.persona, "born_date", "") or ""),
            owner_name=str(getattr(self.config.app.persona, "owner_name", "") or "主人"),
        )
        self.self_core = SelfCore(self.db)
        self.meme_vault = MemeVault(data_dir / "memes", config=self.config)
        self.prompt_builder = PromptBuilder(
            self.config,
            image_cache=self.image_cache,
            visual_entities=self.visual_entities,
            self_timeline=self.self_timeline,
            self_model=self.self_model,
            meme_vault=self.meme_vault,
        )
        self.planner = CognitivePlanner(self.config, self.router, self.tools)
        self.bili_auth = BilibiliAuthManager(self.config, data_dir / "bilibili_account.json")
        self.bilibili_session = BilibiliSession(self.config, self.bili_auth)
        self.memewiki = MemeWikiService(self.config, data_dir / "memewiki")
        self.intentions = IntentionStore(mem_root)

        # Channels / Adapters (Solivaga Multi-Platform Hub)
        self.napuketto = NapukettoService(self.config)
        self.qq_adapter = QQOneBotAdapter(
            self.config,
            self.firewall,
            self.breaker,
            on_event=self._on_incoming_event,
            on_status=self._on_onebot_status,
            on_log=self.add_log,
            vision_describe=self._describe_chat_image,
            vision_describe_batch=self._describe_chat_images_batch,
            meme_vault=self.meme_vault,
            image_cache=self.image_cache,
        )
        self.image_cache.set_summary_requester(self.qq_adapter.request_image_summary)
        self.channels = ChannelManager(
            db=self.db,
            on_log=self.add_log,
            broadcast=self.ws_hub.broadcast,
            guard=self.guard,
            on_draft_sent=self._on_outbox_draft_sent,
        )
        self.web_channel = WebChannelAdapter()
        self.qq_channel = QQOneBotChannelAdapter(self.config, self.qq_adapter)
        self.bilibili_channel = BilibiliChannelAdapter(
            self.config,
            self.bili_auth,
            self.db,
            session=self.bilibili_session,
            on_event=self._on_incoming_event,
            on_log=self.add_log,
        )
        self.channels.register(self.web_channel)
        self.channels.register(self.qq_channel)
        self.channels.register(self.bilibili_channel)

        # Phase 2: 受控成长提案箱 (PR 模式) + 按需加载 SKILL.md 软技能库 + 标准 MCP Client
        self.growth_proposals = GrowthProposalStore(
            self.db,
            self.config,
            router=self.router,
            persons=self.persons,
            on_log=self.add_log,
            broadcast=self.ws_hub.broadcast,
        )
        self.consolidator.proposal_store = self.growth_proposals
        self.skill_store = SkillStore(
            data_dir / "skills", db=self.db, config=self.config, on_change=self.invalidate_hot_sessions
        )
        self.mcp_manager = MCPClientManager(
            self.config,
            self.tools,
            firewall=self.firewall,
            on_log=self.add_log,
        )

        self.heartflow = HeartFlowEngine(
            config=self.config,
            self_core=self.self_core,
            streams=self.streams,
            persons=self.persons,
            recall=self.recall,
            prompt_builder=self.prompt_builder,
            planner=self.planner,
            consolidator=self.consolidator,
            firewall=self.firewall,
            guard=self.guard,
            send_handlers=self.channels.send_handlers_map(),
            meme_handlers=self.channels.meme_handlers_map(),
            react_handlers={"qq": self.qq_adapter.react_message},
            meme_vault=self.meme_vault,
            memewiki=self.memewiki,
            intentions=self.intentions,
            compaction=self.compaction,
            broadcast=self.ws_hub.broadcast,
            recent_mentions=self.recent_mentions,
            image_cache=self.image_cache,
            self_model=self.self_model,
            self_notes=self.self_notes,
            persona_store=self.persona_store,
            channel_manager=self.channels,
            proposal_store=self.growth_proposals,
            skill_store=self.skill_store,
            on_log=self.add_log,
            on_memories_written=self.request_embedding_maintenance,
        )

        # Register tools
        register_memory_tools(
            self.tools,
            config=self.config,
            vault=self.vault,
            indexer=self.indexer,
            self_notes=self.self_notes,
            persons=self.persons,
            persona_store=self.persona_store,
            self_timeline=self.self_timeline,
            self_model=self.self_model,
            proposal_store=self.growth_proposals,
            compaction=self.compaction,
            get_onebot=lambda: self.qq_adapter,
            firewall=self.firewall,
            router=self.router,
            intentions=self.intentions,
            on_memory_mutated=lambda ids, stream_id="", reason="memory_mutated": (
                self.heartflow.hot_sessions.invalidate_if_contains_memory(
                    ids, stream_id=stream_id, reason=reason
                )
                if getattr(self, "heartflow", None) is not None
                else 0
            ),
        )
        self.vision_reader = register_vision_tools(
            self.tools,
            config=self.config,
            cache=self.image_cache,
            router=self.router,
        )
        register_qq_tools(
            self.tools,
            config=self.config,
            firewall=self.firewall,
            get_onebot=lambda: self.qq_adapter,
            recent_mentions=self.recent_mentions,
            pending_approvals=self.pending_profile_approvals,
            persons=self.persons,
            image_cache=self.image_cache,
            vision_reader=self.vision_reader,
            router=self.router,
            guard=self.guard,
        )
        register_surf_tools(
            self.tools,
            config=self.config,
            firewall=self.firewall,
            image_cache=self.image_cache,
        )
        self._stop_bili_watchers = register_bilibili_tools(
            self.tools,
            config=self.config,
            auth_manager=self.bili_auth,
            session=self.bilibili_session,
            router=self.router,
            on_watch_complete=self.heartflow.on_bili_watch_finished,
        )
        register_meme_tools(self.tools, config=self.config, vault=self.meme_vault)
        register_memewiki_tools(self.tools, config=self.config, service=self.memewiki)
        register_autonomy_tools(self.tools, config=self.config, intentions=self.intentions)
        register_skill_tools(
            self.tools,
            config=self.config,
            skill_store=self.skill_store,
            proposal_store=self.growth_proposals,
        )

        # Semi-hot-pluggable external plugins directory (<data_root>/plugins)
        self.external_plugins = runtime_plugins.build_external_plugin_manager(self)

    async def register_external_channel(self, adapter: Any) -> None:
        await runtime_plugins.register_external_channel(self, adapter)

    async def unregister_external_channel(self, platform_id: str) -> None:
        await runtime_plugins.unregister_external_channel(self, platform_id)

    def _ocr_image_bytes(self, image_bytes: bytes, *, skip_top_ratio: float = 0.0) -> str:
        """本机 Windows OCR：截图正文用它比视觉模型准得多（零 token、逐字、不会编）。

        skip_top_ratio>0 时按行坐标丢掉图片最顶部那条（手机状态栏：时间/电量/信号），
        这样不必写关键词黑名单，靠几何位置就能把界面噪声挡在外面。
        """
        import io as _io
        import tempfile
        from pathlib import Path as _Path

        tmp: _Path | None = None
        try:
            from PIL import Image as _Image

            from app.sensory.ocr import (
                _run_windows_ocr_sync,
                _run_windows_ocr_words_sync,
            )

            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp = _Path(tf.name)
            img_h = 0
            with _Image.open(_io.BytesIO(image_bytes)) as im:
                img_h = int(im.size[1] or 0)
                im.convert("RGB").save(tmp, format="PNG")
            # Windows OCR 常把整屏并成一行，所以按**词**的 y 坐标过滤顶部状态栏，并剔除半高图标/截断乱码行。
            words = _run_windows_ocr_words_sync(tmp)
            if words:
                from app.sensory.vision_clean import filter_ocr_words_to_text

                return filter_ocr_words_to_text(words, img_height=img_h, skip_top_ratio=skip_top_ratio)
            return _run_windows_ocr_sync(tmp)
        except Exception:
            return ""
        finally:
            try:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
            except Exception:
                pass

    async def _describe_tall_screenshot(self, image_bytes: bytes) -> str:
        """整屏长截图：直接走本机 OCR 抄字，比让视觉模型读整屏准得多也便宜得多。

        1440x3200 的手机整屏截图压到 1536 长边只剩 48%，正文行高十几像素，视觉模型会直接丢掉
        正文、只描述中间那张表情包（2026-11-30 群里 QQ空间 那张就是这么错的）。OCR 逐字识别，
        顶部状态栏按行坐标剔掉，出来的就是「谁: 说了什么」的原文。
        """
        from app.sensory.vision_clean import clean_ocr_text, clean_screenshot_text

        if not bool(getattr(self.config.app.plugins.vision, "screenshot_ocr", True)):
            return ""
        # 最顶上那条状态栏按坐标丢掉；剩下的就是正文。
        ocr_raw = await asyncio.to_thread(self._ocr_image_bytes, image_bytes, skip_top_ratio=0.045)
        ocr_txt = clean_ocr_text(ocr_raw, limit=900)
        if len(ocr_txt) < 60:
            return ""
        # 不再让模型「整理」这一步：实测这类长文整理会把 max_tokens 全花在推理上、正文返回空，
        # 既慢又不稳。OCR 原文本身就是逐字转录，按行整理成「谁: 说了什么」的连续一段就够了。
        return clean_screenshot_text(ocr_txt, limit=600)

    def _is_tall_screenshot(self, image_bytes: bytes, frames: int = 1) -> bool:
        """整屏长截图判定：纯几何（够高够长、不是动图），不猜内容、不认关键词。"""
        try:
            if int(frames or 1) > 1:
                return False
            import io as _io

            from PIL import Image as _Image

            with _Image.open(_io.BytesIO(image_bytes)) as im:
                w, h = im.size
        except Exception:
            return False
        if not w or not h or w < 320:
            return False
        aspect = float(getattr(self.config.app.plugins.vision, "tall_aspect", 1.9) or 1.9)
        return (h / float(w)) >= aspect and h >= 1400

    async def _describe_chat_image(self, image_bytes: bytes, mime: str, summary: str = "") -> str:
        if self.router.is_ready("vision"):
            role = "vision"
        elif self.router.is_ready("planner") and (
            not hasattr(self.router, "supports_vision") or self.router.supports_vision("planner")
        ):
            role = "planner"
        else:
            role = ""
        if not role:
            return f"未配置可用的视觉理解模型{f' ({summary})' if summary else ''}"

        import base64
        from app.plugins.vision_tools import _prepare_image_with_meta, probe_media_meta, strip_storyboard_jargon

        # 首轮只求快而便宜：按配置的最长边压一遍；如果是 GIF 动图（>1 帧），自动抽取 6 帧关键帧网格
        edge = max(480, int(self.config.app.plugins.vision.first_pass_edge_px or 1536))
        media_kind, probed_frames, dur_sec = probe_media_meta(image_bytes, mime or "")
        tall_shot = self._is_tall_screenshot(image_bytes, probed_frames)
        if tall_shot:
            # 整屏长截图先走本机 OCR：逐字准、零 token、不会编。OCR 拿不到东西（截图里没有字/没装 OCR）
            # 才退回视觉模型，那时也按更高的长边送（1536 会把正文压到十几像素高，读不出来）。
            shot_desc = await self._describe_tall_screenshot(image_bytes)
            if shot_desc:
                return shot_desc
            edge = max(edge, int(getattr(self.config.app.plugins.vision, "tall_edge_px", 2560) or 2560))
        prepared, out_mime, is_anim, total_frames = _prepare_image_with_meta(image_bytes, max_edge=edge, prefer_jpeg=True)
        total_frames = max(int(total_frames or 1), int(probed_frames or 1))
        b64 = base64.b64encode(prepared).decode("ascii")

        hint_parts = []
        if tall_shot:
            hint_parts.append("这是整屏长截图")
        if summary:
            hint_parts.append(f"QQ原图备注：{summary}")
        if is_anim:
            dur_note = f"、循环时长约 {dur_sec:.1f} 秒" if dur_sec > 0 else ""
            kind_lbl = "短视频" if media_kind == "video" else f"共 {total_frames} 帧的循环 GIF 动图"
            hint_parts.append(f"这是单张{kind_lbl}{dur_note}，为了看清动态变化才按时间展开为 6 格关键帧")
        hint = f"（{'；'.join(hint_parts)}）" if hint_parts else ""
        anim_rule = (
            "真人在聊天里看到的是一张连续播放的动图/视频，请直接描述它在做什么连续动作或循环变化（例如不停点头、背景循环换色、快速鬼畜抖动），"
            "严禁在描述里写出「#1到#6」「第1格」「六宫格」「拼图」这类抽帧术语；"
            if is_anim
            else ""
        )
        # 角色/梗图识别已改由 DeepSeek 官方搜图 (`search_image`) 按需完成，首轮看图不再注入静态角色图鉴噪音
        cheat_block = ""
        from app.brain.prompt_overrides import DEFAULT_VISION_FIRST_PASS, safe_render
        from app.llm.router import llm_stage

        vision_tpl = (
            self.config.get_prompt("vision_first_pass", DEFAULT_VISION_FIRST_PASS)
            if hasattr(self.config, "get_prompt")
            else DEFAULT_VISION_FIRST_PASS
        )
        # 截图模式：caption 的写法（25~90 字一句画面描述）对文字截图是错的——模型会去描述最显眼的
        # 那张表情包、把整页正文丢掉。规则写在代码里而不是可覆盖的提示词里，保证一定生效。
        shot_rule = ""
        if tall_shot and not is_anim:
            shot_rule = (
                "\n这张图是整屏长截图（聊天记录 / 帖子评论区 / 网页 / 文档这类），主体是文字而不是画面：\n"
                "1) 先用一句话说清这是哪儿的什么内容（谁发的什么帖、什么页面、大概什么事）；\n"
                "2) 再从上到下把关键文字抄下来，尽量保留「谁: 说了什么」的原样，事件经过、时间、数字、结论不许漏；\n"
                "3) 状态栏（时间/电量/信号/图标）、按钮、输入框这类界面元素一律忽略，表情包和头像不用描述；\n"
                "4) 看不清的字写「…」，别猜也别编，不要总结氛围或分析笑点。"
            )
        prompt_txt = safe_render(
            vision_tpl,
            cheat_block=cheat_block,
            media_label=("动图/视频关键帧" if is_anim else ("长截图" if tall_shot else "图片/表情包")),
            hint=hint,
            anim_rule=anim_rule,
        ) + shot_rule
        raw = ""
        last_exc: Exception | None = None
        raw_ve = str(getattr(self.config.app.plugins.vision, "reasoning_effort", "high") or "").strip().lower()
        v_effort: str | None = raw_ve if raw_ve in ("none", "low", "high", "max") else None
        for attempt in range(2):
            try:
                cur_effort = "none" if attempt > 0 else v_effort
                cur_max = 800 if attempt > 0 else 4096
                with llm_stage("vision_first_pass"):
                    resp = await self.router.complete(
                        role,
                        [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt_txt},
                                    {"type": "image_url", "image_url": {"url": f"data:{out_mime};base64,{b64}"}},
                                ],
                            }
                        ],
                        temperature=0.1,
                        max_tokens=cur_max,
                        reasoning_effort=cur_effort,
                    )
                raw = str(resp.content or "").strip()
                if raw:
                    break
                # 严禁把 reasoning_content 当成画面描述：思考吃满 max_tokens 导致正文为空时，
                # 下一拍自动关闭思考（reasoning_effort="none"）直出简短描述，防止思考链污染图库/表情库。
                if attempt == 0:
                    self.add_log(
                        "warn",
                        "onebot",
                        "图片视觉首轮思考耗尽未出正文，自动降为无思考模式重试",
                    )
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(0.35)
                    continue
                raise
        if not raw and last_exc is not None:
            raise last_exc
        # 文字截图要保留「谁: 说了什么」的行结构（clean_vision_description 会把标签剥掉拼成一句）
        if tall_shot and not is_anim:
            desc = clean_screenshot_text(raw, limit=360)
        else:
            desc = clean_vision_description(raw, limit=130)
        if is_anim and desc:
            desc = strip_storyboard_jargon(desc)
        if is_anim and desc and not desc.startswith(("【GIF", "【动图", "【视频")):
            if media_kind == "video":
                desc = f"【视频{f'·{dur_sec:.1f}秒' if dur_sec > 0 else ''}】{desc}"
            else:
                dur_tag = f"·{dur_sec:.1f}秒" if dur_sec > 0 else ""
                desc = f"【GIF动图·{total_frames}帧{dur_tag}】{desc}"
        if not desc and raw:
            self.add_log(
                "warn",
                "onebot",
                f"图片视觉模型只返回了推理过程/噪声，已丢弃（前60字：{raw[:60]}）",
            )
        return desc

    async def _describe_chat_images_batch(self, jobs: list[dict[str, Any]]) -> dict[str, str]:
        """Background-only multi-image first-pass summary with a stable system prefix."""
        if not isinstance(jobs, list) or not jobs:
            return {}
        role = ""
        try:
            if self.router.is_ready("vision"):
                role = "vision"
            elif self.router.is_ready("planner") and (
                not hasattr(self.router, "supports_vision") or self.router.supports_vision("planner")
            ):
                role = "planner"
        except Exception:
            role = ""
        if not role:
            return {}

        import base64
        from app.plugins.vision_tools import _prepare_image_with_meta, probe_media_meta

        edge = max(480, int(self.config.app.plugins.vision.first_pass_edge_px or 1536))
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": "请分别总结以下图片，严格按编号返回 JSON。"},
        ]
        included: list[tuple[int, str]] = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            iid = str(job.get("image_id") or "").strip()
            raw = job.get("raw") or b""
            if not iid or not isinstance(raw, (bytes, bytearray)) or not raw:
                continue
            mime = str(job.get("mime") or "image/jpeg")
            try:
                media_kind, frames, _duration = probe_media_meta(bytes(raw), mime)
                if media_kind in ("gif", "webp_anim", "video") or int(frames or 1) > 1:
                    continue
                if self._is_tall_screenshot(bytes(raw), int(frames or 1)):
                    continue
                prepared, out_mime, is_anim, total_frames = _prepare_image_with_meta(
                    bytes(raw), max_edge=edge, prefer_jpeg=True,
                )
                if is_anim or int(total_frames or 1) > 1:
                    continue
            except Exception:
                continue
            index = len(included) + 1
            hint = " ".join(str(job.get("qq_summary") or "").split())[:40]
            label = f"\n【图片 {index}】" + (f" QQ原图备注：{hint}" if hint else "")
            parts.append({"type": "text", "text": label})
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{out_mime};base64,{base64.b64encode(prepared).decode('ascii')}"},
            })
            included.append((index, iid))
        if not included:
            return {}
        count = len(included)
        parts.append({"type": "text", "text": f"\n请按编号返回 {count} 个结果；只输出 JSON 对象。"})
        _vision_sys = (
            self.config.get_prompt("vision_batch_system", _VISION_BATCH_SYSTEM_PROMPT)
            if hasattr(self.config, "get_prompt")
            else _VISION_BATCH_SYSTEM_PROMPT
        )
        messages = [
            {"role": "system", "content": _vision_sys},
            {"role": "user", "content": parts},
        ]
        raw_effort = str(getattr(self.config.app.plugins.vision, "reasoning_effort", "high") or "").strip().lower()
        v_effort: str | None = raw_effort if raw_effort in ("none", "low", "high", "max") else None
        from app.llm.router import llm_stage

        for attempt in range(2):
            try:
                with llm_stage("vision_first_pass"):
                    resp = await self.router.complete(
                        role,
                        messages,
                        temperature=0.1,
                        max_tokens=min(8192, 1024 * count + 512),
                        reasoning_effort=("none" if attempt else v_effort),
                    )
            except Exception:
                if attempt == 0:
                    continue
                return {}
            parsed = self._parse_vision_batch_json(str(resp.content or ""), count)
            if parsed:
                return {iid: parsed[str(index)] for index, iid in included if str(index) in parsed}
        return {}

    @staticmethod
    def _parse_vision_batch_json(raw: str, expected: int) -> dict[str, str]:
        text = str(raw or "").strip()
        if text.startswith("```"):
            code_lines = text.splitlines()
            if code_lines and code_lines[0].strip().startswith("```"):
                code_lines = code_lines[1:]
            if code_lines and code_lines[-1].strip() == "```":
                code_lines = code_lines[:-1]
            text = "\n".join(code_lines).strip()
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            payload = json.loads(text[start:end + 1])
        except Exception:
            return {}
        if not isinstance(payload, dict):
            return {}
        out: dict[str, str] = {}
        for index in range(1, expected + 1):
            value = payload.get(str(index))
            if value is None:
                value = payload.get(f"图片{index}")
            if value is None:
                value = payload.get(f"图{index}")
            if isinstance(value, str):
                clean = clean_vision_description(value, limit=130)
                if clean:
                    out[str(index)] = clean
        return out

    async def _send_from_plugin(self, stream_id: str, text: str, reply_to_msg_id: str = "") -> dict[str, Any]:
        return await runtime_plugins.send_from_plugin(self, stream_id, text, reply_to_msg_id)

    async def _send_media_from_plugin(
        self,
        stream_id: str,
        media_bytes: bytes,
        *,
        kind: str = "image",
        filename: str = "",
        mime: str = "",
        reply_to_msg_id: str = "",
        summary: str = "",
        tool_context: Any = None,
    ) -> dict[str, Any]:
        """Plugin media bridge with turn-aware delivery-guard accounting."""
        return await runtime_plugins.send_media_from_plugin(
            self,
            stream_id,
            media_bytes,
            kind=kind,
            filename=filename,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
            tool_context=tool_context,
        )

    async def _on_incoming_event(self, ev: Any) -> None:
        await runtime_plugins.on_incoming_event(self, ev)

    async def _on_onebot_status(self, status: dict[str, Any]) -> None:
        await self.ws_hub.broadcast("onebot_status", status)

    async def start(self) -> None:
        await self.db.connect()
        if (
            self.embedding_provider is not None
            and self._embedding_task is None
            and os.environ.get("SOULFLOW_DISABLE_EMBEDDING_WARMUP", "") != "1"
        ):
            self._embedding_task = asyncio.create_task(self._embedding_maintenance_loop())
        await self.self_core.load()
        try:
            self.self_timeline.ensure_born_milestone()
            planner_p = self.router.resolve_provider("planner")
            if planner_p and getattr(planner_p, "model", ""):
                self.self_timeline.record_model_if_changed(str(planner_p.model))
        except Exception:
            pass
        try:
            await self.self_model.ensure_bootstrapped(
                persona_store=self.persona_store,
                self_notes=self.self_notes,
                self_timeline=self.self_timeline,
                force=False,
            )
        except Exception:
            pass
        await self.streams.ensure_stream(
            WebChatAdapter.STREAM_ID,
            platform="web",
            chat_type="web",
            chat_name="网页控制台直聊",
        )
        # Sync paused flag from config if set
        if self.config.app.guard.paused_speaking != self.self_core.state.paused_speaking:
            await self.self_core.set_paused(self.config.app.guard.paused_speaking)
        await self.heartflow.start()
        if self.config.app.onebot.enabled:
            if (
                os.environ.get("SOULFLOW_DESKTOP") == "1"
                and os.environ.get("SOULFLOW_DISABLE_QQ_ENGINE_AUTOSTART", "") != "1"
            ):
                mode = self.active_qq_engine_mode()
                if mode == "napuketto":
                    npk_cfg = self.config.app.plugins.napuketto
                    if bool(getattr(npk_cfg, "manage_lifecycle", True)):
                        # Always run unified startup reconciler in managed Napuketto mode:
                        # - If already running with stale toml/patch (e.g. after hot-update), auto-reloads seamlessly;
                        # - If stopped and auto_start is enabled, launches automatically inside Solivaga's process tree.
                        self._qq_autostart_task = asyncio.create_task(self._autostart_qq_engine_if_needed("napuketto"))
            await self.qq_adapter.start()
        if self.config.app.channels.bilibili.enabled:
            await self.bilibili_channel.start()
        if self.config.app.mcp.enabled and self.config.app.mcp.servers:
            await self.mcp_manager.start_all()
        await self.external_plugins.scan_and_load_all()

    async def _embedding_maintenance_loop(self) -> None:
        """Low-priority warmup + full incremental backfill; any failure degrades to FTS5."""
        # Brief initial delay so startup/chat and short-lived test runtimes are untouched.
        await asyncio.sleep(EMBEDDING_INITIAL_DELAY_SEC)
        while True:
            provider = self.embedding_provider
            vi = self.vector_index
            try:
                if provider is not None and vi is not None:
                    if getattr(provider, "is_ready", True) is False:
                        warmup = getattr(provider, "warmup", None)
                        if warmup is not None:
                            ok = await asyncio.wait_for(warmup(), timeout=180.0)
                            if not ok:
                                self.add_log("info", "memory", "本地向量模型未就绪，继续使用 FTS5 检索")
                                await asyncio.sleep(300)
                                continue
                    total_added = 0
                    for _ in range(25):
                        added = await vi.backfill_missing(batch_size=32, max_items=200)
                        total_added += added
                        if added < 200:
                            break
                        await asyncio.sleep(1.0)
                    if total_added:
                        await vi.refresh()
                        self.add_log("info", "memory", f"向量索引已补算 {total_added} 条")
                    unload = getattr(provider, "maybe_unload_idle", None)
                    if callable(unload) and unload():
                        self.add_log("info", "memory", "本地向量模型闲置，已释放内存")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.add_log("debug", "memory", f"向量维护跳过：{type(exc).__name__}")
            try:
                await asyncio.wait_for(
                    self._embedding_wake.wait(), timeout=EMBEDDING_WAIT_TIMEOUT_SEC
                )
            except asyncio.TimeoutError:
                continue
            # Event 只负责从长睡眠中唤醒；清掉标记并冷却 5 秒，合并同批写入。
            self._embedding_wake.clear()
            await asyncio.sleep(EMBEDDING_WAKE_COOLDOWN_SEC)
            self._embedding_wake.clear()

    def request_embedding_maintenance(self) -> None:
        """Non-blocking, idempotent wakeup for the embedding maintenance loop."""
        if self.embedding_provider is None:
            return
        if os.environ.get("SOULFLOW_DISABLE_EMBEDDING_WARMUP", "") == "1":
            return
        self._embedding_wake.set()

    def invalidate_hot_sessions(self, reason: str = "") -> int:
        """Central hook for stores whose mutation invalidates static prompt prefixes."""
        hot = getattr(getattr(self, "heartflow", None), "hot_sessions", None)
        if hot is None:
            return 0
        try:
            return int(hot.invalidate_all(reason=reason) or 0)
        except Exception:
            return 0

    async def _on_outbox_draft_sent(self, draft: Any, final_text: str, receipt: Any) -> None:
        """审阅箱草稿放行后的通用回写：自身消息落库 + 失效该窗口 HotSession。

        任何一步失败都不影响「已真实发出」的结论（由 ChannelManager 的 try/except 兜底）。
        """
        try:
            if str(getattr(draft, "chat_type", "")) not in ("group", "private"):
                return
            hf = getattr(self, "heartflow", None)
            if hf is None:
                return
            stream = await self.streams.get_stream(draft.stream_id)
            if stream is None:
                return
            msg_id = str(getattr(receipt, "message_id", "") or "") or f"self_draft_{draft.draft_id}"
            await hf._record_self_message(
                stream,
                final_text,
                msg_id=msg_id,
                raw_meta={"approved_from_outbox": True},
            )
            hot = getattr(hf, "hot_sessions", None)
            if hot is not None:
                hot.invalidate(draft.stream_id, reason="outbox_draft_sent")
        except Exception as exc:
            self.add_log("warning", "channels", f"审阅放行后自我消息回写失败（不影响已发出）: {type(exc).__name__}: {exc}")

    def active_qq_engine_mode(self) -> str:
        mode = str(getattr(self.config.app.onebot, "engine_mode", "napuketto") or "napuketto").strip().lower()
        return mode if mode in ("napuketto", "external") else "napuketto"

    def active_qq_engine(self) -> NapukettoService | None:
        mode = self.active_qq_engine_mode()
        if mode == "napuketto":
            return self.napuketto
        return None

    _AUTOSTART_RETRY_DELAYS: tuple[float, ...] = (5.0, 12.0)
    _BOOT_SETTLE_POLLS: tuple[int, float] = (5, 2.0)

    async def _nudge_qq_adapter_after_engine_ready(self) -> None:
        """Immediately reconnect OneBot WS once the local QQ engine comes online (skip exponential backoff)."""
        if not self.config.app.onebot.enabled:
            return
        if getattr(self.qq_adapter, "online", False):
            return
        try:
            await self.qq_adapter.stop()
            await self.qq_adapter.start()
        except Exception:
            pass

    async def _autostart_qq_engine_if_needed(self, mode: str) -> None:
        """Desktop-mode unified manager: launch, recover, or hot-reconcile the built-in QQ engine inside Solivaga."""
        mode = "napuketto"
        label = "内置 QQ 引擎 (Napuketto)"
        engine = self.napuketto
        try:
            info = await engine.detect_async()
            if not info.get("installed"):
                self.add_log("info", mode, f"桌面自动启动跳过：未检测到 {label} 安装目录")
                return
            if mode == "napuketto" and (not info.get("node_ok") or not info.get("qq_uin_valid")):
                self.add_log("info", mode, "桌面自动启动跳过：请先填好 Bot QQ 号")
                return

            force_recover_zombie = False
            if info.get("engine_online") or info.get("serve_alive"):
                # Adopt lifecycle ownership so quitting Solivaga cleanly stops the engine too.
                self._qq_engine_launched_by_us = mode
                if mode == "napuketto" and hasattr(self.napuketto, "needs_reconcile"):
                    drifted, reason = await asyncio.to_thread(self.napuketto.needs_reconcile)
                    if drifted:
                        self.add_log("info", mode, f"检测到{reason}，正在自动重载{label}使其立即生效...")
                        res = await self.napuketto.launch_async(stop_desktop_qq=False)
                        if res.get("ok"):
                            phase = "等待扫码" if res.get("qr_needed") else "已在线"
                            self.add_log("info", mode, f"{label}已自动重载（{phase}）")
                            if not res.get("qr_needed"):
                                await self._nudge_qq_adapter_after_engine_ready()
                        return
                # If serve_alive is True but OneBot isn't online and no QR is available, wait briefly
                # for initialization to settle; if still stuck/zombie, fall through to clean relaunch.
                if not info.get("engine_online") and not info.get("qr_available"):
                    polls, interval = self._BOOT_SETTLE_POLLS
                    settled = False
                    for _ in range(max(1, int(polls))):
                        await asyncio.sleep(max(0.0, float(interval)))
                        info = await engine.detect_async()
                        if info.get("engine_online") or info.get("qr_available") or not info.get("serve_alive"):
                            settled = True
                            break
                    if not settled and info.get("serve_alive") and not info.get("engine_online") and not info.get("qr_available"):
                        force_recover_zombie = True
                        self.add_log("warn", mode, f"检测到{label}进程启动卡住，正在自动重启恢复...")
                if not force_recover_zombie and (info.get("engine_online") or info.get("qr_available")):
                    self.add_log("info", mode, f"检测到{label}已在运行，已自动接管连接")
                    if info.get("engine_online"):
                        await self._nudge_qq_adapter_after_engine_ready()
                    return

            if not force_recover_zombie and mode == "napuketto" and not bool(getattr(self.config.app.plugins.napuketto, "auto_start", True)):
                self.add_log("info", mode, f"桌面自动启动跳过：已关闭「随软件启动自动拉起」（可在 QQ 设置中开启）")
                return

            retry_delays = tuple(self._AUTOSTART_RETRY_DELAYS)
            total_attempts = 1 + len(retry_delays)
            for attempt in range(total_attempts):
                if attempt == 0:
                    self.add_log("info", mode, f"正在后台启动{label}...")
                try:
                    res = await engine.launch_async(stop_desktop_qq=False)
                    if res.get("ok"):
                        self._qq_engine_launched_by_us = mode
                        phase = "等待扫码" if res.get("qr_needed") else "已在线"
                        self.add_log("info", mode, f"{label}已启动（{phase}）")
                        if not res.get("qr_needed"):
                            await self._nudge_qq_adapter_after_engine_ready()
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if attempt < len(retry_delays):
                        delay = retry_delays[attempt]
                        self.add_log(
                            "warn",
                            mode,
                            f"自动拉起{label}第 {attempt + 1} 次未就绪（{int(delay)}s 后重试）: {exc}",
                        )
                        await asyncio.sleep(max(0.0, float(delay)))
                        continue
                    self.add_log("warn", mode, f"自动拉起{label}失败（可在通道页点击启动）: {exc}")
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.add_log("warn", mode, f"自动拉起{label}失败（可在通道页点击启动）: {exc}")

    async def stop(self) -> None:
        if self._embedding_task is not None and not self._embedding_task.done():
            self._embedding_task.cancel()
            try:
                await self._embedding_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._embedding_task = None
        if self._qq_autostart_task is not None and not self._qq_autostart_task.done():
            self._qq_autostart_task.cancel()
            try:
                await self._qq_autostart_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self.external_plugins.unload_all()
        await self.mcp_manager.stop_all()
        if getattr(self, "_stop_bili_watchers", None) is not None:
            await self._stop_bili_watchers()
        await self.bilibili_channel.stop()
        await self.qq_adapter.stop()
        await self.heartflow.stop()
        await self.gateway.close()
        await self.db.close()
        launched_mode = self._qq_engine_launched_by_us
        owns_napuketto = bool(getattr(self.napuketto, "has_owned_process", lambda: False)())
        should_stop_engine = bool(launched_mode) or owns_napuketto
        if should_stop_engine:
            target_mode = launched_mode or ("napuketto" if owns_napuketto else self.active_qq_engine_mode())
            if target_mode == "napuketto" and bool(getattr(self.config.app.plugins.napuketto, "manage_lifecycle", True)):
                try:
                    await self.napuketto.stop_async()
                except Exception:
                    pass
        elif owns_napuketto and hasattr(self.napuketto, "detach_owned_process"):
            self.napuketto.detach_owned_process()

    def _on_llm_call(self, summary: dict[str, Any]) -> None:
        try:
            loop = asyncio.get_running_loop()
            if not hasattr(self, "_ws_tasks"):
                self._ws_tasks: set[asyncio.Task[Any]] = set()
            task = loop.create_task(self.ws_hub.broadcast("llm_call", summary))
            self._ws_tasks.add(task)
            task.add_done_callback(self._ws_tasks.discard)
        except Exception:
            pass

    def add_log(self, level: str, category: str, message: str) -> None:
        self.logs.append(
            {
                "ts": int(time.time() * 1000),
                "level": level,
                "category": category,
                "message": str(message)[:300],
            }
        )

    def approve_profile_lookup(self, approval_id: str) -> bool:
        clean = str(approval_id or "").strip()
        if not clean:
            return False
        item = self.pending_profile_approvals.pop(clean, None)
        if not isinstance(item, dict):
            return False
        target_uid = str(item.get("target_uid") or "").strip()
        if not target_uid:
            return False
        self.recent_mentions[target_uid] = time.time() + 900.0
        return True

    def reject_profile_lookup(self, uid: str) -> bool:
        """Drop a pending lookup request without granting the 15-minute approval window."""
        clean = str(uid or "").strip()
        if not clean:
            return False
        return self.pending_profile_approvals.pop(clean, None) is not None


# 品牌平滑兼容别名（Solivaga Multi-Platform Living Agent）
SolivagaRuntime = SoulFlowRuntime
