"""Entry builder: combine passing picks into the highest-EV PrizePicks entries.

For every entry type/size in payouts.yaml we search all combinations of the strongest
passing picks (by fair win %) and keep the best few by exact EV (`pricing.payouts.entry_ev`).

Legs are treated as independent, so the builder avoids the obvious correlations:
  * one prop per player (PrizePicks also forbids the same player twice),
  * at most `thresholds.max_legs_per_game` legs from one game,
  * at least two different teams (PrizePicks rule).
"""
from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, field

from .pricing.engine import PricedPick
from .pricing.payouts import entry_ev
from .settings import Payouts

DEFAULT_POOL_SIZE = 16   # sum_{n=2..6} C(16, n) ~ 14k combinations: fast enough per command


@dataclass(frozen=True)
class EntryCandidate:
    legs: tuple[PricedPick, ...]
    entry_type: str           # power | flex
    ev: float                 # expected return per 1 unit staked (1.05 = +5%)
    p_all_hit: float
    evs: dict[str, float] = field(default_factory=dict, compare=False)   # same legs, every entry type

    @property
    def size(self) -> int:
        return len(self.legs)

    @property
    def key(self) -> str:
        return f"{self.entry_type}_{self.size}"

    @property
    def label(self) -> str:
        return f"{self.size}-pick {self.entry_type.capitalize()}"

    @property
    def ev_pct(self) -> float:
        return self.ev - 1.0

    @property
    def estimated(self) -> bool:
        return any(p.estimated for p in self.legs)


def _player_key(p: PricedPick) -> str:
    pr = p.prop
    return pr.player_ppid or f"{pr.league}:{pr.player_name.lower()}"


def _game_key(p: PricedPick) -> str:
    pr = p.prop
    if pr.game_id:
        return f"{pr.league}:{pr.game_id}"
    # No PrizePicks game id: fall back to the matched odds event, then to league + start time.
    ev = p.matched.event
    if ev is not None and getattr(ev, "event_id", None):
        return f"{pr.league}:ev:{ev.event_id}"
    return f"{pr.league}:{pr.start_time.isoformat()}"


def _team_key(p: PricedPick) -> str:
    pr = p.prop
    # Individual sports (UFC, boxing) have no team: each fighter counts as their own team.
    return f"{pr.league}:{pr.team}" if pr.team else f"{pr.league}:player:{_player_key(p)}"


def valid_combo(legs: tuple[PricedPick, ...], max_legs_per_game: int) -> bool:
    players = [_player_key(p) for p in legs]
    if len(set(players)) != len(players):
        return False
    if max(Counter(_game_key(p) for p in legs).values()) > max_legs_per_game:
        return False
    return len({_team_key(p) for p in legs}) >= 2


def entry_types_for(payouts: Payouts, size: int) -> list[str]:
    return [t for t, table in (("power", payouts.power), ("flex", payouts.flex)) if size in table]


def build_entries(picks: list[PricedPick], payouts: Payouts, *, max_legs_per_game: int,
                  sizes: list[int] | None = None, entry_types: list[str] | None = None,
                  per_key: int = 1, min_ev: float = 1.0, pool_size: int = DEFAULT_POOL_SIZE
                  ) -> list[EntryCandidate]:
    """Best `per_key` entries for each (type, size) with EV > `min_ev`, best EV first.

    `picks` should already be the passing picks. Only one side per projection is ever
    priced, so the pool needs no side de-duplication.
    """
    pool = sorted(picks, key=lambda p: p.fair_prob, reverse=True)[:pool_size]
    all_sizes = sorted(set(payouts.power) | set(payouts.flex))
    out: list[EntryCandidate] = []
    for n in sizes or all_sizes:
        types = [t for t in entry_types_for(payouts, n) if entry_types is None or t in entry_types]
        if not types or n > len(pool):
            continue
        best: dict[str, list[EntryCandidate]] = {t: [] for t in types}
        for legs in itertools.combinations(pool, n):
            if not valid_combo(legs, max_legs_per_game):
                continue
            probs = [p.fair_prob for p in legs]
            p_all = 1.0
            for q in probs:
                p_all *= q
            evs = {t: entry_ev(probs, t, payouts) for t in entry_types_for(payouts, n)}
            for t in types:
                ev = evs[t]
                if ev <= min_ev:
                    continue
                bucket = best[t]
                if len(bucket) < per_key or ev > bucket[-1].ev:
                    bucket.append(EntryCandidate(legs, t, ev, p_all, evs))
                    bucket.sort(key=lambda e: e.ev, reverse=True)
                    del bucket[per_key:]
        for bucket in best.values():
            out.extend(bucket)
    out.sort(key=lambda e: e.ev, reverse=True)
    return out
