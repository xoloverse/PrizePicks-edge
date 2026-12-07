"""Discord bot: /picks, /player, /best, /track, /alerts, /results, /status (slash commands, one server only).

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
from ..alerts import claim_new_alerts, get_subscription, set_subscription
from ..entries import build_entries
from ..grading import run_grading
from ..results import summarize
from ..retention import prune
from ..scheduling import choose_cadence
from ..pricing.engine import PricingEngine
from ..storage import record_posted_entries, record_posted_picks, record_tracked_entry
from ..tracking import track_entry, tracked_ev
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
    cadence: str | None = None
    last_grading: datetime | None = None
    grading_counts: dict[str, int] = field(default_factory=dict)
    grading_error: str | None = None


class EdgeBot(commands.Bot):
    def __init__(self, settings: Settings, config: AppConfig, payouts: Payouts):
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
        self.settings, self.config, self.payouts = settings, config, payouts
        embeds.set_display_timezone(config.display_timezone)
        self.stat_map = StatMap.load(settings.stat_map_path)
        self.state = BotState()
        self.lines: LinesProvider = make_lines_provider(settings, config)
        key = settings.propline_api_key.get_secret_value() if settings.propline_api_key else ""
        self.odds = PropLineOddsProvider(config, key)
        self._refresh_lock = asyncio.Lock()
        self.scheduler = AsyncIOScheduler(timezone=timezone.utc,
                                          job_defaults={"coalesce": True, "max_instances": 1,
                                                        "misfire_grace_time": 300})
        self.guild_obj = discord.Object(id=settings.discord_guild_id) if settings.discord_guild_id else None

    # ---------- lifecycle ----------
    async def setup_hook(self) -> None:
        await asyncio.to_thread(init_db, self.settings.database_url)
        register_commands(self)
        if self.guild_obj is None:
            raise RuntimeError("DISCORD_GUILD_ID is not set; refusing to register global commands.")
        self.tree.copy_global_to(guild=self.guild_obj)
        synced = await self.tree.sync(guild=self.guild_obj)
        log.info("Synced %d slash commands to guild %s", len(synced), self.guild_obj.id)
        now = datetime.now(timezone.utc)
        self.scheduler.add_job(self.refresh_job, "date", run_date=now, id="refresh")
        if self.config.grading.enabled:
            self.scheduler.add_job(self.grade_job, "interval", minutes=self.config.polling.grade_minutes,
                                   next_run_time=now + timedelta(minutes=2), id="grade")
        self.scheduler.add_job(self.prune_job, "cron", hour=9, minute=17, id="prune")  # 4:17 AM ET
        self.scheduler.start()

    async def close(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        await self.lines.aclose()
        await self.odds.aclose()
        await super().close()

    def _pin_gateway(self) -> None:
        if self.settings.discord_pin_gateway and self.ws is not None:
            self.ws.gateway = self.ws.DEFAULT_GATEWAY

    async def on_ready(self) -> None:
        self._pin_gateway()
        log.info("Logged in as %s (guilds: %s)", self.user, [g.id for g in self.guilds])

    async def on_resumed(self) -> None:
        self._pin_gateway()

    # ---------- scheduled jobs (APScheduler on the bot's event loop) ----------
    async def refresh_job(self) -> None:
        """Refresh, post alerts, then schedule the next refresh at the active or idle cadence."""
        try:
            await self.do_refresh()
            await self.send_alerts()
        finally:
            now = datetime.now(timezone.utc)
            res = self.state.result
            starts = [p.start_time for p in filter_props(res.board.props, self.config)] if res else [now]
            minutes, self.state.cadence = choose_cadence(
                starts, self.odds.quota.info, self.config.polling, now, reserve=self.odds.quota.reserve,
                leagues_per_refresh=max(len(res.odds), 1) if res else 4)
            if res is None:  # first refresh failed: retry soon
                minutes = min(minutes, self.config.polling.active_minutes)
            self.state.next_refresh = now + timedelta(minutes=minutes)
            self.scheduler.add_job(self.refresh_job, "date", run_date=self.state.next_refresh, id="refresh",
                                   replace_existing=True)

    async def send_alerts(self) -> None:
        res = self.state.result
        if res is None or self.guild_obj is None or not self.is_ready():
            return
        sub = await asyncio.to_thread(get_subscription, self.guild_obj.id)
        if sub is None or not sub.enabled:
            return
        channel_id = self.settings.alerts_channel_id or sub.channel_id
        channel = self.get_channel(channel_id) if channel_id else None
        if channel is None:
            log.warning("Alerts are on but channel %s is not reachable", channel_id)
            return
        fresh = await asyncio.to_thread(claim_new_alerts, res.passing, sub.min_edge, channel_id,
                                        self.config.alerts.max_per_refresh)
        if not fresh:
            return
        try:
            await asyncio.to_thread(record_posted_picks, fresh)
        except Exception:
            log.exception("Could not record alerted picks")
        await channel.send(embed=embeds.alerts_embed(fresh, min_edge=sub.min_edge, refreshed_at=self.state.refreshed_at))
        log.info("Alerted %d new picks in channel %s", len(fresh), channel_id)

    async def grade_job(self) -> None:
        try:
            counts = await run_grading(self.odds)
            self.state.grading_counts, self.state.grading_error = counts, None
            if counts:
                log.info("Grading: %s", counts)
        except Exception as e:
            log.exception("Grading failed")
            self.state.grading_error = f"{type(e).__name__}: {e}"
        self.state.last_grading = datetime.now(timezone.utc)

    async def prune_job(self) -> None:
        try:
            deleted = await asyncio.to_thread(prune, self.config.retention)
            log.info("Pruned old rows: %s", deleted)
        except Exception:
            log.exception("Pruning failed")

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
                                    aliases=aliases)
            except Exception as e:  # never let a refresh crash the bot
                log.exception("Refresh failed")
                self.state.last_error = f"{type(e).__name__}: {e}"
                self.state.errors["PrizePicks"] = self.state.errors.get("PrizePicks") or self.state.last_error
                return
            finally:
                self.state.refreshing = False
            self.state.result = res
            self.state.refreshed_at = now
            self.state.last_error = None
            self.state.errors["PrizePicks"] = "; ".join(f"{k}: {v}" for k, v in res.board.errors.items()) or None
            if res.board.props:
                self.state.last_success["PrizePicks"] = now
            odds_errors = {k: v for o in res.odds.values() for k, v in o.errors.items()}
            self.state.errors["PropLine"] = "; ".join(f"{k}: {v}" for k, v in odds_errors.items()) or None
            if any(o.quotes for o in res.odds.values()):
                self.state.last_success["PropLine"] = now
            try:
                props = filter_props(res.board.props, self.config)
                await asyncio.to_thread(save_snapshot, res.board, props, self.lines.name)
                await asyncio.to_thread(save_results, res.matched, res.odds, self.odds,
                                        self.config.thresholds.max_line_diff)
            except Exception:
                log.exception("Saving refresh to DB failed")
            log.info("Refresh done: %d matched, %d priced, %d passing", len(res.matched), len(res.picks),
                     len(res.passing))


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


def _grading_line(bot: EdgeBot) -> str:
    if not bot.config.grading.enabled:
        return "off (grading.enabled in config.yaml)"
    st = bot.state
    if st.last_grading is None:
        return "not run yet (every %d min)" % bot.config.polling.grade_minutes
    now = datetime.now(timezone.utc)
    mins = int((now - st.last_grading).total_seconds() // 60)
    if st.grading_error:
        return f"⚠️ last run {mins} min ago failed: {st.grading_error[:200]}"
    done = ", ".join(f"{n} {k}" for k, n in sorted(st.grading_counts.items())) or "nothing due"
    return f"last run {mins} min ago: {done}"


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

    sizes = sorted(set(bot.payouts.power) | set(bot.payouts.flex))

    @tree.command(name="best", description="Highest-EV PrizePicks entry built from the current passing picks")
    @app_commands.describe(size="Number of legs", entry_type="Power (all must hit) or Flex",
                           league="Only use picks from one league")
    @app_commands.choices(
        size=[app_commands.Choice(name=str(n), value=n) for n in sizes],
        entry_type=[app_commands.Choice(name="Power", value="power"), app_commands.Choice(name="Flex", value="flex")],
    )
    @app_commands.autocomplete(league=league_autocomplete)
    async def best_cmd(interaction: discord.Interaction, size: app_commands.Choice[int] | None = None,
                       entry_type: app_commands.Choice[str] | None = None, league: str | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if await _not_ready(interaction, bot):
            return
        league = league.upper() if league else None
        if league and league not in leagues:
            await interaction.followup.send(f"Unknown league `{league}`. Options: {', '.join(leagues)}", ephemeral=True)
            return
        n = size.value if size else None
        t = entry_type.value if entry_type else None
        if n is not None and t is not None and n not in (bot.payouts.power if t == "power" else bot.payouts.flex):
            await interaction.followup.send(f"There is no {n}-pick {t.capitalize()} entry in payouts.yaml.",
                                            ephemeral=True)
            return
        pool = [p for p in bot.state.result.passing if league is None or p.prop.league == league]
        max_pg = bot.config.thresholds.max_legs_per_game
        entries = await asyncio.to_thread(
            build_entries, pool, bot.payouts, max_legs_per_game=max_pg,
            sizes=[n] if n else None, entry_types=[t] if t else None)
        if entries:
            try:
                await asyncio.to_thread(record_posted_entries, entries[:1])
            except Exception:
                log.exception("Could not record posted entry")
        await interaction.followup.send(embed=embeds.best_embed(
            entries, refreshed_at=bot.state.refreshed_at, pool=len(pool), size=n, entry_type=t, league=league,
            max_per_game=max_pg))

    @tree.command(name="track", description="Track an entry you placed so it gets graded in /results")
    @app_commands.describe(
        legs="e.g. Schaefer U0.5 Ast, Giannis U0.5 3PTM, Siakam U23.5 Pts (comma-separated)",
        entry_type="Power or Flex", stake="Dollars staked", to_win="Payout if every leg hits (from your slip)")
    @app_commands.choices(entry_type=[app_commands.Choice(name="Power", value="power"),
                                      app_commands.Choice(name="Flex", value="flex")])
    async def track_cmd(interaction: discord.Interaction, legs: str, entry_type: app_commands.Choice[str],
                        stake: app_commands.Range[float, 0.01, 100000.0],
                        to_win: app_commands.Range[float, 0.01, 10000000.0]) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if await _not_ready(interaction, bot):
            return
        res, t = bot.state.result, entry_type.value
        aliases = await asyncio.to_thread(load_aliases, True)
        engine = PricingEngine(bot.config, bot.payouts, res.calibration)
        tr = track_entry(legs, res.board.props, res.odds, bot.config, bot.stat_map, engine, aliases)
        errors = list(tr.errors)
        sizes = bot.payouts.power if t == "power" else bot.payouts.flex
        if tr.legs and not errors and len(tr.legs) not in sizes:
            errors.append(f"PrizePicks has no {len(tr.legs)}-pick {t.capitalize()} (sizes: {', '.join(map(str, sizes))})")
        if to_win <= stake:
            errors.append("`to_win` is the total payout if every leg hits; it should be more than the stake")
        if not tr.legs and not errors:
            errors.append("No legs found. Example: `Schaefer U0.5 Ast, Siakam U23.5 Pts`")
        if errors:
            await interaction.followup.send(embed=embeds.track_embed(
                None, tr.legs, entry_type=t, stake=stake, to_win=to_win, ev=None, errors=errors), ephemeral=True)
            return
        probs = [tl.fair_prob for tl in tr.legs]
        ev = tracked_ev(probs, t, to_win / stake, bot.payouts) if all(p is not None for p in probs) else None
        entry_id = await asyncio.to_thread(record_tracked_entry, tr.legs, t, stake, to_win, ev)
        notes = [f"`{tl.parsed.text}`: not priced ({tl.no_price_reason}); it will still be graded"
                 for tl in tr.legs if tl.fair_prob is None]
        await interaction.followup.send(embed=embeds.track_embed(
            entry_id, tr.legs, entry_type=t, stake=stake, to_win=to_win, ev=ev, errors=notes or None))

    @tree.command(name="alerts", description="Post new picks automatically after each refresh")
    @app_commands.describe(enabled="Turn alerts on or off",
                           min_edge="Only alert picks with at least this edge, in percentage points (default 3)")
    async def alerts_cmd(interaction: discord.Interaction, enabled: bool,
                         min_edge: app_commands.Range[float, 0.0, 50.0] | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        edge = min_edge / 100 if min_edge is not None else None
        sub = await asyncio.to_thread(set_subscription, interaction.guild_id, enabled, edge, interaction.channel_id)
        if not sub.enabled:
            await interaction.response.send_message("Alerts are **off**.")
            return
        channel_id = bot.settings.alerts_channel_id or sub.channel_id
        await interaction.response.send_message(
            f"Alerts are **on**: new picks with edge ≥ {sub.min_edge:+.1%} will be posted in <#{channel_id}> "
            f"after each refresh (max {bot.config.alerts.max_per_refresh} at a time, each pick once).")

    @tree.command(name="results", description="Track record of the picks and entries the bot posted")
    @app_commands.describe(days="How many days back (default 7)", league="Only one league")
    @app_commands.autocomplete(league=league_autocomplete)
    async def results_cmd(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 7,
                          league: str | None = None) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        league = league.upper() if league else None
        summary = await asyncio.to_thread(summarize, bot.payouts, days, league)
        await interaction.followup.send(embed=embeds.results_embed(summary))

    @tree.command(name="status", description="Data freshness, API usage and match stats")
    async def status_cmd(interaction: discord.Interaction) -> None:
        if not _guard(bot, interaction):
            await interaction.response.send_message("This is a private bot.", ephemeral=True)
            return
        st, res, q = bot.state, bot.state.result, bot.odds.quota.info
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
            next_refresh=st.next_refresh, refreshing=st.refreshing, cadence=st.cadence,
            grading=_grading_line(bot),
        )
        await interaction.response.send_message(embed=embeds.status_embed(info))


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    missing = [n for n, v in (("DISCORD_TOKEN", settings.discord_token), ("DISCORD_GUILD_ID", settings.discord_guild_id),
                               ("PROPLINE_API_KEY", settings.propline_api_key)) if not v]
    if missing:
        raise SystemExit(f"Missing required environment variables: {', '.join(missing)} (see .env.example)")
    bot = EdgeBot(settings, get_config(), get_payouts())
    bot.run(settings.discord_token.get_secret_value(), log_handler=None)
