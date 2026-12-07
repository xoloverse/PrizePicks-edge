"""Discord embed builders (pure functions, no network)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord

from ..matching.matcher import MatchedProp
from ..entries import EntryCandidate
from ..pricing.engine import PricedPick
from ..results import Record, ResultsSummary
from ..tracking import TrackedLeg

DISPLAY_TZ = ZoneInfo("America/Los_Angeles")


def set_display_timezone(name: str) -> None:
    global DISPLAY_TZ
    DISPLAY_TZ = ZoneInfo(name)


def _clock(dt: datetime, fmt: str) -> str:
    local = dt.astimezone(DISPLAY_TZ)
    zone = local.strftime("%Z")
    # "PST"/"PDT" -> "PT", "EST"/"EDT" -> "ET"; keep other zone names as they are.
    if len(zone) == 3 and zone[1] in "SD" and zone.endswith("T"):
        zone = zone[0] + "T"
    return f"{local.strftime(fmt)} {zone}"
DISCLAIMER = "Odds-based estimates, not guarantees. For entertainment. Play responsibly."
COLOR_OK = 0x2ECC71
COLOR_INFO = 0x3498DB
COLOR_WARN = 0xE67E22
MAX_FIELDS = 10


def _footer(e: discord.Embed, extra: str | None = None) -> discord.Embed:
    e.set_footer(text=(extra + " • " if extra else "") + DISCLAIMER)
    return e


def _ago(ts: datetime | None, now: datetime) -> str:
    if ts is None:
        return "never"
    s = int((now - ts).total_seconds())
    if s < 90:
        return f"{s}s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    return f"{s // 3600}h {s % 3600 // 60}m ago"


def _game_time(dt: datetime) -> str:
    return _clock(dt, "%a %-I:%M %p")


def _books(p: PricedPick, limit: int = 5) -> str:
    names = [b.book + ("*" if b.estimated else "") for b in p.books]
    s = ", ".join(names[:limit])
    return s + (f" +{len(names) - limit}" if len(names) > limit else "")


def pick_field(p: PricedPick) -> tuple[str, str]:
    pr = p.prop
    side = "Over" if p.side == "over" else "Under"
    name = f"{pr.player_name} — {pr.stat_type} {side} {pr.effective_line:g}"
    tags = []
    if p.estimated:
        tags.append("estimated")
    if p.one_sided:
        tags.append("one-sided")
    value = (f"Fair **{p.fair_prob:.1%}** · Edge **{p.edge:+.1%}** · {pr.league} · {_game_time(pr.start_time)}\n"
             f"{len(p.books)} book{'s' if len(p.books) != 1 else ''}: {_books(p)}"
             + (f"\n_{', '.join(tags)}_" if tags else ""))
    return name[:256], value[:1024]


def picks_embed(picks: list[PricedPick], *, league: str | None, min_edge: float | None,
                refreshed_at: datetime | None, near_misses: int = 0,
                now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    title = "Top picks" + (f" — {league}" if league else "")
    e = discord.Embed(title=title, color=COLOR_OK if picks else COLOR_WARN)
    if picks:
        ref = picks[0].breakeven
        e.description = (f"Edge = fair win % minus the {ref.key.replace('_', '-')} break-even ({ref.prob:.2%}). "
                         f"`*` = book line differs from PrizePicks (estimated).")
        for p in picks[:MAX_FIELDS]:
            n, v = pick_field(p)
            e.add_field(name=n, value=v, inline=False)
        if len(picks) > MAX_FIELDS:
            e.add_field(name="…", value=f"{len(picks) - MAX_FIELDS} more picks above the threshold", inline=False)
    else:
        e.description = ("No picks clear the thresholds right now"
                         + (f" (min edge {min_edge:+.1%})" if min_edge is not None else "")
                         + (f". {near_misses} props were priced but fell short." if near_misses else "."))
    return _footer(e, f"Data {_ago(refreshed_at, now)}")


def _leg_line(p: PricedPick) -> str:
    pr = p.prop
    side = "Over" if p.side == "over" else "Under"
    est = " *est*" if p.estimated else ""
    return (f"**{pr.player_name}** — {pr.stat_type} {side} {pr.effective_line:g} · "
            f"fair {p.fair_prob:.1%} · {pr.league} {_game_time(pr.start_time)}{est}")


def _short_leg(p: PricedPick) -> str:
    pr = p.prop
    return f"{pr.player_name.split()[-1]} {'O' if p.side == 'over' else 'U'}{pr.effective_line:g}"


def best_embed(entries: list[EntryCandidate], *, refreshed_at: datetime | None, pool: int,
               size: int | None = None, entry_type: str | None = None, league: str | None = None,
               max_per_game: int = 2, now: datetime | None = None) -> discord.Embed:
    """`entries`: best entry per type/size, best EV first (entries.build_entries)."""
    now = now or datetime.now(timezone.utc)
    scope = " · ".join(x for x in (league, f"{size} picks" if size else None,
                                    entry_type.capitalize() if entry_type else None) if x)
    if not entries:
        e = discord.Embed(title="Best entry" + (f" — {scope}" if scope else ""), color=COLOR_WARN)
        e.description = (f"No +EV entry right now from {pool} passing pick{'s' if pool != 1 else ''}"
                         + (" (need at least 2 legs from 2 different teams)." if pool < 2 else "."))
        return _footer(e, f"Data {_ago(refreshed_at, now)}")
    top = entries[0]
    e = discord.Embed(title=f"Best entry: {top.label}" + (f" — {league}" if league else ""), color=COLOR_OK)
    other = {t: v for t, v in top.evs.items() if t != top.entry_type}
    alt = "".join(f" · as {t.capitalize()}: {v - 1:+.1%}" for t, v in other.items())
    e.description = (f"EV **{top.ev_pct:+.1%}** per unit staked (expected return {top.ev:.3f}×) · "
                     f"all {top.size} hit: {top.p_all_hit:.1%}{alt}\n\n"
                     + "\n".join(_leg_line(p) for p in top.legs))
    rest = entries[1:MAX_FIELDS + 1]
    if rest:
        e.add_field(name="Other sizes", value="\n".join(
            f"**{x.label}** {x.ev_pct:+.1%} — {', '.join(_short_leg(p) for p in x.legs)}" for x in rest)[:1024],
            inline=False)
    e.add_field(name="How this is built", value=(
        f"Best combination of the {pool} picks that pass thresholds. One prop per player, legs from 2+ teams, "
        f"max {max_per_game} legs per game. Legs are treated as independent. Payouts come from payouts.yaml: check them "
        "in the app."), inline=False)
    return _footer(e, f"Data {_ago(refreshed_at, now)}")


def alerts_embed(picks: list[PricedPick], *, min_edge: float, refreshed_at: datetime | None,
                 now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    e = discord.Embed(title=f"New pick{'s' if len(picks) != 1 else ''} (edge ≥ {min_edge:+.1%})", color=COLOR_OK)
    for p in picks[:MAX_FIELDS]:
        n, v = pick_field(p)
        e.add_field(name=n, value=v, inline=False)
    return _footer(e, f"Data {_ago(refreshed_at, now)} • /alerts to change")


def _record_line(r: Record) -> str:
    line = f"**{r.won}-{r.lost}**"
    extras = [f"{n} {k}" for k, n in (("push", r.push), ("void", r.void), ("ungraded", r.ungraded)) if n]
    if extras:
        line += f" ({', '.join(extras)})"
    if r.hit_rate is not None:
        line += f" · hit {r.hit_rate:.1%} vs expected {r.expected_rate:.1%}"
    return line


def results_embed(s: ResultsSummary, now: datetime | None = None) -> discord.Embed:
    scope = f"last {s.days} day{'s' if s.days != 1 else ''}" + (f" · {s.league}" if s.league else "")
    e = discord.Embed(title=f"Results — {scope}", color=COLOR_INFO)
    if not (s.picks.decided or s.picks.push or s.picks.void or s.picks.ungraded or s.pending or s.entries_settled
            or s.entries_pending or s.mine):
        e.description = "No posted picks in this window yet. Picks count once /picks, /best or an alert shows them."
        return _footer(e)
    e.description = ("Every pick the bot posted (/picks, /best, alerts), graded against box scores. "
                     "\"Expected\" is the average fair win % at posting time.")
    e.add_field(name="Picks", value=_record_line(s.picks) + (f"\n{s.pending} waiting for results" if s.pending else ""),
                inline=False)
    if len(s.by_league) > 1:
        e.add_field(name="By league", value="\n".join(f"{lg}: {_record_line(r)}" for lg, r in s.by_league.items())[:1024],
                    inline=False)
    if s.entries_settled or s.entries_pending:
        if s.entries_settled:
            v = (f"{s.entries_settled} settled · returned {s.entries_returned:.2f} units on {s.entries_staked:.0f} staked "
                 f"(ROI {s.entries_roi:+.1%})")
            v += "".join(f"\n{k.replace('_', ' ').title()}: {c} · returned {r:.2f}" for k, (c, r) in
                         sorted(s.entries_by_key.items()))
        else:
            v = "none settled yet"
        if s.entries_pending:
            v += f"\n{s.entries_pending} pending"
        e.add_field(name="Entries from /best (1 unit each)", value=v[:1024], inline=False)
    if s.mine:
        settled = [t for t in s.mine if t.returned is not None]
        lines = []
        if settled:
            staked = sum(t.stake for t in settled)
            back = sum(t.returned for t in settled)
            lines.append(f"**{len(settled)} settled** · staked ${staked:,.2f} · back ${back:,.2f} "
                         f"(**{back - staked:+,.2f}**)")
        for t in s.mine[:8]:
            if t.returned is None:
                status = f"pending · {t.hits}/{t.decided} hit so far" if t.decided else "pending"
            else:
                status = f"{t.hits}/{t.size} hit · {'+' if t.profit >= 0 else '-'}${abs(t.profit):,.2f}"
            lines.append(f"#{t.entry_id} {t.label} ${t.stake:g}→${t.to_win:,.2f}: {status}")
        e.add_field(name="Your entries (/track)", value="\n".join(lines)[:1024], inline=False)
    return _footer(e, "Payouts from payouts.yaml")


def track_embed(entry_id: int | None, legs: list[TrackedLeg], *, entry_type: str, stake: float, to_win: float,
                ev: float | None, errors: list[str] | None = None, now: datetime | None = None) -> discord.Embed:
    mult = to_win / stake if stake else 0
    ok = entry_id is not None
    title = (f"Tracking entry #{entry_id}: " if ok else "Not tracked: ") + f"{len(legs)}-pick {entry_type.capitalize()}"
    e = discord.Embed(title=title, color=COLOR_OK if ok else COLOR_WARN)
    rows = []
    for tl in legs:
        pr, leg = tl.prop, tl.parsed
        side = "Over" if leg.side == "over" else "Under"
        moved = f" (board now {tl.board_line:g})" if tl.board_line != leg.line else ""
        price = (f"fair **{tl.fair_prob:.1%}** ({len(tl.priced.books)} bk{' est' if tl.priced.estimated else ''})"
                 if tl.fair_prob is not None else f"no fair price ({tl.no_price_reason})")
        rows.append(f"**{pr.player_name}** {side} {leg.line:g} {pr.stat_type}{moved} · {price} · "
                    f"{pr.league} {_game_time(pr.start_time)}")
    desc = f"${stake:,.2f} to win ${to_win:,.2f} ({mult:.2f}×)"
    probs = [tl.fair_prob for tl in legs]
    if ev is not None and all(p is not None for p in probs):
        p_all = 1.0
        for p in probs:
            p_all *= p
        desc += f" · all hit {p_all:.1%} · EV **{ev - 1:+.1%}** at your payout"
    e.description = desc + "\n\n" + "\n".join(rows)
    if errors:
        e.add_field(name="Fix these and try again" if not ok else "Notes", value="\n".join(errors)[:1024], inline=False)
    if ok:
        e.add_field(name="Next", value="Graded automatically after the games; see /results.", inline=False)
    return _footer(e)


@dataclass
class PlayerLine:
    stat: str
    line: float
    league: str
    start: datetime
    pick: PricedPick | None = None
    status: str = ""        # why there's no price, if pick is None


def player_embed(display_name: str, rows: list[PlayerLine], refreshed_at: datetime | None,
                 now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    e = discord.Embed(title=f"{display_name} — current props", color=COLOR_INFO)
    if not rows:
        e.description = "No standard PrizePicks props for this player right now."
        return _footer(e, f"Data {_ago(refreshed_at, now)}")
    e.description = f"{rows[0].league} · {_game_time(rows[0].start)}"
    lines = []
    for r in sorted(rows, key=lambda r: (r.pick is None, -(r.pick.edge if r.pick else 0), r.stat)):
        if r.pick:
            p = r.pick
            side = "O" if p.side == "over" else "U"
            mark = "✅" if p.passes else "▫️"
            est = " est" if p.estimated else ""
            lines.append(f"{mark} **{r.stat} {r.line:g}** — {side} fair {p.fair_prob:.1%}, "
                         f"edge {p.edge:+.1%}, over {p.fair_over:.1%} ({len(p.books)} bk{est})")
        else:
            lines.append(f"▫️ **{r.stat} {r.line:g}** — no fair price ({r.status})")
    text = "\n".join(lines)
    if len(text) <= 1024:
        e.add_field(name="Props", value=text, inline=False)
    else:  # descriptions allow 4096 chars, fields only 1024
        e.description = (e.description + "\n\n" + text)[:4000]
    e.add_field(name="Legend", value="✅ passes thresholds · ▫️ doesn't · est = estimated from another line",
                inline=False)
    return _footer(e, f"Data {_ago(refreshed_at, now)}")


@dataclass
class SourceHealth:
    name: str
    last_success: datetime | None = None
    last_attempt: datetime | None = None
    error: str | None = None
    detail: str | None = None


@dataclass
class StatusInfo:
    sources: list[SourceHealth] = field(default_factory=list)
    quota_used: int | None = None
    quota_limit: int | None = None
    quota_remaining: int | None = None
    plan: str = "free"
    unmatched: int = 0
    unmatched_by_reason: Counter = field(default_factory=Counter)
    priced: int = 0
    passing: int = 0
    next_refresh: datetime | None = None
    refreshing: bool = False
    cadence: str | None = None          # "active (10 min)" | "idle (60 min)"
    grading: str | None = None          # summary of the last grading run


def status_embed(s: StatusInfo, now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    bad = any(src.error for src in s.sources)
    e = discord.Embed(title="Bot status", color=COLOR_WARN if bad else COLOR_OK)
    for src in s.sources:
        v = f"Last success: {_ago(src.last_success, now)}"
        if src.detail:
            v += f"\n{src.detail}"
        if src.error:
            v += f"\n⚠️ {src.error[:300]}"
        e.add_field(name=src.name, value=v, inline=False)
    quota = "unknown (no requests yet)"
    if s.quota_used is not None and s.quota_limit:
        quota = f"{s.quota_used} / {s.quota_limit} today ({s.quota_remaining} left) · plan: {s.plan}"
    e.add_field(name="PropLine requests", value=quota, inline=False)
    reasons = ", ".join(f"{k} {v}" for k, v in s.unmatched_by_reason.most_common(4))
    e.add_field(name="Matching", value=f"{s.unmatched} unmatched props" + (f" ({reasons})" if reasons else ""),
                inline=False)
    e.add_field(name="Picks", value=f"{s.priced} priced · {s.passing} pass thresholds", inline=False)
    nxt = "refreshing now…" if s.refreshing else (
        _clock(s.next_refresh, "%-I:%M %p") if s.next_refresh else "not scheduled")
    if s.cadence and not s.refreshing:
        nxt += f" · {s.cadence}"
    e.add_field(name="Next refresh", value=nxt, inline=False)
    if s.grading:
        e.add_field(name="Grading", value=s.grading, inline=False)
    return _footer(e)


def find_player_rows(name: str, matched: list[MatchedProp], picks: list[PricedPick],
                     failures_by_id: dict[str, str]) -> tuple[str, list[PlayerLine]]:
    """Look up a player by (fuzzy) name across the current board."""
    from rapidfuzz import fuzz, process

    from ..matching.names import normalize_name

    by_norm: dict[str, list[MatchedProp]] = {}
    for m in matched:
        by_norm.setdefault(normalize_name(m.prop.player_name), []).append(m)
    if not by_norm:
        return name, []
    best = process.extractOne(normalize_name(name), list(by_norm), scorer=fuzz.WRatio)
    if not best or best[1] < 80:
        return name, []
    group = by_norm[best[0]]
    pick_by_id = {p.prop.projection_id: p for p in picks}
    rows = []
    for m in group:
        pid = m.prop.projection_id
        rows.append(PlayerLine(
            stat=m.prop.stat_type, line=m.prop.effective_line, league=m.prop.league, start=m.prop.start_time,
            pick=pick_by_id.get(pid),
            status=failures_by_id.get(pid) or m.status.value.replace("_", " "),
        ))
    return group[0].prop.player_name, rows
