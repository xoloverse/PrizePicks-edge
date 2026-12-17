import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.domain import Prop
from edgebot.matching.matcher import MatchedProp, MatchStatus
from edgebot.pricing.dist import Dist, poisson_cdf, poisson_pmf
from edgebot.pricing.engine import PriceFailure, PricedPick, PricingEngine
from edgebot.pricing.odds import (american_to_decimal, american_to_prob, devig, devig_multiplicative,
                                  devig_power, weighted_average)
from edgebot.pricing.one_sided import MarginCalibration
from edgebot.pricing.payouts import all_breakevens, breakeven, entry_ev, reference_breakeven
from edgebot.providers.odds import BookQuote
from edgebot.settings import load_config, load_payouts

ROOT = Path(__file__).resolve().parents[1]
PAYOUTS = load_payouts(ROOT / "payouts.yaml")
NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
START = NOW + timedelta(hours=3)


# ---------- odds & de-vig ----------

def test_american_conversions():
    assert american_to_prob(-110) == pytest.approx(0.523810, abs=1e-6)
    assert american_to_prob(+150) == pytest.approx(0.4)
    assert american_to_prob(+100) == pytest.approx(0.5)
    assert american_to_decimal(-200) == pytest.approx(1.5)
    with pytest.raises(ValueError):
        american_to_decimal(50)


def test_minus110_both_sides_is_50_50():
    for fn in (devig_power, devig_multiplicative):
        o, u = fn(american_to_prob(-110), american_to_prob(-110))
        assert o == pytest.approx(0.5) and u == pytest.approx(0.5)
    o, u, method = devig(-110, -110)
    assert (o, u, method) == (pytest.approx(0.5), pytest.approx(0.5), "power")


def test_multiplicative_known_example():
    o, u = devig_multiplicative(american_to_prob(-150), american_to_prob(+130))
    assert o == pytest.approx(0.6 / (0.6 + 100 / 230), abs=1e-9)
    assert o + u == pytest.approx(1)


def test_power_devig_properties():
    po, pu = american_to_prob(-300), american_to_prob(+240)
    fo, fu = devig_power(po, pu)
    mo, _ = devig_multiplicative(po, pu)
    assert fo + fu == pytest.approx(1)
    assert fo > mo            # power puts more of the margin on the longshot
    assert fo < po            # but never above the vigged favourite price
    k = math.log(fo) / math.log(po)
    assert po**k + pu**k == pytest.approx(1, abs=1e-8)


def test_devig_falls_back_to_multiplicative():
    # A no-vig pair that sums to <1 (arb) still de-vigs; garbage raises.
    o, u = devig_power(0.45, 0.45)
    assert o == pytest.approx(0.5)
    with pytest.raises(ValueError):
        devig_power(0.0, 0.5)


def test_weighted_average():
    assert weighted_average([(0.6, 3), (0.5, 1)]) == pytest.approx(0.575)


# ---------- distributions ----------

def test_poisson_basics():
    lam = 1.3
    assert poisson_cdf(0, lam) == pytest.approx(math.exp(-lam))
    assert sum(poisson_pmf(k, lam) for k in range(60)) == pytest.approx(1)
    d = Dist("poisson")
    assert d.p_over(0.5, lam) == pytest.approx(1 - math.exp(-lam))
    # integer line excludes the push
    p0, p1 = poisson_pmf(0, lam), poisson_pmf(1, lam)
    assert d.p_over(1, lam) == pytest.approx((1 - p0 - p1) / (1 - p1))


def test_translate_identity_and_monotone():
    for d in (Dist("poisson"), Dist("normal", sqrt_k=1.6), Dist("normal", cv=0.5)):
        line = 2.5 if d.kind == "poisson" else 24.5
        assert d.translate(line, 0.56, line) == pytest.approx(0.56, abs=1e-6)
        assert d.translate(line, 0.56, line + 1) < 0.56 < d.translate(line, 0.56, line - 1)


def test_normal_symmetric_at_mean():
    d = Dist("normal", sqrt_k=1.6)
    assert d.p_over(24.5, 24.5) == pytest.approx(0.5)


def test_poisson_fit_recovers_lambda():
    d = Dist("poisson")
    lam = 2.7
    p = d.p_over(2.5, lam)
    assert d.fit_mean(2.5, p) == pytest.approx(lam, rel=1e-6)


# ---------- payouts ----------

def test_power_2_breakeven():
    assert breakeven("power", 2, PAYOUTS) == pytest.approx(0.57735, abs=1e-5)  # 1/sqrt(3)


def test_flex_breakeven_gives_ev_of_one():
    for n in PAYOUTS.flex:
        p = breakeven("flex", n, PAYOUTS)
        assert entry_ev([p] * n, "flex", PAYOUTS) == pytest.approx(1.0, abs=1e-6)


def test_entry_ev_enumeration():
    assert entry_ev([0.6, 0.6], "power", PAYOUTS) == pytest.approx(0.36 * 3)
    # 3-flex 3x/1x at 60%: P(3)=.216*3 + P(2)=.432*1
    assert entry_ev([0.6] * 3, "flex", PAYOUTS) == pytest.approx(0.216 * 3 + 0.432 * 1)
    # Mixed probabilities, 3-flex, by hand
    a, b, c = 0.7, 0.6, 0.55
    p3 = a * b * c
    p2 = a * b * (1 - c) + a * (1 - b) * c + (1 - a) * b * c
    assert entry_ev([a, b, c], "flex", PAYOUTS) == pytest.approx(3 * p3 + 1 * p2)
    with pytest.raises(ValueError):
        entry_ev([0.6] * 7, "power", PAYOUTS)


def test_reference_breakeven():
    best = reference_breakeven(PAYOUTS, "best")
    assert best.prob == min(b.prob for b in all_breakevens(PAYOUTS))
    assert reference_breakeven(PAYOUTS, "power_2").prob == pytest.approx(0.57735, abs=1e-5)
    with pytest.raises(ValueError):
        reference_breakeven(PAYOUTS, "power_9")


# ---------- one-sided calibration (Option A) ----------

def q(book, side, line, price, *, line_type="main", player="P", market="m", age_min=1, event="e"):
    return BookQuote(event_id=event, book=book, market=market, player_name=player, side=side, line=line,
                     price_american=price, last_update=NOW - timedelta(minutes=age_min), line_type=line_type)


def test_calibration_measures_book_margin():
    cal = MarginCalibration(default_margin=1.08, min_pairs=3)
    quotes = []
    for i in range(4):
        p = f"P{i}"
        quotes += [q("dk", "over", 2.5, -130, player=p), q("dk", "under", 2.5, -105, player=p),
                   q("dk", "over", 2.5, -130, line_type="milestone", player=p)]
    cal.add_quotes(quotes)
    fair_over, _, _ = devig(-130, -105)
    expected = american_to_prob(-130) / fair_over
    m, measured = cal.margin("dk")
    assert measured and m == pytest.approx(expected)
    m2, measured2 = cal.margin("fanduel")         # unseen book -> pooled median
    assert not measured2 and m2 == pytest.approx(expected)
    assert MarginCalibration(1.08, 3).margin("x") == (1.08, False)


# ---------- engine ----------

@pytest.fixture
def engine():
    cfg = load_config(ROOT / "config.yaml")
    return PricingEngine(cfg, PAYOUTS)


def mp(quotes, line=2.5, league="NHL", allowed=None, market="player_shots_on_goal"):
    prop = Prop(source="t", projection_id="1", league=league, pp_league_id=8, pp_league_name=league,
                player_name="P", stat_type="Shots On Goal", line_score=line, odds_type="standard",
                start_time=START, allowed_wager_types=allowed)
    return MatchedProp(prop, MatchStatus.EXACT_LINE, market=market, quotes=quotes)


def test_engine_exact_two_books(engine):
    m = mp([q("dk", "over", 2.5, -150), q("dk", "under", 2.5, +120),
            q("fd", "over", 2.5, -145), q("fd", "under", 2.5, +115)])
    r = engine.price(m, NOW)
    assert isinstance(r, PricedPick) and r.side == "over" and not r.estimated
    exp = (devig(-150, 120)[0] + devig(-145, 115)[0]) / 2
    assert r.fair_prob == pytest.approx(exp)
    assert r.edge == pytest.approx(exp - engine.reference.prob)


def test_engine_pinnacle_weight_and_alone(engine):
    pin_only = mp([q("pinnacle", "over", 2.5, -140), q("pinnacle", "under", 2.5, +120)])
    r = engine.price(pin_only, NOW)
    assert isinstance(r, PricedPick) and r.has_pinnacle
    one_soft = mp([q("dk", "over", 2.5, -140), q("dk", "under", 2.5, +120)])
    assert engine.price(one_soft, NOW).reason == "too_few_books"
    both = mp([q("pinnacle", "over", 2.5, -140), q("pinnacle", "under", 2.5, +120),
               q("dk", "over", 2.5, -110), q("dk", "under", 2.5, -110)])
    r = engine.price(both, NOW)
    assert r.fair_over == pytest.approx((3 * devig(-140, 120)[0] + 1 * 0.5) / 4)


def test_engine_drops_stale_and_started(engine):
    stale = mp([q("dk", "over", 2.5, -150, age_min=30), q("dk", "under", 2.5, 120, age_min=30),
                q("fd", "over", 2.5, -150, age_min=30), q("fd", "under", 2.5, 120, age_min=30)])
    assert engine.price(stale, NOW).reason == "no_fresh_prices"
    m = mp([q("pinnacle", "over", 2.5, -140), q("pinnacle", "under", 2.5, +120)])
    assert engine.price(m, START + timedelta(minutes=1)).reason == "started"


def test_engine_translates_other_line(engine):
    # Books at 3.5, PrizePicks at 2.5 -> estimated, higher P(over)
    m = mp([q("dk", "over", 3.5, +150), q("dk", "under", 3.5, -190),
            q("fd", "over", 3.5, +145), q("fd", "under", 3.5, -180)])
    r = engine.price(m, NOW)
    assert isinstance(r, PricedPick) and r.estimated
    assert all(b.method == "translated" for b in r.books)
    assert r.fair_over > (devig(150, -190)[0] + devig(145, -180)[0]) / 2


def test_engine_skips_lines_too_far(engine):
    m = mp([q("dk", "over", 4.5, +300), q("dk", "under", 4.5, -400),
            q("fd", "over", 4.5, +300), q("fd", "under", 4.5, -400)])
    assert engine.price(m, NOW).reason == "no_fresh_prices"


def test_engine_prefers_exact_when_supported(engine):
    m = mp([q("dk", "over", 2.5, -150), q("dk", "under", 2.5, 120),
            q("fd", "over", 2.5, -150), q("fd", "under", 2.5, 120),
            q("mgm", "over", 3.5, 150), q("mgm", "under", 3.5, -190)])
    r = engine.price(m, NOW)
    assert not r.estimated and {b.book for b in r.books} == {"dk", "fd"}


def test_engine_under_side_and_over_only(engine):
    under = mp([q("dk", "over", 2.5, +140), q("dk", "under", 2.5, -170),
                q("fd", "over", 2.5, +135), q("fd", "under", 2.5, -165)])
    r = engine.price(under, NOW)
    assert r.side == "under" and r.fair_prob == pytest.approx(1 - r.fair_over)
    r2 = engine.price(mp(under.quotes, allowed="over"), NOW)
    assert r2.side == "over" and not r2.passes


def test_engine_one_sided_only_for_allowed_league(engine):
    os_quotes = [q("dk", "over", 0.5, -200, line_type="milestone", market="player_shots_on_target"),
                 q("fd", "over", 0.5, -190, line_type="milestone", market="player_shots_on_target")]
    nhl = mp(os_quotes, line=0.5, league="NHL")
    assert engine.price(nhl, NOW).reason == "no_fresh_prices"   # NHL: two-way required
    epl = mp(os_quotes, line=0.5, league="EPL", market="player_shots_on_target")
    r = engine.price(epl, NOW)
    assert isinstance(r, PricedPick) and r.one_sided and r.estimated
    m = engine.config.one_sided.default_margin
    assert r.fair_over == pytest.approx((american_to_prob(-200) / m + american_to_prob(-190) / m) / 2)
    # one-sided picks need extra edge
    assert engine.config.one_sided.extra_min_edge > 0


def test_engine_threshold_rejects(engine):
    m = mp([q("dk", "over", 2.5, -112), q("dk", "under", 2.5, -108),
            q("fd", "over", 2.5, -112), q("fd", "under", 2.5, -108)])
    r = engine.price(m, NOW)
    assert isinstance(r, PricedPick) and not r.passes and "min" in r.reject_reason


def test_engine_drops_broken_quotes(engine):
    # ProphetX-style Over -10000 / Under -230 must be ignored, leaving one book -> too few
    m = mp([q("prophetx", "over", 2.5, -10000), q("prophetx", "under", 2.5, -230),
            q("dk", "over", 2.5, -115), q("dk", "under", 2.5, -105)])
    assert engine.price(m, NOW).reason == "too_few_books"
    # huge overround (sum of implied ~1.3) also dropped
    assert not engine._sane(-200, -200)
    assert engine._sane(-110, -110)


def test_engine_copycat_books_count_once(engine):
    m = mp([q(b, s, 2.5, p) for b in ("bet99", "elabet", "sportzino")
            for s, p in (("over", -180), ("under", 130))])
    assert engine.price(m, NOW).reason == "too_few_books"
    m2 = mp(m.quotes + [q("dk", "over", 2.5, -150), q("dk", "under", 2.5, 120)])
    r = engine.price(m2, NOW)
    assert isinstance(r, PricedPick)
    exp = (devig(-180, 130)[0] + devig(-150, 120)[0]) / 2  # group averaged, weight 1 each
    assert r.fair_over == pytest.approx(exp)


def test_engine_longest_markets_exact_line_only(engine):
    quotes = [q(b, s, 4.5, p, market="player_rush_longest") for b in ("dk", "fd")
              for s, p in (("over", -120), ("under", 100))]
    m = mp(quotes, line=5.5, league="NFL", market="player_rush_longest")
    assert engine.price(m, NOW).reason == "no_fresh_prices"
