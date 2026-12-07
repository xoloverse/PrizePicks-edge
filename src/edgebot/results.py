"""Track record of posted picks and entries (for /results)."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import selectinload

from .db import session_scope
from .db.models import Entry, EntryLeg, Grade, Pick
from .settings import Payouts

DECIDED = ("won", "lost")
NO_DECISION = ("push", "void")


def entry_return(entry_type: str, leg_results: list[str], payouts: Payouts) -> float | None:
    """Return per 1 unit staked, or None while any leg is unsettled.

    PrizePicks drops tied/DNP legs and pays the entry as the smaller size: Flex falls back to
    Power when there is no Flex table for the smaller size; under 2 legs the stake is refunded.
    """
    if any(r not in DECIDED + NO_DECISION for r in leg_results):
        return None
    live = [r for r in leg_results if r in DECIDED]
    n, hits = len(live), live.count("won")
    if n < 2:
        return 1.0
    if entry_type == "flex" and n in payouts.flex:
        return payouts.flex[n].get(hits, 0.0)
    if n in payouts.power:
        return payouts.power[n] if hits == n else 0.0
    return 1.0


@dataclass
class Record:
    won: int = 0
    lost: int = 0
    push: int = 0
    void: int = 0
    ungraded: int = 0
    expected_sum: float = 0.0   # sum of fair win % over decided picks

    @property
    def decided(self) -> int:
        return self.won + self.lost

    @property
    def hit_rate(self) -> float | None:
        return self.won / self.decided if self.decided else None

    @property
    def expected_rate(self) -> float | None:
        return self.expected_sum / self.decided if self.decided else None

    def add(self, result: str, fair_prob: float) -> None:
        setattr(self, result, getattr(self, result) + 1)
        if result in DECIDED:
            self.expected_sum += fair_prob


@dataclass
class ResultsSummary:
    days: int
    league: str | None
    picks: Record = field(default_factory=Record)
    by_league: dict[str, Record] = field(default_factory=dict)
    pending: int = 0
    entries_settled: int = 0
    entries_pending: int = 0
    entries_staked: float = 0.0
    entries_returned: float = 0.0
    entries_by_key: dict[str, tuple[int, float]] = field(default_factory=dict)   # key -> (count, returned)
    # /track entries (real money, real payouts)
    mine: list["TrackedSummary"] = field(default_factory=list)

    @property
    def entries_roi(self) -> float | None:
        return self.entries_returned / self.entries_staked - 1 if self.entries_staked else None


def summarize(payouts: Payouts, days: int = 7, league: str | None = None,
              now: datetime | None = None) -> ResultsSummary:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    out = ResultsSummary(days=days, league=league)
    by_league: dict[str, Record] = defaultdict(Record)
    with session_scope() as s:
        q = select(Pick, Grade).outerjoin(Grade).where(
            Pick.posted.is_(True), or_(Pick.source.is_(None), Pick.source != "user"), Pick.start_time >= since)
        if league:
            q = q.where(Pick.league == league)
        for pick, grade in s.execute(q).all():
            if grade is None:
                if pick.start_time <= now:
                    out.pending += 1
                continue
            out.picks.add(grade.result, pick.fair_prob)
            by_league[pick.league].add(grade.result, pick.fair_prob)

        eq = (select(Entry).where(Entry.created_at >= since)
              .options(selectinload(Entry.legs).selectinload(EntryLeg.pick).selectinload(Pick.grade)))
        for e in s.execute(eq).scalars():
            if league and any(leg.pick.league != league for leg in e.legs):
                continue
            results = [leg.pick.grade.result if leg.pick.grade else "pending" for leg in e.legs]
            if e.source == "user":
                out.mine.append(_tracked_summary(e, results, payouts))
                continue
            ret = entry_return(e.entry_type, results, payouts)
            if ret is None:
                out.entries_pending += 1
                continue
            out.entries_settled += 1
            out.entries_staked += 1
            out.entries_returned += ret
            key = f"{e.entry_type}_{e.size}"
            c, r = out.entries_by_key.get(key, (0, 0.0))
            out.entries_by_key[key] = (c + 1, r + ret)
    out.by_league = dict(sorted(by_league.items()))
    out.mine.sort(key=lambda t: t.created_at, reverse=True)
    return out


@dataclass
class TrackedSummary:
    entry_id: int
    created_at: datetime
    label: str
    stake: float
    to_win: float
    hits: int
    decided: int
    size: int
    returned: float | None      # dollars back (stake included); None while pending
    ev: float | None
    legs: list[tuple[str, str]] = field(default_factory=list)   # (short leg, result)

    @property
    def profit(self) -> float | None:
        return None if self.returned is None else self.returned - self.stake


def _tracked_summary(e: Entry, results: list[str], payouts: Payouts) -> TrackedSummary:
    from .tracking import scaled_payouts

    stake, to_win = e.stake or 0.0, e.to_win or 0.0
    mult = to_win / stake if stake else 0.0
    ret = None
    try:
        r = entry_return(e.entry_type, results, scaled_payouts(payouts, e.entry_type, e.size, mult))
        ret = None if r is None else r * stake
    except ValueError:
        pass
    legs = [(f"{leg.pick.player_name} {'O' if leg.pick.side == 'over' else 'U'}{leg.pick.line:g} {leg.pick.stat_type}",
             res) for leg, res in zip(e.legs, results)]
    return TrackedSummary(e.id, e.created_at, f"{e.size}-pick {e.entry_type.capitalize()}", stake, to_win,
                          results.count("won"), sum(r in DECIDED for r in results), e.size, ret,
                          e.ev or None, legs)
