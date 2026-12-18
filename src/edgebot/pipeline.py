"""One refresh: PrizePicks board -> odds -> match -> calibrate -> price.

Shared by the CLIs now and by the bot/scheduler later.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .matching.matcher import MatchedProp, PropMatcher
from .matching.names import NameMatcher
from .matching.stats import StatMap
from .pricing.engine import PriceFailure, PricedPick, PricingEngine
from .pricing.one_sided import MarginCalibration
from .providers.lines import BoardResult, LinesProvider, filter_props
from .providers.odds import OddsProvider, OddsResult
from .settings import AppConfig, Payouts


@dataclass
class RefreshResult:
    board: BoardResult
    odds: dict[str, OddsResult] = field(default_factory=dict)
    matched: list[MatchedProp] = field(default_factory=list)
    picks: list[PricedPick] = field(default_factory=list)       # priced (passing or not), best edge first
    failures: list[PriceFailure] = field(default_factory=list)
    calibration: MarginCalibration | None = None
    fresh_leagues: set[str] = field(default_factory=set)       # odds fetched this refresh (not cached)

    @property
    def passing(self) -> list[PricedPick]:
        return [p for p in self.picks if p.passes]


async def refresh(config: AppConfig, payouts: Payouts, stat_map: StatMap, lines: LinesProvider,
                  odds_provider: OddsProvider, leagues: list[str] | None = None,
                  aliases: dict[str, dict[str, str]] | None = None,
                  odds_cache: dict[str, OddsResult] | None = None,
                  now: datetime | None = None) -> RefreshResult:
    """With `odds_cache` (the bot), each league's odds are re-fetched only when due: see
    `odds_due`. Without it (CLIs), every league is fetched. Picks are priced as of their
    league's odds fetch time, so a cached league prices exactly as it did when fetched."""
    now = now or datetime.now(timezone.utc)
    leagues = leagues or config.enabled_leagues
    board = await lines.fetch_board(leagues)
    props = filter_props(board.props, config, now)
    result = RefreshResult(board=board)

    by_league: dict[str, list] = defaultdict(list)
    for p in props:
        by_league[p.league].append(p)

    for league, lp in by_league.items():
        # A league whose board has no mapped stat costs no PropLine request.
        cached = (odds_cache or {}).get(league)
        if not any(stat_map.lookup(league, p.stat_type) for p in lp):
            odds = OddsResult()
        elif cached is not None and not odds_due(config, league, lp, cached, now):
            odds = cached
        else:
            odds = await odds_provider.fetch_league_odds(league, stat_map.markets_for(league))
            result.fresh_leagues.add(league)
            if odds_cache is not None:
                odds_cache[league] = odds
        result.odds[league] = odds
        matcher = PropMatcher(stat_map, NameMatcher((aliases or {}).get(league), config.matching.fuzzy_threshold))
        result.matched.extend(matcher.match_league(lp, odds.events, odds.quotes))

    # Option A calibration uses every league that has both kinds of price.
    cal = MarginCalibration(config.one_sided.default_margin, config.one_sided.min_calibration_pairs)
    for league, odds in result.odds.items():
        if not config.leagues[league].allow_one_sided:
            cal.add_quotes(odds.quotes)
    result.calibration = cal

    engine = PricingEngine(config, payouts, cal)
    by_lg: dict[str, list[MatchedProp]] = defaultdict(list)
    for mp in result.matched:
        by_lg[mp.prop.league].append(mp)
    for league, mps in by_lg.items():
        picks, fails = engine.price_all(mps, min(now, result.odds[league].fetched_at)
                                        if league not in result.fresh_leagues else None)
        result.picks.extend(picks)
        result.failures.extend(fails)
    result.picks.sort(key=lambda p: p.edge, reverse=True)
    return result


def league_minutes(config: AppConfig, league: str, props: list, now: datetime) -> int:
    """Refresh cadence for one league: fast when one of its games starts within
    polling.active_window_hours, slow otherwise; a league can cap its fast pace."""
    window = now + timedelta(hours=config.polling.active_window_hours)
    if any(now < p.start_time <= window for p in props):
        return config.leagues[league].active_minutes or config.polling.active_minutes
    return config.polling.idle_minutes


def odds_due(config: AppConfig, league: str, props: list, cached: OddsResult, now: datetime) -> bool:
    if cached.errors or cached.skipped_for_quota:
        return True
    # 1 minute of slack so a 10-minute league isn't skipped by a tick landing a few seconds early.
    return now - cached.fetched_at >= timedelta(minutes=league_minutes(config, league, props, now) - 1)
