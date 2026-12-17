import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from edgebot.db import init_db, session_scope
from edgebot.db.models import AlertHistory, Entry, EntryLeg, Grade, Pick
from edgebot.grading.boxscore import stat_value
from edgebot.grading.grader import PickRow, decide, find_game, grade_pending, outcome
from edgebot.grading.results import settle_entry, summarize
from edgebot.settings import load_config, load_payouts
from edgebot.storage import prune_snapshots

ROOT = Path(__file__).resolve().parents[1]
# Real PropLine response (2026-12-17): Ovechkin, 3 SOG on 2026-12-16T02:30Z, 1 SOG on 2026-12-13T02:00Z
GAMES = json.loads((ROOT / "tests/fixtures/propline_player_games_ovechkin.json").read_text())
GAME1 = datetime(2026, 12, 16, 2, 30, tzinfo=timezone.utc)


@pytest.fixture
def config():
    return load_config(ROOT / "config.yaml")


@pytest.fixture
def payouts():
    return load_payouts(ROOT / "payouts.yaml")


def row(side="over", line=2.5, stat="Shots On Goal", start=GAME1, pid=1):
    return PickRow(pid, "NHL", "Alex Ovechkin", stat, line, side, start)


def test_outcome():
    assert outcome("over", 2.5, 3) == "won"
    assert outcome("under", 2.5, 3) == "lost"
    assert outcome("under", 2.0, 1) == "won"
    assert outcome("over", 2.0, 2) == "push"


def test_stat_value_sums_and_refuses_to_guess():
    assert stat_value("EPL", "Goal + Assist", {"goals": 1.0, "assists": 1.0}) == (2.0, None)
    v, why = stat_value("NFL", "Sacks", {"tackles_assists": 3.0})
    assert v is None and "sacks" in why
    v, why = stat_value("NFL", "Anytime TDs", {"total_tds": 1.0})
    assert v is None and "mapping" in why


def test_find_game_by_start_time():
    assert find_game(GAMES["games"], GAME1 + timedelta(minutes=5), 3)["event_id"] == "1019790"
    assert find_game(GAMES["games"], GAME1 + timedelta(hours=10), 3) is None


def test_decide_against_real_box_score(config):
    now = GAME1 + timedelta(hours=6)
    d = decide(row("over", 2.5), GAMES, now, config)
    assert (d.result, d.actual_value) == ("won", 3.0)
    assert decide(row("under", 2.5), GAMES, now, config).result == "lost"
    assert decide(row("over", 3.0), GAMES, now, config).result == "push"
    assert decide(row(stat="Hits", side="under", line=0.5), GAMES, now, config).result == "won"


def test_decide_waits_then_voids(config):
    later = GAME1 + timedelta(days=1)       # a game the feed doesn't have yet
    assert decide(row(start=later), GAMES, later + timedelta(hours=5), config) is None
    d = decide(row(start=later), GAMES, later + timedelta(hours=49), config)
    assert d.result == "void"
    unknown = {"player_name": "X", "player_id": None, "games": []}
    assert decide(row(start=later), unknown, later + timedelta(hours=49), config).result == "ungraded"


def test_settle_entry(payouts):
    assert settle_entry("power", ["won"] * 6, payouts) == 37.5
    assert settle_entry("power", ["won"] * 5 + ["lost"], payouts) == 0.0
    assert settle_entry("flex", ["won"] * 5 + ["lost"], payouts) == 2.0
    # a push drops a 6-Power to a 5-Power
    assert settle_entry("power", ["won"] * 5 + ["push"], payouts) == 20
    # flex dropped to 2 legs pays as 2-Power
    assert settle_entry("flex", ["won", "won", "void"], payouts) == 3
    assert settle_entry("power", ["won", "void"], payouts) == 1.0          # refund
    assert settle_entry("power", ["won", "ungraded"], payouts) is None


class FakeProvider:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    async def fetch_player_games(self, league, player, limit=5):
        self.calls.append((league, player))
        return self.payload


def _pick(s, pid, side, line, stat="Shots On Goal", start=GAME1, league="NHL", fair=0.6):
    p = Pick(projection_id=pid, league=league, player_name="Alex Ovechkin", stat_type=stat, line=line, side=side,
             fair_prob=fair, breakeven=0.5421, edge=fair - 0.5421, start_time=start, posted=True)
    s.add(p)
    return p


async def test_grade_pending_end_to_end(tmp_path, config, payouts):
    init_db(f"sqlite:///{tmp_path}/g.db")
    with session_scope() as s:
        a = _pick(s, "a", "over", 2.5)
        b = _pick(s, "b", "under", 1.5)
        _pick(s, "c", "over", 2.5, start=GAME1 + timedelta(days=5))          # not started yet
        _pick(s, "d", "over", 0.5, stat="Significant Strikes", league="UFC")  # no source
        s.flush()
        e = Entry(size=2, entry_type="power", ev=1.1)
        e.legs = [EntryLeg(pick_id=a.id), EntryLeg(pick_id=b.id)]
        s.add(e)
    prov = FakeProvider(GAMES)
    run = await grade_pending(prov, config, now=GAME1 + timedelta(hours=6))
    assert prov.calls == [("NHL", "Alex Ovechkin")]                     # one request per player
    assert run.counts() == {"won": 1, "lost": 1, "ungraded": 1}
    again = await grade_pending(prov, config, now=GAME1 + timedelta(hours=7))
    assert again.counts() == {} and len(prov.calls) == 1                 # nothing re-graded

    summ = summarize(30, payouts, now=GAME1 + timedelta(hours=7))
    assert (summ.picks.won, summ.picks.lost, summ.picks.ungraded) == (1, 1, 1)
    assert summ.picks.expected_rate == pytest.approx(0.6)
    assert summ.entries.settled == 1 and summ.entries.returned == 0.0


def test_prune_keeps_picks(tmp_path):
    from edgebot.db.models import OddsSnapshot
    init_db(f"sqlite:///{tmp_path}/p.db")
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    with session_scope() as s:
        for days in (0, 5):
            s.add(OddsSnapshot(fetched_at=now - timedelta(days=days), provider="propline", league="NBA",
                               event_id="e", book="dk", market="m", player_name="p", side="over"))
        _pick(s, "x", "over", 1.5)
    assert prune_snapshots(2, 7, now=now) == {"odds_snapshots": 1, "prop_snapshots": 0}
    with session_scope() as s:
        assert s.query(OddsSnapshot).count() == 1 and s.query(Pick).count() == 1
