"""Discord embed builders (pure functions, no network)."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord

from ..matching.matcher import MatchedProp
from ..pricing.engine import PricedPick

ET = ZoneInfo("America/New_York")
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
    return dt.astimezone(ET).strftime("%a %-I:%M %p ET")


def _books(p: PricedPick, limit: int = 5) -> str:
    names = [b.book + ("*" if b.estimated else "") for b in p.books]
    s = ", ".join(names[:limit])
    return s + (f" +{len(names) - limit}" if len(names) > limit else "")


def context_lines(p: PricedPick, show_min: float = 0.015) -> list[str]:
    out = list(p.news.notes()) if p.news is not None else []
    if p.move is not None and abs(p.move) >= show_min:
        arrow = "📈" if p.move > 0 else "📉"
        way = "toward" if p.move > 0 else "against"
        out.append(f"{arrow} sharp price moved {p.move * 100:+.1f} pts {way} this pick")
    return out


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
             + (f"\n_{', '.join(tags)}_" if tags else "")
             + "".join(f"\n{c}" for c in context_lines(p)))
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
    news: str | None = None              # injuries/lineups feed health
    mode: str | None = None              # "active" | "idle"
    grading: str | None = None           # one-line summary of the last grading run
    alerts: str | None = None            # e.g. "on in #alerts at +3.0%"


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
        s.next_refresh.astimezone(ET).strftime("%-I:%M %p ET") if s.next_refresh else "not scheduled")
    if s.mode and not s.refreshing:
        nxt += f" ({s.mode} cadence)"
    e.add_field(name="Next refresh", value=nxt, inline=False)
    if s.news:
        e.add_field(name="Injuries & lineups", value=s.news[:1000], inline=False)
    if s.grading:
        e.add_field(name="Grading", value=s.grading[:1000], inline=False)
    if s.alerts:
        e.add_field(name="Alerts", value=s.alerts, inline=False)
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


def best_embed(plan, *, size: int, requested_type: str, refreshed_at: datetime | None,
               now: datetime | None = None, boost: float = 0.0, boost_mode: str = "payout",
               unboosted_ev: float | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    if plan is None:
        e = discord.Embed(title=f"Best {size}-pick entry", color=COLOR_WARN,
                          description=f"Couldn't build a {size}-pick entry from the current board "
                                      "(not enough priced legs that fit the rules).")
        return _footer(e, f"Data {_ago(refreshed_at, now)}")
    plus = plan.ev > 1
    e = discord.Embed(title=f"Best {size}-pick {plan.entry_type.title()} entry",
                      color=COLOR_OK if plus and plan.all_legs_pass else COLOR_WARN)
    ret = f"{plan.ev:.3f}"
    lines = [f"Expected return per $1: **${ret}** ({(plan.ev - 1):+.1%})"]
    alt = []
    alt.append(f"Power {plan.power_ev:.3f}")
    if plan.flex_ev is not None:
        alt.append(f"Flex {plan.flex_ev:.3f}")
    lines.append("EV by type: " + " · ".join(alt)
                 + (" → recommended: **" + plan.entry_type.title() + "**" if requested_type == "auto" else ""))
    if boost:
        lines.append(f"🎁 Includes a **+{boost:.0%} {boost_mode} boost**"
                     + (f" (without it: {unboosted_ev:.3f})" if unboosted_ev is not None else "")
                     + ". Check the promo's terms and max payout in the app.")
    if not plus:
        lines.append("⚠️ **No +EV entry of this size right now.** This is the least-bad option.")
    elif not plan.all_legs_pass:
        lines.append("⚠️ Some legs are below the pick thresholds (marked ▫️).")
    lines.append("Max 2 legs per game, 1 per player, no negatively correlated pairs. "
                 "EV assumes legs are independent.")
    e.description = "\n".join(lines)
    for leg in plan.legs:
        pr = leg.prop
        side = "Over" if leg.side == "over" else "Under"
        tags = [t for t, on in (("estimated", leg.estimated), ("one-sided", leg.one_sided)) if on]
        e.add_field(
            name=f"{'✅' if leg.passes else '▫️'} {pr.player_name} — {pr.stat_type} {side} {pr.effective_line:g}"[:256],
            value=(f"Fair **{leg.fair_prob:.1%}** · Edge {leg.edge:+.1%} · {pr.league} · {_game_time(pr.start_time)}\n"
                   f"{len(leg.books)} books: {_books(leg, 4)}" + (f"\n_{', '.join(tags)}_" if tags else "")
                   + "".join(f"\n{c}" for c in context_lines(leg)))[:1024],
            inline=False)
    return _footer(e, f"Data {_ago(refreshed_at, now)} • Check payouts in the app")


def alert_embed(p: PricedPick) -> discord.Embed:
    name, value = pick_field(p)
    e = discord.Embed(title="New edge", color=COLOR_OK)
    e.add_field(name=name, value=value, inline=False)
    return _footer(e)


def _rec_line(r) -> str:
    if not r.decided:
        return f"no graded picks yet ({r.pending} pending)"
    s = (f"**{r.won}-{r.lost}** ({r.hit_rate:.1%} hit) vs {r.expected_rate:.1%} expected from fair odds")
    extra = [f"{n} {k}" for k, n in (("push", r.push), ("void", r.void), ("ungraded", r.ungraded),
                                    ("pending", r.pending)) if n]
    return s + (f" · {', '.join(extra)}" if extra else "")


def results_embed(summary, now: datetime | None = None) -> discord.Embed:
    e = discord.Embed(title=f"Results: last {summary.days} days", color=COLOR_INFO,
                      description="Every pick the bot posted (/picks, /best, alerts), graded against box scores.")
    e.add_field(name="All picks", value=_rec_line(summary.picks), inline=False)
    for lg, r in sorted(summary.by_league.items()):
        if r.decided or r.pending:
            e.add_field(name=lg, value=_rec_line(r), inline=True)
    en = summary.entries
    if en.settled or en.pending:
        if en.settled:
            v = (f"{en.settled} settled · {en.cashed} cashed · returned {en.returned:.2f} on {en.staked:.0f} "
                 f"units ({en.roi:+.1%}) vs expected {en.expected_return:.2f}")
        else:
            v = "none settled yet"
        if en.pending:
            v += f" · {en.pending} pending"
        e.add_field(name="/best entries (1 unit each)", value=v, inline=False)
    if summary.recent:
        lines = []
        for pick, res, actual in summary.recent:
            icon = {"won": "✅", "lost": "❌", "push": "➖"}[res]
            act = f"{actual:g}" if actual is not None else "?"
            lines.append(f"{icon} {pick.player_name} {pick.stat_type} {pick.side[0].upper()}{pick.line:g} "
                         f"→ {act} ({pick.fair_prob:.0%})")
        e.add_field(name="Recent", value="\n".join(lines)[:1024], inline=False)
    return _footer(e, "Small samples are noisy; judge over hundreds of picks")


# ---------- /gamelines ----------
def _am(p: float | None) -> str:
    return "—" if p is None else f"{p:+.0f}"


def _book(b: str | None) -> str:
    return (b or "").replace("_", " ").title() or "—"


def _pt(market: str, name: str, point: float | None) -> str:
    if market == "h2h":
        return f"{name} ML"
    if market == "totals":
        return f"{name} {point:g}"
    return f"{name} {point:+g}"


def gamelines_winners_embed(views, *, league: str | None, book: str | None, errors: dict[str, str],
                            fetched_at: datetime | None, now: datetime | None = None, limit: int = 15) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    views = sorted(views, key=lambda v: (v.game.start, -v.favorite.fair))
    e = discord.Embed(title="Who's expected to win" + (f" · {league}" if league else ""), color=COLOR_INFO,
                      description="Win chances from Pinnacle's moneyline with the vig removed. "
                                  f"Best price shown at {_book(book) if book else 'your books'}. "
                                  "EV = expected profit per $1 at that price.")
    for v in views[:limit]:
        parts = []
        for o in v.outcomes:
            ev = f", EV {o.ev:+.1%}" if o.ev is not None else ""
            parts.append(f"**{v.game.display(o.name)}** {o.fair:.0%} ({_am(o.best_price)} {_book(o.best_book)}{ev})")
        src = "" if v.source == "Pinnacle" else f"\n_{v.source}_"
        e.add_field(name=f"{v.game.league} · {v.game.label} · {_game_time(v.game.start)}",
                    value=" · ".join(parts)[:1000] + src, inline=False)
    if not views:
        e.description += "\n\nNo games with prices in the next 36 hours."
    elif len(views) > limit:
        e.description += f"\n\nShowing the next {limit} of {len(views)} games; filter with `league`."
    if errors:
        e.add_field(name="⚠️ Data problems", value="; ".join(f"{k}: {v}" for k, v in errors.items())[:1000],
                    inline=False)
    return _footer(e, f"Odds {_ago(fetched_at, now)}")


def gamelines_value_embed(bets, *, league: str | None, book: str | None, errors: dict[str, str],
                          fetched_at: datetime | None, now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    e = discord.Embed(title="Game-line value vs Pinnacle" + (f" · {league}" if league else ""), color=COLOR_OK,
                      description="Prices that beat Pinnacle's fair (no-vig) price at the same line. "
                                  "Bet singles, only at the listed price or better.")
    for b in sorted(bets, key=lambda b: -b.ev)[:MAX_FIELDS]:
        e.add_field(name=f"{_pt(b.market, b.game.display(b.name), b.point)} · {_book(b.book)} {_am(b.price)} · EV {b.ev:+.1%}",
                    value=f"{b.game.league} · {b.game.label} · {_game_time(b.game.start)}\n"
                          f"Fair **{b.fair:.1%}** (Pinnacle {_am(b.pin_price)})", inline=False)
    if not bets:
        e.description += "\n\nNothing clears the minimum edge right now."
    if errors:
        e.add_field(name="⚠️ Data problems", value="; ".join(f"{k}: {v}" for k, v in errors.items())[:1000],
                    inline=False)
    return _footer(e, f"Odds {_ago(fetched_at, now)}")


def gamelines_parlay_embed(plan, *, legs: int, book: str | None, errors: dict[str, str],
                           fetched_at: datetime | None, now: datetime | None = None) -> discord.Embed:
    now = now or datetime.now(timezone.utc)
    if plan is None:
        e = discord.Embed(title=f"{legs}-leg favorites parlay", color=COLOR_WARN,
                          description="Not enough games with prices to build it.")
        return _footer(e, f"Odds {_ago(fetched_at, now)}")
    miss = 1 - plan.hit_prob
    e = discord.Embed(title=f"{len(plan.legs)}-leg parlay of the most likely winners", color=COLOR_WARN,
                      description=f"Chance **all {len(plan.legs)} win: {plan.hit_prob:.1%}**. "
                                  f"You lose the whole stake about **{miss:.0%}** of the time.\n"
                                  f"Fair parlay odds: {_am(plan.fair_american)}.")
    for v in plan.legs:
        f = v.favorite
        e.add_field(name=f"{v.game.display(f.name)} ML · {f.fair:.0%} to win",
                    value=f"{v.game.league} · {v.game.label} · {_game_time(v.game.start)}\n"
                          f"Best: {_am(f.best_price)} {_book(f.best_book)}", inline=False)
    if plan.payout is not None:
        e.add_field(name="If every leg is bet at its best listed price",
                    value=f"Pays {plan.payout:.2f}x · expected value {plan.ev:+.1%} per $1. Your book's parlay "
                          "price may differ, and prices from different books can't be combined in one parlay.",
                    inline=False)
    if errors:
        e.add_field(name="⚠️ Data problems", value="; ".join(f"{k}: {v}" for k, v in errors.items())[:1000],
                    inline=False)
    return _footer(e, f"Odds {_ago(fetched_at, now)} • Only stake what you can afford to lose")
