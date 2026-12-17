"""Entry builder: the best 2-6 leg PrizePicks entry from priced picks.

Objective: maximize exact entry EV (pricing.payouts.entry_ev, which enumerates
every hit/miss outcome). Constraints keep the independence assumption honest:
  - one leg per player (same-player props are strongly correlated)
  - at most `max_legs_per_game` legs from one game
  - no negatively correlated pairs: same team & game, one passing-type leg and
    one receiving-type leg on opposite sides (e.g. QB pass yds Under + his WR
    rec yds Over)
  - legs from at least 2 different teams (PrizePicks lineup rule)
Search: greedy by fair probability, then pairwise swap improvement.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..settings import Payouts
from .engine import PricedPick
from .payouts import entry_ev

PASSING = ("pass", "completion", "interception")
RECEIVING = ("reception", "receiving", "rec_", "targets")


def _family(market: str | None) -> str | None:
    m = (market or "").lower()
    if any(k in m for k in RECEIVING):
        return "receiving"
    if any(k in m for k in PASSING):
        return "passing"
    return None


def _game(p: PricedPick) -> str:
    return p.prop.game_id or f"{p.prop.league}:{p.prop.start_time.isoformat()}"


def negatively_correlated(a: PricedPick, b: PricedPick) -> bool:
    if _game(a) != _game(b) or not a.prop.team or a.prop.team != b.prop.team or a.side == b.side:
        return False
    fa, fb = _family(a.matched.market), _family(b.matched.market)
    return {fa, fb} == {"passing", "receiving"}


def compatible(legs: list[PricedPick], cand: PricedPick, max_per_game: int) -> bool:
    name = cand.prop.player_name.lower()
    g = _game(cand)
    if any(l.prop.player_name.lower() == name for l in legs):
        return False
    if sum(1 for l in legs if _game(l) == g) >= max_per_game:
        return False
    return not any(negatively_correlated(l, cand) for l in legs)


def _teams_ok(legs: list[PricedPick]) -> bool:
    teams = {l.prop.team or l.prop.player_name for l in legs}
    return len(teams) >= 2


@dataclass
class EntryPlan:
    legs: list[PricedPick]
    power_ev: float
    flex_ev: float | None
    entry_type: str           # power | flex (the recommended / requested one)
    ev: float

    @property
    def size(self) -> int:
        return len(self.legs)

    @property
    def all_legs_pass(self) -> bool:
        return all(l.passes for l in self.legs)


def _score(legs: list[PricedPick], entry_type: str, payouts: Payouts) -> tuple[float, float, float | None, str]:
    probs = [l.fair_prob for l in legs]
    p_ev = entry_ev(probs, "power", payouts)
    f_ev = entry_ev(probs, "flex", payouts) if len(legs) in payouts.flex else None
    if entry_type == "power":
        return p_ev, p_ev, f_ev, "power"
    if entry_type == "flex":
        if f_ev is None:
            raise ValueError(f"no Flex payout for {len(legs)} legs")
        return f_ev, p_ev, f_ev, "flex"
    if f_ev is not None and f_ev > p_ev:
        return f_ev, p_ev, f_ev, "flex"
    return p_ev, p_ev, f_ev, "power"


def build_best_entry(picks: list[PricedPick], size: int, entry_type: str, payouts: Payouts,
                     max_per_game: int = 2, pool_size: int = 60) -> EntryPlan | None:
    """Best entry of `size` legs. Uses passing picks first; falls back to the best
    remaining priced picks if there aren't enough (EntryPlan.all_legs_pass tells you)."""
    if size not in payouts.power:
        raise ValueError(f"size must be one of {sorted(payouts.power)}")
    pool = sorted(picks, key=lambda p: (p.passes, p.fair_prob), reverse=True)[:pool_size]

    legs: list[PricedPick] = []
    for cand in pool:
        if len(legs) == size:
            break
        if compatible(legs, cand, max_per_game):
            legs.append(cand)
    if len(legs) < size:
        return None
    if not _teams_ok(legs):
        # swap the weakest leg for the best compatible leg from another team
        for cand in pool:
            if cand in legs:
                continue
            trial = legs[:-1]
            if compatible(trial, cand, max_per_game) and _teams_ok(trial + [cand]):
                legs = trial + [cand]
                break
        else:
            return None

    best = _score(legs, entry_type, payouts)[0]
    improved = True
    while improved:  # pairwise swap local search
        improved = False
        for i in range(len(legs)):
            rest = legs[:i] + legs[i + 1:]
            for cand in pool:
                if cand in legs or not compatible(rest, cand, max_per_game):
                    continue
                trial = rest[:i] + [cand] + rest[i:]
                if not _teams_ok(trial):
                    continue
                s = _score(trial, entry_type, payouts)[0]
                if s > best + 1e-12:
                    legs, best, improved = trial, s, True
                    break
            if improved:
                break

    ev, p_ev, f_ev, chosen = _score(legs, entry_type, payouts)
    legs.sort(key=lambda l: l.fair_prob, reverse=True)
    return EntryPlan(legs=legs, power_ev=p_ev, flex_ev=f_ev, entry_type=chosen, ev=ev)
