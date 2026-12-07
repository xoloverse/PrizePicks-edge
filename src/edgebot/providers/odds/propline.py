"""PropLine odds client (the-odds-api compatible schema).

Verified against live responses on 2026-12-06:
  GET {base}/sports/{sport}/odds?markets=a,b,c   (one request = 1 quota unit,
      regardless of how many markets; returns every upcoming event with odds)
  Auth: X-API-Key header.  Quota: X-Daily-Limit / -Used / -Remaining / -Reset.
  Event:    id, home_team, away_team, commence_time (Z), live, bookmakers[]
  Book:     key, title, last_update, pregame_only, markets[]
  Market:   key, description, period (null = full game), suspended_at,
            line_type (main | alternate | milestone), last_update, outcomes[]
  Outcome:  name ("Over"/"Under", "Yes"/"No", or "N+ Stat"), description
            (player name), point, price (American), last_seen_at, player_id,
            player_team
Full API schema: GET https://api.prop-line.com/openapi.json (no quota cost).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ...settings import AppConfig
from .base import BookQuote, OddsEvent, OddsProvider, OddsResult, QuotaTracker

log = logging.getLogger(__name__)

_MILESTONE = re.compile(r"^\s*(\d+(?:\.\d+)?)\+")


def _dt(v: str | None) -> datetime | None:
    if not v:
        return None
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _side_and_line(outcome: dict) -> tuple[str, float] | None:
    """Normalize an outcome to (over|under, line). None if it isn't a player O/U."""
    name = (outcome.get("name") or "").strip()
    point = outcome.get("point")
    low = name.lower()
    if low in ("over", "under") and point is not None:
        return low, float(point)
    if point is None and low in ("yes", "no"):
        # Yes/No props (anytime TD/goal) are "1 or more", i.e. Over/Under 0.5.
        return ("over" if low == "yes" else "under"), 0.5
    m = _MILESTONE.match(name)
    if m and point is None:
        # "N+ Points" == Over N-0.5. Books only post this side.
        return "over", float(m.group(1)) - 0.5
    return None


def parse_odds_payload(payload: list[dict[str, Any]], league: str, markets: set[str],
                       excluded_books: set[str], now: datetime | None = None) -> tuple[list[OddsEvent], list[BookQuote]]:
    now = now or datetime.now(timezone.utc)
    events: list[OddsEvent] = []
    quotes: list[BookQuote] = []
    for e in payload:
        start = _dt(e.get("commence_time"))
        if start is None:
            continue
        ev = OddsEvent(
            event_id=str(e["id"]), league=league, home_team=e.get("home_team", ""),
            away_team=e.get("away_team", ""), commence_time=start, live=bool(e.get("live")),
        )
        events.append(ev)
        if ev.live or start <= now:
            continue  # pregame only
        for bk in e.get("bookmakers") or []:
            book = bk.get("key")
            if not book or book in excluded_books or bk.get("pregame_only"):
                continue
            for m in bk.get("markets") or []:
                if m.get("key") not in markets or m.get("period") is not None or m.get("suspended_at"):
                    continue
                m_updated = _dt(m.get("last_update")) or _dt(bk.get("last_update"))
                for o in m.get("outcomes") or []:
                    player = o.get("description")
                    price = o.get("price")
                    sl = _side_and_line(o)
                    if not player or sl is None or not isinstance(price, (int, float)):
                        continue
                    quotes.append(BookQuote(
                        event_id=ev.event_id, book=book, market=m["key"], player_name=player,
                        side=sl[0], line=sl[1], price_american=float(price),
                        last_update=_dt(o.get("last_seen_at")) or m_updated,
                        line_type=m.get("line_type"), player_id=o.get("player_id"),
                        player_team=o.get("player_team"),
                    ))
    return events, quotes


class PropLineError(RuntimeError):
    pass


class PropLineOddsProvider(OddsProvider):
    name = "propline"

    def __init__(self, config: AppConfig, api_key: str, client: httpx.AsyncClient | None = None):
        if not api_key:
            raise ValueError("PROPLINE_API_KEY is not set.")
        self.config = config
        pc = config.propline
        self.quota = QuotaTracker(pc.daily_limit, pc.reserve_fraction)
        self._client = client or httpx.AsyncClient(
            base_url=pc.base_url.rstrip("/") + "/",
            timeout=pc.request_timeout_seconds,
            headers={"X-API-Key": api_key, "Accept": "application/json", "Accept-Encoding": "gzip"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _capture_quota(self, r: httpx.Response) -> None:
        h = r.headers

        def num(k: str) -> int | None:
            v = h.get(k)
            return int(v) if v and v.lstrip("-").isdigit() else None

        reset = num("X-Daily-Reset")
        self.quota.update(num("X-Daily-Limit"), num("X-Daily-Used"), num("X-Daily-Remaining"),
                          datetime.fromtimestamp(reset, timezone.utc) if reset else None)

    async def _get(self, path: str, params: dict | None = None, essential: bool = False) -> Any:
        if not self.quota.can_spend(essential=essential):
            raise PropLineError(
                f"daily quota guard: {self.quota.info.remaining} left, reserve {self.quota.reserve}"
            )
        for attempt in range(2):
            self.quota.note_request()
            try:
                r = await self._client.get(path.lstrip("/"), params=params)
            except httpx.HTTPError as e:
                if attempt == 0:
                    await asyncio.sleep(3)
                    continue
                raise PropLineError(f"network error: {e!r}") from e
            self._capture_quota(r)
            if r.status_code == 200:
                return r.json()
            detail = r.text[:300]
            try:
                body = r.json()
                detail = body.get("detail") or body.get("error_code") or detail
            except ValueError:
                body = {}
            if r.status_code == 429 and attempt == 0:
                wait = body.get("retry_after_seconds") if isinstance(body, dict) else None
                if isinstance(wait, (int, float)) and wait <= 30:
                    await asyncio.sleep(wait)
                    continue
            if r.status_code >= 500 and attempt == 0:
                await asyncio.sleep(3)
                continue
            raise PropLineError(f"HTTP {r.status_code}: {detail}")
        raise PropLineError("unreachable")

    async def fetch_league_odds(self, league: str, markets: list[str]) -> OddsResult:
        result = OddsResult()
        lc = self.config.leagues.get(league)
        if lc is None or not lc.odds_sport_key:
            result.errors[league] = "no odds_sport_key configured"
            return result
        if not markets:
            return result
        try:
            payload = await self._get(f"sports/{lc.odds_sport_key}/odds", {"markets": ",".join(markets)})
        except PropLineError as e:
            if "quota guard" in str(e):
                result.skipped_for_quota.append(league)
            result.errors[league] = str(e)
            log.warning("PropLine %s failed: %s", league, e)
            return result
        if not isinstance(payload, list):
            result.errors[league] = f"unexpected response type {type(payload).__name__}"
            return result
        result.events, result.quotes = parse_odds_payload(
            payload, league, set(markets), set(self.config.excluded_books), now=result.fetched_at
        )
        return result

    async def fetch_events(self, league: str) -> list[OddsEvent]:
        """Cheap schedule lookup (1 request) used to decide which leagues to poll."""
        lc = self.config.leagues[league]
        payload = await self._get(f"sports/{lc.odds_sport_key}/events")
        events, _ = parse_odds_payload(payload, league, set(), set())
        return events

    # ---------- grading (free tier; verified 2026-12-07) ----------
    # GET sports/{sport}/scores?days_from=N -> [{id, home_team, away_team, commence_time,
    #     status: upcoming | in_progress | final, home_score, away_score, ...}]
    # GET sports/{sport}/events/{id}/stats -> {id, status, stats: [{player_name, player_id,
    #     team_abbr, stat_type, stat_value}]}.  Zero stats are listed explicitly; players who
    #     didn't play are absent. NHL names are abbreviated ("A. Levshunov").

    async def fetch_scores(self, league: str, days_from: int = 3) -> list[dict]:
        lc = self.config.leagues[league]
        payload = await self._get(f"sports/{lc.odds_sport_key}/scores", {"days_from": days_from}, essential=True)
        if not isinstance(payload, list):
            raise PropLineError(f"unexpected scores response type {type(payload).__name__}")
        return payload

    async def fetch_event_stats(self, league: str, event_id: str) -> dict:
        lc = self.config.leagues[league]
        payload = await self._get(f"sports/{lc.odds_sport_key}/events/{event_id}/stats", essential=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("stats"), list):
            raise PropLineError("unexpected stats response")
        return payload
