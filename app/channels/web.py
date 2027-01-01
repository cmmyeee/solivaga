"""Web 控制台直聊通道适配器（封装现有 WebChatAdapter）。"""

from __future__ import annotations

from typing import Any

from app.adapters.web_chat import WebChatAdapter
from app.schemas import DeliveryReceipt
from .base import ChannelAdapter, ChannelCapabilities, ChannelModeProfile, ChannelStatus


class WebChannelAdapter(ChannelAdapter):
    platform_id = "web"
    display_name = "网页控制台"
    short_name = "网页"
    description = "本地 WebUI 主人直聊通道（owner_private 最高权限）"
    capabilities = ChannelCapabilities(
        supports_dm=True,
        supports_group=False,
        supports_public_thread=False,
        supports_proactive=True,
        supports_multi_bubble=True,
        supports_quote_reply=False,
        supports_image_in=True,
        supports_image_out=True,
        supports_voice_in=False,
        supports_meme=True,
        supports_typing=False,
        supports_qr_login=False,
        default_hot_session=True,
        max_reply_chars=2400,
    )

    def mode_profile(self, *, chat_type: str = "", stream_id: str = "") -> ChannelModeProfile:
        return ChannelModeProfile(tier_default="owner_private", style_hint="", review_before_send=False)

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def health(self) -> dict[str, Any]:
        return {
            "status": ChannelStatus.RUNNING.value,
            "enabled": True,
            "online": True,
            "detail": "WebUI 本地直聊在线",
        }

    async def send_message(
        self,
        stream_id: str,
        text: str,
        reply_to_msg_id: str = "",
        mention_uid: str = "",
        *,
        meta: dict[str, Any] | None = None,
    ) -> DeliveryReceipt:
        return await WebChatAdapter.send_message(
            stream_id,
            text,
            reply_to_msg_id=reply_to_msg_id,
            mention_uid=mention_uid,
        )

    async def send_meme(
        self,
        stream_id: str,
        meme_bytes: bytes,
        *,
        mime: str = "image/png",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        return await WebChatAdapter.send_meme(
            stream_id,
            meme_bytes,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
        )
