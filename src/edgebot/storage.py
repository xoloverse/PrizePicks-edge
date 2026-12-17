"""DB writes shared by the bot and scheduler (sync; call via asyncio.to_thread)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select

from .db import session_scope
from .db.models import Pick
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


def record_entry(plan) -> int:
    """Store a recommended entry and its legs (legs are stored as posted picks first)."""
    from .db.models import Entry, EntryLeg

    record_posted_picks(plan.legs)
    with session_scope() as s:
        entry = Entry(size=plan.size, entry_type=plan.entry_type, ev=plan.ev,
                      power_ev=plan.power_ev, flex_ev=plan.flex_ev)
        for leg in plan.legs:
            pick = s.execute(
                select(Pick).where(Pick.projection_id == leg.prop.projection_id, Pick.side == leg.side,
                                   Pick.line == leg.prop.effective_line, Pick.posted.is_(True))
                .order_by(Pick.created_at).limit(1)
            ).scalar_one()
            entry.legs.append(EntryLeg(pick_id=pick.id))
        s.add(entry)
        s.flush()
        return entry.id
