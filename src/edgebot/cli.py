"""Phase 1 CLI: fetch today's PrizePicks board, store a snapshot, print it by league.

    python -m edgebot.cli [--league NBA ...] [--limit 15] [--no-db]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .db import init_db, session_scope
from .db.models import PropSnapshot, SourceStatus
from .domain import Prop
from .providers.lines import BoardResult, filter_props, make_lines_provider
from .settings import AppConfig, get_config, get_settings

log = logging.getLogger("edgebot")


def _tz() -> ZoneInfo:
    return ZoneInfo(get_config().display_timezone)


def save_snapshot(board: BoardResult, props: list[Prop], source: str) -> None:
    with session_scope() as s:
        for p in props:
            s.add(
                PropSnapshot(
                    fetched_at=board.fetched_at,
                    source=p.source,
                    projection_id=p.projection_id,
                    league=p.league,
                    pp_league_id=p.pp_league_id,
                    player_name=p.player_name,
                    player_ppid=p.player_ppid,
                    team=p.team,
                    opponent=p.opponent,
                    game_id=p.game_id,
                    stat_type=p.stat_type,
                    line_score=p.line_score,
                    flash_sale_line_score=p.flash_sale_line_score,
                    odds_type=p.odds_type,
                    is_promo=p.is_promo,
                    is_combo=p.is_combo,
                    start_time=p.start_time,
                )
            )
        status = s.query(SourceStatus).filter_by(source=source).one_or_none()
        if status is None:
            status = SourceStatus(source=source)
            s.add(status)
        status.last_attempt_at = board.fetched_at
        if board.props:
            status.last_success_at = board.fetched_at
        status.last_error = "; ".join(f"{k}: {v}" for k, v in board.errors.items()) or None


def print_board(board: BoardResult, shown: list[Prop], config: AppConfig, limit: int) -> None:
    raw_by_league = Counter(p.league for p in board.props)
    odds_by_league: dict[str, Counter] = defaultdict(Counter)
    for p in board.props:
        odds_by_league[p.league]["combo" if p.is_combo else p.odds_type] += 1

    print(f"\nPrizePicks board fetched {board.fetched_at.astimezone(_tz()):%a %b %d %I:%M %p %Z}")
    print(f"Total props: {len(board.props)}   after filters: {len(shown)}")
    filt = []
    if not config.lines.include_goblin_demon:
        filt.append("standard lines only")
    if not config.lines.include_combo:
        filt.append("no combos")
    filt.append("not started")
    print("Filters: " + ", ".join(filt))

    by_league: dict[str, list[Prop]] = defaultdict(list)
    for p in shown:
        by_league[p.league].append(p)

    for league in config.leagues:
        props = sorted(by_league.get(league, []), key=lambda p: (p.start_time, p.game_id or "", p.player_name))
        err = board.errors.get(league)
        mix = ", ".join(f"{k} {v}" for k, v in sorted(odds_by_league[league].items()))
        print(f"\n=== {league}: {len(props)} props shown / {raw_by_league.get(league, 0)} on board"
              + (f"  ({mix})" if mix else "") + (f"  ERROR: {err}" if err else ""))
        if not props:
            continue
        games: dict[str, list[Prop]] = defaultdict(list)
        for p in props:
            games[p.game_id or p.projection_id].append(p)
        for gprops in sorted(games.values(), key=lambda g: min(p.start_time for p in g)):
            g = gprops[0]
            start = min(p.start_time for p in gprops)
            matchup = f"{g.away_team} @ {g.home_team}" if g.home_team else (g.description or "?")
            if g.event_type == "matchup":
                matchup = f"{g.player_name} vs {g.opponent}"
            print(f"  {start.astimezone(_tz()):%a %I:%M %p}  {matchup}  ({len(gprops)} props)")
        stats = Counter(p.stat_type for p in props)
        print("  Top stats: " + ", ".join(f"{s} ({n})" for s, n in stats.most_common(8)))
        print(f"  {'Player':<26}{'Team':<12}{'Opp':<12}{'Stat':<24}{'Line':>6}")
        for p in props[:limit]:
            line = f"{p.effective_line:g}" + ("*" if p.flash_sale_line_score is not None else "")
            print(f"  {p.player_name[:25]:<26}{(p.team or '')[:11]:<12}{(p.opponent or '')[:11]:<12}"
                  f"{p.stat_type[:23]:<24}{line:>6}")
        if len(props) > limit:
            print(f"  ... {len(props) - limit} more")


async def run(leagues: list[str] | None, limit: int, use_db: bool) -> int:
    settings = get_settings()
    config = get_config()
    leagues = leagues or config.enabled_leagues
    provider = make_lines_provider(settings, config)
    try:
        board = await provider.fetch_board(leagues)
    finally:
        await provider.aclose()
    shown = filter_props(board.props, config, now=datetime.now(timezone.utc))
    if use_db:
        init_db(settings.database_url)
        save_snapshot(board, board.props, provider.name)
        log.info("Saved %d prop snapshots to %s", len(board.props), settings.database_url.split("@")[-1])
    print_board(board, shown, config, limit)
    if board.errors:
        print("\nErrors:")
        for k, v in board.errors.items():
            print(f"  {k}: {v}")
    return 0 if board.props else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Print today's PrizePicks board grouped by league.")
    ap.add_argument("--league", action="append", help="League key from config.yaml (repeatable)")
    ap.add_argument("--limit", type=int, default=15, help="Props listed per league")
    ap.add_argument("--no-db", action="store_true", help="Don't write a snapshot to the database")
    args = ap.parse_args()
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(asyncio.run(run(args.league, args.limit, not args.no_db)))


if __name__ == "__main__":
    main()
