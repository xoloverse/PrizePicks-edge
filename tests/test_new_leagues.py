"""CBB / CFB / TENNIS (added 2026-12-18) and the per-league odds cadence."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.domain import Prop
from edgebot.grading.boxscore import stat_value
from edgebot.grading.grader import PickRow, decide
from edgebot.matching.matcher import MatchStatus, PropMatcher
from edgebot.matching.names import NameMatcher
from edgebot.matching.stats import StatMap
from edgebot.pipeline import league_minutes, odds_due, refresh
from edgebot.pricing.engine import PricedPick, PricingEngine
from edgebot.pricing.one_sided import MarginCalibration
from edgebot.providers.lines import BoardResult
from edgebot.providers.odds import OddsResult
from edgebot.providers.odds.propline import parse_odds_payload
from edgebot.settings import load_config, load_payouts

ROOT = Path(__file__).resolve().parents[1]
# Real PropLine responses (2026-12-18), trimmed: one tennis match (Pinnacle, Hard Rock, Fanatics,
# Bovada "games won"), and Lisa Pigato's game log (12-5 win -> games_w 12).
TENNIS = json.loads((ROOT / "tests/fixtures/propline_odds_tennis.json").read_text())
PIGATO = json.loads((ROOT / "tests/fixtures/propline_player_games_pigato.json").read_text())
START = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
FETCHED = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def config():
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def sm():
    return StatMap.load(ROOT / "stat_map.yaml")


def _prop(name, stat, line, start, league="TENNIS", pid=None):
    return Prop(source="t", projection_id=pid or f"{name}-{stat}-{line}", league=league, pp_league_id=5,
                pp_league_name=league, player_name=name, stat_type=stat, line_score=line,
                odds_type="standard", start_time=start)


def test_new_leagues_configured(config, sm):
    assert config.leagues["CBB"].prizepicks_league_ids == [20]
    assert config.leagues["CFB"].odds_sport_key == "football_ncaaf"
    assert config.leagues["TENNIS"].active_minutes == 30
    assert sm.lookup("CBB", "Pts+Rebs+Asts") == "player_points_rebounds_assists"
    assert sm.lookup("CFB", "Receiving Yards") == "player_reception_yds"
    assert sm.lookup("TENNIS", "Total Games Won") == "player_games_won"
    # Match totals have no player on the book side; not mapped.
    assert sm.lookup("TENNIS", "Total Games") is None
    assert config.distributions.normal["CBB"]["player_points"] == {"sqrt": 1.6}


def test_tennis_games_won_prices_with_pinnacle(config, sm):
    events, quotes = parse_odds_payload(TENNIS, "TENNIS", set(sm.markets_for("TENNIS")),
                                        set(config.excluded_books), now=FETCHED)
    trav = [q for q in quotes if q.player_name == "Stefano Travaglia"]
    assert {q.book for q in trav} >= {"pinnacle", "hardrock", "bovada", "fanatics"}
    mp = PropMatcher(sm, NameMatcher(threshold=90)).match_league(
        [_prop("Stefano Travaglia", "Total Games Won", 12.5, START)], events, quotes)[0]
    assert mp.status is MatchStatus.EXACT_LINE
    engine = PricingEngine(config, load_payouts(ROOT / "payouts.yaml"),
                           MarginCalibration(config.one_sided.default_margin, 10))
    pick = engine.price(mp, FETCHED)
    assert isinstance(pick, PricedPick)
    # Pinnacle -114/-104 de-vigs to ~52% over; everyone agrees it's close to a coin flip.
    assert 0.48 < pick.fair_over < 0.58


def test_tennis_grading_uses_games_won(config):
    assert stat_value("TENNIS", "Total Games Won", {"games_w": 12.0, "games": 17.0}) == (12.0, None)
    # Scheduled 15:00Z, actually started 18:26Z ("followed by"): still the same match.
    pick = PickRow(id=1, league="TENNIS", player_name="Lisa Pigato", stat_type="Total Games Won", side="over", line=10.5,
                   start_time=datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc))
    d = decide(pick, PIGATO, datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc), config)
    assert d is not None and d.result == "won" and d.actual_value == 12.0
    assert config.grading.match_hours("TENNIS") == 10 and config.grading.match_hours("NBA") == 3


def test_college_box_scores_share_pro_keys():
    assert stat_value("CBB", "Pts+Rebs", {"points_rebounds": 11.0})[0] == 11.0
    assert stat_value("CFB", "Pass Yards", {"passing_yards": 253.0})[0] == 253.0


def test_league_cadence(config):
    now = FETCHED
    soon = [_prop("A", "Total Games Won", 10.5, now + timedelta(hours=2))]
    later = [_prop("A", "Points", 10.5, now + timedelta(hours=20), league="NBA")]
    assert league_minutes(config, "TENNIS", soon, now) == 30
    assert league_minutes(config, "NBA", [_prop("A", "Points", 1, now + timedelta(hours=2), "NBA")], now) == 10
    assert league_minutes(config, "NBA", later, now) == 60
    fresh = OddsResult(fetched_at=now - timedelta(minutes=20))
    assert not odds_due(config, "TENNIS", soon, fresh, now)
    assert odds_due(config, "NBA", [_prop("A", "Points", 1, now + timedelta(hours=2), "NBA")], fresh, now)
    assert odds_due(config, "TENNIS", soon, OddsResult(fetched_at=now, errors={"TENNIS": "boom"}), now)


class _Lines:
    name = "fake"

    def __init__(self, props):
        self.props = props

    async def fetch_board(self, leagues):
        return BoardResult(fetched_at=datetime.now(timezone.utc), props=self.props)


class _Odds:
    name = "fake"

    def __init__(self):
        self.calls = []
        self.clock = FETCHED

    async def fetch_league_odds(self, league, markets):
        self.calls.append(league)
        events, quotes = parse_odds_payload(TENNIS, league, set(markets), set(), now=FETCHED)
        return OddsResult(fetched_at=self.clock, events=events, quotes=quotes)


async def test_refresh_reuses_cached_odds_and_skips_unmapped(config, sm):
    now = START - timedelta(hours=3)
    props = [_prop("Stefano Travaglia", "Total Games Won", 12.5, START),
             _prop("Nobody", "Fantasy Score", 20.5, START, league="CBB")]   # unmapped: no request
    lines, odds, cache = _Lines(props), _Odds(), {}
    payouts = load_payouts(ROOT / "payouts.yaml")
    r1 = await refresh(config, payouts, sm, lines, odds, ["TENNIS", "CBB"], odds_cache=cache, now=now)
    assert odds.calls == ["TENNIS"] and r1.fresh_leagues == {"TENNIS"}
    assert any(m.status is MatchStatus.NO_STAT_MAP for m in r1.matched)   # still reported
    r2 = await refresh(config, payouts, sm, lines, odds, ["TENNIS", "CBB"], odds_cache=cache,
                       now=now + timedelta(minutes=10))
    assert odds.calls == ["TENNIS"] and r2.fresh_leagues == set()
    odds.clock = now + timedelta(minutes=31)
    r3 = await refresh(config, payouts, sm, lines, odds, ["TENNIS", "CBB"], odds_cache=cache,
                       now=now + timedelta(minutes=31))
    assert odds.calls == ["TENNIS", "TENNIS"] and r3.fresh_leagues == {"TENNIS"}
