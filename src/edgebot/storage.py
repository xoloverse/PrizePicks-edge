"""DB writes shared by the bot and scheduler (sync; call via asyncio.to_thread)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from .db import session_scope
from .db.models import Entry, EntryLeg, Pick
from .entries import EntryCandidate
from .pricing.engine import PricedPick


def pick_books_json(p: PricedPick) -> list[dict]:
    return [
        {"book": b.book, "line": b.line, "fair_over": round(b.fair_over, 5), "weight": b.weight,
         "method": b.method, "over": b.price_over, "under": b.price_under}
        for b in p.books
    ]


PickKey = tuple[str, str, float]


def _key(p: PricedPick) -> PickKey:
    return (p.prop.projection_id, p.side, p.prop.effective_line)


def _ensure_picks(s, picks: list[PricedPick], now: datetime) -> tuple[dict[PickKey, int], int]:
    """Posted Pick rows for these picks, creating missing ones. First posting wins (that's what
    was recommended); re-showing the same projection/side/line reuses the row."""
    keys = {_key(p) for p in picks}
    ids: dict[PickKey, int] = {}
    for pid, proj, side, line in s.execute(
        select(Pick.id, Pick.projection_id, Pick.side, Pick.line).where(
            Pick.projection_id.in_([k[0] for k in keys]), Pick.posted.is_(True))
    ).all():
        ids.setdefault((proj, side, line), pid)
    new = 0
    for p in picks:
        k = _key(p)
        if k in ids:
            continue
        pr = p.prop
        row = Pick(
            created_at=now, posted=True, projection_id=pr.projection_id, league=pr.league,
            player_name=pr.player_name, team=pr.team, game_id=pr.game_id, stat_type=pr.stat_type,
            line=pr.effective_line, side=p.side, fair_prob=p.fair_prob, breakeven=p.breakeven.prob,
            edge=p.edge, estimated=p.estimated, books=pick_books_json(p), start_time=pr.start_time,
            odds_event_id=p.matched.event.event_id if p.matched.event else None, market=p.matched.market,
            book_player_name=p.matched.book_player_name,
        )
        s.add(row)
        s.flush()
        ids[k] = row.id
        new += 1
    return ids, new


def record_posted_picks(picks: list[PricedPick]) -> int:
    """Store picks the bot showed to users (deduped). Returns # new rows."""
    if not picks:
        return 0
    with session_scope() as s:
        return _ensure_picks(s, picks, datetime.now(timezone.utc))[1]


def record_posted_entries(entries: list[EntryCandidate]) -> int:
    """Store entries the bot showed (and their legs as posted picks). An entry with the same
    type and the same leg picks as one already stored is skipped. Returns # new entries."""
    if not entries:
        return 0
    now = datetime.now(timezone.utc)
    new = 0
    with session_scope() as s:
        ids, _ = _ensure_picks(s, [p for e in entries for p in e.legs], now)
        for e in entries:
            leg_ids = sorted(ids[_key(p)] for p in e.legs)
            existing = s.execute(
                select(Entry.id).join(EntryLeg).where(
                    Entry.entry_type == e.entry_type, Entry.size == e.size, EntryLeg.pick_id == leg_ids[0])
            ).scalars().all()
            if any(sorted(l.pick_id for l in s.get(Entry, eid).legs) == leg_ids for eid in existing):
                continue
            s.add(Entry(created_at=now, size=e.size, entry_type=e.entry_type, ev=e.ev,
                        power_ev=e.evs.get("power"), flex_ev=e.evs.get("flex"),
                        legs=[EntryLeg(pick_id=i) for i in leg_ids]))
            new += 1
    return new
