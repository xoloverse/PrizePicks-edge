"""Discord bot: /picks /player /best /results /alerts /status (slash commands, one server only).

Background jobs (APScheduler): refresh (active/idle cadence), alerts after each refresh,
grading every `polling.grade_minutes`, daily snapshot pruning.

    python -m edgebot.bot
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from discord.ext import commands

from ..cli import save_snapshot
from ..db import init_db
from ..match_report import load_aliases, save_results
from ..matching.stats import StatMap
from ..pipeline import RefreshResult, refresh
from ..providers.lines import LinesProvider, filter_props, make_lines_provider
from ..providers.odds.propline import PropLineOddsProvider
from ..settings import AppConfig, Payouts, Settings, get_config, get_payouts, get_settings
from ..pricing.entries import build_best_entry
from ..pricing.payouts import boosted, entry_ev
from .. import gamelines as gl
from ..movement import MovementTracker
from ..news import NewsBoard, parse_injuries, parse_lineups
from ..grading.grader import grade_pending
from ..grading.results import summarize
from ..storage import (get_alert_setting, new_alerts, prune_snapshots, record_alerts, record_entry,
                       record_posted_picks, set_alert_setting)
from . import embeds

log = logging.getLogger("edgebot.bot")


@dataclass
class BotState:
    result: RefreshResult | None = None
    refreshed_at: datetime | None = None
    refreshing: bool = False
    next_refresh: datetime | None = None
    last_error: str | None = None
    last_success: dict[str, datetime] = field(default_factory=dict)
    last_attempt: dict[str, datetime] = field(default_factory=dict)
    errors: dict[str, str | None] = field(default_factory=dict)
    mode: str = "active"
    grading: str | None = None
    news: dict = field(default_factory=dict)          # league -> NewsBoard
    news_errors: dict = field(default_factory=dict)   # league -> error text
    odds_cache: dict = field(default_factory=dict)    # league -> OddsResult (per-league cadence)
    news_checked: datetime | None = None


class EdgeBot(commands.Bot):
    def __init__(self, settings: Settings, config: AppConfig, payouts: Payouts):
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
        self.settings, self.config, self.payouts = settings, config, payouts
        self.stat_map = StatMap.load(settings.stat_map_path)
        self.state = BotState()
        self.lines: LinesProvider = make_lines_provider(settings, config)
        key = settings.propline_api_key.get_secret_value() if settings.propline_api_key else ""
        self.odds = PropLineOddsProvider(config, key)
        self._refresh_lock = asyncio.Lock()
        self.guild_obj = discord.Object(id=settings.discord_guild_id) if settings.discord_guild_id else None
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self._gl_cache: dict[str, tuple[datetime, list]] = {}
        self.movement = MovementTracker()
        self._gl_lock = asyncio.Lock()

    # ---------- lifecycle ----------
    async def setup_hook(self) -> None:
        await asyncio.to_thread(init_db, self.settings.database_url)
        register_commands(self)
        if self.guild_obj is None:
            raise RuntimeError("DISCORD_GUILD_ID is not set; refusing to register global commands.")
        self.tree.copy_global_to(guild=self.guild_obj)
        synced = await self.tree.sync(guild=self.guild_obj)
        log.info("Synced %d slash commands to guild %s", len(synced), self.guild_obj.id)
        self._start_scheduler()

    def _start_scheduler(self) -> None:
        now = datetime.now(timezone.utc)
        self.state.next_refresh = now
        common = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 300}
        self.scheduler.add_job(self.refresh_tick, "interval", minutes=1, id="refresh",
                               next_run_time=now + timedelta(seconds=5), **common)
        self.scheduler.add_job(self.grade_job, "interval", minutes=self.config.polling.grade_minutes, id="grade",
                               next_run_time=now + timedelta(minutes=3), **common)
        self.scheduler.add_job(self.prune_job, "interval", hours=24, id="prune",
                               next_run_time=now + timedelta(minutes=5), **common)
        self.scheduler.start()
        log.info("Scheduler started: refresh %d/%d min (active/idle), grading every %d min",
                 self.config.polling.active_minutes, self.config.polling.idle_minutes,
                 self.config.polling.grade_minutes)

    async def close(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        await self.lines.aclose()
        await self.odds.aclose()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (guilds: %s)", self.user, [g.id for g in self.guilds])

    # ---------- scheduled jobs ----------
    async def refresh_tick(self) -> None:
        """Runs every minute; refreshes when due. Cadence: active when a game on the board starts
        within polling.active_window_hours, idle otherwise."""
        await self.wait_until_ready()
        now = datetime.now(timezone.utc)
        if self.state.next_refresh and now < self.state.next_refresh:
            return
        try:
            await self.do_refresh()
        finally:
            self.state.mode = self._cadence_mode(now)
            minutes = (self.config.polling.active_minutes if self.state.mode == "active"
                       else self.config.polling.idle_minutes)
            self.state.next_refresh = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        if self.state.result is not None:
            await self.send_alerts()

    def _cadence_mode(self, now: datetime) -> str:
        res = self.state.result
        if res is None:
            return "active"  # keep trying at the faster pace until we have data
        window = now + timedelta(hours=self.config.polling.active_window_hours)
        soon = any(now < p.start_time <= window for p in filter_props(res.board.props, self.config, now))
        return "active" if soon else "idle"

    async def grade_job(self) -> None:
        try:
            run = await grade_pending(self.odds, self.config)
        except Exception as e:
            log.exception("Grading failed")
            self.state.grading = f"⚠️ last run failed: {type(e).__name__}: {e}"
            return
        counts = ", ".join(f"{n} {k}" for k, n in sorted(run.counts().items())) or "nothing new"
        msg = f"Last run {datetime.now(timezone.utc).astimezone(embeds.ET).strftime('%-I:%M %p ET')}: {counts}"
        if run.waiting:
            msg += f", {run.waiting} waiting on box scores"
        if run.skipped_players:
            msg += f", {run.skipped_players} players deferred"
        if run.errors:
            msg += f"\n⚠️ {len(run.errors)} errors, e.g. {run.errors[0][:200]}"
        self.state.grading = msg

    async def prune_job(self) -> None:
        r = self.config.retention
        try:
            n = await asyncio.to_thread(prune_snapshots, r.odds_snapshots_days, r.prop_snapshots_days)
            log.info("Pruned old snapshots: %s", n)
        except Exception:
            log.exception("Pruning failed")

    # ---------- news + movement context ----------
    async def refresh_news(self, now: datetime) -> None:
        nc = self.config.news
        if self.state.news_checked and now - self.state.news_checked < timedelta(minutes=nc.refresh_minutes):
            return
        self.state.news_checked = now
        for lg in nc.leagues:
            if lg not in self.config.leagues or not self.config.leagues[lg].enabled:
                continue
            try:
                inj = parse_injuries(await self.odds.fetch_injuries(lg))
                lu = parse_lineups(await self.odds.fetch_lineups(lg))
                self.state.news[lg] = NewsBoard.build(lg, inj, lu, now)
                self.state.news_errors.pop(lg, None)
            except Exception as e:  # keep the previous board; say so in /status
                log.warning("Injuries/lineups for %s failed: %s", lg, e)
                self.state.news_errors[lg] = f"{type(e).__name__}: {e}"[:200]

    def annotate(self, res: RefreshResult, now: datetime) -> None:
        """Attach injury/lineup news and price movement to each pick; drop ruled-out players."""
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        self.movement.update(res.picks, now)
        blocked = 0
        for p in res.picks:
            board = self.state.news.get(p.prop.league)
            if board is not None:
                p.news = board.for_player(p.prop.player_name, p.prop.team,
                                          p.prop.start_time.astimezone(et).date().isoformat(), now,
                                          self.config.news.teammate_window_hours)
                if p.news.blocked and p.passes:
                    p.passes, p.reject_reason = False, "ruled_out"
                    blocked += 1
            p.move = self.movement.change(p.prop.projection_id, p.side, self.config.movement.minutes, now)
        if blocked:
            log.info("Removed %d passing picks on players ruled out or inactive", blocked)

    def entry_pool(self, picks: list) -> list:
        """Picks /best may use: no ruled-out players, and (by default) no questionable ones."""
        risky_ok = not self.config.news.exclude_risky_from_best
        return [p for p in picks if not (p.news and (p.news.blocked or (p.news.risky and not risky_ok)))]

    async def game_lines(self, leagues: list[str]) -> tuple[list, dict[str, str], datetime | None]:
        """Games for these leagues, cached `gamelines.cache_minutes` (1 PropLine request per league)."""
        gc = self.config.gamelines
        games, errors, oldest = [], {}, None
        async with self._gl_lock:
            for lg in leagues:
                now = datetime.now(timezone.utc)
                hit = self._gl_cache.get(lg)
                if hit is None or now - hit[0] > timedelta(minutes=gc.cache_minutes):
                    try:
                        payload = await self.odds.fetch_game_lines(lg)
                        hit = (now, gl.parse_games(payload, lg, now, gc.lookahead_hours, gc.odds_max_age_minutes,
                                                   self.config.quote_sanity.max_abs_american))
                        self._gl_cache[lg] = hit
                    except Exception as e:
                        log.warning("Game lines for %s failed: %s", lg, e)
                        errors[lg] = str(e)[:200]
                        if hit is None:
                            continue
                games.extend(hit[1])
                oldest = hit[0] if oldest is None or hit[0] < oldest else oldest
        return games, errors, oldest

    async def send_alerts(self) -> None:
        if self.guild_obj is None:
            return
        try:
            setting = await asyncio.to_thread(get_alert_setting, self.guild_obj.id,
                                              self.config.alerts.default_min_edge, self.settings.alerts_channel_id)
            if not setting.enabled or not setting.channel_id:
                return
            channel = self.get_channel(setting.channel_id) or await self.fetch_channel(setting.channel_id)
            pool = self.state.result.picks
            if self.config.news.exclude_risky_from_alerts:
                pool = [p for p in pool if not (p.news and p.news.risky)]
            picks = await asyncio.to_thread(new_alerts, pool, setting.min_edge,
                                            self.config.alerts.max_per_refresh, self.config.movement.alert_min_move)
            for p in picks:
                await channel.send(embed=embeds.alert_embed(p))
            if picks:
                await asyncio.to_thread(record_alerts, picks, setting.channel_id)
                log.info("Sent %d alerts to channel %s", len(picks), setting.channel_id)
        except discord.HTTPException as e:
            log.error("Could not post alerts (check the bot can send messages in that channel): %s", e)
        except Exception:
            log.exception("Alerts failed")

    async def do_refresh(self) -> None:
        if self._refresh_lock.locked():
            return
        async with self._refresh_lock:
            self.state.refreshing = True
            now = datetime.now(timezone.utc)
            for src in ("PrizePicks", "PropLine"):
                self.state.last_attempt[src] = now
            try:
                aliases = await asyncio.to_thread(load_aliases, True)
                res = await refresh(self.config, self.payouts, self.stat_map, self.lines, self.odds,
                                    aliases=aliases, odds_cache=self.state.odds_cache)
            except Exception as e:  # never let a refresh crash the bot
                log.exception("Refresh failed")
                self.state.last_error = f"{type(e).__name__}: {e}"
                self.state.errors["PrizePicks"] = self.state.errors.get("PrizePicks") or self.state.last_error
                return
            finally:
                self.state.refreshing = False
            try:
                await self.refresh_news(now)
                self.annotate(res, now)
            except Exception:
                log.exception("Adding injury/lineup/movement context failed")
            self.state.result = res
            self.state.refreshed_at = now
            self.state.last_error = None
            self.state.errors["PrizePicks"] = "; ".join(f"{k}: {v}" for k, v in res.board.errors.items()) or None
            if res.board.props:
                self.state.last_success["PrizePicks"] = now
            odds_errors = {k: v for o in res.odds.values() for k, v in o.errors.items()}
            self.state.errors["PropLine"] = "; ".join(f"{k}: {v}" for k, v in odds_errors.items()) or None
            if any(res.odds[lg].quotes for lg in res.fresh_leagues):
                self.state.last_success["PropLine"] = now
            try:
                props = filter_props(res.board.props, self.config)
                await asyncio.to_thread(save_snapshot, res.board, props, self.lines.name)
                fresh = [m for m in res.matched if m.prop.league in res.fresh_leagues]
                await asyncio.to_thread(save_results, fresh, res.odds, self.odds,
                                        self.config.thresholds.max_line_diff)
            except Exception:
                log.exception("Saving refresh to DB failed")
            log.info("Refresh done: %d matched, %d priced, %d passing", len(res.matched), len(res.picks),
                     len(res.passing))
            try:
                plan = build_best_entry(self.entry_pool(res.picks), 6, "auto", self.payouts,
                                        max_per_game=self.config.thresholds.max_legs_per_game)
                if plan:
                    log.info("Best 6-pick: %s EV %.3f (power %.3f, flex %s) | %s", plan.entry_type, plan.ev,
                             plan.power_ev, f"{plan.flex_ev:.3f}" if plan.flex_ev else "-",
                             " | ".join(f"{l.prop.league} {l.prop.player_name} {l.prop.stat_type} "
                                        f"{l.side[0].upper()}{l.prop.effective_line:g} {l.fair_prob:.1%}"
                                        f"{'' if l.passes else ' (below threshold)'}" for l in plan.legs))
            except Exception:
                log.exception("Best-entry preview failed")


def _guard(bot: EdgeBot, interaction: discord.Interaction) -> bool:
    return bot.guild_obj is not None and interaction.guild_id == bot.guild_obj.id


async def _not_ready(interaction: discord.Interaction, bot: EdgeBot) -> bool:
    if bot.state.result is None:
        msg = ("Still loading the first data refresh, try again in a minute."
               if bot.state.refreshing or bot.state.last_error is None
               else f"No data yet: the last refresh failed ({bot.state.last_error}). See /status.")
        await interaction.followup.send(msg, ephemeral=True)
        return True
    return False


def _news_status(st: BotState) -> str:
    parts = []
    for lg, b in sorted(st.news.items()):
        n_out = sum(1 for i in b.injuries.values() if i.severity == "out")
        parts.append(f"{lg}: {len(b.injuries)} on report ({n_out} out), {len(b.lineups)} in lineups")
    for lg, err in sorted(st.news_errors.items()):
        parts.append(f"⚠️ {lg}: {err}")
    if not parts:
        return "not loaded yet"
    when = st.news_checked.astimezone(embeds.ET).strftime("%-I:%M %p ET") if st.news_checked else "?"
    return f"Checked {when}\n" + "\n".join(parts)


def register_commands(bot: EdgeBot) -> None:
    tree = bot.tree
    leagues = bot.config.enabled_leagues

    async def league_autocomplete(_: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=lg, value=lg) for lg in leagues if current.upper() in lg][:25]

    @tree.command(name="picks", description="Top PrizePicks picks by edge vs de-vigged sportsbook odds")
    @app_commands.describe(league="Filter to one league", min_edge="Minimum edge in percentage points, e.g. 2 = +2%")
    @app_commands.autocomplete(league=league_autocomplete)
    async def picks_cmd(interaction: discord.Interaction, league: str | None = None,
                        min_edge: app_commands.Range[float, -20.0, 50.0] | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if await _not_ready(interaction, bot):
            return
        res = bot.state.result
        league = league.upper() if league else None
        if league and league not in leagues:
            await interaction.followup.send(f"Unknown league `{league}`. Options: {', '.join(leagues)}", ephemeral=True)
            return
        threshold = min_edge / 100 if min_edge is not None else None
        rows = [p for p in res.passing
                if (league is None or p.prop.league == league) and (threshold is None or p.edge >= threshold)]
        near = sum(1 for p in res.picks if not p.passes and (league is None or p.prop.league == league))
        shown = rows[:embeds.MAX_FIELDS]
        try:
            await asyncio.to_thread(record_posted_picks, shown)
        except Exception:
            log.exception("Could not record posted picks")
        await interaction.followup.send(embed=embeds.picks_embed(
            rows, league=league, min_edge=threshold, refreshed_at=bot.state.refreshed_at, near_misses=near))

    @tree.command(name="player", description="All current props and fair % for one player")
    @app_commands.describe(name="Player name (partial is fine)")
    async def player_cmd(interaction: discord.Interaction, name: app_commands.Range[str, 2, 64]) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if await _not_ready(interaction, bot):
            return
        res = bot.state.result
        fails = {f.matched.prop.projection_id: f.reason.replace("_", " ") for f in res.failures}
        display, rows = embeds.find_player_rows(name, res.matched, res.picks, fails)
        if not rows:
            await interaction.followup.send(f"No current standard props found for **{name}**.", ephemeral=True)
            return
        await interaction.followup.send(embed=embeds.player_embed(display, rows, bot.state.refreshed_at))

    @tree.command(name="best", description="Best PrizePicks entry of a given size, any sport, with its EV")
    @app_commands.describe(size="Number of picks (2-6)", type="power, flex, or auto (higher EV)",
                           boost="PrizePicks promo boost in %, e.g. 25 for +25%",
                           boost_on="payout = whole payout boosted (default) · profit = only the winnings")
    @app_commands.choices(type=[app_commands.Choice(name=t, value=t) for t in ("auto", "power", "flex")],
                          boost_on=[app_commands.Choice(name=t, value=t) for t in ("payout", "profit")])
    async def best_cmd(interaction: discord.Interaction, size: app_commands.Range[int, 2, 6] = 6,
                       type: str = "auto", boost: app_commands.Range[float, 0.0, 300.0] = 0.0,
                       boost_on: str = "payout") -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if await _not_ready(interaction, bot):
            return
        if type == "flex" and size not in bot.payouts.flex:
            await interaction.followup.send(f"No Flex payout for {size} picks; Flex is {sorted(bot.payouts.flex)}.",
                                            ephemeral=True)
            return
        b = boost / 100
        payouts = boosted(bot.payouts, b, boost_on)
        plan = build_best_entry(bot.entry_pool(bot.state.result.picks), size, type, payouts,
                                max_per_game=bot.config.thresholds.max_legs_per_game)
        plain_ev = None
        if plan is not None:
            if b:
                probs = [l.fair_prob for l in plan.legs]
                plain_ev = entry_ev(probs, plan.entry_type, bot.payouts)
            try:
                await asyncio.to_thread(record_entry, plan, b or None, boost_on)
            except Exception:
                log.exception("Could not record entry")
        await interaction.followup.send(embed=embeds.best_embed(
            plan, size=size, requested_type=type, refreshed_at=bot.state.refreshed_at,
            boost=b, boost_mode=boost_on, unboosted_ev=plain_ev))

    gl_leagues = [lg for lg in leagues if bot.config.leagues[lg].odds_sport_key]

    async def gl_league_autocomplete(_: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=lg, value=lg) for lg in gl_leagues if current.upper() in lg][:25]

    async def book_autocomplete(_: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=b, value=b) for b in bot.config.gamelines.books
                if current.lower() in b][:25]

    @tree.command(name="gamelines", description="Sportsbook game lines: who's expected to win, value prices, parlays")
    @app_commands.describe(view="winners = win % per game · value = prices beating fair · parlay = most likely winners",
                           league="One league (default: all but CBB/tennis)", legs="Parlay legs (2-12, default 4)",
                           book="Only prices at this sportsbook")
    @app_commands.choices(view=[app_commands.Choice(name=v, value=v) for v in ("winners", "value", "parlay")])
    @app_commands.autocomplete(league=gl_league_autocomplete, book=book_autocomplete)
    async def gamelines_cmd(interaction: discord.Interaction, view: str = "winners", league: str | None = None,
                            legs: app_commands.Range[int, 2, 12] = 4, book: str | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        league = league.upper() if league else None
        if league and league not in gl_leagues:
            await interaction.followup.send(f"Unknown league `{league}`. Options: {', '.join(gl_leagues)}",
                                            ephemeral=True)
            return
        books = set(bot.config.gamelines.books)
        if book:
            if book.lower() not in books:
                await interaction.followup.send(f"Unknown book `{book}`. Options: {', '.join(sorted(books))}",
                                                ephemeral=True)
                return
            books = {book.lower()}
        default = [lg for lg in gl_leagues if lg not in bot.config.gamelines.not_in_default]
        games, errors, fetched = await bot.game_lines([league] if league else default)
        if view == "value":
            bets = [b for g in games for b in gl.value_bets(g, books, bot.config.gamelines.min_ev)]
            emb = embeds.gamelines_value_embed(bets, league=league, book=book, errors=errors, fetched_at=fetched)
        else:
            views = [v for v in (gl.winners(g, books) for g in games) if v]
            if view == "parlay":
                emb = embeds.gamelines_parlay_embed(gl.favorites_parlay(views, legs), legs=legs, book=book,
                                                    errors=errors, fetched_at=fetched)
            else:
                emb = embeds.gamelines_winners_embed(views, league=league, book=book, errors=errors,
                                                     fetched_at=fetched)
        await interaction.followup.send(embed=emb)

    @tree.command(name="results", description="Track record of the bot's posted picks and /best entries")
    @app_commands.describe(days="Look back this many days (default 7)")
    async def results_cmd(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 7) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            summary = await asyncio.to_thread(summarize, days, bot.payouts)
        except Exception as e:
            log.exception("/results failed")
            await interaction.followup.send(f"Couldn't load results: {type(e).__name__}: {e}", ephemeral=True)
            return
        await interaction.followup.send(embed=embeds.results_embed(summary))

    @tree.command(name="alerts", description="Turn automatic edge alerts on/off for this server")
    @app_commands.describe(enabled="on or off", min_edge="Minimum edge in points, e.g. 3 = +3% (default 3)",
                           channel="Where to post (default: this channel)")
    @app_commands.choices(enabled=[app_commands.Choice(name="on", value="on"),
                                   app_commands.Choice(name="off", value="off")])
    async def alerts_cmd(interaction: discord.Interaction, enabled: str,
                         min_edge: app_commands.Range[float, 0.0, 50.0] | None = None,
                         channel: discord.TextChannel | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        target = channel.id if channel else (interaction.channel_id if enabled == "on" else None)
        row = await asyncio.to_thread(set_alert_setting, interaction.guild_id, enabled == "on",
                                      min_edge / 100 if min_edge is not None else None, target)
        if row.enabled:
            msg = (f"Alerts **on** in <#{row.channel_id}> for picks with edge ≥ {row.min_edge:+.1%}. "
                   f"Each pick is alerted once, at most {bot.config.alerts.max_per_refresh} per refresh.")
        else:
            msg = "Alerts **off**."
        await interaction.response.send_message(msg)

    @tree.command(name="status", description="Data freshness, API usage and match stats")
    async def status_cmd(interaction: discord.Interaction) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        st, res, q = bot.state, bot.state.result, bot.odds.quota.info
        try:
            a = await asyncio.to_thread(get_alert_setting, interaction.guild_id, bot.config.alerts.default_min_edge,
                                        bot.settings.alerts_channel_id)
            alerts_line = (f"on in <#{a.channel_id}> at ≥ {a.min_edge:+.1%}" if a.enabled and a.channel_id
                           else "off (turn on with /alerts)")
        except Exception as e:
            alerts_line = f"⚠️ couldn't read setting: {e}"
        unmatched = Counter(m.status.value for m in res.matched if not m.status.is_match) if res else Counter()
        pp_detail = pl_detail = None
        if res:
            pp_detail = f"{len(filter_props(res.board.props, bot.config))} standard props on the board"
            n_q = sum(len(o.quotes) for o in res.odds.values())
            pl_detail = f"{n_q} quotes across {len(res.odds)} leagues"
        info = embeds.StatusInfo(
            sources=[
                embeds.SourceHealth("PrizePicks", st.last_success.get("PrizePicks"), st.last_attempt.get("PrizePicks"),
                                    st.errors.get("PrizePicks") or st.last_error, pp_detail),
                embeds.SourceHealth("PropLine", st.last_success.get("PropLine"), st.last_attempt.get("PropLine"),
                                    st.errors.get("PropLine"), pl_detail),
            ],
            quota_used=q.used, quota_limit=q.limit, quota_remaining=q.remaining, plan=bot.config.propline.plan,
            unmatched=sum(unmatched.values()), unmatched_by_reason=unmatched,
            priced=len(res.picks) if res else 0, passing=len(res.passing) if res else 0,
            next_refresh=st.next_refresh, refreshing=st.refreshing, mode=st.mode,
            news=_news_status(st),
            grading=st.grading or ("no run yet (first run ~3 min after start, then every "
                                   f"{bot.config.polling.grade_minutes} min)"),
            alerts=alerts_line,
        )
        await interaction.response.send_message(embed=embeds.status_embed(info))


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    missing = [n for n, v in (("DISCORD_TOKEN", settings.discord_token), ("DISCORD_GUILD_ID", settings.discord_guild_id),
                               ("PROPLINE_API_KEY", settings.propline_api_key)) if not v]
    if missing:
        raise SystemExit(f"Missing required environment variables: {', '.join(missing)} (see .env.example)")
    bot = EdgeBot(settings, get_config(), get_payouts())
    bot.run(settings.discord_token.get_secret_value(), log_handler=None)
