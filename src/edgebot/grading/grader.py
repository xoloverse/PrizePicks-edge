"""Grade posted picks against box scores from PropLine's free player game log.

A pick is graded `grading.after_hours` after its start. Results:
  won / lost        - stat landed on the pick's side of the line
  push              - stat exactly on an integer line (PrizePicks removes the leg)
  void              - no box score by `give_up_hours` (likely did not play), or game never final
  ungraded          - can't be graded from this source (unmapped stat, stat missing from the feed)
Picks with no decision yet stay pending and are retried next run.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from ..db import session_scope
from ..db.models import Grade, Pick
from ..providers.odds.propline import PropLineError, PropLineOddsProvider
from ..settings import AppConfig
from .boxscore import BOXSCORE_KEYS, stat_value

log = logging.getLogger(__name__)
SOURCE = "propline_games"


@dataclass
class PickRow:
    id: int
    league: str
    player_name: str
    stat_type: str
    line: float
    side: str
    start_time: datetime


@dataclass
class Decision:
    pick_id: int
    result: str
    actual_value: float | None = None
    note: str | None = None


@dataclass
class GradeRun:
    decided: list[Decision] = field(default_factory=list)
    waiting: int = 0
    requests: int = 0
    errors: list[str] = field(default_factory=list)
    skipped_players: int = 0

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = defaultdict(int)
        for d in self.decided:
            out[d.result] += 1
        return dict(out)


def outcome(side: str, line: float, value: float) -> str:
    if value == line:
        return "push"
    over_hit = value > line
    return "won" if over_hit == (side == "over") else "lost"


def _parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def find_game(games: list[dict], start: datetime, hours: float) -> dict | None:
    best, best_gap = None, None
    for g in games or []:
        t = _parse_time(g.get("commence_time"))
        if t is None:
            continue
        gap = abs((t - start).total_seconds())
        if gap <= hours * 3600 and (best_gap is None or gap < best_gap):
            best, best_gap = g, gap
    return best


def decide(pick: PickRow, payload: dict, now: datetime, config: AppConfig) -> Decision | None:
    """Pure decision for one pick given the player's game-log payload. None = try again later."""
    gc = config.grading
    give_up = now >= pick.start_time + timedelta(hours=gc.give_up_hours)
    game = find_game(payload.get("games") or [], pick.start_time, gc.match_hours(pick.league))
    if game is None:
        if not give_up:
            return None
        if not payload.get("player_id"):
            return Decision(pick.id, "ungraded", None, "player not found in the stats feed (name mismatch?)")
        return Decision(pick.id, "void", None, "no box score for this game (did not play?)")
    if game.get("status") != "final":
        return Decision(pick.id, "void", None, f"game status {game.get('status')!r}") if give_up else None
    value, why = stat_value(pick.league, pick.stat_type, game.get("stats") or {})
    if value is None:
        return Decision(pick.id, "ungraded", None, why)
    return Decision(pick.id, outcome(pick.side, pick.line, value), value, f"event {game.get('event_id')}")


def _load_pending(now: datetime, after_hours: float) -> list[PickRow]:
    cutoff = now - timedelta(hours=after_hours)
    with session_scope() as s:
        rows = s.execute(
            select(Pick).outerjoin(Grade, Grade.pick_id == Pick.id)
            .where(Pick.posted.is_(True), Grade.id.is_(None), Pick.start_time <= cutoff)
            .order_by(Pick.start_time)
        ).scalars().all()
        return [PickRow(p.id, p.league, p.player_name, p.stat_type, p.line, p.side,
                        p.start_time if p.start_time.tzinfo else p.start_time.replace(tzinfo=timezone.utc))
                for p in rows]


def _save(decisions: list[Decision], now: datetime) -> None:
    if not decisions:
        return
    with session_scope() as s:
        done = set(s.execute(select(Grade.pick_id).where(
            Grade.pick_id.in_([d.pick_id for d in decisions]))).scalars())
        for d in decisions:
            if d.pick_id in done:
                continue
            s.add(Grade(pick_id=d.pick_id, graded_at=now, result=d.result, actual_value=d.actual_value,
                        source=SOURCE, note=d.note))


async def grade_pending(provider: PropLineOddsProvider, config: AppConfig,
                        now: datetime | None = None) -> GradeRun:
    now = now or datetime.now(timezone.utc)
    run = GradeRun()
    pending = await asyncio.to_thread(_load_pending, now, config.grading.after_hours)
    groups: dict[tuple[str, str], list[PickRow]] = defaultdict(list)
    for p in pending:
        if not BOXSCORE_KEYS.get(p.league, {}).get(p.stat_type):
            run.decided.append(Decision(p.id, "ungraded", None, f"no box-score mapping for {p.league} '{p.stat_type}'"))
            continue
        groups[(p.league, p.player_name)].append(p)

    for i, ((league, player), picks) in enumerate(groups.items()):
        if i >= config.grading.max_players_per_run:
            run.skipped_players = len(groups) - i
            break
        try:
            payload = await provider.fetch_player_games(league, player, limit=5)
            run.requests += 1
        except PropLineError as e:
            run.errors.append(f"{league} {player}: {e}")
            if "quota" in str(e):
                run.skipped_players = len(groups) - i
                break
            continue
        for p in picks:
            d = decide(p, payload, now, config)
            if d is None:
                run.waiting += 1
            else:
                run.decided.append(d)

    await asyncio.to_thread(_save, run.decided, now)
    log.info("Grading: %s, %d waiting, %d requests, %d errors%s", run.counts(), run.waiting, run.requests,
             len(run.errors), f", {run.skipped_players} players deferred" if run.skipped_players else "")
    return run
