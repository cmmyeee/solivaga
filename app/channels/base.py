"""通道抽象接口、能力声明与薄面具配置（借鉴 AstrBot PlatformMetadata + Solivaga 四档信任域）。"""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from app.schemas import DeliveryReceipt


class ChannelStatus(str, Enum):
    """统一的通道运行状态枚举。"""

    DISABLED = "disabled"
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    ERROR = "error"


@dataclass(frozen=True)
class ChannelCapabilities:
    """通道能力元数据：核心主脑只看能力位，不再硬编码判断 `platform == "qq"`。"""

    supports_dm: bool = True
    supports_group: bool = False
    supports_public_thread: bool = False
    supports_proactive: bool = False        # 是否允许主动冒泡/发起对话
    supports_multi_bubble: bool = True      # 是否适合拆成多条气泡连续发出
    supports_quote_reply: bool = False      # 是否支持原生引用框回复
    supports_image_in: bool = False
    supports_image_out: bool = False
    supports_voice_in: bool = False
    supports_voice_out: bool = False
    supports_video_out: bool = False
    supports_file_out: bool = False
    supports_meme: bool = False
    supports_typing: bool = False           # 是否支持“对方正在输入…”态
    supports_qr_login: bool = False         # WebUI 是否提供扫码登录面板
    requires_context_token: bool = False    # 如微信 iLink 需原样回传 context_token
    default_hot_session: bool = True        # public_thread 通道关闭长期 HotSession
    max_reply_chars: int = 800              # 单条回复建议上限


@dataclass
class ChannelModeProfile:
    """挂载在通道上的极薄场合适配提示（只约束场合分寸与篇幅，不改核心性格底色）。"""

    tier_default: str = "group_social"      # owner_private | trusted_dm | group_social | public_square
    style_hint: str = ""
    review_before_send: bool = False        # True 时出站先进入 WebUI 审阅箱


@dataclass
class SendTarget:
    """统一出站投递目标描述。"""

    stream_id: str
    reply_to_msg_id: str = ""
    mention_uid: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboxDraft:
    """外发草稿审阅箱中的一条待发/已发/已弃草稿。"""

    draft_id: str
    platform: str
    stream_id: str
    chat_type: str
    target_meta: dict[str, Any]
    draft_text: str
    edited_text: str = ""
    status: str = "pending"                 # pending | sent | discarded | failed
    error: str = ""
    external_msg_id: str = ""
    trace_id: str = ""
    created_at: int = 0
    updated_at: int = 0
    sent_at: int = 0

    def effective_text(self) -> str:
        return (self.edited_text or self.draft_text or "").strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "draft_id": self.draft_id,
            "platform": self.platform,
            "stream_id": self.stream_id,
            "chat_type": self.chat_type,
            "target_meta": dict(self.target_meta or {}),
            "draft_text": self.draft_text,
            "edited_text": self.edited_text,
            "effective_text": self.effective_text(),
            "status": self.status,
            "error": self.error,
            "external_msg_id": self.external_msg_id,
            "trace_id": self.trace_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "sent_at": self.sent_at,
        }


class ChannelAdapter(abc.ABC):
    """所有平台通道适配器必须实现的统一接口。"""

    platform_id: str = ""
    display_name: str = ""
    description: str = ""
    short_name: str = ""
    capabilities: ChannelCapabilities = ChannelCapabilities()

    def mode_profile(self, *, chat_type: str = "", stream_id: str = "") -> ChannelModeProfile:
        """返回该通道在指定场景下的薄面具与外发策略（子类可按需覆写）。"""
        return ChannelModeProfile()

    @abc.abstractmethod
    async def start(self) -> None:
        """启动通道后台监听/连接协程（若未启用应安全空返）。"""

    @abc.abstractmethod
    async def stop(self) -> None:
        """优雅停止通道连接并释放资源（绝不抛未捕获异常）。"""

    @abc.abstractmethod
    def health(self) -> dict[str, Any]:
        """返回实时健康状态字典（供 WebUI / `/api/channels` 渲染）。"""

    @abc.abstractmethod
    async def send_message(
        self,
        stream_id: str,
        text: str,
        reply_to_msg_id: str = "",
        mention_uid: str = "",
        *,
        meta: dict[str, Any] | None = None,
    ) -> DeliveryReceipt:
        """发送一条文本消息（兼容原有 `send_handlers[platform]` 调用签名）。"""

    async def send_meme(
        self,
        stream_id: str,
        meme_bytes: bytes,
        *,
        mime: str = "image/png",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        """发送图片/表情包（不支持的通道默认返回清晰错误，不抛异常）。"""
        return DeliveryReceipt(ok=False, error=f"channel {self.platform_id} does not support meme/image outbound")

    async def send_media(
        self,
        stream_id: str,
        media_bytes: bytes,
        *,
        kind: str = "image",
        filename: str = "",
        mime: str = "",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        """Send non-meme rich media (image/voice/video/file).

        Channels that have not implemented this capability fail explicitly instead of
        dropping media or substituting a text placeholder.
        """
        return DeliveryReceipt(
            ok=False,
            error=f"channel {self.platform_id} does not support media outbound",
        )

    async def send_typing(self, stream_id: str, *, active: bool = True) -> None:
        """可选：发送“对方正在输入”状态。"""
        return None

    def should_review_before_send(
        self,
        *,
        stream_id: str,
        chat_type: str = "",
        sender_uid: str = "",
        meta: dict[str, Any] | None = None,
    ) -> bool:
        """是否应拦截该条回复进入外发草稿审阅箱。"""
        return False

    def allows_unprompted_group_wake(self, *, stream_id: str = "") -> bool:
        """群消息仅凭「叫名字 / 接话追聊」是否允许主动唤醒（默认 True，保持既有通道行为）。"""
        return True

    def allows_repeater(self, *, stream_id: str = "") -> bool:
        """该通道是否允许 0-Token 复读机直接外发（默认 True，外部通道可收紧为 False）。"""
        return True

    async def set_enabled(self, enabled: bool) -> None:
        """切换通道启停（外部通道可覆写为持久化启停意图；默认仅 start/stop）。"""
        if enabled:
            await self.start()
        else:
            await self.stop()

    def config_schema(self) -> list[dict[str, Any]]:
        """声明供 WebUI 动态渲染的通道配置字段元数据。"""
        return []
