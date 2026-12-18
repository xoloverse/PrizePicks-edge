"""Environment settings (secrets) and YAML config loading."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Values that come from the environment / .env. Secrets only live here."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    discord_token: SecretStr | None = None
    discord_guild_id: int | None = None
    alerts_channel_id: int | None = None
    propline_api_key: SecretStr | None = None
    apify_token: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    database_url: str = "sqlite:///./edgebot.db"
    lines_provider: Literal["prizepicks", "apify"] = "prizepicks"
    config_path: Path = Path("config.yaml")
    payouts_path: Path = Path("payouts.yaml")
    stat_map_path: Path = Path("stat_map.yaml")
    log_level: str = "INFO"

    @field_validator("discord_guild_id", "alerts_channel_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        return None if v in ("", None) else v

    @field_validator("database_url")
    @classmethod
    def _normalize_db_url(cls, v: str) -> str:
        # Railway (and Heroku-style) URLs use postgres:// or postgresql://;
        # SQLAlchemy needs an explicit driver for psycopg 3.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+psycopg://" + v[len("postgresql://"):]
        return v


class LeagueConfig(BaseModel):
    prizepicks_league_ids: list[int]
    odds_sport_key: str | None = None
    sport: str
    enabled: bool = True
    allow_one_sided: bool = False
    active_minutes: int | None = None   # cap on the fast refresh pace for this league


class PrizePicksConfig(BaseModel):
    base_url: str = "https://partner-api.prizepicks.com"
    fallback_base_url: str | None = None
    user_agent: str
    min_poll_seconds: int = 600
    request_timeout_seconds: float = 45
    delay_between_leagues_seconds: float = 6
    per_page: int = 1000


class LinesConfig(BaseModel):
    include_goblin_demon: bool = False
    include_combo: bool = False


class BookWeights(BaseModel):
    pinnacle: float = 3
    sharp_default: float = 2
    default: float = 1


class Thresholds(BaseModel):
    min_fair_prob: float = 0.55
    min_edge: float = 0.0
    max_line_diff: float = 1.0
    max_line_diff_pct: float = 0.06
    odds_max_age_minutes: int = 15
    max_legs_per_game: int = 2


class PropLineConfig(BaseModel):
    base_url: str = "https://api.prop-line.com/v1"
    plan: Literal["free", "hobby"] = "free"
    daily_limits: dict[str, int] = Field(default_factory=lambda: {"free": 1000, "hobby": 5000})
    reserve_fraction: float = 0.10
    request_timeout_seconds: float = 30

    @property
    def grading_enabled(self) -> bool:
        """Resolved-prop results are Hobby+ (free tier gets HTTP 403)."""
        return self.plan != "free"

    @property
    def daily_limit(self) -> int:
        return self.daily_limits.get(self.plan, 1000)


class QuoteSanity(BaseModel):
    max_overround: float = 1.15
    min_overround: float = 0.98
    max_abs_american: float = 2000


class OneSided(BaseModel):
    default_margin: float = 1.08
    min_calibration_pairs: int = 5
    extra_min_edge: float = 0.03


class Distributions(BaseModel):
    # league -> market -> {"sqrt": k} | {"cv": c}
    normal: dict[str, dict[str, dict[str, float]]] = Field(default_factory=dict)


class Polling(BaseModel):
    active_minutes: int = 10
    idle_minutes: int = 60
    active_window_hours: int = 6
    lookahead_hours: int = 36
    grade_minutes: int = 60


class Grading(BaseModel):
    after_hours: float = 4
    give_up_hours: float = 48
    max_players_per_run: int = 60
    game_match_hours: float = 3
    game_match_hours_by_league: dict[str, float] = Field(default_factory=dict)

    def match_hours(self, league: str) -> float:
        return self.game_match_hours_by_league.get(league, self.game_match_hours)


class Alerts(BaseModel):
    default_min_edge: float = 0.03
    max_per_refresh: int = 5


class GameLines(BaseModel):
    books: list[str] = Field(default_factory=list)
    min_ev: float = 0.01
    lookahead_hours: float = 36
    odds_max_age_minutes: float = 15
    cache_minutes: float = 10
    # Leagues left out when /gamelines is run without a league (still available by name).
    not_in_default: list[str] = Field(default_factory=list)


class News(BaseModel):
    leagues: list[str] = Field(default_factory=lambda: ["NBA", "NHL", "NFL"])
    refresh_minutes: float = 30
    teammate_window_hours: float = 24
    exclude_risky_from_best: bool = True
    exclude_risky_from_alerts: bool = True


class Movement(BaseModel):
    minutes: float = 90
    show_min: float = 0.015
    alert_min_move: float = 0.03


class Retention(BaseModel):
    odds_snapshots_days: int = 2
    prop_snapshots_days: int = 7


class Matching(BaseModel):
    fuzzy_threshold: int = 90


class AppConfig(BaseModel):
    leagues: dict[str, LeagueConfig]
    prizepicks: PrizePicksConfig
    lines: LinesConfig = Field(default_factory=LinesConfig)
    book_weights: BookWeights = Field(default_factory=BookWeights)
    sharp_books: list[str] = Field(default_factory=list)
    excluded_books: list[str] = Field(default_factory=list)
    min_books: int = 2
    book_groups: dict[str, list[str]] = Field(default_factory=dict)
    quote_sanity: QuoteSanity = Field(default_factory=lambda: QuoteSanity())
    exact_line_only: list[str] = Field(default_factory=list)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    propline: PropLineConfig = Field(default_factory=PropLineConfig)
    edge_reference: str = "best"
    one_sided: OneSided = Field(default_factory=OneSided)
    distributions: Distributions = Field(default_factory=Distributions)
    polling: Polling = Field(default_factory=Polling)
    matching: Matching = Field(default_factory=Matching)
    grading: Grading = Field(default_factory=Grading)
    alerts: Alerts = Field(default_factory=Alerts)
    retention: Retention = Field(default_factory=Retention)
    gamelines: GameLines = Field(default_factory=GameLines)
    news: News = Field(default_factory=News)
    movement: Movement = Field(default_factory=Movement)

    def book_group(self, book: str) -> str:
        for g, members in self.book_groups.items():
            if book in members:
                return g
        return book

    @property
    def enabled_leagues(self) -> list[str]:
        return [k for k, v in self.leagues.items() if v.enabled]

    def league_for_pp_id(self, pp_league_id: int) -> str | None:
        for key, lc in self.leagues.items():
            if pp_league_id in lc.prizepicks_league_ids:
                return key
        return None


class Payouts(BaseModel):
    power: dict[int, float]
    flex: dict[int, dict[int, float]]


def load_config(path: Path) -> AppConfig:
    with open(path, encoding="utf-8") as f:
        return AppConfig.model_validate(yaml.safe_load(f))


def load_payouts(path: Path) -> Payouts:
    with open(path, encoding="utf-8") as f:
        return Payouts.model_validate(yaml.safe_load(f))


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_config() -> AppConfig:
    return load_config(get_settings().config_path)


@lru_cache
def get_payouts() -> Payouts:
    return load_payouts(get_settings().payouts_path)
