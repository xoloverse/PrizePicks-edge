"""DB writes shared by the bot and scheduler (sync; call via asyncio.to_thread)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from .db import session_scope
from .db.models import (AlertHistory, AlertSubscription, Entry, EntryLeg, OddsSnapshot, Pick,
                        PropSnapshot)
from .pricing.engine import PricedPick


def pick_books_json(p: PricedPick) -> list[dict]:
    return [
        {"book": b.book, "line": b.line, "fair_over": round(b.fair_over, 5), "weight": b.weight,
         "method": b.method, "over": b.price_over, "under": b.price_under}
        for b in p.books
    ]


def record_posted_picks(picks: list[PricedPick]) -> int:
    """Store picks the bot showed to users. First posting wins (that's what was recommended);
    re-showing the same projection/side/line doesn't create duplicates. Returns # new rows."""
    if not picks:
        return 0
    now = datetime.now(timezone.utc)
    new = 0
    with session_scope() as s:
        keys = {(p.prop.projection_id, p.side, p.prop.effective_line) for p in picks}
        existing = set(s.execute(
            select(Pick.projection_id, Pick.side, Pick.line).where(
                Pick.projection_id.in_([k[0] for k in keys]), Pick.posted.is_(True))
        ).all())
        for p in picks:
            k = (p.prop.projection_id, p.side, p.prop.effective_line)
            if k in existing:
                continue
            existing.add(k)
            pr = p.prop
            s.add(Pick(
                created_at=now, posted=True, projection_id=pr.projection_id, league=pr.league,
                player_name=pr.player_name, team=pr.team, game_id=pr.game_id, stat_type=pr.stat_type,
                line=pr.effective_line, side=p.side, fair_prob=p.fair_prob, breakeven=p.breakeven.prob,
                edge=p.edge, estimated=p.estimated, books=pick_books_json(p), start_time=pr.start_time,
            ))
            new += 1
    return new


def record_entry(plan, boost: float | None = None, boost_mode: str | None = None) -> int:
    """Store a recommended entry and its legs (legs are stored as posted picks first).
    The same legs + type suggested again within 24h reuse the earlier entry, so /results
    counts each distinct suggestion once. Returns the entry id."""
    record_posted_picks(plan.legs)
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        pick_ids = []
        for leg in plan.legs:
            pick = s.execute(
                select(Pick).where(Pick.projection_id == leg.prop.projection_id, Pick.side == leg.side,
                                   Pick.line == leg.prop.effective_line, Pick.posted.is_(True))
                .order_by(Pick.created_at).limit(1)
            ).scalar_one()
            pick_ids.append(pick.id)
        recent = s.execute(
            select(Entry).where(Entry.created_at >= now - timedelta(hours=24),
                                Entry.entry_type == plan.entry_type, Entry.size == plan.size,
                                Entry.boost.is_(boost) if not boost else Entry.boost == boost)
        ).scalars().all()
        for e in recent:
            if sorted(l.pick_id for l in e.legs) == sorted(pick_ids):
                return e.id
        entry = Entry(created_at=now, size=plan.size, entry_type=plan.entry_type, ev=plan.ev,
                      power_ev=plan.power_ev, flex_ev=plan.flex_ev, boost=boost or None,
                      boost_mode=boost_mode if boost else None)
        entry.legs = [EntryLeg(pick_id=pid) for pid in pick_ids]
        s.add(entry)
        s.flush()
        return entry.id


def prune_snapshots(odds_days: int, prop_days: int, now: datetime | None = None) -> dict[str, int]:
    """Delete old raw snapshots. Picks, grades and entries are kept forever."""
    now = now or datetime.now(timezone.utc)
    with session_scope() as s:
        n_odds = s.execute(delete(OddsSnapshot).where(
            OddsSnapshot.fetched_at < now - timedelta(days=odds_days))).rowcount
        n_props = s.execute(delete(PropSnapshot).where(
            PropSnapshot.fetched_at < now - timedelta(days=prop_days))).rowcount
    return {"odds_snapshots": n_odds or 0, "prop_snapshots": n_props or 0}


def get_alert_setting(guild_id: int, default_min_edge: float, default_channel: int | None) -> AlertSubscription:
    """Return this server's alert setting, creating it (on if ALERTS_CHANNEL_ID is set) on first use."""
    with session_scope() as s:
        row = s.execute(select(AlertSubscription).where(AlertSubscription.guild_id == guild_id)).scalar_one_or_none()
        if row is None:
            row = AlertSubscription(guild_id=guild_id, enabled=default_channel is not None,
                                    min_edge=default_min_edge, channel_id=default_channel)
            s.add(row)
            s.flush()
        s.expunge(row)
        return row


def set_alert_setting(guild_id: int, enabled: bool, min_edge: float | None, channel_id: int | None) -> AlertSubscription:
    with session_scope() as s:
        row = s.execute(select(AlertSubscription).where(AlertSubscription.guild_id == guild_id)).scalar_one_or_none()
        if row is None:
            row = AlertSubscription(guild_id=guild_id, min_edge=0.03)
            s.add(row)
        row.enabled = enabled
        if min_edge is not None:
            row.min_edge = min_edge
        if channel_id is not None:
            row.channel_id = channel_id
        s.flush()
        s.expunge(row)
        return row


def new_alerts(picks: list[PricedPick], min_edge: float, limit: int,
               move_min: float | None = None) -> list[PricedPick]:
    """Passing picks at or above min_edge (or whose fair % rose at least move_min recently)
    that haven't been alerted before (best edge first)."""
    cands = sorted((p for p in picks if p.passes and (p.edge >= min_edge or (
        move_min is not None and p.move is not None and p.move >= move_min))), key=lambda p: -p.edge)
    if not cands:
        return []
    with session_scope() as s:
        sent = set(s.execute(select(AlertHistory.projection_id, AlertHistory.side, AlertHistory.line).where(
            AlertHistory.projection_id.in_([p.prop.projection_id for p in cands]))).all())
    return [p for p in cands if (p.prop.projection_id, p.side, p.prop.effective_line) not in sent][:limit]


def record_alerts(picks: list[PricedPick], channel_id: int) -> None:
    record_posted_picks(picks)
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        for p in picks:
            s.add(AlertHistory(sent_at=now, projection_id=p.prop.projection_id, side=p.side,
                               line=p.prop.effective_line, edge=p.edge, channel_id=channel_id))
