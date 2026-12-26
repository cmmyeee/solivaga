from __future__ import annotations

import time


class RiskBreaker:
    """Circuit breaker that freezes outbound platform actions when QQ risk/ban/mute is detected."""

    def __init__(self) -> None:
        self.paused_until: float = 0.0
        self.last_reason: str = ""
        self.triggered_at: float = 0.0

    def trigger(self, reason: str, duration_sec: int = 1800) -> None:
        now = time.time()
        self.triggered_at = now
        self.paused_until = max(self.paused_until, now + max(60, duration_sec))
        self.last_reason = (reason or "platform_risk_detected")[:120]

    def clear(self) -> None:
        self.paused_until = 0.0
        self.last_reason = ""

    def is_tripped(self) -> bool:
        return time.time() < self.paused_until

    def remaining_sec(self) -> int:
        return max(0, int(self.paused_until - time.time()))

    def status_dict(self) -> dict[str, object]:
        return {
            "tripped": self.is_tripped(),
            "remaining_sec": self.remaining_sec(),
            "reason": self.last_reason,
            "triggered_at": int(self.triggered_at * 1000) if self.triggered_at else 0,
        }
