"""New-pick alerts: which passing picks haven't been alerted yet (sync; call via asyncio.to_thread)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from .db import session_scope
from .db.models import AlertHistory, AlertSubscription
from .pricing.engine import PricedPick


def get_subscription(guild_id: int) -> AlertSubscription | None:
    with session_scope() as s:
        return s.execute(select(AlertSubscription).where(AlertSubscription.guild_id == guild_id)).scalar_one_or_none()


def set_subscription(guild_id: int, enabled: bool, min_edge: float | None, channel_id: int | None
                     ) -> AlertSubscription:
    with session_scope() as s:
        sub = s.execute(select(AlertSubscription).where(AlertSubscription.guild_id == guild_id)).scalar_one_or_none()
        if sub is None:
            sub = AlertSubscription(guild_id=guild_id, enabled=enabled, min_edge=min_edge if min_edge is not None else 0.03)
            s.add(sub)
        sub.enabled = enabled
        if min_edge is not None:
            sub.min_edge = min_edge
        if channel_id is not None:
            sub.channel_id = channel_id
        s.flush()
        return sub


def claim_new_alerts(picks: list[PricedPick], min_edge: float, channel_id: int | None,
                     limit: int) -> list[PricedPick]:
    """Passing picks with edge >= min_edge never alerted before (same projection/side/line).
    Records them as alerted and returns them, best edge first."""
    cands = sorted((p for p in picks if p.passes and p.edge >= min_edge), key=lambda p: p.edge, reverse=True)
    if not cands:
        return []
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        seen = set(s.execute(
            select(AlertHistory.projection_id, AlertHistory.side, AlertHistory.line).where(
                AlertHistory.projection_id.in_([p.prop.projection_id for p in cands]))
        ).all())
        fresh = []
        for p in cands:
            k = (p.prop.projection_id, p.side, p.prop.effective_line)
            if k in seen:
                continue
            seen.add(k)
            fresh.append(p)
            s.add(AlertHistory(sent_at=now, projection_id=k[0], side=k[1], line=k[2], edge=p.edge,
                               channel_id=channel_id))
            if len(fresh) >= limit:
                break
    return fresh
