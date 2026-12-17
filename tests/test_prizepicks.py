import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx

from edgebot.providers.lines import PrizePicksLinesProvider, filter_props, parse_projections
from edgebot.settings import Settings, load_config, load_payouts

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "projections_sample.json").read_text())
BEFORE_GAMES = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def config():
    cfg = load_config(ROOT / "config.yaml")
    cfg.prizepicks.delay_between_leagues_seconds = 0
    return cfg


def test_parse_skips_unconfigured_leagues(config):
    props = parse_projections(FIXTURE, config)
    assert {p.league for p in props} == {"NBA", "NHL", "BOXING"}  # COD (esports) dropped
    assert len(props) == 7


def test_parse_fields(config):
    props = {p.projection_id: p for p in parse_projections(FIXTURE, config)}
    nba = next(p for p in props.values() if p.league == "NBA" and p.odds_type == "standard" and not p.is_combo)
    assert nba.player_name and nba.team and nba.opponent
    assert nba.opponent in (nba.home_team, nba.away_team) and nba.opponent != nba.team
    assert nba.game_id.startswith("NBA_game_")
    assert isinstance(nba.line_score, float)
    assert nba.start_time.tzinfo is not None
    boxing = next(p for p in props.values() if p.league == "BOXING")
    assert boxing.event_type == "matchup" and boxing.opponent


def test_filter_defaults_drop_goblin_demon_combo_and_started(config):
    props = parse_projections(FIXTURE, config)
    config.polling.lookahead_hours = 24 * 365
    kept = filter_props(props, config, now=BEFORE_GAMES)
    assert all(p.odds_type == "standard" and not p.is_combo for p in kept)
    assert len(kept) == 4  # 2 NBA + 1 NHL + 1 boxing
    assert filter_props(props, config, now=datetime(2030, 1, 1, tzinfo=timezone.utc)) == []


def test_filter_drops_props_beyond_lookahead(config):
    props = parse_projections(FIXTURE, config)
    config.polling.lookahead_hours = 24 * 365
    everything = filter_props(props, config, now=BEFORE_GAMES)
    config.polling.lookahead_hours = 36
    near = filter_props(props, config, now=BEFORE_GAMES)
    cutoff = BEFORE_GAMES + timedelta(hours=36)
    assert near == [p for p in everything if p.start_time <= cutoff]
    assert len(near) < len(everything)


def test_filter_can_include_goblin_demon(config):
    config.lines.include_goblin_demon = True
    kept = filter_props(parse_projections(FIXTURE, config), config, now=BEFORE_GAMES)
    assert {p.odds_type for p in kept} == {"standard", "goblin", "demon"}


def test_flash_sale_line_overrides(config):
    p = parse_projections(FIXTURE, config)[0]
    assert p.effective_line == p.line_score
    assert p.model_copy(update={"flash_sale_line_score": 1.5}).effective_line == 1.5


@respx.mock
async def test_fetch_board_caches_and_reports_errors(config):
    config.prizepicks.fallback_base_url = None
    route = respx.get("https://partner-api.prizepicks.com/projections").mock(
        side_effect=lambda req: httpx.Response(200, json=FIXTURE)
        if req.url.params["league_id"] == "7"
        else httpx.Response(404, text="nope")
    )
    provider = PrizePicksLinesProvider(config)
    board = await provider.fetch_board(["NBA", "NHL"])
    assert any(p.league == "NBA" for p in board.props)
    assert "NHL" in board.errors and "404" in board.errors["NHL"]
    calls = route.call_count
    board2 = await provider.fetch_board(["NBA"])  # within min_poll_seconds -> cache
    assert route.call_count == calls and board2.from_cache["NBA"] is True
    await provider.aclose()


@respx.mock
async def test_captcha_is_reported_clearly(config):
    config.prizepicks.fallback_base_url = None
    respx.get("https://partner-api.prizepicks.com/projections").mock(
        return_value=httpx.Response(403, json={"url": "https://geo.captcha-delivery.com/captcha/?x"})
    )
    provider = PrizePicksLinesProvider(config)
    board = await provider.fetch_board(["NBA"])
    assert "captcha" in board.errors["NBA"]
    await provider.aclose()


def test_payouts_load():
    p = load_payouts(ROOT / "payouts.yaml")
    assert p.power[2] == 3.0 and p.power[6] == 37.5
    assert p.flex[5] == {5: 10.0, 4: 2.0, 3: 0.4}


def test_railway_database_url_normalized():
    s = Settings(_env_file=None, database_url="postgresql://u:p@host:5432/db")
    assert s.database_url == "postgresql+psycopg://u:p@host:5432/db"
    s = Settings(_env_file=None, database_url="postgres://u:p@host/db")
    assert s.database_url.startswith("postgresql+psycopg://")
