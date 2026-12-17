import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot import gamelines as gl
from edgebot.bot import embeds
from edgebot.pricing.odds import american_to_prob

ROOT = Path(__file__).resolve().parents[1]
# Real PropLine /sports/hockey_nhl/odds?markets=h2h,spreads,totals (2026-12-17), trimmed
PAYLOAD = json.loads((ROOT / "tests/fixtures/propline_gamelines_nhl.json").read_text())
NOW = datetime(2026, 12, 17, 17, 26, tzinfo=timezone.utc)
BOOKS = {"draftkings", "fanduel", "betmgm", "novig", "hardrock"}


@pytest.fixture
def games():
    return gl.parse_games(PAYLOAD, "NHL", NOW, 36, 15)


def test_parse_keeps_fresh_pregame_main_markets(games):
    assert len(games) == 3
    g = games[0]
    assert g.home == "Pittsburgh Penguins" and g.away == "Los Angeles Kings"
    assert {q.market for q in g.quotes} == {"h2h", "spreads", "totals"}
    # DraftKings spells teams "PIT Penguins"; keyed by side so it lines up with other books
    dk = {q.name: q.price for q in g.quotes if q.book == "draftkings" and q.market == "h2h"}
    assert dk == {"home": -122.0, "away": 102.0}
    assert g.display("home") == "Pittsburgh Penguins" and g.display("draw") == "Draw"
    # an hour later every quote is stale, so nothing is returned
    assert gl.parse_games(PAYLOAD, "NHL", NOW + timedelta(hours=1), 36, 15) == []
    # outside the lookahead
    assert gl.parse_games(PAYLOAD, "NHL", NOW, 1, 15) == []


def test_devig_n_sums_to_one_and_keeps_order():
    imp = [american_to_prob(p) for p in (-104, 274, 294)]   # real EPL 3-way line
    fair = gl.devig_n(imp)
    assert sum(fair) == pytest.approx(1)
    assert fair[0] > fair[2] > fair[1] or fair[0] > fair[1]
    assert all(f < i for f, i in zip(fair, imp))


def test_winners_from_pinnacle(games):
    v = gl.winners(games[0], BOOKS)
    assert v.source == "Pinnacle"
    assert sum(o.fair for o in v.outcomes) == pytest.approx(1)
    assert v.outcomes[0].fair >= v.outcomes[1].fair
    for o in v.outcomes:
        assert o.best_book in BOOKS and o.best_price is not None
    only_dk = gl.winners(games[0], {"draftkings"})
    assert [o.best_book for o in only_dk.outcomes] == ["draftkings", "draftkings"]


def test_consensus_when_no_pinnacle(games):
    g = games[0]
    no_pin = gl.Game(g.league, g.event_id, g.home, g.away, g.start, [q for q in g.quotes if q.book != "pinnacle"])
    v = gl.winners(no_pin, BOOKS)
    assert v is not None and "consensus" in v.source
    assert sum(o.fair for o in v.outcomes) == pytest.approx(1)


def test_value_bets_are_positive_ev_at_allowed_books(games):
    bets = [b for g in games for b in gl.value_bets(g, BOOKS, 0.0)]
    assert bets and all(b.ev >= 0 and b.book in BOOKS for b in bets)
    for b in bets:
        assert b.fair == pytest.approx(b.fair)  # fair from Pinnacle's pair at the same line
    # never compares a book with itself
    assert not [b for b in bets if b.book == "pinnacle"]


def test_favorites_parlay_math(games):
    views = [gl.winners(g, BOOKS) for g in games]
    plan = gl.favorites_parlay(views, 3)
    assert len(plan.legs) == 3
    exp = 1.0
    for v in plan.legs:
        exp *= v.favorite.fair
    assert plan.hit_prob == pytest.approx(exp)
    assert plan.ev == pytest.approx(plan.hit_prob * plan.payout - 1)
    assert gl.favorites_parlay(views[:1], 3) is None
    # most likely favorites come first
    favs = [v.favorite.fair for v in plan.legs]
    assert favs == sorted(favs, reverse=True)


def test_gamelines_embeds_render(games):
    views = [gl.winners(g, BOOKS) for g in games]
    bets = [b for g in games for b in gl.value_bets(g, BOOKS, 0.0)]
    for e in (embeds.gamelines_winners_embed(views, league="NHL", book=None, errors={}, fetched_at=NOW, now=NOW),
              embeds.gamelines_value_embed(bets, league=None, book=None, errors={"NFL": "boom"}, fetched_at=NOW,
                                           now=NOW),
              embeds.gamelines_parlay_embed(gl.favorites_parlay(views, 3), legs=3, book=None, errors={},
                                            fetched_at=NOW, now=NOW)):
        d = e.to_dict()
        assert embeds.DISCLAIMER in d["footer"]["text"]
        assert "lock" not in str(d).lower() and "guaranteed" not in str(d).lower()
    p = embeds.gamelines_parlay_embed(gl.favorites_parlay(views, 3), legs=3, book=None, errors={},
                                      fetched_at=NOW, now=NOW).to_dict()
    assert "Chance **all 3 win" in p["description"] and "lose the whole stake" in p["description"]
