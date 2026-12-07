from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot import grading
from edgebot.bot import embeds
from edgebot.db import init_db, session_scope
from edgebot.db.models import Entry
from edgebot.domain import Prop
from edgebot.matching.stats import StatMap
from edgebot.pricing.engine import PricingEngine
from edgebot.pricing.payouts import entry_ev
from edgebot.providers.odds import BookQuote, OddsEvent, OddsResult
from edgebot.results import summarize
from edgebot.settings import load_config, load_payouts
from edgebot.storage import record_tracked_entry
from edgebot.tracking import find_board_prop, parse_legs, scaled_payouts, track_entry, tracked_ev

ROOT = Path(__file__).resolve().parents[1]
CFG = load_config(ROOT / "config.yaml")
PAYOUTS = load_payouts(ROOT / "payouts.yaml")
STATS = StatMap.load(ROOT / "stat_map.yaml")
NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
START = NOW + timedelta(hours=6)


def prop(pid, player, stat, line, league="NBA", team="IND", odds_type="standard"):
    return Prop(source="t", projection_id=pid, league=league, pp_league_id=7 if league == "NBA" else 8,
                pp_league_name=league, player_name=player, team=team, game_id="g1", stat_type=stat,
                line_score=line, odds_type=odds_type, start_time=START)


BOARD = [
    prop("1", "Pascal Siakam", "Points", 22.5), prop("2", "Pascal Siakam", "Assists", 3.5),
    prop("3", "Kelly Oubre Jr.", "Pts+Asts", 12.5),
    prop("4", "Giannis Antetokounmpo", "3-PT Made", 0.5, team="MIA", odds_type="demon"),
    prop("5", "Thanasis Antetokounmpo", "Points", 2.5, team="MIA"),
    prop("6", "Matthew Schaefer", "Assists", 0.5, league="NHL", team="NYI"),
    prop("7", "Jalen Williams", "Points", 20.5, team="OKC"), prop("8", "Jaylin Williams", "Points", 6.5, team="OKC"),
]


def q(player, market, side, line, price, book):
    return BookQuote(event_id="e1", book=book, market=market, player_name=player, side=side, line=line,
                     price_american=price, last_update=NOW - timedelta(minutes=2), line_type="main")


def odds():
    ev = OddsEvent(event_id="e1", league="NBA", home_team="Indiana Pacers", away_team="Miami Heat",
                   commence_time=START)
    quotes = []
    for book in ("pinnacle", "draftkings", "fanduel"):
        quotes += [q("Pascal Siakam", "player_points", "over", 23.5, +120, book),
                   q("Pascal Siakam", "player_points", "under", 23.5, -150, book)]
    return {"NBA": OddsResult(events=[ev], quotes=quotes)}


def test_parse_legs():
    legs, errs = parse_legs("Schaefer U0.5 Ast, Giannis under 0.5 3PTM; Siakam o23.5 points\nbad leg, Clowney More 3.5 Reb")
    assert [(l.name, l.side, l.line, l.stat) for l in legs] == [
        ("Schaefer", "under", 0.5, "Ast"), ("Giannis", "under", 0.5, "3PTM"),
        ("Siakam", "over", 23.5, "points"), ("Clowney", "over", 3.5, "Reb")]
    assert len(errs) == 1 and "bad leg" in errs[0]


def test_find_board_prop():
    leg = lambda t: parse_legs(t)[0][0]  # noqa: E731
    p, err = find_board_prop(leg("Siakam U23.5 Pts"), BOARD)
    assert err is None and p.projection_id == "1"                    # line moved 23.5 -> 22.5, still found
    p, _ = find_board_prop(leg("Oubre U13.5 PA"), BOARD)
    assert p.stat_type == "Pts+Asts"
    p, _ = find_board_prop(leg("Antetokounmpo U0.5 3PTM"), BOARD)
    assert p.player_name == "Giannis Antetokounmpo"                   # only Giannis has 3PTM; demon line counts
    p, _ = find_board_prop(leg("Schaefer U0.5 Assists"), BOARD)
    assert p.league == "NHL"
    _, err = find_board_prop(leg("Williams O10.5 Pts"), BOARD)
    assert "more than one player" in err
    _, err = find_board_prop(leg("Siakam O1.5 Steals"), BOARD)
    assert "no `Steals` prop" in err and "Points" in err
    _, err = find_board_prop(leg("Zzyzx Qwerty O1.5 Pts"), BOARD)
    assert "no player" in err


def test_track_entry_prices_at_users_line():
    eng = PricingEngine(CFG, PAYOUTS)
    tr = track_entry("Siakam U23.5 Pts, Oubre U13.5 PA", BOARD, odds(), CFG, STATS, eng, now=NOW)
    assert tr.errors == []
    siakam, oubre = tr.legs
    assert siakam.prop.effective_line == 23.5 and siakam.board_line == 22.5
    assert siakam.fair_prob == pytest.approx(1 - siakam.priced.fair_over) and siakam.fair_prob > 0.55
    assert oubre.fair_prob is None and oubre.no_price_reason                # no quotes for that market
    dup = track_entry("Siakam U23.5 Pts, Pascal Siakam O22.5 Points", BOARD, odds(), CFG, STATS, eng, now=NOW)
    assert any("same player and stat" in e for e in dup.errors)


def test_scaled_payouts_and_ev():
    sp = scaled_payouts(PAYOUTS, "power", 6, 55.75)
    assert sp.power[6] == 55.75 and sp.power[5] == PAYOUTS.power[5]
    probs = [0.553, 0.549, 0.543, 0.571, 0.565, 0.572]
    assert tracked_ev(probs, "power", 55.75, PAYOUTS) == pytest.approx(55.75 * __import__("math").prod(probs))
    sf = scaled_payouts(PAYOUTS, "flex", 6, 30.0)
    k = 30.0 / PAYOUTS.flex[6][6]
    assert sf.flex[6][5] == pytest.approx(PAYOUTS.flex[6][5] * k)
    assert tracked_ev(probs, "flex", 30.0, PAYOUTS) == pytest.approx(entry_ev(probs, "flex", sf))


async def test_tracked_entry_is_graded_and_reported(tmp_path):
    init_db(f"sqlite:///{tmp_path}/t.db")
    eng = PricingEngine(CFG, PAYOUTS)
    tr = track_entry("Siakam U23.5 Pts, Oubre U13.5 PA", BOARD, odds(), CFG, STATS, eng, now=NOW)
    eid = record_tracked_entry(tr.legs, "power", 5.0, 15.0, None)
    with session_scope() as s:
        e = s.get(Entry, eid)
        assert e.source == "user" and e.stake == 5.0 and e.to_win == 15.0 and len(e.legs) == 2
        legs = {l.pick.player_name: l.pick for l in e.legs}
        assert legs["Pascal Siakam"].line == 23.5 and legs["Pascal Siakam"].odds_event_id == "e1"
        assert legs["Kelly Oubre Jr."].fair_prob == 0.0 and not legs["Kelly Oubre Jr."].posted

    class Odds:
        name = "propline"

        async def fetch_scores(self, league, days_from=3):
            return [{"id": "e1", "status": "final"}]

        async def fetch_event_stats(self, league, event_id):
            return {"stats": [
                {"player_name": "Pascal Siakam", "team_abbr": "IND", "stat_type": "points", "stat_value": 19.0},
                {"player_name": "Kelly Oubre Jr.", "team_abbr": "IND", "stat_type": "points_assists",
                 "stat_value": 11.0}]}

    later = START + timedelta(hours=4)
    counts = await grading.run_grading(Odds(), now=later)
    assert counts == {"won": 2}                    # unpriced legs are graded too
    r = summarize(PAYOUTS, days=7, now=later)
    assert r.picks.decided == 0                                              # bot record excludes /track legs
    (t,) = r.mine
    assert t.returned == pytest.approx(15.0) and t.profit == pytest.approx(10.0) and t.hits == 2
    d = str(embeds.results_embed(r).to_dict())
    assert "Your entries" in d and "+$10.00" in d


def test_track_embed_and_pacific_times():
    eng = PricingEngine(CFG, PAYOUTS)
    tr = track_entry("Siakam U23.5 Pts", BOARD, odds(), CFG, STATS, eng, now=NOW)
    embeds.set_display_timezone("America/Los_Angeles")
    d = embeds.track_embed(12, tr.legs, entry_type="power", stake=5, to_win=278.75, ev=1.2, now=NOW).to_dict()
    assert "#12" in d["title"] and "55.75×" in d["description"] and "board now 22.5" in d["description"]
    assert "Mon 4:00 PM PT" in d["description"]                              # 00:00 UTC Tue = 4 PM PST Mon
    bad = embeds.track_embed(None, [], entry_type="power", stake=5, to_win=4, ev=None, errors=["x"]).to_dict()
    assert bad["title"].startswith("Not tracked") and bad["fields"][0]["value"] == "x"
    embeds.set_display_timezone("America/New_York")
    assert "Mon 7:00 PM ET" in embeds._game_time(START)
    embeds.set_display_timezone("America/Los_Angeles")
