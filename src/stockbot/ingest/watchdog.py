"""When to give up on a quiet news websocket."""

from __future__ import annotations

from datetime import datetime, time, timedelta

from stockbot.timeutil import NY

STALL_MINUTES = 20


def market_hours(now: datetime) -> bool:
    local = now.astimezone(NY)
    return local.weekday() < 5 and time(9, 30) <= local.time() < time(16, 0)


def stalled(last_message: datetime, started: datetime, now: datetime, minutes: int = STALL_MINUTES) -> bool:
    """True if, during market hours, nothing has arrived for `minutes` (and we've been up that long)."""
    limit = timedelta(minutes=minutes)
    return market_hours(now) and now - started >= limit and now - last_message >= limit
