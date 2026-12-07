"""Refresh cadence: poll often while games are coming up, slowly otherwise."""
from __future__ import annotations

from datetime import datetime, timedelta

from .providers.odds import QuotaInfo
from .settings import Polling


def choose_cadence(start_times: list[datetime], quota: QuotaInfo, polling: Polling, now: datetime,
                   reserve: int = 0, leagues_per_refresh: int = 4) -> tuple[int, str]:
    """(minutes until the next refresh, label for /status).

    Active when any prop starts within `lookahead_hours`; idle otherwise. Also idle when the
    PropLine quota left would not last the rest of the day at the active pace.
    """
    horizon = now + timedelta(hours=polling.lookahead_hours)
    if not any(now < t <= horizon for t in start_times):
        return polling.idle_minutes, f"idle ({polling.idle_minutes} min, no games within {polling.lookahead_hours}h)"
    if quota.remaining is not None and quota.reset_at is not None:
        hours_left = max((quota.reset_at - now).total_seconds() / 3600, 0.1)
        refreshes_left = hours_left * 60 / polling.active_minutes
        if quota.remaining - reserve < refreshes_left * leagues_per_refresh:
            return polling.idle_minutes, f"idle ({polling.idle_minutes} min, saving PropLine quota)"
    return polling.active_minutes, f"active ({polling.active_minutes} min)"
