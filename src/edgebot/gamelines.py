"""Sportsbook game lines (moneyline, spread, total): who's expected to win, and value prices.

Separate from the PrizePicks pipeline: PrizePicks has no team bets, so these compare
sportsbooks against Pinnacle's de-vigged ("fair") prices.

PropLine payload shape verified 2026-12-17 on /sports/{key}/odds?markets=h2h,spreads,totals:
event {id, home_team, away_team, commence_time, live, is_outright, bookmakers: [{key, markets:
[{key, period, team, suspended_at, last_update, outcomes: [{name, price, point, side, last_seen_at}]}]}]}.
Moneyline/spread `side` is home/away/draw (soccer has a Draw outcome). Books spell team names
differently (DraftKings: "PIT Penguins"), so outcomes are keyed by `side`, not name; totals by
Over/Under. Outcomes with no side fall back to their name (e.g. fights).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .pricing.odds import american_to_decimal, american_to_prob

MARKETS = ("h2h", "spreads", "totals")


@dataclass(frozen=True)
class GLQuote:
    book: str
    market: str          # h2h | spreads | totals
    name: str            # "home" | "away" | "draw" when the feed gives a side, else the outcome name
    point: float | None
    price: float         # American


@dataclass
class Game:
    league: str
    event_id: str
    home: str
    away: str
    start: datetime
    quotes: list[GLQuote] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.away} @ {self.home}"

    def display(self, name: str) -> str:
        return {"home": self.home, "away": self.away, "draw": "Draw"}.get(name, name)


@dataclass
class Outcome:
    name: str
    fair: float                       # de-vigged win probability
    best_book: str | None = None
    best_price: float | None = None   # best American price at an allowed book

    @property
    def ev(self) -> float | None:
        return None if self.best_price is None else self.fair * american_to_decimal(self.best_price) - 1


@dataclass
class GameView:
    game: Game
    outcomes: list[Outcome]           # moneyline, most likely first
    source: str                       # "pinnacle" or "consensus of N books"

    @property
    def favorite(self) -> Outcome:
        return self.outcomes[0]


@dataclass
class ValueBet:
    game: Game
    market: str
    name: str
    point: float | None
    book: str
    price: float
    pin_price: float
    fair: float

    @property
    def ev(self) -> float:
        return self.fair * american_to_decimal(self.price) - 1


def _t(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_games(payload: list[dict], league: str, now: datetime, lookahead_hours: float,
                max_age_minutes: float, max_abs_american: float = 2000) -> list[Game]:
    games = []
    for e in payload or []:
        start = _t(e.get("commence_time"))
        if e.get("is_outright") or e.get("live") or start is None:
            continue
        if not now < start <= now + timedelta(hours=lookahead_hours):
            continue
        g = Game(league, str(e.get("id")), e.get("home_team") or "?", e.get("away_team") or "?", start)
        for b in e.get("bookmakers") or []:
            for m in b.get("markets") or []:
                if m.get("key") not in MARKETS or m.get("period") or m.get("team") or m.get("suspended_at"):
                    continue
                for o in m.get("outcomes") or []:
                    price = o.get("price")
                    if price is None or not isinstance(price, (int, float)) or -100 < price < 100:
                        continue
                    if abs(price) > max_abs_american:
                        continue
                    seen = _t(o.get("last_seen_at")) or _t(m.get("last_update"))
                    if seen is None or now - seen > timedelta(minutes=max_age_minutes):
                        continue
                    pt = o.get("point")
                    side = o.get("side")
                    if m["key"] == "totals":
                        key = o.get("name") or "?"
                    elif side in ("home", "away", "draw"):
                        key = side
                    elif m["key"] == "h2h" and o.get("name") in (g.home, g.away):
                        key = "home" if o.get("name") == g.home else "away"
                    else:
                        continue  # can't tell whose price this is
                    g.quotes.append(GLQuote(b["key"], m["key"], key,
                                            float(pt) if pt is not None else None, float(price)))
        if g.quotes:
            games.append(g)
    return games


def devig_n(probs: list[float]) -> list[float]:
    """Power-method de-vig for any number of outcomes: find k with sum(p**k) = 1."""
    lo, hi = 0.2, 5.0
    for _ in range(80):
        k = (lo + hi) / 2
        lo, hi = (k, hi) if sum(p ** k for p in probs) > 1 else (lo, k)
    k = (lo + hi) / 2
    fair = [p ** k for p in probs]
    s = sum(fair)
    return [f / s for f in fair]


def _sane(probs: list[float], max_overround: float) -> bool:
    return 1.0 <= sum(probs) <= max_overround


def _moneyline_sets(g: Game) -> dict[str, dict[str, float]]:
    """book -> {outcome name: price} for complete moneyline sets."""
    by_book: dict[str, dict[str, float]] = {}
    for q in g.quotes:
        if q.market == "h2h":
            by_book.setdefault(q.book, {})[q.name] = q.price
    n = max((len(v) for v in by_book.values()), default=0)
    return {b: v for b, v in by_book.items() if len(v) == n and n in (2, 3)}


def winners(g: Game, books: set[str], max_overround: float = 1.12, min_consensus_books: int = 3) -> GameView | None:
    sets = _moneyline_sets(g)
    fair: dict[str, float] | None = None
    source = ""
    pin = sets.get("pinnacle")
    if pin and _sane([american_to_prob(p) for p in pin.values()], max_overround):
        names = list(pin)
        fair = dict(zip(names, devig_n([american_to_prob(pin[n]) for n in names])))
        source = "Pinnacle"
    else:
        acc: dict[str, list[float]] = {}
        for b, prices in sets.items():
            imp = [american_to_prob(p) for p in prices.values()]
            if not _sane(imp, max_overround):
                continue
            for n, f in zip(prices, devig_n(imp)):
                acc.setdefault(n, []).append(f)
        counts = {len(v) for v in acc.values()}
        if acc and min(counts) >= min_consensus_books:
            fair = {n: sum(v) / len(v) for n, v in acc.items()}
            s = sum(fair.values())
            fair = {n: f / s for n, f in fair.items()}
            source = f"consensus of {min(counts)} books (no Pinnacle)"
    if not fair:
        return None
    outs = []
    for n, f in fair.items():
        best = max(((b, p[n]) for b, p in sets.items() if b in books and n in p),
                   key=lambda bp: american_to_decimal(bp[1]), default=(None, None))
        outs.append(Outcome(n, f, best[0], best[1]))
    outs.sort(key=lambda o: -o.fair)
    return GameView(g, outs, source)


def value_bets(g: Game, books: set[str], min_ev: float, max_overround: float = 1.10) -> list[ValueBet]:
    """Prices at allowed books that beat Pinnacle's de-vigged price at the same line."""
    pin: dict[tuple[str, str, float | None], float] = {}
    for q in g.quotes:
        if q.book == "pinnacle":
            pin[(q.market, q.name, q.point)] = q.price
    groups: list[list[tuple[str, str, float | None]]] = []
    ml = [k for k in pin if k[0] == "h2h"]
    if len(ml) in (2, 3):
        groups.append(ml)
    for k in pin:
        mk, name, pt = k
        if mk == "totals" and name == "Over" and ("totals", "Under", pt) in pin:
            groups.append([k, ("totals", "Under", pt)])
        if mk == "spreads" and pt is not None:
            other = [o for o in pin if o[0] == "spreads" and o[1] != name and o[2] == -pt]
            if len(other) == 1 and name < other[0][1]:
                groups.append([k, other[0]])
    out = []
    for grp in groups:
        imp = [american_to_prob(pin[k]) for k in grp]
        if not _sane(imp, max_overround):
            continue
        fair = dict(zip(grp, devig_n(imp)))
        best: dict[tuple, ValueBet] = {}
        for q in g.quotes:
            k = (q.market, q.name, q.point)
            if q.book not in books or k not in fair:
                continue
            vb = ValueBet(g, q.market, q.name, q.point, q.book, q.price, pin[k], fair[k])
            if vb.ev >= min_ev and (k not in best or vb.ev > best[k].ev):
                best[k] = vb
        out.extend(best.values())
    return out


@dataclass
class ParlayPlan:
    legs: list[GameView]
    hit_prob: float
    payout: float | None        # decimal payout if every leg is bet at its best listed price

    @property
    def fair_american(self) -> float:
        dec = 1 / self.hit_prob
        return (dec - 1) * 100 if dec >= 2 else -100 / (dec - 1)

    @property
    def ev(self) -> float | None:
        return None if self.payout is None else self.hit_prob * self.payout - 1


def favorites_parlay(views: list[GameView], legs: int) -> ParlayPlan | None:
    """The `legs` games whose favorite is most likely to win (one leg per game, draws excluded).
    Treats games as independent; books may price parlays differently than the product of legs."""
    cands = [v for v in views if v.favorite.name.lower() != "draw"]
    cands.sort(key=lambda v: -v.favorite.fair)
    pick = cands[:legs]
    if len(pick) < 2:
        return None
    hit = math.prod(v.favorite.fair for v in pick)
    payout = (math.prod(american_to_decimal(v.favorite.best_price) for v in pick)
              if all(v.favorite.best_price is not None for v in pick) else None)
    return ParlayPlan(pick, hit, payout)
