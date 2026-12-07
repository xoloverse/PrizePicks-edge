"""OddsProvider interface: anything that can supply sportsbook player-prop prices.

PropLine is the first implementation; The Odds API / SportsGameOdds can be added
later as other implementations without touching the matching or math code.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass(frozen=True)
class OddsEvent:
    event_id: str
    league: str               # our config key, e.g. "NBA"
    home_team: str
    away_team: str
    commence_time: datetime
    live: bool = False


@dataclass(frozen=True)
class BookQuote:
    """One book's price on one side of one player-prop line."""

    event_id: str
    book: str
    market: str               # provider market key, e.g. "player_points"
    player_name: str
    side: str                 # "over" | "under"
    line: float
    price_american: float
    last_update: datetime | None = None
    line_type: str | None = None      # main | alternate | milestone
    player_id: str | None = None
    player_team: str | None = None


@dataclass
class QuotaInfo:
    limit: int | None = None
    used: int | None = None
    remaining: int | None = None
    reset_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class OddsResult:
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    events: list[OddsEvent] = field(default_factory=list)
    quotes: list[BookQuote] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)   # league -> message
    skipped_for_quota: list[str] = field(default_factory=list)


class QuotaTracker:
    """Tracks daily usage and decides when to back off.

    PropLine's X-Daily-* headers come from several servers whose counters lag
    each other (observed: 16, 11, 12, 19 on consecutive calls), so we keep the
    highest `used` seen in the current quota day.
    """

    def __init__(self, daily_limit: int, reserve_fraction: float):
        self.info = QuotaInfo(limit=daily_limit)
        self.reserve_fraction = reserve_fraction

    def _maybe_roll_over(self, reset_at: datetime | None) -> None:
        now = datetime.now(timezone.utc)
        if self.info.reset_at and now >= self.info.reset_at:
            self.info.used = 0
            self.info.remaining = self.info.limit
            self.info.reset_at = reset_at if reset_at and reset_at > now else None

    def update(self, limit: int | None, used: int | None, remaining: int | None,
               reset_at: datetime | None) -> None:
        self._maybe_roll_over(reset_at)
        if limit is not None:
            self.info.limit = limit
        if reset_at is not None:
            self.info.reset_at = reset_at
        if used is not None and (self.info.used is None or used > self.info.used):
            self.info.used = used
        if remaining is not None and (self.info.remaining is None or remaining < self.info.remaining):
            self.info.remaining = remaining
        if self.info.limit is not None and self.info.used is not None:
            self.info.remaining = min(self.info.remaining if self.info.remaining is not None else 10**9,
                                      max(0, self.info.limit - self.info.used))
        self.info.updated_at = datetime.now(timezone.utc)

    def note_request(self) -> None:
        """Count a request locally until the next header update arrives."""
        self._maybe_roll_over(None)
        if self.info.used is not None:
            self.info.used += 1
        if self.info.remaining is not None:
            self.info.remaining = max(0, self.info.remaining - 1)

    @property
    def reserve(self) -> int:
        return int((self.info.limit or 0) * self.reserve_fraction)

    def can_spend(self, n: int = 1, essential: bool = False) -> bool:
        """Essential calls (e.g. grading) may dip into the reserve; others may not."""
        self._maybe_roll_over(None)
        if self.info.remaining is None:
            return True
        floor = 0 if essential else self.reserve
        return self.info.remaining - n >= floor


class OddsProvider(ABC):
    name: str
    quota: QuotaTracker

    @abstractmethod
    async def fetch_league_odds(self, league: str, markets: list[str]) -> OddsResult:
        """All upcoming events for one league with player-prop quotes for `markets`.

        Must not raise for an API failure: put it in OddsResult.errors.
        """

    async def aclose(self) -> None:  # pragma: no cover
        return None
