"""Odds conversion and vig removal. Pure functions, no I/O."""
from __future__ import annotations


def american_to_decimal(american: float) -> float:
    if american == 0 or -100 < american < 100:
        raise ValueError(f"invalid American odds: {american}")
    return 1 + (american / 100 if american > 0 else 100 / -american)


def american_to_prob(american: float) -> float:
    """Implied probability including vig. -110 -> 0.5238, +150 -> 0.4."""
    return 1 / american_to_decimal(american)


def devig_multiplicative(p_over: float, p_under: float) -> tuple[float, float]:
    total = p_over + p_under
    if total <= 0:
        raise ValueError("implied probabilities must be positive")
    return p_over / total, p_under / total


def devig_power(p_over: float, p_under: float, tol: float = 1e-10, max_iter: int = 200) -> tuple[float, float]:
    """Power method: find k with p_over**k + p_under**k = 1; fair = p**k.

    Shifts more of the margin onto the longshot than the multiplicative method
    (the favourite-longshot bias). Raises ValueError if it can't be solved, so
    the caller can fall back to multiplicative.
    """
    if not (0 < p_over < 1 and 0 < p_under < 1):
        raise ValueError("implied probabilities must be in (0, 1)")
    total = p_over + p_under
    if abs(total - 1) < 1e-12:
        return p_over, p_under
    # f(k) = p_o^k + p_u^k - 1 is strictly decreasing in k. With vig (total > 1)
    # the root is k > 1; with negative vig (total < 1) it's k < 1.
    lo, hi = (1.0, 2.0) if total > 1 else (0.01, 1.0)
    f = lambda k: p_over**k + p_under**k - 1  # noqa: E731
    if total > 1:
        while f(hi) > 0:
            hi *= 2
            if hi > 1e4:
                raise ValueError("power de-vig did not bracket a root")
    for _ in range(max_iter):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            lo = mid
        else:
            hi = mid
        if hi - lo < tol:
            break
    k = (lo + hi) / 2
    fo, fu = p_over**k, p_under**k
    s = fo + fu
    if abs(s - 1) > 1e-6:
        raise ValueError("power de-vig failed to converge")
    return fo / s, fu / s


def devig(price_over: float, price_under: float) -> tuple[float, float, str]:
    """De-vig a two-way American price pair. Returns (fair_over, fair_under, method)."""
    po, pu = american_to_prob(price_over), american_to_prob(price_under)
    try:
        fo, fu = devig_power(po, pu)
        return fo, fu, "power"
    except ValueError:
        fo, fu = devig_multiplicative(po, pu)
        return fo, fu, "multiplicative"


def weighted_average(values: list[tuple[float, float]]) -> float:
    """[(prob, weight), ...] -> weighted mean."""
    wsum = sum(w for _, w in values)
    if wsum <= 0:
        raise ValueError("weights must sum to a positive number")
    return sum(p * w for p, w in values) / wsum
