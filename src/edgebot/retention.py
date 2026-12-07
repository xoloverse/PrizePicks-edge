"""Delete old rows so the DB stays small (odds_snapshots grows ~20k rows per refresh)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete

from .db import session_scope
from .db.models import AlertHistory, OddsSnapshot, PropSnapshot, UnmatchedProp
from .settings import Retention


def prune(cfg: Retention, now: datetime | None = None) -> dict[str, int]:
    """Picks, entries and grades are kept forever (they are the track record)."""
    now = now or datetime.now(timezone.utc)
    plan = [
        ("odds_snapshots", OddsSnapshot, OddsSnapshot.fetched_at, cfg.odds_snapshots_days),
        ("prop_snapshots", PropSnapshot, PropSnapshot.fetched_at, cfg.prop_snapshots_days),
        ("unmatched_props", UnmatchedProp, UnmatchedProp.seen_at, cfg.unmatched_days),
        ("alert_history", AlertHistory, AlertHistory.sent_at, cfg.alert_history_days),
    ]
    out = {}
    with session_scope() as s:
        for name, model, col, days in plan:
            out[name] = s.execute(delete(model).where(col < now - timedelta(days=days))).rowcount or 0
    return out
