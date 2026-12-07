"""Match PrizePicks props to sportsbook quotes.

A prop matches when we find, in the same league:
  1. an odds event starting within `event_window` of the prop's start time,
  2. a market for the prop's stat (stat_map.yaml),
  3. the player's name among that market's quotes (alias table, exact, fuzzy).
Then we classify what the books offer for that line. The de-vig and
line-mismatch math (Phase 3) works from MatchedProp.quotes.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum

from ..domain import Prop
from ..providers.odds import BookQuote, OddsEvent
from .names import NameMatcher, normalize_name
from .stats import StatMap


class MatchStatus(str, Enum):
    EXACT_LINE = "exact_line"            # >=1 book has Over+Under at the PrizePicks line
    OTHER_LINE = "other_line"            # two-way prices exist, but only at other lines
    ONE_SIDED_ONLY = "one_sided_only"    # books only post one side (can't de-vig)
    NO_PLAYER = "no_player"              # market exists in the event, player not found
    NO_MARKET = "no_market"              # event found, nobody posts this market for it
    NO_EVENT = "no_event"                # no odds event near this game time
    NO_STAT_MAP = "no_stat_map"          # stat type not in stat_map.yaml

    @property
    def is_match(self) -> bool:
        return self in (MatchStatus.EXACT_LINE, MatchStatus.OTHER_LINE)


@dataclass
class MatchedProp:
    prop: Prop
    status: MatchStatus
    market: str | None = None
    event: OddsEvent | None = None
    book_player_name: str | None = None
    name_via: str | None = None
    quotes: list[BookQuote] = field(default_factory=list)   # this player+market, all lines/books

    def two_way_books_at(self, line: float) -> list[str]:
        sides: dict[str, set[str]] = defaultdict(set)
        for q in self.quotes:
            if q.line == line:
                sides[q.book].add(q.side)
        return sorted(b for b, s in sides.items() if s == {"over", "under"})

    def two_way_lines(self) -> list[float]:
        sides: dict[tuple[str, float], set[str]] = defaultdict(set)
        for q in self.quotes:
            sides[(q.book, q.line)].add(q.side)
        return sorted({line for (_, line), s in sides.items() if s == {"over", "under"}})


class PropMatcher:
    def __init__(self, stat_map: StatMap, name_matcher: NameMatcher,
                 event_window: timedelta = timedelta(hours=3)):
        self.stat_map = stat_map
        self.names = name_matcher
        self.event_window = event_window

    def match_league(self, props: list[Prop], events: list[OddsEvent],
                     quotes: list[BookQuote]) -> list[MatchedProp]:
        # (event_id, market) -> normalized player -> quotes
        idx: dict[tuple[str, str], dict[str, list[BookQuote]]] = defaultdict(lambda: defaultdict(list))
        spelling: dict[tuple[str, str], dict[str, str]] = defaultdict(dict)
        for q in quotes:
            key = (q.event_id, q.market)
            n = normalize_name(q.player_name)
            idx[key][n].append(q)
            spelling[key].setdefault(n, q.player_name)

        out: list[MatchedProp] = []
        for p in props:
            market = self.stat_map.lookup(p.league, p.stat_type)
            if market is None:
                out.append(MatchedProp(p, MatchStatus.NO_STAT_MAP))
                continue
            near = sorted(
                (e for e in events if abs(e.commence_time - p.start_time) <= self.event_window),
                key=lambda e: abs(e.commence_time - p.start_time),
            )
            if not near:
                out.append(MatchedProp(p, MatchStatus.NO_EVENT, market=market))
                continue
            found = None
            any_market = False
            for ev in near:
                names = list(spelling.get((ev.event_id, market), {}).values())
                any_market = any_market or bool(names)
                m = self.names.match(p.player_name, names)
                if m:
                    found = (ev, m)
                    break
            if found is None:
                out.append(MatchedProp(p, MatchStatus.NO_PLAYER if any_market else MatchStatus.NO_MARKET,
                                       market=market, event=near[0]))
                continue
            ev, m = found
            qs = idx[(ev.event_id, market)][normalize_name(m.candidate)]
            mp = MatchedProp(p, MatchStatus.ONE_SIDED_ONLY, market=market, event=ev,
                             book_player_name=m.candidate, name_via=m.via, quotes=qs)
            if mp.two_way_books_at(p.effective_line):
                mp.status = MatchStatus.EXACT_LINE
            elif mp.two_way_lines():
                mp.status = MatchStatus.OTHER_LINE
            out.append(mp)
        return out
