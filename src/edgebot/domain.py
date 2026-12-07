"""Provider-agnostic domain objects."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

OddsType = Literal["standard", "goblin", "demon"]


class Prop(BaseModel):
    """One PrizePicks projection, normalized."""

    source: str                      # "prizepicks" | "apify"
    projection_id: str
    league: str                      # our config key, e.g. "NBA"
    pp_league_id: int
    pp_league_name: str
    player_name: str
    player_ppid: str | None = None
    team: str | None = None
    opponent: str | None = None
    position: str | None = None
    game_id: str | None = None       # PrizePicks external game id
    home_team: str | None = None
    away_team: str | None = None
    stat_type: str
    line_score: float
    odds_type: OddsType
    event_type: str | None = None    # team | combo | matchup | team_with_duration
    is_combo: bool = False
    is_promo: bool = False
    flash_sale_line_score: float | None = None
    allowed_wager_types: str | None = None  # e.g. "over" when under is not offered
    start_time: datetime
    status: str | None = None
    description: str | None = None
    updated_at: datetime | None = None

    @property
    def effective_line(self) -> float:
        """Flash-sale lines replace the normal line while active."""
        return self.flash_sale_line_score if self.flash_sale_line_score is not None else self.line_score
