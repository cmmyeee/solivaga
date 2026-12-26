from __future__ import annotations

from datetime import datetime


def is_quiet_hour(start_hour: int, end_hour: int, now: datetime | None = None) -> bool:
    if start_hour == end_hour:
        return False
    h = (now or datetime.now()).hour
    if start_hour < end_hour:
        return start_hour <= h < end_hour
    return h >= start_hour or h < end_hour
