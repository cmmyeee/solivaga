from __future__ import annotations


_QR_DEFAULT_TTL_SEC = 150.0


def qr_is_stale(age_sec: float, ttl_sec: float = _QR_DEFAULT_TTL_SEC) -> bool:
    """登录码超过 ttl 就算过期；不能把轮换前的旧图当作当前可用码。"""
    try:
        return float(age_sec) > max(30.0, float(ttl_sec))
    except (TypeError, ValueError):
        return True
