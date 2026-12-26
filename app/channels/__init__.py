"""Solivaga 统一多平台通道层 (`app/channels/`).

所有即时通讯与公开社交平台均实现统一的 `ChannelAdapter` 契约，并由 `ChannelManager`
集中负责生命周期管理、健康观测、出站分发以及公开区外发草稿审阅箱（`OutboxReviewQueue`）。
"""

from .base import (
    ChannelAdapter,
    ChannelCapabilities,
    ChannelModeProfile,
    ChannelStatus,
    OutboxDraft,
    SendTarget,
)
from .bilibili import BilibiliChannelAdapter
from .manager import ChannelManager, OutboxReviewQueue
from .qq import QQOneBotChannelAdapter
from .web import WebChannelAdapter

__all__ = [
    "BilibiliChannelAdapter",
    "ChannelAdapter",
    "ChannelCapabilities",
    "ChannelModeProfile",
    "ChannelManager",
    "ChannelStatus",
    "OutboxDraft",
    "OutboxReviewQueue",
    "QQOneBotChannelAdapter",
    "SendTarget",
    "WebChannelAdapter",
]
