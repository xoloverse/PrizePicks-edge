"""PrizePicks entry math: per-leg break-evens and exact entry EV.

EV is computed by enumerating every hit/miss outcome of the legs (2^n, n <= 6),
so legs can have different probabilities. Legs are assumed independent; the
entry builder (Phase 5) avoids stacking correlated legs.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

from ..settings import Payouts


def power_multiplier(payouts: Payouts, n: int) -> float:
    if n not in payouts.power:
        raise ValueError(f"no Power payout for {n} legs")
    return payouts.power[n]


def entry_ev(probs: list[float], entry_type: str, payouts: Payouts) -> float:
    """Expected return per 1 unit staked (1.0 = break-even, 1.10 = +10%)."""
    n = len(probs)
    if entry_type == "power":
        mult = power_multiplier(payouts, n)
        p_all = 1.0
        for p in probs:
            p_all *= p
        return p_all * mult
    if entry_type == "flex":
        table = payouts.flex.get(n)
        if table is None:
            raise ValueError(f"no Flex payout for {n} legs")
        ev = 0.0
        for outcome in itertools.product((True, False), repeat=n):
            hits = sum(outcome)
            mult = table.get(hits, 0.0)
            if mult == 0:
                continue
            p = 1.0
            for hit, q in zip(outcome, probs):
                p *= q if hit else 1 - q
            ev += p * mult
        return ev
    raise ValueError(f"unknown entry type {entry_type!r}")


def breakeven(entry_type: str, n: int, payouts: Payouts) -> float:
    """Per-leg win probability (all legs equal) at which the entry's EV is exactly 1."""
    if entry_type == "power":
        return power_multiplier(payouts, n) ** (-1 / n)
    lo, hi = 0.0, 1.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if entry_ev([mid] * n, entry_type, payouts) < 1:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@dataclass(frozen=True)
class Breakeven:
    key: str           # e.g. "power_2"
    entry_type: str
    size: int
    prob: float


def all_breakevens(payouts: Payouts) -> list[Breakeven]:
    out = [Breakeven(f"power_{n}", "power", n, breakeven("power", n, payouts)) for n in sorted(payouts.power)]
    out += [Breakeven(f"flex_{n}", "flex", n, breakeven("flex", n, payouts)) for n in sorted(payouts.flex)]
    return sorted(out, key=lambda b: b.prob)


def reference_breakeven(payouts: Payouts, reference: str) -> Breakeven:
    bes = all_breakevens(payouts)
    if reference == "best":
        return bes[0]
    for b in bes:
        if b.key == reference:
            return b
    raise ValueError(f"edge_reference {reference!r} not in payouts.yaml (have: {[b.key for b in bes]})")
