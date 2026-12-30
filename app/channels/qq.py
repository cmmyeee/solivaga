"""QQ 通道适配器（零破坏包装现有 QQOneBotAdapter + AnchorService）。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from app.config import ConfigManager, mask_account
from app.schemas import DeliveryReceipt
from .base import ChannelAdapter, ChannelCapabilities, ChannelModeProfile, ChannelStatus


class QQOneBotChannelAdapter(ChannelAdapter):
    platform_id = "qq"
    display_name = "QQ (OneBot v11)"
    description = "通过 Napuketto / External / Anchor (OneBot v11) 接入 QQ 群聊与私聊，支持表情包、引用、合并转发与扫码登录"
    capabilities = ChannelCapabilities(
        supports_dm=True,
        supports_group=True,
        supports_public_thread=False,
        supports_proactive=True,
        supports_multi_bubble=True,
        supports_quote_reply=True,
        supports_image_in=True,
        supports_image_out=True,
        supports_voice_in=False,
        supports_meme=True,
        supports_typing=False,
        supports_qr_login=True,
        default_hot_session=True,
        max_reply_chars=900,
    )

    def __init__(self, config: ConfigManager, qq_adapter: Any) -> None:
        self.config = config
        self.qq_adapter = qq_adapter
        engine = str(getattr(config.app.onebot, "engine_mode", "anchor") or "anchor").lower()
        self.capabilities = replace(
            type(self).capabilities,
            supports_voice_out=engine in ("napuketto", "anchor"),
            supports_video_out=engine == "napuketto",
            supports_file_out=engine == "napuketto",
        )

    def mode_profile(self, *, chat_type: str = "", stream_id: str = "") -> ChannelModeProfile:
        tier = "trusted_dm" if (chat_type == "private" or ":private:" in str(stream_id)) else "group_social"
        return ChannelModeProfile(tier_default=tier, style_hint="", review_before_send=False)

    async def start(self) -> None:
        if self.config.app.onebot.enabled:
            await self.qq_adapter.start()

    async def stop(self) -> None:
        await self.qq_adapter.stop()

    def health(self) -> dict[str, Any]:
        ob = self.config.app.onebot
        enabled = bool(ob.enabled)
        connected = bool(
            getattr(self.qq_adapter, "online", False)
            or getattr(self.qq_adapter, "connected", False)
        )
        self_id = str(getattr(self.qq_adapter, "self_id", "") or ob.account_id or "")
        self_nick = str(getattr(self.qq_adapter, "self_nickname", "") or "")
        last_err = str(getattr(self.qq_adapter, "last_error", "") or "")
        eng_mode = str(getattr(ob, "engine_mode", "") or "anchor")
        if not enabled:
            st = ChannelStatus.DISABLED.value
            detail = "未启用"
        elif connected:
            st = ChannelStatus.RUNNING.value
            detail = f"已连接 ({eng_mode} / {ob.connection_mode})"
        else:
            st = ChannelStatus.DEGRADED.value
            detail = f"重连中 ({eng_mode} / {ob.connection_mode})"
        return {
            "status": st,
            "enabled": enabled,
            "online": connected,
            "account_masked": mask_account(self_id) if self_id else "",
            "account_name": self_nick,
            "engine_mode": eng_mode,
            "mode": ob.connection_mode,
            "detail": detail,
            "last_error": "" if connected else last_err,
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
        return await self.qq_adapter.send_message(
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
        return await self.qq_adapter.send_meme(
            stream_id,
            meme_bytes,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
        )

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
        return await self.qq_adapter.send_media(
            stream_id,
            media_bytes,
            kind=kind,
            filename=filename,
            mime=mime,
            reply_to_msg_id=reply_to_msg_id,
            summary=summary,
        )
