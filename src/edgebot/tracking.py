"""/track: parse an entry the user placed, match each leg to the PrizePicks board, price it.

Leg text, comma/semicolon/newline separated:  "<player> <O|U|over|under|more|less><line> <stat>"
e.g. "Schaefer U0.5 Ast, Giannis U0.5 3PTM, Siakam under 23.5 points".
Players match by (partial) name, stats by common abbreviations or fuzzy name. Every board line
counts (goblin/demon included) and the leg is priced at the user's own line, which may differ
from the current board line.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from rapidfuzz import fuzz, process

from .domain import Prop
from .matching.matcher import MatchedProp, PropMatcher
from .matching.names import NameMatcher, normalize_name
from .matching.stats import StatMap
from .pricing.engine import PriceFailure, PricedPick, PricingEngine
from .pricing.payouts import entry_ev
from .providers.odds import OddsResult
from .settings import AppConfig, Payouts

_LEG = re.compile(
    r"^\s*(?P<name>.+?)\s+(?P<side>o|u|over|under|more|less|higher|lower)\s*(?P<line>\d+(?:\.\d+)?)\s+(?P<stat>.+?)\s*$",
    re.IGNORECASE)
_OVER = {"o", "over", "more", "higher"}

# abbreviation -> PrizePicks stat_type candidates (first one the player has wins)
STAT_ALIASES: dict[str, list[str]] = {
    "pts": ["Points"], "points": ["Points"], "point": ["Points"],
    "reb": ["Rebounds"], "rebs": ["Rebounds"], "rebounds": ["Rebounds"],
    "ast": ["Assists"], "asts": ["Assists"], "assists": ["Assists"],
    "pra": ["Pts+Rebs+Asts"], "pr": ["Pts+Rebs"], "pa": ["Pts+Asts"], "ra": ["Rebs+Asts"],
    "3pm": ["3-PT Made"], "3ptm": ["3-PT Made"], "3s": ["3-PT Made"], "threes": ["3-PT Made"],
    "3pa": ["3-PT Attempted"], "blk": ["Blocked Shots"], "blocks": ["Blocked Shots"],
    "stl": ["Steals"], "steals": ["Steals"], "bs": ["Blks+Stls"], "stocks": ["Blks+Stls"],
    "to": ["Turnovers"], "tov": ["Turnovers"], "turnovers": ["Turnovers"],
    "fga": ["FG Attempted"], "fgm": ["FG Made"], "fta": ["Free Throws Attempted"], "ftm": ["Free Throws Made"],
    "sog": ["Shots On Goal"], "shots": ["Shots On Goal", "Shots"], "goals": ["Goals"],
    "saves": ["Goalie Saves"], "hits": ["Hits"], "ppp": ["Power Play Points"],
    "pass yds": ["Pass Yards"], "rush yds": ["Rush Yards"], "rec yds": ["Receiving Yards"],
    "rec": ["Receptions"], "receptions": ["Receptions"], "sot": ["Shots On Target"],
}


@dataclass
class ParsedLeg:
    text: str
    name: str
    side: str        # over | under
    line: float
    stat: str


@dataclass
class TrackedLeg:
    parsed: ParsedLeg
    prop: Prop                      # board prop, re-lined at the user's line
    board_line: float               # the board's line when tracked
    matched: MatchedProp | None = None
    priced: PricedPick | None = None
    no_price_reason: str | None = None

    @property
    def fair_prob(self) -> float | None:
        if self.priced is None:
            return None
        p = self.priced
        return p.fair_over if self.parsed.side == "over" else 1 - p.fair_over


@dataclass
class TrackResult:
    legs: list[TrackedLeg] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def parse_legs(text: str) -> tuple[list[ParsedLeg], list[str]]:
    legs, errors = [], []
    for chunk in re.split(r"[,;\n]+", text):
        if not chunk.strip():
            continue
        m = _LEG.match(chunk)
        if not m:
            errors.append(f"`{chunk.strip()}`: couldn't read it. Use `Name U23.5 Points`.")
            continue
        legs.append(ParsedLeg(chunk.strip(), m["name"].strip(), "over" if m["side"].lower() in _OVER else "under",
                              float(m["line"]), m["stat"].strip()))
    return legs, errors


def _stat_for(stat_text: str, available: list[str]) -> str | None:
    key = stat_text.lower().strip()
    for cand in STAT_ALIASES.get(key, []):
        if cand in available:
            return cand
    exact = [s for s in available if s.lower() == key]
    if exact:
        return exact[0]
    best = process.extractOne(key, available, scorer=fuzz.WRatio, processor=str.lower)
    return best[0] if best and best[1] >= 80 else None


def find_board_prop(leg: ParsedLeg, board: list[Prop]) -> tuple[Prop | None, str | None]:
    """Board prop for this player + stat, closest to the user's line. (prop, error)."""
    by_player: dict[str, list[Prop]] = {}
    for p in board:
        by_player.setdefault(p.player_name, []).append(p)
    if not by_player:
        return None, "the PrizePicks board is empty right now"
    norm = {n: normalize_name(n) for n in by_player}
    key = normalize_name(leg.name)
    scored = process.extract(key, norm, scorer=fuzz.WRatio, limit=6)
    cands = [(name, score) for _, score, name in scored if score >= 85]
    if not cands:
        return None, f"`{leg.name}`: no player by that name on the board (game may have started)"
    with_stat = [(n, sc, _stat_for(leg.stat, sorted({p.stat_type for p in by_player[n]}))) for n, sc in cands]
    with_stat = [x for x in with_stat if x[2]]
    if not with_stat:
        stats = sorted({p.stat_type for p in by_player[cands[0][0]]})
        return None, f"`{leg.text}`: no `{leg.stat}` prop for {cands[0][0]} (has: {', '.join(stats[:12])})"
    with_stat.sort(key=lambda x: -x[1])
    if len(with_stat) > 1 and with_stat[0][1] - with_stat[1][1] < 3 and with_stat[0][0] != with_stat[1][0]:
        names = " / ".join(x[0] for x in with_stat[:3])
        return None, f"`{leg.name}` matches more than one player ({names}): add the first name"
    name, _, stat = with_stat[0]
    props = [p for p in by_player[name] if p.stat_type == stat]
    # Prefer standard lines, then the line closest to the user's.
    props.sort(key=lambda p: (abs(p.effective_line - leg.line), p.odds_type != "standard"))
    return props[0], None


def track_entry(text: str, board: list[Prop], odds: dict[str, OddsResult], config: AppConfig, stat_map: StatMap,
                engine: PricingEngine, aliases: dict[str, dict[str, str]] | None = None,
                now: datetime | None = None) -> TrackResult:
    now = now or datetime.now(timezone.utc)
    out = TrackResult()
    parsed, out.errors = parse_legs(text)
    upcoming = [p for p in board if p.start_time > now]
    for leg in parsed:
        prop, err = find_board_prop(leg, upcoming)
        if err:
            out.errors.append(err)
            continue
        relined = prop.model_copy(update={"line_score": leg.line, "flash_sale_line_score": None,
                                          "odds_type": "standard", "allowed_wager_types": None})
        tl = TrackedLeg(parsed=leg, prop=relined, board_line=prop.effective_line)
        lo = odds.get(prop.league)
        if lo is None:
            tl.no_price_reason = "no odds for this league"
        else:
            matcher = PropMatcher(stat_map, NameMatcher((aliases or {}).get(prop.league),
                                                        config.matching.fuzzy_threshold))
            tl.matched = matcher.match_league([relined], lo.events, lo.quotes)[0]
            if not tl.matched.quotes:
                tl.no_price_reason = tl.matched.status.value.replace("_", " ")
            else:
                r = engine.price(tl.matched, now)
                if isinstance(r, PriceFailure):
                    tl.no_price_reason = r.reason.replace("_", " ")
                else:
                    tl.priced = r
        out.legs.append(tl)
    seen = set()
    for tl in out.legs:
        k = (tl.prop.player_name, tl.prop.stat_type)
        if k in seen:
            out.errors.append(f"`{tl.parsed.text}`: same player and stat twice")
        seen.add(k)
    return out


def scaled_payouts(payouts: Payouts, entry_type: str, size: int, multiplier: float) -> Payouts:
    """payouts.yaml scaled so the all-hit payout equals the user's actual multiplier
    (PrizePicks varies payouts by lineup; the user's slip is the truth for their entry)."""
    if entry_type == "power":
        return payouts.model_copy(update={"power": {**payouts.power, size: multiplier}})
    table = payouts.flex.get(size)
    if not table:
        raise ValueError(f"no {size}-pick Flex in payouts.yaml")
    k = multiplier / table[size]
    return payouts.model_copy(update={"flex": {**payouts.flex, size: {h: m * k for h, m in table.items()}}})


def tracked_ev(probs: list[float], entry_type: str, multiplier: float, payouts: Payouts) -> float:
    return entry_ev(probs, entry_type, scaled_payouts(payouts, entry_type, len(probs), multiplier))
