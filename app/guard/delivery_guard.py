from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from app.config import ConfigManager
from .quiet_hours import is_quiet_hour
from .rate_limiter import RateLimiter
from .risk_breaker import RiskBreaker


@dataclass
class GuardCheckResult:
    allowed: bool
    reason: str = ""


class DeliveryGuard:
    """Unified anti-detection & safety gatekeeper for all outbound platform actions."""

    def __init__(self, config: ConfigManager, breaker: RiskBreaker, limiter: RateLimiter) -> None:
        self.config = config
        self.breaker = breaker
        self.limiter = limiter

    def can_send(
        self,
        stream_id: str,
        *,
        platform: str,
        chat_type: str,
        is_direct_trigger: bool = False,
        is_owner: bool = False,
        manual_review: bool = False,
        now: datetime | None = None,
    ) -> GuardCheckResult:
        """统一出站闸门。

        manual_review=True 表示主人在审阅箱里刚手动点批准：保留 paused_speaking / 熔断 /
        每小时硬上限，但跳过夜间静默与全局/群冷却（拟人节奏不该拦人工放行）。
        """
        # Web console owner chat never blocked by QQ anti-spam limits
        if platform == "web":
            if self.config.app.guard.paused_speaking:
                return GuardCheckResult(False, "paused_speaking")
            return GuardCheckResult(True)

        if self.config.app.guard.paused_speaking:
            return GuardCheckResult(False, "paused_speaking")

        if self.breaker.is_tripped():
            return GuardCheckResult(False, f"risk_breaker:{self.breaker.last_reason}")

        g = self.config.app.guard
        if not manual_review and g.quiet_hours_enabled and is_quiet_hour(g.quiet_start_hour, g.quiet_end_hour, now):
            if not (chat_type == "private" and is_owner):
                return GuardCheckResult(False, "quiet_hours")

        # Periodic group chime-ins obey full group cooldown; @bot bypasses group cooldown but still respects global + hourly cap
        bypass_group = is_direct_trigger and chat_type == "group"
        ok, reason = self.limiter.check(
            stream_id,
            is_group=(chat_type == "group" and not bypass_group and not manual_review),
            global_cooldown_sec=0 if manual_review else g.global_cooldown_sec,
            group_cooldown_sec=0 if manual_review else g.group_cooldown_sec,
            max_per_hour=g.max_replies_per_hour,
            bypass_cooldown=(chat_type == "private" and is_owner) or manual_review,
        )
        return GuardCheckResult(ok, reason)

    def can_send_followup(
        self,
        stream_id: str,
        *,
        platform: str,
        chat_type: str,
        is_owner: bool = False,
        now: datetime | None = None,
    ) -> GuardCheckResult:
        """Re-check right before every extra bubble / sticker inside one reply turn.

        Cooldowns are per-turn pacing (the turn's first message already consumed them), so only
        the hard stops are re-evaluated here: pause switch, risk breaker, quiet hours, hourly cap.
        This is what keeps a 3-bubble reply from overshooting the global rate limit unnoticed.
        """
        if self.config.app.guard.paused_speaking:
            return GuardCheckResult(False, "paused_speaking")
        if platform == "web":
            return GuardCheckResult(True)
        if self.breaker.is_tripped():
            return GuardCheckResult(False, f"risk_breaker:{self.breaker.last_reason}")
        g = self.config.app.guard
        if g.quiet_hours_enabled and is_quiet_hour(g.quiet_start_hour, g.quiet_end_hour, now):
            if not (chat_type == "private" and is_owner):
                return GuardCheckResult(False, "quiet_hours")
        ok, reason = self.limiter.check(
            stream_id,
            is_group=chat_type == "group",
            global_cooldown_sec=0,
            group_cooldown_sec=0,
            max_per_hour=g.max_replies_per_hour,
            bypass_cooldown=False,
        )
        return GuardCheckResult(ok, reason)

    def record_sent(self, stream_id: str, platform: str) -> None:
        if platform != "web":
            self.limiter.record_sent(stream_id)

    def record_followup_sent(self, stream_id: str, platform: str) -> None:
        """Record an in-turn follow-up in the hourly window only.

        The current chat turn already passed the full guard before planning. Recording
        cooldown now would make the turn's own text bubble fail a later ``can_send``.
        """
        if platform != "web":
            self.limiter.record_followup_sent(stream_id)

    def mark_cooldown(self, stream_id: str, platform: str) -> None:
        """Publish cooldown timestamps once after a turn that sent plugin media."""
        if platform != "web":
            self.limiter.mark_cooldown(stream_id)
