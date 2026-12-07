"""Option A: estimate fair probabilities from one-sided prices.

Books post one-sided prices ("3+ Shots on Goal -130", "Anytime scorer: Yes +250")
with margin baked into that single side. We measure each book's one-sided
margin from players where the SAME book also posts a two-way Over/Under at the
SAME line:

    margin_b = median( implied(one-sided over) / fair_over(two-way, de-vigged) )

Then a one-sided price elsewhere (EPL) is converted with fair ~= implied / margin_b.
This is an estimate: the true margin varies with the price (longshots usually
carry more), so every pick that uses it is tagged "estimated" and must clear a
higher edge bar.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field

from ..providers.odds import BookQuote
from .odds import american_to_prob, devig


def _key(q: BookQuote) -> tuple:
    return (q.event_id, q.book, q.market, q.player_name, q.line)


@dataclass
class MarginCalibration:
    default_margin: float = 1.08
    min_pairs: int = 5
    ratios: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))

    def add_quotes(self, quotes: list[BookQuote]) -> None:
        two_way: dict[tuple, dict[str, float]] = defaultdict(dict)
        one_sided: dict[tuple, float] = {}
        for q in quotes:
            if q.line_type == "milestone":
                if q.side == "over":
                    one_sided.setdefault(_key(q), q.price_american)
            else:
                two_way[_key(q)][q.side] = q.price_american
        for k, over_price in one_sided.items():
            pair = two_way.get(k)
            if not pair or "over" not in pair or "under" not in pair:
                continue
            fair_over, _, _ = devig(pair["over"], pair["under"])
            if not 0.15 <= fair_over <= 0.85:
                continue  # extreme prices are noisy
            self.ratios[k[1]].append(american_to_prob(over_price) / fair_over)

    def margin(self, book: str) -> tuple[float, bool]:
        """(margin, measured?) for a book; falls back to the pooled median, then the default."""
        r = self.ratios.get(book, [])
        if len(r) >= self.min_pairs:
            return max(1.0, statistics.median(r)), True
        pooled = [x for v in self.ratios.values() for x in v]
        if len(pooled) >= self.min_pairs:
            return max(1.0, statistics.median(pooled)), False
        return self.default_margin, False

    def summary(self) -> dict[str, tuple[float, int]]:
        return {b: (statistics.median(v), len(v)) for b, v in sorted(self.ratios.items()) if v}

    def fair_from_one_sided(self, book: str, price_american: float) -> float:
        m, _ = self.margin(book)
        return min(american_to_prob(price_american) / m, 0.99)
