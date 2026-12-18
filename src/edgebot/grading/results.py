"""/results: track record of posted picks and suggested entries.

Entry settlement follows PrizePicks' published rules as we understand them (check in app):
a pushed or voided leg is removed and the entry drops to the next size down; an entry left
with fewer than 2 legs is refunded. Flex entries that drop to a size with no Flex table
pay as Power. Payout multipliers come from payouts.yaml.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..db import session_scope
from ..db.models import Entry, EntryLeg, Grade, Pick
from ..pricing.payouts import boosted
from ..settings import Payouts

DECIDED = ("won", "lost")


def settle_entry(entry_type: str, results: list[str], payouts: Payouts) -> float | None:
    """Return multiplier paid per 1 unit staked, or None if a leg isn't graded yet / can't be."""
    if any(r not in ("won", "lost", "push", "void") for r in results):
        return None
    live = [r for r in results if r in DECIDED]
    n, hits = len(live), sum(r == "won" for r in live)
    if n < 2:
        return 1.0  # refund
    if entry_type == "flex" and n in payouts.flex:
        return payouts.flex[n].get(hits, 0.0)
    return payouts.power.get(n, 0.0) if hits == n else 0.0


@dataclass
class Record:
    won: int = 0
    lost: int = 0
    push: int = 0
    void: int = 0
    ungraded: int = 0
    pending: int = 0
    expected_wins: float = 0.0   # sum of fair_prob over won+lost picks

    @property
    def decided(self) -> int:
        return self.won + self.lost

    @property
    def hit_rate(self) -> float | None:
        return self.won / self.decided if self.decided else None

    @property
    def expected_rate(self) -> float | None:
        return self.expected_wins / self.decided if self.decided else None


@dataclass
class EntryRecord:
    settled: int = 0
    pending: int = 0
    staked: float = 0.0
    returned: float = 0.0
    expected_return: float = 0.0     # sum of EV at posting, settled entries only
    cashed: int = 0

    @property
    def roi(self) -> float | None:
        return (self.returned - self.staked) / self.staked if self.staked else None


@dataclass
class ResultsSummary:
    days: int
    picks: Record = field(default_factory=Record)
    by_league: dict[str, Record] = field(default_factory=dict)
    entries: EntryRecord = field(default_factory=EntryRecord)
    recent: list[tuple[Pick, str | None, float | None]] = field(default_factory=list)


def _add(rec: Record, result: str | None, fair_prob: float) -> None:
    if result is None:
        rec.pending += 1
    elif result in ("won", "lost"):
        setattr(rec, result, getattr(rec, result) + 1)
        rec.expected_wins += fair_prob
    elif result in ("push", "void", "ungraded"):
        setattr(rec, result, getattr(rec, result) + 1)


def summarize(days: int, payouts: Payouts, now: datetime | None = None, recent: int = 8) -> ResultsSummary:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    out = ResultsSummary(days=days)
    with session_scope() as s:
        rows = s.execute(
            select(Pick, Grade).outerjoin(Grade, Grade.pick_id == Pick.id)
            .where(Pick.posted.is_(True), Pick.start_time >= since, Pick.start_time <= now)
            .order_by(Pick.start_time.desc())
        ).all()
        by_league: dict[str, Record] = defaultdict(Record)
        for pick, grade in rows:
            res = grade.result if grade else None
            _add(out.picks, res, pick.fair_prob)
            _add(by_league[pick.league], res, pick.fair_prob)
            if grade and res in ("won", "lost", "push") and len(out.recent) < recent:
                out.recent.append((pick, res, grade.actual_value))
        out.by_league = dict(by_league)

        entries = s.execute(
            select(Entry).where(Entry.created_at >= since)
            .options(selectinload(Entry.legs).selectinload(EntryLeg.pick).selectinload(Pick.grade))
        ).scalars().all()
        for e in entries:
            results = [leg.pick.grade.result if leg.pick.grade else "pending" for leg in e.legs]
            if "pending" in results:
                out.entries.pending += 1
                continue
            pay = boosted(payouts, e.boost, e.boost_mode or "payout") if e.boost else payouts
            mult = settle_entry(e.entry_type, results, pay)
            if mult is None:      # a leg can't be graded from our source
                continue
            out.entries.settled += 1
            out.entries.staked += 1
            out.entries.returned += mult
            out.entries.expected_return += e.ev
            out.entries.cashed += mult > 1.0
    return out
