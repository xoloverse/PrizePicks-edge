"""SQLAlchemy models. Works on SQLite (dev) and PostgreSQL (Railway)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class PropSnapshot(Base):
    """A PrizePicks projection as seen at one fetch."""

    __tablename__ = "prop_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    source: Mapped[str] = mapped_column(String(32))
    projection_id: Mapped[str] = mapped_column(String(64), index=True)
    league: Mapped[str] = mapped_column(String(32), index=True)
    pp_league_id: Mapped[int] = mapped_column(Integer)
    player_name: Mapped[str] = mapped_column(String(128), index=True)
    player_ppid: Mapped[str | None] = mapped_column(String(128))
    team: Mapped[str | None] = mapped_column(String(64))
    opponent: Mapped[str | None] = mapped_column(String(64))
    game_id: Mapped[str | None] = mapped_column(String(128), index=True)
    stat_type: Mapped[str] = mapped_column(String(128))
    line_score: Mapped[float] = mapped_column(Float)
    flash_sale_line_score: Mapped[float | None] = mapped_column(Float)
    odds_type: Mapped[str] = mapped_column(String(16))
    is_promo: Mapped[bool] = mapped_column(Boolean, default=False)
    is_combo: Mapped[bool] = mapped_column(Boolean, default=False)
    start_time: Mapped[datetime] = mapped_column(index=True)
    raw: Mapped[dict | None] = mapped_column(JSON)


class OddsSnapshot(Base):
    """One book's price for one side of a player-prop market."""

    __tablename__ = "odds_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    provider: Mapped[str] = mapped_column(String(32))
    league: Mapped[str] = mapped_column(String(32), index=True)
    event_id: Mapped[str] = mapped_column(String(128), index=True)
    commence_time: Mapped[datetime | None]
    home_team: Mapped[str | None] = mapped_column(String(128))
    away_team: Mapped[str | None] = mapped_column(String(128))
    book: Mapped[str] = mapped_column(String(64))
    market: Mapped[str] = mapped_column(String(64))
    player_name: Mapped[str] = mapped_column(String(128), index=True)
    side: Mapped[str] = mapped_column(String(8))           # over | under | yes | no
    line: Mapped[float | None] = mapped_column(Float)
    price_american: Mapped[float | None] = mapped_column(Float)
    price_decimal: Mapped[float | None] = mapped_column(Float)
    book_last_update: Mapped[datetime | None]


class Pick(Base):
    """A pick the bot computed and/or posted, frozen at posting time."""

    __tablename__ = "picks"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    posted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    projection_id: Mapped[str] = mapped_column(String(64), index=True)
    league: Mapped[str] = mapped_column(String(32), index=True)
    player_name: Mapped[str] = mapped_column(String(128))
    team: Mapped[str | None] = mapped_column(String(64))
    game_id: Mapped[str | None] = mapped_column(String(128))
    stat_type: Mapped[str] = mapped_column(String(128))
    line: Mapped[float] = mapped_column(Float)
    side: Mapped[str] = mapped_column(String(8))            # over | under
    fair_prob: Mapped[float] = mapped_column(Float)
    breakeven: Mapped[float] = mapped_column(Float)
    edge: Mapped[float] = mapped_column(Float)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)
    books: Mapped[list | None] = mapped_column(JSON)        # [{book, line, over, under, fair, weight}]
    start_time: Mapped[datetime]

    grade: Mapped["Grade | None"] = relationship(back_populates="pick", uselist=False)

    __table_args__ = (Index("ix_picks_dedupe", "projection_id", "side", "line"),)


class Entry(Base):
    __tablename__ = "entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=utcnow, index=True)
    size: Mapped[int] = mapped_column(Integer)
    entry_type: Mapped[str] = mapped_column(String(8))      # power | flex
    ev: Mapped[float] = mapped_column(Float)                 # expected return per 1 unit staked
    power_ev: Mapped[float | None] = mapped_column(Float)
    flex_ev: Mapped[float | None] = mapped_column(Float)
    boost: Mapped[float | None] = mapped_column(Float)           # promo boost, e.g. 0.25 = +25%
    boost_mode: Mapped[str | None] = mapped_column(String(8))     # payout | profit
    legs: Mapped[list["EntryLeg"]] = relationship(back_populates="entry", cascade="all, delete-orphan")


class EntryLeg(Base):
    __tablename__ = "entry_legs"
    id: Mapped[int] = mapped_column(primary_key=True)
    entry_id: Mapped[int] = mapped_column(ForeignKey("entries.id", ondelete="CASCADE"), index=True)
    pick_id: Mapped[int] = mapped_column(ForeignKey("picks.id"), index=True)
    entry: Mapped[Entry] = relationship(back_populates="legs")
    pick: Mapped[Pick] = relationship()


class Grade(Base):
    __tablename__ = "grades"
    id: Mapped[int] = mapped_column(primary_key=True)
    pick_id: Mapped[int] = mapped_column(ForeignKey("picks.id"), unique=True)
    graded_at: Mapped[datetime] = mapped_column(default=utcnow)
    result: Mapped[str] = mapped_column(String(16))          # won | lost | push | ungraded | void
    actual_value: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    pick: Mapped[Pick] = relationship(back_populates="grade")


class PlayerAlias(Base):
    """Manual name overrides: PrizePicks name -> sportsbook name, per league."""

    __tablename__ = "player_aliases"
    id: Mapped[int] = mapped_column(primary_key=True)
    league: Mapped[str] = mapped_column(String(32))
    pp_name: Mapped[str] = mapped_column(String(128))
    book_name: Mapped[str] = mapped_column(String(128))
    __table_args__ = (UniqueConstraint("league", "pp_name", name="uq_alias"),)


class AlertHistory(Base):
    __tablename__ = "alert_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(default=utcnow)
    projection_id: Mapped[str] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(8))
    line: Mapped[float] = mapped_column(Float)
    edge: Mapped[float] = mapped_column(Float)
    channel_id: Mapped[int | None] = mapped_column(BigInteger)
    __table_args__ = (UniqueConstraint("projection_id", "side", "line", name="uq_alert"),)


class AlertSubscription(Base):
    """Per-guild /alerts setting."""

    __tablename__ = "alert_settings"
    id: Mapped[int] = mapped_column(primary_key=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    min_edge: Mapped[float] = mapped_column(Float, default=0.03)
    channel_id: Mapped[int | None] = mapped_column(BigInteger)


class SourceStatus(Base):
    """Health of each data source, surfaced by /status."""

    __tablename__ = "source_status"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(64), unique=True)
    last_attempt_at: Mapped[datetime | None]
    last_success_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    requests_used: Mapped[int | None]
    requests_remaining: Mapped[int | None]
    extra: Mapped[dict | None] = mapped_column(JSON)


class UnmatchedProp(Base):
    """Props we couldn't map to a book market, so the mapping tables can grow."""

    __tablename__ = "unmatched_props"
    id: Mapped[int] = mapped_column(primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(default=utcnow)
    league: Mapped[str] = mapped_column(String(32), index=True)
    player_name: Mapped[str] = mapped_column(String(128))
    stat_type: Mapped[str] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(String(64))           # no_stat_map | no_player | no_event
    __table_args__ = (UniqueConstraint("league", "player_name", "stat_type", "reason", name="uq_unmatched"),)
