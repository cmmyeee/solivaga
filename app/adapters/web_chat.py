from __future__ import annotations

import time
import uuid
from app.schemas import DeliveryReceipt, UnifiedMessageEvent


class WebChatAdapter:
    """Direct owner conversation channel from WebUI console ('web:main')."""

    STREAM_ID = "web:main"

    @staticmethod
    def make_incoming_event(text: str, sender_name: str = "主人") -> UnifiedMessageEvent:
        return UnifiedMessageEvent(
            msg_id=f"web_{uuid.uuid4().hex[:12]}",
            stream_id=WebChatAdapter.STREAM_ID,
            platform="web",
            chat_type="web",
            chat_name="网页控制台",
            sender_uid="web_owner",
            sender_name=sender_name,
            is_owner=True,
            is_at_bot=True,
            content_text=text.strip(),
            created_at=int(time.time() * 1000),
        )

    @staticmethod
    async def send_message(
        stream_id: str,
        text: str,
        reply_to_msg_id: str = "",
        mention_uid: str = "",
    ) -> DeliveryReceipt:
        return DeliveryReceipt(ok=True, message_id=f"web_self_{uuid.uuid4().hex[:10]}", retcode=0)

    @staticmethod
    async def send_meme(
        stream_id: str,
        meme_bytes: bytes,
        *,
        mime: str = "image/png",
        reply_to_msg_id: str = "",
        summary: str = "",
    ) -> DeliveryReceipt:
        return DeliveryReceipt(ok=True, message_id=f"web_meme_{uuid.uuid4().hex[:10]}", retcode=0)
