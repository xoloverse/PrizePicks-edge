"""Injury reports and starting lineups (PropLine free tier) as context for picks.

Never changes a fair probability. Used to:
  - drop picks on players ruled out (PrizePicks sometimes leaves the line up),
  - keep questionable players out of /best and alerts, and flag them in /picks,
  - flag picks whose teammates were ruled out recently (lines can lag that news).

Shapes verified 2026-12-18 (live responses):
  GET /sports/{key}/injuries -> {sport, count, players: [{player_name, team_abbr, status,
      status_code, status_since, official_status, expected_return, ...}]}
      status: Out | Day-To-Day | Injured Reserve | Questionable | Doubtful | Suspension
      official_status (NBA only): Out | Doubtful | Questionable | Probable | Available | null
  GET /sports/{key}/lineups -> {sport, count, games: [{event_id, game_date, teams: [{team_abbr,
      status, updated_at, players: [{player_name, role, status, since}]}]}]}
      role: starter | bench | active | inactive
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .matching.names import normalize_name

OUT = "out"
DOUBTFUL = "doubtful"
QUESTIONABLE = "questionable"

_STATUS = {
    "out": OUT, "injured reserve": OUT, "suspension": OUT, "doubtful": DOUBTFUL,
    "questionable": QUESTIONABLE, "day-to-day": QUESTIONABLE,
}


def _t(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Injury:
    name: str
    team: str | None
    status: str            # as reported
    severity: str | None   # out | doubtful | questionable | None (probable/available)
    since: datetime | None


@dataclass
class LineupSpot:
    team: str | None
    role: str              # starter | bench | active | inactive
    confirmed: bool
    game_date: str | None


@dataclass
class PickNews:
    severity: str | None = None            # this player's own status
    status: str | None = None
    lineup: LineupSpot | None = None
    teammates_out: list[tuple[str, datetime | None]] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        """Ruled out (injury report) or listed inactive in a confirmed lineup."""
        return self.severity == OUT or (self.lineup is not None and self.lineup.confirmed
                                        and self.lineup.role == "inactive")

    @property
    def risky(self) -> bool:
        return self.blocked or self.severity in (DOUBTFUL, QUESTIONABLE)

    def notes(self) -> list[str]:
        out = []
        if self.status:
            out.append(f"🩹 {self.status}")
        if self.lineup and self.lineup.confirmed and self.lineup.role in ("starter", "bench", "inactive"):
            out.append({"starter": "✅ confirmed starter", "bench": "↘️ confirmed bench",
                        "inactive": "⛔ inactive"}[self.lineup.role])
        if self.teammates_out:
            names = ", ".join(n for n, _ in self.teammates_out[:3])
            out.append(f"📰 teammate out: {names}")
        return out


def severity_of(status: str | None, official: str | None) -> str | None:
    # NBA's official report wins when present (e.g. ESPN "Day-To-Day" but officially "Out").
    for s in (official, status):
        if s:
            sev = _STATUS.get(s.strip().lower())
            if sev or s.strip().lower() in ("probable", "available"):
                return sev
    return None


def parse_injuries(payload: dict) -> list[Injury]:
    out = []
    for p in (payload or {}).get("players") or []:
        name = p.get("player_name")
        if not name:
            continue
        official = p.get("official_status")
        status = official or p.get("status")
        out.append(Injury(name, p.get("team_abbr"), status or "?", severity_of(p.get("status"), official),
                          _t(p.get("status_since"))))
    return out


def parse_lineups(payload: dict) -> dict[str, LineupSpot]:
    """normalized player name -> their spot in the most recent game listed for them."""
    spots: dict[str, tuple[str, LineupSpot]] = {}
    for g in (payload or {}).get("games") or []:
        date = g.get("game_date") or ""
        for t in g.get("teams") or []:
            confirmed = t.get("status") == "confirmed"
            for p in t.get("players") or []:
                n = normalize_name(p.get("player_name") or "")
                if not n:
                    continue
                if n not in spots or date >= spots[n][0]:
                    spots[n] = (date, LineupSpot(t.get("team_abbr"), p.get("role") or "?", confirmed, date or None))
    return {n: s for n, (_, s) in spots.items()}


@dataclass
class NewsBoard:
    """One league's news. Team codes are converted to PrizePicks' codes."""
    league: str
    injuries: dict[str, Injury] = field(default_factory=dict)        # normalized name -> injury
    lineups: dict[str, LineupSpot] = field(default_factory=dict)
    fetched_at: datetime | None = None

    @classmethod
    def build(cls, league: str, injuries: list[Injury], lineups: dict[str, LineupSpot],
              fetched_at: datetime) -> "NewsBoard":
        for i in injuries:
            i.team = canon_team(league, i.team)
        for spot in lineups.values():
            spot.team = canon_team(league, spot.team)
        return cls(league, {normalize_name(i.name): i for i in injuries}, lineups, fetched_at)

    def for_player(self, name: str, team: str | None, game_date: str, now: datetime,
                   teammate_window_hours: float = 24) -> PickNews:
        n = normalize_name(name)
        team = canon_team(self.league, team)
        news = PickNews()
        inj = self.injuries.get(n)
        if inj and (team is None or inj.team is None or inj.team == team):
            news.severity, news.status = inj.severity, inj.status if inj.severity else None
        spot = self.lineups.get(n)
        if spot and spot.game_date == game_date and (team is None or spot.team in (None, team)):
            news.lineup = spot
        if team:
            cutoff = now - timedelta(hours=teammate_window_hours)
            news.teammates_out = sorted(
                ((i.name, i.since) for k, i in self.injuries.items()
                 if k != n and i.severity == OUT and i.team and i.team == team
                 and i.since and i.since >= cutoff),
                key=lambda x: x[1] or now, reverse=True)
        return news


# Feed abbreviation -> PrizePicks abbreviation, per league (compared 2026-12-18: PrizePicks board
# vs the injury and lineup feeds, which don't even agree with each other: NHL "NJ" and "NJD").
TEAM_ALIASES = {
    "NBA": {"GS": "GSW", "NO": "NOP", "NY": "NYK", "SA": "SAS", "UTAH": "UTA", "WSH": "WAS"},
    "NHL": {"LAK": "LA", "NJD": "NJ", "SJS": "SJ", "TBL": "TB"},
    "NFL": {"JAX": "JAC", "LAR": "LA", "WSH": "WAS"},
}


def canon_team(league: str, abbr: str | None) -> str | None:
    if not abbr:
        return None
    a = abbr.upper()
    return TEAM_ALIASES.get(league, {}).get(a, a)
