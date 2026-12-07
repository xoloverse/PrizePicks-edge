from datetime import datetime, timezone

from sqlalchemy import inspect

from edgebot.db import init_db, session_scope
from edgebot.db.models import Grade, Pick


def test_all_tables_created_and_pick_roundtrip(tmp_path):
    engine = init_db(f"sqlite:///{tmp_path}/t.db")
    tables = set(inspect(engine).get_table_names())
    assert {
        "prop_snapshots", "odds_snapshots", "picks", "entries", "entry_legs", "grades",
        "player_aliases", "alert_history", "alert_settings", "source_status", "unmatched_props",
    } <= tables
    with session_scope() as s:
        p = Pick(projection_id="1", league="NBA", player_name="X", stat_type="Points", line=20.5,
                 side="over", fair_prob=0.6, breakeven=0.5774, edge=0.0226,
                 books=[{"book": "pinnacle", "fair": 0.6}], start_time=datetime.now(timezone.utc))
        p.grade = Grade(result="won", actual_value=25)
        s.add(p)
    with session_scope() as s:
        got = s.query(Pick).one()
        assert got.grade.result == "won" and got.books[0]["book"] == "pinnacle"
