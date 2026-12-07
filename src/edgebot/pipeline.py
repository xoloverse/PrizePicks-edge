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

    @property
    def passing(self) -> list[PricedPick]:
        return [p for p in self.picks if p.passes]


async def refresh(config: AppConfig, payouts: Payouts, stat_map: StatMap, lines: LinesProvider,
                  odds_provider: OddsProvider, leagues: list[str] | None = None,
                  aliases: dict[str, dict[str, str]] | None = None,
                  now: datetime | None = None) -> RefreshResult:
    leagues = leagues or config.enabled_leagues
    board = await lines.fetch_board(leagues)
    # Only price games inside the lookahead window; a league with nothing in it costs no odds request.
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(hours=config.polling.lookahead_hours)
    props = [p for p in filter_props(board.props, config) if now < p.start_time <= horizon]
    result = RefreshResult(board=board)

    by_league: dict[str, list] = defaultdict(list)
    for p in props:
        by_league[p.league].append(p)

    for league, lp in by_league.items():
        markets = stat_map.markets_for(league)
        odds = await odds_provider.fetch_league_odds(league, markets) if markets else OddsResult()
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
    result.picks, result.failures = engine.price_all(result.matched)
    return result
