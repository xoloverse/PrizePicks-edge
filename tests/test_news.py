import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from edgebot.bot import embeds
from edgebot.movement import MovementTracker
from edgebot.news import NewsBoard, canon_team, parse_injuries, parse_lineups, severity_of

ROOT = Path(__file__).resolve().parents[1]
# Real PropLine responses (2026-12-18), trimmed
INJ = json.loads((ROOT / "tests/fixtures/propline_injuries_nba.json").read_text())
LU = json.loads((ROOT / "tests/fixtures/propline_lineups_nhl.json").read_text())
NOW = datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc)


def test_severity_prefers_nba_official_report():
    assert severity_of("Day-To-Day", "Questionable") == "questionable"
    assert severity_of("Day-To-Day", "Out") == "out"
    assert severity_of("Day-To-Day", "Probable") is None
    assert severity_of("Injured Reserve", None) == "out"
    assert severity_of("Suspension", None) == "out"
    assert severity_of(None, None) is None


def test_team_codes_mapped_per_league():
    assert canon_team("NBA", "GS") == "GSW" and canon_team("NBA", "UTAH") == "UTA"
    assert canon_team("NHL", "LAK") == "LA" and canon_team("NFL", "LAR") == "LA"
    assert canon_team("NFL", "JAX") == "JAC" and canon_team("NHL", "WSH") == "WSH"


def test_player_news_from_real_report():
    board = NewsBoard.build("NBA", parse_injuries(INJ), {}, NOW)
    # GS on ESPN = GSW on PrizePicks
    dray = board.for_player("Draymond Green", "GSW", "2026-12-18", NOW)
    assert dray.severity == "questionable" and dray.status == "Questionable" and dray.risky and not dray.blocked
    assert board.for_player("Jimmy Butler", "GSW", "2026-12-18", NOW).blocked   # "Jimmy Butler III" on ESPN
    assert board.for_player("Some Healthy Guy", "GSW", "2026-12-18", NOW).severity is None
    # recent teammate outs only (Devin Carter ruled out 2026-12-18T05:03Z)
    tatum = board.for_player("Jayson Tatum", "BOS", "2026-12-18", NOW)
    assert [n for n, _ in tatum.teammates_out] == ["Devin Carter"]
    assert "📰 teammate out: Devin Carter" in tatum.notes()
    assert board.for_player("Jayson Tatum", "BOS", "2026-12-18", NOW + timedelta(days=2)).teammates_out == []


def test_lineups_match_game_date_and_team():
    board = NewsBoard.build("NHL", [], parse_lineups(LU), NOW)
    rempe = board.for_player("Matt Rempe", "NYR", "2026-12-16", NOW)
    assert rempe.lineup.role == "inactive" and rempe.lineup.confirmed and rempe.blocked
    assert board.for_player("Matt Rempe", "NYR", "2026-12-18", NOW).lineup is None    # a different game
    assert board.for_player("Matt Rempe", "BOS", "2026-12-16", NOW).lineup is None    # name clash, other team
    garand = board.for_player("Dylan Garand", "NYR", "2026-12-16", NOW)
    assert "✅ confirmed starter" in garand.notes() and not garand.risky


class P:
    def __init__(self, pid, line, fair_over, side="over"):
        self.prop = type("Prop", (), {"projection_id": pid, "effective_line": line})()
        self.fair_over, self.side, self.has_pinnacle = fair_over, side, True


def test_movement_tracks_side_and_resets_on_line_change():
    m = MovementTracker()
    m.update([P("1", 2.5, 0.55)], NOW)
    assert m.change("1", "over", 90, NOW) is None
    m.update([P("1", 2.5, 0.58)], NOW + timedelta(minutes=30))
    assert m.change("1", "over", 90, NOW + timedelta(minutes=30)) == pytest.approx(0.03)
    assert m.change("1", "under", 90, NOW + timedelta(minutes=30)) == pytest.approx(-0.03)
    m.update([P("1", 3.5, 0.40)], NOW + timedelta(minutes=40))      # PrizePicks moved the line
    assert m.change("1", "over", 90, NOW + timedelta(minutes=40)) is None


def test_context_lines_in_pick_embed():
    from edgebot.news import PickNews
    p = type("Pk", (), {})()
    p.news = PickNews(severity="questionable", status="Questionable")
    p.move = 0.031
    lines = embeds.context_lines(p)
    assert "🩹 Questionable" in lines and any("+3.1 pts toward" in l for l in lines)
    p.news, p.move = None, 0.005
    assert embeds.context_lines(p) == []
