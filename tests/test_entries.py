from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.bot import embeds
from edgebot.db import init_db, session_scope
from edgebot.db.models import Entry
from edgebot.domain import Prop
from edgebot.matching.matcher import MatchedProp, MatchStatus
from edgebot.pricing.engine import PricedPick
from edgebot.pricing.entries import build_best_entry, negatively_correlated
from edgebot.pricing.payouts import entry_ev, reference_breakeven
from edgebot.settings import load_payouts
from edgebot.storage import record_entry

ROOT = Path(__file__).resolve().parents[1]
PAYOUTS = load_payouts(ROOT / "payouts.yaml")
REF = reference_breakeven(PAYOUTS, "best")
START = datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc)
_id = iter(range(10_000))


def pick(player, team, game, fair, side="over", market="player_points", league="NBA", passes=True):
    pid = str(next(_id))
    prop = Prop(source="t", projection_id=pid, league=league, pp_league_id=7, pp_league_name=league,
                player_name=player, team=team, game_id=game, stat_type=market, line_score=10.5,
                odds_type="standard", start_time=START)
    mp = MatchedProp(prop, MatchStatus.EXACT_LINE, market=market)
    return PricedPick(matched=mp, side=side, fair_prob=fair, fair_over=fair if side == "over" else 1 - fair,
                      breakeven=REF, edge=fair - REF.prob, estimated=False, one_sided=False, passes=passes)


def test_best_entry_respects_game_and_player_limits():
    picks = [pick(f"A{i}", "AAA", "g1", 0.62 - i * 0.001) for i in range(5)]        # 5 legs in one game
    picks += [pick("B0", "BBB", "g2", 0.60), pick("B0", "BBB", "g2", 0.595, market="player_rebounds")]
    picks += [pick(f"C{i}", "CCC", f"g{3 + i}", 0.57) for i in range(5)]
    plan = build_best_entry(picks, 6, "auto", PAYOUTS, max_per_game=2)
    assert plan.size == 6
    games = [l.prop.game_id for l in plan.legs]
    assert max(games.count(g) for g in set(games)) <= 2
    names = [l.prop.player_name for l in plan.legs]
    assert len(names) == len(set(names))
    assert plan.ev == pytest.approx(max(plan.power_ev, plan.flex_ev))
    assert plan.ev == pytest.approx(entry_ev([l.fair_prob for l in plan.legs], plan.entry_type, PAYOUTS))


def test_entry_picks_highest_ev_legs_and_type():
    picks = [pick(f"P{i}", f"T{i}", f"g{i}", p) for i, p in enumerate([0.60, 0.59, 0.58, 0.57, 0.56, 0.555, 0.50])]
    plan = build_best_entry(picks, 6, "auto", PAYOUTS)
    assert {l.fair_prob for l in plan.legs} == {0.60, 0.59, 0.58, 0.57, 0.56, 0.555}
    assert plan.ev > 1 and plan.all_legs_pass
    pw = build_best_entry(picks, 6, "power", PAYOUTS)
    assert pw.entry_type == "power" and pw.ev == pytest.approx(pw.power_ev)


def test_negative_correlation_blocked():
    qb_under = pick("QB", "KC", "g1", 0.62, side="under", market="player_pass_yds", league="NFL")
    wr_over = pick("WR", "KC", "g1", 0.61, side="over", market="player_reception_yds", league="NFL")
    wr_under = pick("WR2", "KC", "g1", 0.61, side="under", market="player_reception_yds", league="NFL")
    assert negatively_correlated(qb_under, wr_over)
    assert not negatively_correlated(qb_under, wr_under)
    others = [pick(f"O{i}", f"T{i}", f"g{10 + i}", 0.56) for i in range(5)]
    plan = build_best_entry([qb_under, wr_over] + others, 6, "auto", PAYOUTS)
    names = {l.prop.player_name for l in plan.legs}
    assert not {"QB", "WR"} <= names


def test_needs_two_teams_and_enough_legs():
    same_team = [pick(f"S{i}", "AAA", f"g{i}", 0.6) for i in range(6)]
    assert build_best_entry(same_team, 6, "auto", PAYOUTS) is None
    assert build_best_entry(same_team[:3], 6, "auto", PAYOUTS) is None


def test_falls_back_to_non_passing_legs_and_flags_it():
    picks = [pick(f"P{i}", f"T{i}", f"g{i}", 0.58) for i in range(3)]
    picks += [pick(f"N{i}", f"U{i}", f"h{i}", 0.53, passes=False) for i in range(3)]
    plan = build_best_entry(picks, 6, "auto", PAYOUTS)
    assert plan.size == 6 and not plan.all_legs_pass
    d = embeds.best_embed(plan, size=6, requested_type="auto", refreshed_at=START).to_dict()
    assert embeds.DISCLAIMER in d["footer"]["text"] and len(d["fields"]) == 6
    if plan.ev <= 1:
        assert "No +EV" in d["description"]


def test_record_entry(tmp_path):
    init_db(f"sqlite:///{tmp_path}/e.db")
    picks = [pick(f"P{i}", f"T{i}", f"g{i}", 0.6 - i * 0.005) for i in range(6)]
    plan = build_best_entry(picks, 6, "auto", PAYOUTS)
    eid = record_entry(plan)
    with session_scope() as s:
        e = s.get(Entry, eid)
        assert e.size == 6 and len(e.legs) == 6 and e.entry_type == plan.entry_type


def test_boosted_payouts_and_ev():
    from edgebot.pricing.payouts import boosted, entry_ev
    from edgebot.settings import load_payouts
    pay = load_payouts(ROOT / "payouts.yaml")
    up = boosted(pay, 0.25, "payout")
    assert up.power[3] == pytest.approx(pay.power[3] * 1.25)
    assert up.flex[6][4] == pytest.approx(pay.flex[6][4] * 1.25)
    pr = boosted(pay, 0.25, "profit")
    assert pr.power[3] == pytest.approx(1 + (pay.power[3] - 1) * 1.25)
    assert pr.flex[6][4] == pay.flex[6][4]            # a 0.4x partial refund has no profit to boost
    assert boosted(pay, 0.0) is pay
    probs = [0.56] * 6
    assert entry_ev(probs, "power", up) == pytest.approx(entry_ev(probs, "power", pay) * 1.25)


def test_boost_screen_and_settlement(tmp_path):
    from edgebot.bot import embeds
    from edgebot.grading.results import settle_entry
    from edgebot.pricing.payouts import boosted
    from edgebot.settings import load_payouts
    pay = load_payouts(ROOT / "payouts.yaml")
    assert settle_entry("power", ["won"] * 3 + ["push"] * 3, boosted(pay, 0.7, "payout")) == pytest.approx(
        pay.power[3] * 1.7)
    d = embeds.best_embed(None, size=6, requested_type="auto", refreshed_at=None).to_dict()
    assert "boost" not in str(d).lower()
