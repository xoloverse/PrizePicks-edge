from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.bot import embeds
from edgebot.db import init_db, session_scope
from edgebot.db.models import Entry, Pick
from edgebot.domain import Prop
from edgebot.entries import build_entries, valid_combo
from edgebot.matching.matcher import MatchedProp, MatchStatus
from edgebot.pricing.engine import PricedPick
from edgebot.pricing.payouts import entry_ev, reference_breakeven
from edgebot.settings import load_payouts
from edgebot.storage import record_posted_entries

ROOT = Path(__file__).resolve().parents[1]
PAYOUTS = load_payouts(ROOT / "payouts.yaml")
REF = reference_breakeven(PAYOUTS, "best")
NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)


def pick(pid, player, team, game, fair, league="NBA", side="over", estimated=False):
    prop = Prop(source="t", projection_id=pid, league=league, pp_league_id=7, pp_league_name=league,
                player_name=player, team=team, game_id=game, stat_type="Points", line_score=10.5,
                odds_type="standard", start_time=NOW + timedelta(hours=3))
    return PricedPick(matched=MatchedProp(prop, MatchStatus.EXACT_LINE), side=side, fair_prob=fair,
                      fair_over=fair if side == "over" else 1 - fair, breakeven=REF, edge=fair - REF.prob,
                      estimated=estimated, one_sided=False, passes=True)


@pytest.fixture
def board():
    return [
        pick("1", "Alpha One", "AAA", "g1", 0.64),
        pick("2", "Bravo Two", "BBB", "g1", 0.62),
        pick("3", "Charlie Three", "AAA", "g1", 0.61),     # 3rd leg from g1
        pick("4", "Delta Four", "CCC", "g2", 0.60),
        pick("5", "Echo Five", "DDD", "g2", 0.59),
        pick("6", "Foxtrot Six", "EEE", "g3", 0.58),
        pick("7", "Golf Seven", "FFF", "g3", 0.57),
        pick("8", "Alpha One", "AAA", "g1", 0.63),          # same player, different prop
    ]


def test_valid_combo_rules(board):
    a1, b2, c3, d4, *_ , a1_again = board
    assert valid_combo((a1, b2), 2)
    assert not valid_combo((a1, a1_again), 2)            # same player twice
    assert not valid_combo((a1, b2, c3), 2)              # 3 legs from one game
    assert valid_combo((a1, b2, c3), 3)
    same_team = (pick("x", "X", "AAA", "g1", 0.6), pick("y", "Y", "AAA", "g9", 0.6))
    assert not valid_combo(same_team, 2)                 # PrizePicks needs 2+ teams
    fighters = (pick("f1", "Fighter A", None, "u1", 0.6, "UFC"), pick("f2", "Fighter B", None, "u1", 0.6, "UFC"))
    assert valid_combo(fighters, 2)                      # no team: each fighter is their own


def test_best_entries_match_brute_force(board):
    entries = build_entries(board, PAYOUTS, max_legs_per_game=2)
    assert entries == sorted(entries, key=lambda e: e.ev, reverse=True)
    assert len({e.key for e in entries}) == len(entries)  # one per type/size
    p2 = next(e for e in entries if e.key == "power_2")
    assert [p.prop.projection_id for p in p2.legs] == ["1", "2"]
    assert p2.ev == pytest.approx(0.64 * 0.62 * PAYOUTS.power[2])
    f6 = next(e for e in entries if e.key == "flex_6")
    ids = {p.prop.projection_id for p in f6.legs}
    assert "8" not in ids or "1" not in ids
    assert sum(p.prop.game_id == "g1" for p in f6.legs) <= 2
    assert f6.ev == pytest.approx(entry_ev([p.fair_prob for p in f6.legs], "flex", PAYOUTS))
    assert set(f6.evs) == {"power", "flex"} and f6.evs["flex"] == f6.ev
    assert f6.p_all_hit == pytest.approx(
        __import__("math").prod(p.fair_prob for p in f6.legs))
    for e in entries:
        assert e.ev > 1 and valid_combo(e.legs, 2)


def test_filters_and_no_ev(board):
    only = build_entries(board, PAYOUTS, max_legs_per_game=2, sizes=[3], entry_types=["flex"], per_key=3)
    assert [e.key for e in only] == ["flex_3"] * 3
    assert only[0].ev >= only[1].ev >= only[2].ev
    coin_flips = [pick(str(i), f"P{i}", f"T{i}", f"g{i}", 0.52) for i in range(6)]
    assert build_entries(coin_flips, PAYOUTS, max_legs_per_game=2) == []
    assert build_entries(board[:1], PAYOUTS, max_legs_per_game=2) == []


def test_record_posted_entries_dedupes(tmp_path, board):
    init_db(f"sqlite:///{tmp_path}/e.db")
    entries = build_entries(board, PAYOUTS, max_legs_per_game=2)[:2]
    assert record_posted_entries(entries) == 2
    assert record_posted_entries(entries) == 0
    with session_scope() as s:
        rows = s.query(Entry).all()
        assert len(rows) == 2
        for r, e in zip(sorted(rows, key=lambda r: -r.ev), entries):
            assert r.entry_type == e.entry_type and r.size == e.size and r.ev == pytest.approx(e.ev)
            assert {l.pick.projection_id for l in r.legs} == {p.prop.projection_id for p in e.legs}
        # Legs shared by both entries are stored once as posted picks.
        n_unique = len({p.prop.projection_id for e in entries for p in e.legs})
        assert s.query(Pick).count() == n_unique


def test_best_embed(board):
    entries = build_entries(board, PAYOUTS, max_legs_per_game=2)
    d = embeds.best_embed(entries, refreshed_at=NOW - timedelta(minutes=2), pool=len(board), now=NOW).to_dict()
    top = entries[0]
    assert top.label in d["title"] and f"{top.ev_pct:+.1%}" in d["description"]
    assert all(p.prop.player_name in d["description"] for p in top.legs)
    assert d["fields"][0]["name"] == "Other sizes" and str(len(board)) in d["fields"][-1]["value"]
    assert embeds.DISCLAIMER in d["footer"]["text"] and "2 min ago" in d["footer"]["text"]
    assert len(str(d)) < 6000
    for word in ("lock", "guarantee"):
        assert word not in str(d).lower().replace("not guarantees", "")
    one = embeds.best_embed(entries[:1], refreshed_at=NOW, pool=8, size=entries[0].size,
                            entry_type=entries[0].entry_type, league="NBA", now=NOW).to_dict()
    assert one["title"] == f"Best entry: {entries[0].label} — NBA" and "Other sizes" not in str(one)
    empty = embeds.best_embed([], refreshed_at=NOW, pool=1, size=4, entry_type="power", now=NOW).to_dict()
    assert "No +EV entry" in empty["description"] and "4 picks" in empty["title"] and "Power" in empty["title"]
