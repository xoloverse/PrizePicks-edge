from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.bot import embeds
from edgebot.db import init_db, session_scope
from edgebot.db.models import Pick
from edgebot.domain import Prop
from edgebot.matching.matcher import MatchedProp, MatchStatus
from edgebot.pricing.engine import PricedPick, PricingEngine
from edgebot.providers.odds import BookQuote
from edgebot.settings import load_config, load_payouts
from edgebot.storage import record_posted_picks

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
START = NOW + timedelta(hours=3)


def _q(book, side, line, price, player):
    return BookQuote(event_id="e", book=book, market="player_points", player_name=player, side=side, line=line,
                     price_american=price, last_update=NOW - timedelta(minutes=1), line_type="main")


def _matched(pid, player, stat, line, over, under, books=("pinnacle", "draftkings")):
    prop = Prop(source="t", projection_id=pid, league="NBA", pp_league_id=7, pp_league_name="NBA",
                player_name=player, stat_type=stat, line_score=line, odds_type="standard", start_time=START)
    qs = [x for b in books for x in (_q(b, "over", line, over, player), _q(b, "under", line, under, player))]
    return MatchedProp(prop, MatchStatus.EXACT_LINE, market="player_points", quotes=qs)


@pytest.fixture
def priced():
    eng = PricingEngine(load_config(ROOT / "config.yaml"), load_payouts(ROOT / "payouts.yaml"))
    ms = [
        _matched("1", "Victor Wembanyama", "Points", 24.5, -160, +130),
        _matched("2", "Victor Wembanyama", "Rebounds", 11.5, -105, -115),
        _matched("3", "Jayson Tatum", "Points", 27.5, +140, -175),
    ]
    picks = [eng.price(m, NOW) for m in ms]
    assert all(isinstance(p, PricedPick) for p in picks)
    return ms, picks


def test_picks_embed_fields_and_footer(priced):
    _, picks = priced
    passing = [p for p in picks if p.passes]
    e = embeds.picks_embed(passing, league=None, min_edge=None, refreshed_at=NOW - timedelta(minutes=4), now=NOW)
    d = e.to_dict()
    assert embeds.DISCLAIMER in d["footer"]["text"] and "4 min ago" in d["footer"]["text"]
    assert len(d["fields"]) == len(passing) >= 1
    f = d["fields"][0]
    assert "Fair **" in f["value"] and "Edge **" in f["value"] and "pinnacle" in f["value"]
    assert "Over" in f["name"] or "Under" in f["name"]
    for word in ("lock", "guarantee"):
        assert word not in str(d).lower().replace("not guarantees", "")


def test_picks_embed_empty_and_truncation(priced):
    _, picks = priced
    e = embeds.picks_embed([], league="NHL", min_edge=0.02, refreshed_at=NOW, near_misses=7, now=NOW).to_dict()
    assert "No picks" in e["description"] and "7 props" in e["description"] and embeds.DISCLAIMER in e["footer"]["text"]
    many = [picks[0]] * 14
    e = embeds.picks_embed(many, league=None, min_edge=None, refreshed_at=NOW, now=NOW).to_dict()
    assert len(e["fields"]) == embeds.MAX_FIELDS + 1 and "4 more" in e["fields"][-1]["value"]
    assert len(str(e)) < 6000


def test_player_lookup_fuzzy_and_embed(priced):
    ms, picks = priced
    display, rows = embeds.find_player_rows("wembanyama", ms, picks, {})
    assert display == "Victor Wembanyama" and len(rows) == 2
    e = embeds.player_embed(display, rows, NOW, now=NOW).to_dict()
    assert "Points 24.5" in str(e) and "Rebounds 11.5" in str(e) and embeds.DISCLAIMER in e["footer"]["text"]
    assert embeds.find_player_rows("zzzz qqqq", ms, picks, {})[1] == []


def test_status_embed():
    info = embeds.StatusInfo(
        sources=[embeds.SourceHealth("PrizePicks", NOW - timedelta(minutes=3), NOW, None, "900 standard props"),
                 embeds.SourceHealth("PropLine", NOW - timedelta(hours=2), NOW, "HTTP 429: daily_limit_exceeded")],
        quota_used=990, quota_limit=1000, quota_remaining=10, unmatched=42,
        unmatched_by_reason=Counter({"no_stat_map": 30, "no_market": 12}), priced=300, passing=5,
        next_refresh=NOW + timedelta(minutes=10),
    )
    d = embeds.status_embed(info, now=NOW).to_dict()
    s = str(d)
    assert "990 / 1000" in s and "42 unmatched" in s and "daily_limit_exceeded" in s and "3 min ago" in s
    assert d["color"] == embeds.COLOR_WARN and embeds.DISCLAIMER in d["footer"]["text"]


def test_record_posted_picks_dedupes(tmp_path, priced):
    _, picks = priced
    init_db(f"sqlite:///{tmp_path}/b.db")
    assert record_posted_picks(picks) == 3
    assert record_posted_picks(picks) == 0
    with session_scope() as s:
        rows = s.query(Pick).all()
        assert len(rows) == 3 and all(r.posted for r in rows)
        assert rows[0].books[0]["book"] == "pinnacle" and rows[0].breakeven == pytest.approx(picks[0].breakeven.prob)


def test_alerts_once_per_pick_and_settings(tmp_path, priced):
    from edgebot.storage import get_alert_setting, new_alerts, record_alerts, set_alert_setting
    _, picks = priced
    init_db(f"sqlite:///{tmp_path}/a.db")
    passing = [p for p in picks if p.passes]
    first = new_alerts(picks, min_edge=-1, limit=5)
    assert first == sorted(passing, key=lambda p: -p.edge)
    record_alerts(first, channel_id=123)
    assert new_alerts(picks, min_edge=-1, limit=5) == []
    assert new_alerts(picks, min_edge=0.99, limit=5) == []

    # no ALERTS_CHANNEL_ID -> off until /alerts on
    s = get_alert_setting(1, 0.03, None)
    assert not s.enabled and s.channel_id is None
    s = set_alert_setting(1, True, 0.05, 999)
    assert s.enabled and s.min_edge == 0.05 and s.channel_id == 999
    assert get_alert_setting(1, 0.03, None).channel_id == 999
    assert get_alert_setting(2, 0.03, 555).enabled  # env channel set -> on by default


def test_record_entry_dedupes_same_suggestion(tmp_path, priced):
    from edgebot.db.models import Entry
    from edgebot.pricing.entries import build_best_entry
    from edgebot.storage import record_entry
    _, picks = priced
    init_db(f"sqlite:///{tmp_path}/e.db")
    plan = build_best_entry(picks, 2, "power", load_payouts(ROOT / "payouts.yaml"))
    assert record_entry(plan) == record_entry(plan)
    with session_scope() as s:
        assert s.query(Entry).count() == 1


def test_results_embed_renders():
    from edgebot.grading.results import EntryRecord, Record, ResultsSummary
    summ = ResultsSummary(days=7, picks=Record(won=6, lost=4, push=1, pending=2, expected_wins=5.8),
                          by_league={"NBA": Record(won=6, lost=4, expected_wins=5.8)},
                          entries=EntryRecord(settled=2, staked=2, returned=3.0, expected_return=2.4, cashed=1))
    d = embeds.results_embed(summ).to_dict()
    text = str(d)
    assert "6-4" in text and "60.0% hit" in text and "58.0% expected" in text and "+50.0%" in text
    assert embeds.DISCLAIMER in d["footer"]["text"]


def test_init_db_adds_new_columns(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE alert_settings (id INTEGER PRIMARY KEY, guild_id INTEGER UNIQUE, "
                "enabled BOOLEAN, min_edge FLOAT)")
    con.commit(); con.close()
    init_db(f"sqlite:///{db}")
    cols = [r[1] for r in sqlite3.connect(db).execute("pragma table_info(alert_settings)")]
    assert "channel_id" in cols


def test_alerts_include_movers_below_edge(tmp_path, priced):
    from edgebot.storage import new_alerts
    _, picks = priced
    init_db(f"sqlite:///{tmp_path}/m.db")
    passing = [p for p in picks if p.passes]
    for p in picks:
        p.move = None
    assert new_alerts(picks, min_edge=0.99, limit=5) == []
    passing[0].move = 0.04
    assert new_alerts(picks, min_edge=0.99, limit=5, move_min=0.03) == [passing[0]]
