from __future__ import annotations

import random
import time
from collections import deque


class RateLimiter:
    def __init__(self) -> None:
        self.last_global_sent: float = 0.0
        self.stream_last_sent: dict[str, float] = {}
        self.hourly_window: deque[float] = deque()

    def _prune_hour(self, now: float) -> None:
        while self.hourly_window and now - self.hourly_window[0] > 3600.0:
            self.hourly_window.popleft()

    def check(
        self,
        stream_id: str,
        *,
        is_group: bool,
        global_cooldown_sec: int,
        group_cooldown_sec: int,
        max_per_hour: int,
        bypass_cooldown: bool = False,
    ) -> tuple[bool, str]:
        now = time.time()
        self._prune_hour(now)
        # 每小时硬上限永远生效：bypass_cooldown 只表示"主人私聊免冷却"，
        # 不该连带把防风控的总量配额一起放行。
        if len(self.hourly_window) >= max_per_hour:
            return False, "hourly_rate_limit"
        if not bypass_cooldown and (now - self.last_global_sent) < global_cooldown_sec:
            return False, "global_cooldown"
        if is_group and not bypass_cooldown:
            last_s = self.stream_last_sent.get(stream_id, 0.0)
            if (now - last_s) < group_cooldown_sec:
                return False, "group_cooldown"
        return True, ""

    def remaining_global_cooldown_sec(self, global_cooldown_sec: int) -> float:
        if global_cooldown_sec <= 0 or self.last_global_sent <= 0:
            return 0.0
        return max(0.0, float(global_cooldown_sec) - (time.time() - self.last_global_sent))

    def record_sent(self, stream_id: str) -> None:
        now = time.time()
        self._prune_hour(now)
        self.last_global_sent = now
        self.stream_last_sent[stream_id] = now
        self.hourly_window.append(now)

    def record_followup_sent(self, stream_id: str = "") -> None:
        """Count an in-turn media follow-up in the hourly window without consuming cooldown."""
        now = time.time()
        self._prune_hour(now)
        self.hourly_window.append(now)

    def mark_cooldown(self, stream_id: str) -> None:
        """Publish cooldown timestamps at the end of a media-bearing turn."""
        now = time.time()
        self.last_global_sent = now
        self.stream_last_sent[stream_id] = now

    def count_last_hour(self) -> int:
        self._prune_hour(time.time())
        return len(self.hourly_window)

    @staticmethod
    def jitter_delay_sec(min_ms: int, max_ms: int) -> float:
        lo = max(0, min_ms)
        hi = max(lo, max_ms)
        return random.uniform(lo, hi) / 1000.0
