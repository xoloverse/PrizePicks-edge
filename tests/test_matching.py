import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from edgebot.domain import Prop
from edgebot.matching.matcher import MatchStatus, PropMatcher
from edgebot.matching.names import NameMatcher, normalize_name
from edgebot.matching.stats import StatMap
from edgebot.providers.odds import OddsEvent, QuotaTracker
from edgebot.providers.odds.propline import parse_odds_payload
from edgebot.settings import load_config

ROOT = Path(__file__).resolve().parents[1]
ODDS = json.loads((Path(__file__).parent / "fixtures" / "propline_odds_sample.json").read_text())
BEFORE = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)   # fixture games are later
EXCLUDED = {"prizepicks", "underdog"}


def test_normalize_name():
    assert normalize_name("Luka Dončić") == "luka doncic"
    assert normalize_name("C.J. Stroud") == "cj stroud"
    assert normalize_name("Wendell Carter Jr.") == "wendell carter"
    assert normalize_name("Shai Gilgeous-Alexander") == "shai gilgeous alexander"
    assert normalize_name("De'Andre Hunter") == "deandre hunter"
    assert normalize_name("Cole Caufield (MTL)") == "cole caufield"


def test_name_matcher_exact_fuzzy_alias_and_guard():
    books = ["Luka Doncic", "Wendell Carter Jr", "Jaylin Williams", "Nicolas Claxton"]
    m = NameMatcher(aliases={"Nic Claxton": "Nicolas Claxton"}, threshold=90)
    assert m.match("Luka Dončić", books).via == "exact"
    assert m.match("Wendell Carter Jr.", books).candidate == "Wendell Carter Jr"
    assert m.match("Nic Claxton", books).via == "alias"
    assert m.match("Jalen Williams", books) is None   # different player, same surname
    assert m.match("Nobody Here", books) is None


def test_stat_map():
    sm = StatMap.load(ROOT / "stat_map.yaml")
    assert sm.lookup("NBA", "Pts+Rebs+Asts") == "player_points_rebounds_assists"
    assert sm.lookup("NHL", "Shots On Goal") == "player_shots_on_goal"
    assert sm.lookup("NBA", "Fantasy Score") is None
    assert sm.lookup("UFC", "Significant Strikes") is None
    assert "player_shots_on_target" in sm.markets_for("EPL")
    assert "_SOCCER" not in sm.table


def test_parse_propline_real_shape():
    events, quotes = parse_odds_payload(ODDS, "NHL", {"player_shots_on_goal", "player_points"}, EXCLUDED, now=BEFORE)
    assert {e.event_id for e in events} == {"928059", "912903"}
    assert all(q.book not in EXCLUDED for q in quotes)          # DFS books dropped
    caufield = [q for q in quotes if normalize_name(q.player_name) == "cole caufield"
                and q.market == "player_shots_on_goal"]
    pin = {(q.side, q.line): q.price_american for q in caufield if q.book == "pinnacle"}
    assert pin == {("over", 2.5): -126, ("under", 2.5): -105}
    # Milestone "3+ Shots on Goal" -> Over 2.5, one-sided
    dk_ms = [q for q in caufield if q.book == "draftkings" and q.line_type == "milestone" and q.line == 2.5]
    assert dk_ms and all(q.side == "over" for q in dk_ms)
    assert all(q.last_update is not None for q in quotes)


def test_parse_skips_started_games():
    _, quotes = parse_odds_payload(ODDS, "NHL", {"player_shots_on_goal"}, EXCLUDED,
                                   now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert quotes == []


def test_parse_soccer_yes_only_is_one_sided():
    _, quotes = parse_odds_payload(ODDS, "UCL", {"anytime_goal_scorer", "player_shots"}, EXCLUDED, now=BEFORE)
    assert quotes and {q.side for q in quotes} == {"over"}
    assert {q.line for q in quotes if q.market == "anytime_goal_scorer"} == {0.5}


def _prop(name, stat, line, start, league="NHL"):
    return Prop(source="t", projection_id=f"{name}-{stat}-{line}", league=league, pp_league_id=8,
                pp_league_name=league, player_name=name, stat_type=stat, line_score=line,
                odds_type="standard", start_time=start)


def test_matcher_statuses():
    sm = StatMap.load(ROOT / "stat_map.yaml")
    events, quotes = parse_odds_payload(ODDS, "NHL", set(sm.markets_for("NHL")), EXCLUDED, now=BEFORE)
    start = next(e.commence_time for e in events if e.event_id == "928059")
    m = PropMatcher(sm, NameMatcher(threshold=90))
    props = [
        _prop("Cole Caufield", "Shots On Goal", 2.5, start),                        # exact
        _prop("Cole Caufield", "Shots On Goal", 3.5, start + timedelta(minutes=7)),  # other line
        _prop("Cole Caufield", "Faceoffs Won", 5.5, start),                          # unmapped
        _prop("Nobody Atall", "Shots On Goal", 2.5, start),                          # no player
        _prop("Cole Caufield", "Shots On Goal", 2.5, start + timedelta(days=2)),     # no event
    ]
    res = m.match_league(props, events, quotes)
    assert [r.status for r in res] == [MatchStatus.EXACT_LINE, MatchStatus.OTHER_LINE, MatchStatus.NO_STAT_MAP,
                                       MatchStatus.NO_PLAYER, MatchStatus.NO_EVENT]
    exact = res[0]
    assert {"pinnacle", "draftkings"} <= set(exact.two_way_books_at(2.5))
    # Bovada's "(MTL)" spelling is grouped with the same player
    assert any(q.book == "bovada" for q in exact.quotes)


def test_quota_tracker_reserve_and_lagging_headers():
    q = QuotaTracker(daily_limit=1000, reserve_fraction=0.10)
    assert q.can_spend()
    reset = datetime.now(timezone.utc) + timedelta(hours=3)
    q.update(1000, 895, 105, reset)
    assert q.can_spend(5) and not q.can_spend(6) and q.can_spend(6, essential=True)
    q.update(1000, 880, 120, reset)            # a lagging server reports less usage
    assert q.info.used == 895 and q.info.remaining == 105
    q.note_request()
    assert q.info.remaining == 104 and q.info.used == 896


def test_quota_rolls_over_after_reset():
    q = QuotaTracker(daily_limit=1000, reserve_fraction=0.10)
    q.update(1000, 1000, 0, datetime.now(timezone.utc) - timedelta(seconds=1))
    assert q.can_spend()
    assert q.info.used == 0 and q.info.remaining == 1000


def test_plan_flag():
    cfg = load_config(ROOT / "config.yaml")
    assert cfg.propline.plan == "free"
    assert not cfg.propline.grading_enabled and cfg.propline.daily_limit == 1000
    cfg.propline.plan = "hobby"
    assert cfg.propline.grading_enabled and cfg.propline.daily_limit == 5000
    assert "prizepicks" in cfg.excluded_books
    assert cfg.leagues["UCL"].odds_sport_key == "soccer_uefa_champions_league"
