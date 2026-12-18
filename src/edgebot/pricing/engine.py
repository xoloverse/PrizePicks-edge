"""Turn a matched PrizePicks prop into a priced pick (fair prob, edge, books).

For each book we get one fair P(over) for the PrizePicks line, preferring:
  1. two-way price at the same line            -> de-vig            (exact)
  2. two-way price at another line within tol  -> de-vig + translate (estimated)
  3. one-sided price (only leagues with allow_one_sided) at same / other line
                                               -> margin estimate (+ translate) (estimated)
If enough books price the exact line two-way, only those are used.
Books are combined with a weighted average (Pinnacle 3, sharp 2, others 1).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..matching.matcher import MatchedProp
from ..settings import AppConfig, Payouts
from .dist import dist_for
from .odds import american_to_prob, devig, weighted_average
from .one_sided import MarginCalibration
from .payouts import Breakeven, reference_breakeven


@dataclass
class BookFair:
    book: str
    line: float
    fair_over: float          # P(over) at the PrizePicks line
    weight: float
    method: str               # exact | translated | one_sided | one_sided_translated
    price_over: float | None = None
    price_under: float | None = None
    source_fair_over: float | None = None   # at the book's own line, before translation

    @property
    def estimated(self) -> bool:
        return self.method != "exact"


@dataclass
class PricedPick:
    matched: MatchedProp
    side: str                 # over | under
    fair_prob: float
    fair_over: float
    breakeven: Breakeven
    edge: float
    estimated: bool
    one_sided: bool
    books: list[BookFair] = field(default_factory=list)
    passes: bool = False
    reject_reason: str | None = None
    # Context filled in by the bot after pricing; never changes the math above.
    news: object | None = None          # news.PickNews
    move: float | None = None           # fair-prob change for this side over news.movement_minutes

    @property
    def prop(self):
        return self.matched.prop

    @property
    def has_pinnacle(self) -> bool:
        return any(b.book == "pinnacle" for b in self.books)


@dataclass
class PriceFailure:
    matched: MatchedProp
    reason: str


class PricingEngine:
    def __init__(self, config: AppConfig, payouts: Payouts, calibration: MarginCalibration | None = None):
        self.config = config
        self.payouts = payouts
        self.calibration = calibration or MarginCalibration(
            config.one_sided.default_margin, config.one_sided.min_calibration_pairs)
        self.reference = reference_breakeven(payouts, config.edge_reference)

    def weight(self, book: str) -> float:
        bw = self.config.book_weights
        if book == "pinnacle":
            return bw.pinnacle
        if book in self.config.sharp_books:
            return bw.sharp_default
        return bw.default

    def line_tolerance(self, line: float) -> float:
        t = self.config.thresholds
        return max(t.max_line_diff, t.max_line_diff_pct * abs(line))

    def _supported(self, books: list[BookFair]) -> bool:
        groups = {self.config.book_group(b.book) for b in books}
        return len(groups) >= self.config.min_books or any(b.book == "pinnacle" for b in books)

    def _sane(self, over: float, under: float) -> bool:
        qs = self.config.quote_sanity
        if abs(over) > qs.max_abs_american or abs(under) > qs.max_abs_american:
            return False
        total = american_to_prob(over) + american_to_prob(under)
        return qs.min_overround <= total <= qs.max_overround

    def _expand(self, b: BookFair) -> list[BookFair]:
        # collapsed groups carry "a+b+c" names; any member identifies the group
        return [BookFair(name, b.line, b.fair_over, b.weight, b.method) for name in b.book.split("+")]

    def _collapse_groups(self, books: list[BookFair]) -> list[BookFair]:
        """Average copycat books into one entry per group (weight = the group's max)."""
        by_group: dict[str, list[BookFair]] = defaultdict(list)
        for b in books:
            by_group[self.config.book_group(b.book)].append(b)
        out = []
        for g, members in by_group.items():
            if len(members) == 1:
                out.append(members[0])
                continue
            m0 = members[0]
            out.append(BookFair(
                book="+".join(sorted(x.book for x in members)), line=m0.line,
                fair_over=sum(x.fair_over for x in members) / len(members),
                weight=max(x.weight for x in members), method=m0.method,
                price_over=m0.price_over, price_under=m0.price_under, source_fair_over=m0.source_fair_over))
        return out

    def book_fairs(self, mp: MatchedProp, now: datetime) -> list[BookFair]:
        prop = mp.prop
        L = prop.effective_line
        lc = self.config.leagues[prop.league]
        dist = dist_for(prop.league, mp.market or "", self.config.distributions.normal)
        tol = self.line_tolerance(L)
        max_age = timedelta(minutes=self.config.thresholds.odds_max_age_minutes)

        two_way: dict[tuple[str, float], dict[str, float]] = defaultdict(dict)
        one_sided: dict[tuple[str, float], float] = {}
        for q in mp.quotes:
            if q.last_update is None or now - q.last_update > max_age:
                continue  # stale
            if abs(q.line - L) > tol:
                continue
            if q.line_type == "milestone":
                if q.side == "over":
                    one_sided.setdefault((q.book, q.line), q.price_american)
            else:
                two_way[(q.book, q.line)][q.side] = q.price_american
        # A two-way-looking key with only one side is really one-sided.
        for k, sides in list(two_way.items()):
            if set(sides) != {"over", "under"}:
                if "over" in sides:
                    one_sided.setdefault(k, sides["over"])
                del two_way[k]

        no_translate = (mp.market or "") in self.config.exact_line_only
        per_book: dict[str, list[BookFair]] = defaultdict(list)
        for (book, line), s in two_way.items():
            if not self._sane(s["over"], s["under"]):
                continue  # broken quote, e.g. Over -10000
            if line != L and no_translate:
                continue
            fo, _, _ = devig(s["over"], s["under"])
            if line == L:
                per_book[book].append(BookFair(book, line, fo, self.weight(book), "exact", s["over"], s["under"], fo))
            else:
                per_book[book].append(BookFair(book, line, dist.translate(line, fo, L), self.weight(book),
                                               "translated", s["over"], s["under"], fo))
        if lc.allow_one_sided:
            for (book, line), price in one_sided.items():
                if any(bf.method in ("exact", "translated") for bf in per_book.get(book, [])):
                    continue
                if line != L and no_translate:
                    continue
                fo = self.calibration.fair_from_one_sided(book, price)
                if line == L:
                    per_book[book].append(BookFair(book, line, fo, self.weight(book), "one_sided", price, None, fo))
                else:
                    per_book[book].append(BookFair(book, line, dist.translate(line, fo, L), self.weight(book),
                                                   "one_sided_translated", price, None, fo))

        rank = {"exact": 0, "translated": 1, "one_sided": 2, "one_sided_translated": 3}
        chosen = []
        for book, opts in per_book.items():
            opts.sort(key=lambda b: (rank[b.method], abs(b.line - L)))
            chosen.append(opts[0])
        exact = [b for b in chosen if b.method == "exact"]
        use = exact if self._supported(exact) else chosen
        return self._collapse_groups(use)

    def price(self, mp: MatchedProp, now: datetime | None = None) -> PricedPick | PriceFailure:
        now = now or datetime.now(timezone.utc)
        prop = mp.prop
        if prop.start_time <= now:
            return PriceFailure(mp, "started")
        books = self.book_fairs(mp, now)
        if not books:
            return PriceFailure(mp, "no_fresh_prices")
        if not self._supported([b for bk in books for b in self._expand(bk)]):
            return PriceFailure(mp, "too_few_books")

        fair_over = weighted_average([(b.fair_over, b.weight) for b in books])
        allowed = (prop.allowed_wager_types or "").lower()
        if allowed == "over":
            side = "over"
        elif allowed == "under":
            side = "under"
        else:
            side = "over" if fair_over >= 0.5 else "under"
        fair = fair_over if side == "over" else 1 - fair_over
        one_sided = any(b.method.startswith("one_sided") for b in books)
        pick = PricedPick(
            matched=mp, side=side, fair_prob=fair, fair_over=fair_over, breakeven=self.reference,
            edge=fair - self.reference.prob, estimated=any(b.estimated for b in books),
            one_sided=one_sided, books=sorted(books, key=lambda b: (-b.weight, b.book)),
        )
        t = self.config.thresholds
        min_edge = t.min_edge + (self.config.one_sided.extra_min_edge if one_sided else 0.0)
        if fair < t.min_fair_prob:
            pick.reject_reason = f"fair {fair:.1%} < min {t.min_fair_prob:.0%}"
        elif pick.edge < min_edge:
            pick.reject_reason = f"edge {pick.edge:+.1%} < min {min_edge:+.1%}"
        else:
            pick.passes = True
        return pick

    def price_all(self, matched: list[MatchedProp], now: datetime | None = None
                  ) -> tuple[list[PricedPick], list[PriceFailure]]:
        now = now or datetime.now(timezone.utc)
        picks, fails = [], []
        for mp in matched:
            if mp.quotes:
                r = self.price(mp, now)
                (picks if isinstance(r, PricedPick) else fails).append(r)
        picks.sort(key=lambda p: p.edge, reverse=True)
        return picks, fails
