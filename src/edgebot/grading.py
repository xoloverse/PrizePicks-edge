"""Grade posted picks (and /track legs) against actual box-score stats (PropLine free-tier endpoints).

Flow, per league with ungraded picks whose game should be over:
  1. GET /scores (1 request) -> game status per PropLine event id.
  2. For each `final` event, GET /events/{id}/stats (1 request each, cached per run).
  3. Find the player in the box score and compare the stat with the PrizePicks line.

Results: won | lost | push (stat == line) | void (didn't play / game cancelled) |
ungraded (couldn't be settled, with a note). PrizePicks treats a tie or a DNP like a
removed leg, so push and void both count as "no decision".
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select

from .db import session_scope
from .db.models import Grade, Pick
from .matching.names import NameMatcher, normalize_name

log = logging.getLogger(__name__)

# Box-score stat_type for a PropLine market key, where it isn't just the key minus "player_"/"goalie_".
# "a+b" means the sum of two box-score stats.
_SOCCER = {"anytime_goal_scorer": "goals", "goal_or_assist": "goals+assists"}
STAT_OVERRIDES: dict[str, dict[str, str]] = {
    "NHL": {"player_points": "points_nhl"},
    "EPL": _SOCCER, "UCL": _SOCCER, "LALIGA": _SOCCER, "BUNDESLIGA": _SOCCER,
}
VOID_STATUSES = {"canceled", "cancelled", "postponed", "abandoned"}
GRADE_AFTER = timedelta(hours=2, minutes=30)   # don't look before a game can be over
GIVE_UP_AFTER = timedelta(days=3)              # /scores only reaches back a few days


def stat_key(league: str, market: str) -> str:
    if market in STAT_OVERRIDES.get(league, {}):
        return STAT_OVERRIDES[league][market]
    for prefix in ("player_", "goalie_"):
        if market.startswith(prefix):
            return market[len(prefix):]
    return market


def settle(side: str, line: float, actual: float) -> str:
    if actual == line:
        return "push"
    return "won" if (actual > line) == (side == "over") else "lost"


def _initial_key(norm: str) -> str | None:
    parts = norm.split()
    return f"{parts[0][0]} {' '.join(parts[1:])}" if len(parts) >= 2 else None


def find_player(pp_name: str, book_name: str | None, team: str | None,
                box: dict[str, dict], threshold: int = 90) -> str | None:
    """Box-score name for a player. `box`: name -> {"team": abbr, "stats": {...}}.

    Tries the sportsbook spelling, then the PrizePicks one (exact, then fuzzy), then
    first-initial + last name ("A. Levshunov"), narrowed to the player's team if ambiguous.
    """
    names = list(box)
    matcher = NameMatcher(threshold=threshold)
    for candidate in (book_name, pp_name):
        if candidate:
            m = matcher.match(candidate, names)
            if m:
                return m.candidate
    keys = {_initial_key(normalize_name(n)) for n in (pp_name, book_name) if n} - {None}
    hits = [n for n in names if _initial_key(normalize_name(n)) in keys]
    if len(hits) > 1 and team:
        hits = [n for n in hits if (box[n].get("team") or "").upper() == team.upper()]
    return hits[0] if len(hits) == 1 else None


def box_by_player(stats_payload: dict) -> dict[str, dict]:
    box: dict[str, dict] = {}
    for row in stats_payload.get("stats") or []:
        name = (row.get("player_name") or "").strip()
        if not name:
            continue  # team-level rows
        entry = box.setdefault(name, {"team": row.get("team_abbr"), "stats": {}})
        entry["stats"][row.get("stat_type")] = row.get("stat_value")
    return box


@dataclass
class Settlement:
    result: str
    actual: float | None = None
    note: str | None = None


def grade_one(pick: Pick, game: dict | None, box: dict[str, dict] | None, now: datetime) -> Settlement | None:
    """None = not decidable yet (try again next run)."""
    expired = now - pick.start_time > GIVE_UP_AFTER
    if not pick.odds_event_id or not pick.market:
        return Settlement("ungraded", note="no PropLine event recorded") if expired else None
    if game is None:
        return Settlement("ungraded", note="event not in /scores") if expired else None
    status = (game.get("status") or "").lower()
    if status in VOID_STATUSES:
        return Settlement("void", note=f"game {status}")
    if status != "final" or box is None:
        return Settlement("ungraded", note=f"game status {status or 'unknown'}") if expired else None
    who = find_player(pick.player_name, pick.book_player_name, pick.team, box)
    if who is None:
        return Settlement("void", note="not in box score (did not play?)")
    key = stat_key(pick.league, pick.market)
    parts = [box[who]["stats"].get(k) for k in key.split("+")]
    actual = None if any(v is None for v in parts) else sum(float(v) for v in parts)
    if actual is None:
        return Settlement("ungraded", note=f"stat {key!r} not in box score")
    return Settlement(settle(pick.side, pick.line, float(actual)), float(actual), f"box score: {who}")


def _due_picks(now: datetime) -> list[Pick]:
    with session_scope() as s:
        return list(s.execute(
            select(Pick).outerjoin(Grade).where(
                or_(Pick.posted.is_(True), Pick.source == "user"), Grade.id.is_(None),
                Pick.start_time <= now - GRADE_AFTER)
        ).scalars())


def _save_grades(settled: list[tuple[int, Settlement]], source: str) -> None:
    with session_scope() as s:
        for pick_id, st in settled:
            s.add(Grade(pick_id=pick_id, result=st.result, actual_value=st.actual, source=source, note=st.note))


async def run_grading(odds_provider, now: datetime | None = None) -> dict[str, int]:
    """Grade every due posted pick. Returns counts by result (plus 'pending')."""
    import asyncio

    now = now or datetime.now(timezone.utc)
    picks = await asyncio.to_thread(_due_picks, now)
    counts: dict[str, int] = defaultdict(int)
    if not picks:
        return dict(counts)
    by_league: dict[str, list[Pick]] = defaultdict(list)
    for p in picks:
        by_league[p.league].append(p)

    settled: list[tuple[int, Settlement]] = []
    for league, lp in by_league.items():
        try:
            scores = await odds_provider.fetch_scores(league, days_from=GIVE_UP_AFTER.days)
        except Exception as e:  # keep going with other leagues
            log.warning("Grading: scores for %s failed: %s", league, e)
            continue
        games = {str(g.get("id")): g for g in scores}
        boxes: dict[str, dict | None] = {}
        for p in lp:
            game = games.get(p.odds_event_id or "")
            box = None
            if game and (game.get("status") or "").lower() == "final":
                eid = str(game["id"])
                if eid not in boxes:
                    try:
                        boxes[eid] = box_by_player(await odds_provider.fetch_event_stats(league, eid))
                    except Exception as e:
                        log.warning("Grading: stats for %s %s failed: %s", league, eid, e)
                        boxes[eid] = None
                box = boxes[eid]
            st = grade_one(p, game, box, now)
            if st is None:
                counts["pending"] += 1
            else:
                settled.append((p.id, st))
                counts[st.result] += 1
    await asyncio.to_thread(_save_grades, settled, getattr(odds_provider, "name", "odds"))
    return dict(counts)
