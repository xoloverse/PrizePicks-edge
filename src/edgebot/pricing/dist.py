"""Translate a fair probability at one line to another line.

Used only when a book's line differs from the PrizePicks line. The book's fair
P(over L_book) pins down the distribution's mean; we then read P(over L_pp).

  Poisson: low-count stats (goals, shots, TDs, saves, steals...).
  Normal:  high-count stats (points, yards), sd = k*sqrt(mean) or cv*mean.

Integer lines can push. "Over L" here means P(X > L | X != L), which matches
how a two-way market at an integer line de-vigs (pushes are refunded).
"""
from __future__ import annotations

import math
from dataclasses import dataclass


def poisson_pmf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    return math.exp(k * math.log(lam) - lam - math.lgamma(k + 1)) if lam > 0 else float(k == 0)


def poisson_cdf(k: int, lam: float) -> float:
    if k < 0:
        return 0.0
    # sum in log-space-safe increments
    term = math.exp(-lam)
    total = term
    for i in range(1, k + 1):
        term *= lam / i
        total += term
    return min(1.0, total)


def normal_cdf(x: float, mu: float, sd: float) -> float:
    return 0.5 * (1 + math.erf((x - mu) / (sd * math.sqrt(2))))


def _is_int(x: float) -> bool:
    return abs(x - round(x)) < 1e-9


@dataclass(frozen=True)
class Dist:
    kind: str                       # "poisson" | "normal"
    sqrt_k: float | None = None     # normal: sd = sqrt_k * sqrt(mu)
    cv: float | None = None         # normal: sd = cv * mu

    def sd(self, mu: float) -> float:
        if self.cv is not None:
            return max(self.cv * mu, 1e-6)
        return max((self.sqrt_k or 1.0) * math.sqrt(max(mu, 1e-9)), 1e-6)

    def p_over(self, line: float, mu: float) -> float:
        """P(X > line | no push) for mean mu."""
        if self.kind == "poisson":
            if _is_int(line):
                k = int(round(line))
                p_le = poisson_cdf(k, mu)
                p_eq = poisson_pmf(k, mu)
                denom = 1 - p_eq
                return (1 - p_le) / denom if denom > 0 else 0.0
            return 1 - poisson_cdf(math.floor(line), mu)
        # Normal on a (mostly) discrete stat: half-lines already sit between
        # integers; integer lines exclude the push band [L-0.5, L+0.5].
        sd = self.sd(mu)
        if _is_int(line):
            above = 1 - normal_cdf(line + 0.5, mu, sd)
            below = normal_cdf(line - 0.5, mu, sd)
            return above / (above + below) if above + below > 0 else 0.0
        return 1 - normal_cdf(line, mu, sd)

    def fit_mean(self, line: float, p_over: float) -> float:
        """Mean such that P(X > line) == p_over (bisection; P is increasing in mu)."""
        p_over = min(max(p_over, 1e-6), 1 - 1e-6)
        lo, hi = 1e-6, max(4 * (line + 1), 10.0)
        while self.p_over(line, hi) < p_over:
            hi *= 2
            if hi > 1e6:
                break
        for _ in range(200):
            mid = (lo + hi) / 2
            if self.p_over(line, mid) < p_over:
                lo = mid
            else:
                hi = mid
            if hi - lo < 1e-9 * max(1.0, hi):
                break
        return (lo + hi) / 2

    def translate(self, from_line: float, p_over_from: float, to_line: float) -> float:
        mu = self.fit_mean(from_line, p_over_from)
        return self.p_over(to_line, mu)


def dist_for(league: str, market: str, normal_table: dict[str, dict[str, dict[str, float]]]) -> Dist:
    spec = normal_table.get(league, {}).get(market)
    if spec:
        return Dist("normal", sqrt_k=spec.get("sqrt"), cv=spec.get("cv"))
    return Dist("poisson")
