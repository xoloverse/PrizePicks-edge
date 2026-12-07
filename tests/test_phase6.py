from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from edgebot import alerts, grading, retention
from edgebot.bot import embeds
from edgebot.db import init_db, session_scope
from edgebot.db.models import AlertHistory, Grade, OddsSnapshot, Pick
from edgebot.domain import Prop
from edgebot.entries import EntryCandidate
from edgebot.matching.matcher import MatchedProp, MatchStatus
from edgebot.pricing.engine import PricedPick
from edgebot.pricing.payouts import reference_breakeven
from edgebot.providers.odds import OddsEvent, QuotaInfo
from edgebot.results import entry_return, summarize
from edgebot.scheduling import choose_cadence
from edgebot.settings import Polling, Retention, load_payouts
from edgebot.storage import record_posted_entries, record_posted_picks

ROOT = Path(__file__).resolve().parents[1]
PAYOUTS = load_payouts(ROOT / "payouts.yaml")
REF = reference_breakeven(PAYOUTS, "best")
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
GAME_START = NOW - timedelta(hours=5)


def pick(pid, player, team, line, side="over", fair=0.6, league="NBA", market="player_points", event="900",
         book_name=None, start=GAME_START, edge=None):
    prop = Prop(source="t", projection_id=pid, league=league, pp_league_id=7, pp_league_name=league,
                player_name=player, team=team, game_id="g" + event, stat_type="Points", line_score=line,
                odds_type="standard", start_time=start)
    ev = OddsEvent(event_id=event, league=league, home_team="H", away_team="A", commence_time=start)
    mp = MatchedProp(prop, MatchStatus.EXACT_LINE, market=market, event=ev, book_player_name=book_name)
    return PricedPick(matched=mp, side=side, fair_prob=fair, fair_over=fair if side == "over" else 1 - fair,
                      breakeven=REF, edge=edge if edge is not None else fair - REF.prob,
                      estimated=False, one_sided=False, passes=True)


BOX = {"id": "900", "status": "final", "stats": [
    {"player_name": "Austin Reaves", "team_abbr": "LAL", "stat_type": "points", "stat_value": 24.0},
    {"player_name": "Austin Reaves", "team_abbr": "LAL", "stat_type": "rebounds", "stat_value": 5.0},
    {"player_name": "Alex Caruso", "team_abbr": "OKC", "stat_type": "points", "stat_value": 7.0},
    {"player_name": "", "team_abbr": "OKC", "stat_type": "period_q1_home", "stat_value": 30.0},
]}


# ---------- pure grading pieces ----------

def test_stat_key_and_settle():
    assert grading.stat_key("NBA", "player_points_rebounds_assists") == "points_rebounds_assists"
    assert grading.stat_key("NHL", "player_points") == "points_nhl"
    assert grading.stat_key("NHL", "goalie_saves") == "saves"
    assert grading.settle("over", 20.5, 24) == "won" and grading.settle("under", 20.5, 24) == "lost"
    assert grading.settle("under", 6.5, 3) == "won" and grading.settle("over", 3.0, 3) == "push"


def test_find_player_variants():
    box = grading.box_by_player(BOX)
    assert set(box) == {"Austin Reaves", "Alex Caruso"} and box["Austin Reaves"]["stats"]["points"] == 24.0
    assert grading.find_player("Austin Reaves", None, "LAL", box) == "Austin Reaves"
    assert grading.find_player("Alex Caruso Jr.", None, None, box) == "Alex Caruso"
    nhl = {"A. Levshunov": {"team": "CHI", "stats": {}}, "C. Dach": {"team": "CHI", "stats": {}},
           "A. Larsson": {"team": "EDM", "stats": {}}, "A. Larsson ": {"team": "CHI", "stats": {}}}
    assert grading.find_player("Artyom Levshunov", None, "CHI", nhl) == "A. Levshunov"
    assert grading.find_player("Adam Larsson", None, "EDM", nhl) == "A. Larsson"   # team breaks the tie
    assert grading.find_player("Adam Larsson", None, None, nhl) is None               # ambiguous without team
    assert grading.find_player("Nobody Here", None, "CHI", nhl) is None


def _row(p: PricedPick, **kw) -> Pick:
    pr = p.prop
    row = Pick(projection_id=pr.projection_id, league=pr.league, player_name=pr.player_name, team=pr.team,
               stat_type=pr.stat_type, line=pr.effective_line, side=p.side, fair_prob=p.fair_prob, breakeven=0.54,
               edge=p.edge, start_time=pr.start_time, odds_event_id=p.matched.event.event_id,
               market=p.matched.market, book_player_name=p.matched.book_player_name)
    for k, v in kw.items():
        setattr(row, k, v)
    return row


def test_grade_one_cases():
    box = grading.box_by_player(BOX)
    final = {"id": "900", "status": "final"}
    g = lambda p, game=final, b=box, now=NOW, **kw: grading.grade_one(_row(p, **kw), game, b, now)  # noqa: E731
    st = g(pick("1", "Austin Reaves", "LAL", 20.5))
    assert (st.result, st.actual) == ("won", 24.0)
    assert g(pick("2", "Austin Reaves", "LAL", 20.5, side="under")).result == "lost"
    assert g(pick("3", "Alex Caruso", "OKC", 7.0)).result == "push"
    assert g(pick("4", "Chet Holmgren", "OKC", 15.5)).result == "void"                       # DNP
    st = g(pick("5", "Austin Reaves", "LAL", 2.5, market="player_threes"))
    assert st.result == "ungraded" and "threes" in st.note
    assert g(pick("6", "Austin Reaves", "LAL", 20.5), game={"id": "900", "status": "in_progress"}, b=None) is None
    late = NOW + timedelta(days=4)
    assert g(pick("7", "Austin Reaves", "LAL", 20.5), game={"id": "900", "status": "in_progress"}, b=None,
             now=late).result == "ungraded"
    assert g(pick("8", "Austin Reaves", "LAL", 20.5), game={"id": "900", "status": "postponed"}, b=None).result == "void"
    assert g(pick("9", "Austin Reaves", "LAL", 20.5), game=None, b=None) is None
    assert g(pick("10", "Austin Reaves", "LAL", 20.5), odds_event_id=None, now=late).result == "ungraded"


class FakeOdds:
    name = "propline"

    def __init__(self):
        self.stats_calls = 0

    async def fetch_scores(self, league, days_from=3):
        return [{"id": "900", "status": "final"}, {"id": "901", "status": "in_progress"}]

    async def fetch_event_stats(self, league, event_id):
        self.stats_calls += 1
        return BOX


async def test_run_grading_end_to_end(tmp_path):
    init_db(f"sqlite:///{tmp_path}/g.db")
    picks = [pick("1", "Austin Reaves", "LAL", 20.5), pick("2", "Alex Caruso", "OKC", 9.5),
             pick("3", "Someone Else", "LAL", 9.5, event="901"),
             pick("4", "Future Guy", "LAL", 9.5, start=NOW + timedelta(hours=2))]
    record_posted_picks(picks)
    odds = FakeOdds()
    counts = await grading.run_grading(odds, now=NOW)
    assert counts == {"won": 1, "lost": 1, "pending": 1} and odds.stats_calls == 1   # stats cached per event
    with session_scope() as s:
        grades = {g.pick.projection_id: g for g in s.query(Grade).all()}
        assert set(grades) == {"1", "2"} and grades["1"].actual_value == 24.0 and grades["1"].source == "propline"
    assert await grading.run_grading(odds, now=NOW) == {"pending": 1}               # graded picks aren't redone


# ---------- results ----------

def test_entry_return_rules():
    assert entry_return("power", ["won", "won"], PAYOUTS) == PAYOUTS.power[2]
    assert entry_return("power", ["won", "lost"], PAYOUTS) == 0.0
    assert entry_return("flex", ["won"] * 5 + ["lost"], PAYOUTS) == PAYOUTS.flex[6][5]
    assert entry_return("flex", ["won", "won", "void"], PAYOUTS) == PAYOUTS.power[2]   # 3-flex -> 2-power
    assert entry_return("power", ["won", "push", "void"], PAYOUTS) == 1.0              # <2 legs: refund
    assert entry_return("flex", ["won", "won", "pending"], PAYOUTS) is None


def test_summarize_picks_and_entries(tmp_path):
    init_db(f"sqlite:///{tmp_path}/r.db")
    a, b, c = pick("1", "A A", "T1", 1.5, fair=0.6), pick("2", "B B", "T2", 1.5, fair=0.58), \
        pick("3", "C C", "T3", 1.5, fair=0.56, league="NHL", event="905")
    record_posted_entries([EntryCandidate((a, b), "power", 1.04, 0.35, {"power": 1.04})])
    record_posted_picks([c])
    with session_scope() as s:
        ids = {p.projection_id: p.id for p in s.query(Pick).all()}
        s.add_all([Grade(pick_id=ids["1"], result="won"), Grade(pick_id=ids["2"], result="won"),
                   Grade(pick_id=ids["3"], result="lost")])
    r = summarize(PAYOUTS, days=7, now=NOW)
    assert (r.picks.won, r.picks.lost) == (2, 1) and r.picks.hit_rate == pytest.approx(2 / 3)
    assert r.picks.expected_rate == pytest.approx((0.6 + 0.58 + 0.56) / 3)
    assert set(r.by_league) == {"NBA", "NHL"}
    assert r.entries_settled == 1 and r.entries_returned == PAYOUTS.power[2]
    assert r.entries_roi == pytest.approx(PAYOUTS.power[2] - 1)
    nhl = summarize(PAYOUTS, days=7, league="NHL", now=NOW)
    assert (nhl.picks.won, nhl.picks.lost, nhl.entries_settled) == (0, 1, 0)
    d = embeds.results_embed(r).to_dict()
    assert "2-1" in str(d) and "By league" in str(d) and "Power 2" in str(d) and embeds.DISCLAIMER in d["footer"]["text"]
    assert "No posted picks" in embeds.results_embed(summarize(PAYOUTS, days=7, now=NOW + timedelta(days=30))
                                                     ).to_dict()["description"]


# ---------- alerts, retention, cadence, migration ----------

def test_claim_new_alerts(tmp_path):
    init_db(f"sqlite:///{tmp_path}/a.db")
    ps = [pick(str(i), f"P {i}", f"T{i}", 1.5, edge=e) for i, e in enumerate([0.08, 0.05, 0.04, 0.01])]
    assert alerts.get_subscription(1) is None
    sub = alerts.set_subscription(1, True, None, 555)
    assert sub.enabled and sub.min_edge == 0.03 and sub.channel_id == 555
    assert alerts.set_subscription(1, True, 0.045, None).channel_id == 555        # channel kept
    first = alerts.claim_new_alerts(ps, 0.03, 555, limit=2)
    assert [p.prop.projection_id for p in first] == ["0", "1"]
    assert [p.prop.projection_id for p in alerts.claim_new_alerts(ps, 0.03, 555, limit=5)] == ["2"]
    assert alerts.claim_new_alerts(ps, 0.03, 555, limit=5) == []
    e = embeds.alerts_embed(first, min_edge=0.03, refreshed_at=NOW, now=NOW).to_dict()
    assert "New picks" in e["title"] and len(e["fields"]) == 2


def test_prune_keeps_recent_and_track_record(tmp_path):
    init_db(f"sqlite:///{tmp_path}/p.db")
    with session_scope() as s:
        for age in (1, 5):
            s.add(OddsSnapshot(fetched_at=NOW - timedelta(days=age), provider="p", league="NBA", event_id="e",
                               book="b", market="m", player_name="x", side="over"))
            s.add(AlertHistory(sent_at=NOW - timedelta(days=age * 5), projection_id=str(age), side="over", line=1.5,
                               edge=0.05))
    record_posted_picks([pick("1", "Old Pick", "T", 1.5, start=NOW - timedelta(days=400))])
    out = retention.prune(Retention(), now=NOW)
    assert out["odds_snapshots"] == 1 and out["alert_history"] == 1
    with session_scope() as s:
        assert s.query(OddsSnapshot).count() == 1 and s.query(Pick).count() == 1


def test_choose_cadence():
    pol = Polling(active_minutes=10, idle_minutes=60, lookahead_hours=36)
    soon, far = [NOW + timedelta(hours=3)], [NOW + timedelta(hours=50)]
    plenty = QuotaInfo(limit=1000, used=100, remaining=900, reset_at=NOW + timedelta(hours=10))
    assert choose_cadence(soon, plenty, pol, NOW)[0] == 10
    m, label = choose_cadence(far, plenty, pol, NOW)
    assert m == 60 and "no games" in label
    low = QuotaInfo(limit=1000, used=900, remaining=100, reset_at=NOW + timedelta(hours=10))
    m, label = choose_cadence(soon, low, pol, NOW, reserve=100, leagues_per_refresh=4)
    assert m == 60 and "quota" in label
    assert choose_cadence(soon, QuotaInfo(), pol, NOW)[0] == 10                   # unknown quota: stay active


def test_init_db_adds_missing_columns(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    eng = create_engine(url)
    with eng.begin() as c:   # a picks table from before Phase 6
        c.execute(text("CREATE TABLE picks (id INTEGER PRIMARY KEY, projection_id VARCHAR(64))"))
    init_db(url)
    with create_engine(url).connect() as c:
        cols = {r[1] for r in c.execute(text("PRAGMA table_info(picks)"))}
    assert {"odds_event_id", "market", "book_player_name"} <= cols


def test_status_grading_line():
    info = embeds.StatusInfo(cadence="active (10 min)", grading="last run 3 min ago: 2 won, 1 lost",
                             next_refresh=NOW + timedelta(minutes=10))
    s = str(embeds.status_embed(info, now=NOW).to_dict())
    assert "active (10 min)" in s and "2 won" in s
