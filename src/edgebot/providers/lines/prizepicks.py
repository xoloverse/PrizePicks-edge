"""PrizePicks public board client (JSON:API at partner-api.prizepicks.com).

Response shape (verified 2026-12-06):
  data[]:      type=projection, attributes{line_score, stat_type, odds_type,
               start_time, is_promo, flash_sale_line_score, event_type, ...},
               relationships{new_player, league, game, stat_type, duration, ...}
  included[]:  new_player{display_name, team, position, ppid, combo},
               league{name}, game{metadata.game_info.teams.home/away.abbreviation},
               team, stat_type, duration, projection_type
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ...domain import Prop
from ...settings import AppConfig
from .base import BoardResult, LinesFetchError, LinesProvider

log = logging.getLogger(__name__)


def _parse_dt(v: str | None) -> datetime | None:
    if not v:
        return None
    return datetime.fromisoformat(v)


def _rel_id(rels: dict, name: str) -> str | None:
    d = (rels.get(name) or {}).get("data")
    return d.get("id") if d else None


def parse_projections(payload: dict[str, Any], config: AppConfig, source: str = "prizepicks") -> list[Prop]:
    """Turn one /projections JSON:API payload into Props. Unknown leagues are skipped."""
    included: dict[tuple[str, str], dict] = {
        (i["type"], i["id"]): i.get("attributes", {}) for i in payload.get("included", [])
    }
    props: list[Prop] = []
    for item in payload.get("data", []):
        if item.get("type") != "projection":
            continue
        a = item.get("attributes", {})
        rels = item.get("relationships", {})
        league_id = _rel_id(rels, "league")
        if league_id is None:
            continue
        league_key = config.league_for_pp_id(int(league_id))
        if league_key is None:
            continue
        league_attrs = included.get(("league", league_id), {})
        player = included.get(("new_player", _rel_id(rels, "new_player") or ""), {})
        game = included.get(("game", _rel_id(rels, "game") or ""), {})

        teams = ((game.get("metadata") or {}).get("game_info") or {}).get("teams") or {}
        home = (teams.get("home") or {}).get("abbreviation")
        away = (teams.get("away") or {}).get("abbreviation")
        team = player.get("team")
        opponent = None
        if team and home and away:
            opponent = away if team == home else home if team == away else None
        if opponent is None and a.get("event_type") == "matchup":
            opponent = a.get("description")  # boxing/MMA: description is the opponent

        start = _parse_dt(a.get("start_time"))
        if start is None or a.get("line_score") is None:
            continue

        try:
            props.append(
                Prop(
                    source=source,
                    projection_id=str(item["id"]),
                    league=league_key,
                    pp_league_id=int(league_id),
                    pp_league_name=league_attrs.get("name", league_key),
                    player_name=player.get("display_name") or player.get("name") or "?",
                    player_ppid=player.get("ppid"),
                    team=team,
                    opponent=opponent,
                    position=player.get("position"),
                    game_id=game.get("external_game_id") or a.get("game_id"),
                    home_team=home,
                    away_team=away,
                    stat_type=a.get("stat_type") or a.get("stat_display_name") or "?",
                    line_score=float(a["line_score"]),
                    odds_type=a.get("odds_type", "standard"),
                    event_type=a.get("event_type"),
                    is_combo=bool(player.get("combo")) or a.get("event_type") == "combo",
                    is_promo=bool(a.get("is_promo")),
                    flash_sale_line_score=a.get("flash_sale_line_score"),
                    allowed_wager_types=a.get("allowed_wager_types"),
                    start_time=start,
                    status=a.get("status"),
                    description=a.get("description"),
                    updated_at=_parse_dt(a.get("updated_at")),
                )
            )
        except Exception as e:  # one bad row shouldn't kill the board
            log.warning("Skipping projection %s: %s", item.get("id"), e)
    return props


def filter_props(props: list[Prop], config: AppConfig, now: datetime | None = None) -> list[Prop]:
    """Apply config filters: odds_type, combos, games already started or beyond the lookahead."""
    now = now or datetime.now(timezone.utc)
    out = []
    for p in props:
        if not config.lines.include_goblin_demon and p.odds_type != "standard":
            continue
        if not config.lines.include_combo and p.is_combo:
            continue
        if p.start_time <= now:
            continue
        if p.start_time > now + timedelta(hours=config.polling.lookahead_hours):
            continue
        if p.status and p.status != "pre_game":
            continue
        out.append(p)
    return out


class PrizePicksLinesProvider(LinesProvider):
    name = "prizepicks"

    def __init__(self, config: AppConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        pc = config.prizepicks
        self._client = client or httpx.AsyncClient(
            timeout=pc.request_timeout_seconds,
            headers={
                "User-Agent": pc.user_agent,
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "Referer": "https://app.prizepicks.com/",
                "Origin": "https://app.prizepicks.com",
            },
            follow_redirects=True,
        )
        # league_id -> (monotonic fetch time, payload)
        self._cache: dict[int, tuple[float, dict]] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get_json(self, base: str, league_id: int) -> dict:
        url = f"{base.rstrip('/')}/projections"
        params = {"league_id": league_id, "per_page": self.config.prizepicks.per_page, "single_stat": "true"}
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                r = await self._client.get(url, params=params)
            except httpx.HTTPError as e:
                last_exc = LinesFetchError(f"{base}: network error: {e!r}")
            else:
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError as e:
                        raise LinesFetchError(f"{base}: invalid JSON: {e}") from e
                body = r.text[:300]
                if r.status_code == 403 and "captcha" in body.lower():
                    raise LinesFetchError(f"{base}: blocked by captcha (HTTP 403)")
                last_exc = LinesFetchError(f"{base}: HTTP {r.status_code}: {body}")
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise last_exc
                retry_after = r.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    await asyncio.sleep(min(int(retry_after), 60))
                    continue
            await asyncio.sleep(10 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    async def _fetch_league_payload(self, league_id: int) -> tuple[dict, bool]:
        cached = self._cache.get(league_id)
        if cached and time.monotonic() - cached[0] < self.config.prizepicks.min_poll_seconds:
            return cached[1], True
        pc = self.config.prizepicks
        errors = []
        for base in [pc.base_url] + ([pc.fallback_base_url] if pc.fallback_base_url else []):
            try:
                payload = await self._get_json(base, league_id)
                self._cache[league_id] = (time.monotonic(), payload)
                return payload, False
            except LinesFetchError as e:
                log.warning("PrizePicks league %s via %s failed: %s", league_id, base, e)
                errors.append(str(e))
        if cached:  # serve stale data rather than nothing, but still report the error
            raise LinesFetchError("; ".join(errors) + " (serving stale cache)")
        raise LinesFetchError("; ".join(errors))

    async def fetch_board(self, leagues: list[str]) -> BoardResult:
        result = BoardResult(fetched_at=datetime.now(timezone.utc))
        hit_network = False
        for key in leagues:
            lc = self.config.leagues.get(key)
            if lc is None:
                result.errors[key] = "league not in config.yaml"
                continue
            for league_id in lc.prizepicks_league_ids:
                cached = self._cache.get(league_id)
                fresh = cached and time.monotonic() - cached[0] < self.config.prizepicks.min_poll_seconds
                if not fresh and hit_network:  # be polite between consecutive requests
                    await asyncio.sleep(self.config.prizepicks.delay_between_leagues_seconds)
                hit_network = hit_network or not fresh
                try:
                    payload, from_cache = await self._fetch_league_payload(league_id)
                except LinesFetchError as e:
                    result.errors[key] = str(e)
                    if not cached:
                        continue
                    payload, from_cache = cached[1], True  # stale, but better than nothing
                result.from_cache[key] = from_cache
                result.props.extend(parse_projections(payload, self.config, source=self.name))
        return result
