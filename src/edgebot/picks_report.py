"""Phase 3 CLI: full refresh, then print ranked picks with fair prob and edge.

    python -m edgebot.picks_report [--league NBA ...] [--top 25] [--all] [--no-db]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from collections import Counter
from zoneinfo import ZoneInfo

from .cli import save_snapshot
from .db import init_db
from .match_report import load_aliases, print_report, save_results
from .matching.stats import StatMap
from .pipeline import refresh
from .pricing.engine import PricedPick
from .providers.lines import make_lines_provider
from .providers.odds.propline import PropLineOddsProvider
from .settings import get_config, get_payouts, get_settings



def _tz() -> ZoneInfo:
    return ZoneInfo(get_config().display_timezone)
DISCLAIMER = "Odds-based estimates, not guarantees. For entertainment. Play responsibly."


def fmt_pick(p: PricedPick) -> str:
    pr = p.prop
    tags = []
    if p.estimated:
        tags.append("est")
    if p.one_sided:
        tags.append("1-sided")
    books = ",".join(b.book[:4] + ("*" if b.estimated else "") for b in p.books[:6])
    if len(p.books) > 6:
        books += f",+{len(p.books) - 6}"
    return (f"  {pr.league:<4} {pr.player_name[:22]:<23}{pr.stat_type[:18]:<19}{p.side[:1].upper()} {pr.effective_line:>6g}"
            f"  {p.fair_prob:>6.1%}  {p.edge:>+6.1%}  {len(p.books):>2}  {'P' if p.has_pinnacle else ' '}"
            f"  {pr.start_time.astimezone(_tz()):%a %I:%M%p}  {'/'.join(tags):<11} {books}")


async def run(leagues: list[str] | None, top: int, show_all: bool, use_db: bool) -> int:
    settings, config, payouts = get_settings(), get_config(), get_payouts()
    stat_map = StatMap.load(settings.stat_map_path)
    if use_db:
        init_db(settings.database_url)
    lines = make_lines_provider(settings, config)
    key = settings.propline_api_key.get_secret_value() if settings.propline_api_key else ""
    odds = PropLineOddsProvider(config, key)
    try:
        res = await refresh(config, payouts, stat_map, lines, odds, leagues, load_aliases(use_db))
    finally:
        await lines.aclose()
        await odds.aclose()
    if use_db:
        save_snapshot(res.board, res.board.props, lines.name)
        save_results(res.matched, res.odds, odds, config.thresholds.max_line_diff)

    print_report(res.matched, res.odds, show=6)

    ref = res.picks[0].breakeven if res.picks else None
    print(f"\nPriced {len(res.picks)} props; {len(res.passing)} pass "
          f"(fair >= {config.thresholds.min_fair_prob:.0%}, edge >= {config.thresholds.min_edge:+.1%})")
    if ref:
        print(f"Edge is measured against {ref.key} break-even {ref.prob:.2%} (edge_reference: {config.edge_reference})")
    fails = Counter(f.reason for f in res.failures)
    if fails:
        print("Not priced: " + ", ".join(f"{k} ({v})" for k, v in fails.most_common()))
    cal = res.calibration.summary() if res.calibration else {}
    if cal:
        print("One-sided margin by book (median, pairs): "
              + ", ".join(f"{b} {m:.3f}/{n}" for b, (m, n) in sorted(cal.items(), key=lambda x: -x[1][1])[:10]))

    rows = res.picks if show_all else res.passing
    print(f"\n  {'Lg':<4} {'Player':<23}{'Stat':<19}{'Side/Line':<9}  {'Fair':>6}  {'Edge':>6}  #bk P  Game time"
          "    Tags        Books (*=estimated)")
    for p in rows[:top]:
        print(fmt_pick(p) + ("" if p.passes else f"   [{p.reject_reason}]"))
    if not rows:
        print("  (none)")
    edges = sorted((p.edge for p in res.picks), reverse=True)
    if edges:
        print(f"\nEdge distribution of all priced props: max {edges[0]:+.1%}, "
              f"top-10 avg {sum(edges[:10]) / min(10, len(edges)):+.1%}, median {edges[len(edges) // 2]:+.1%}")
    q = odds.quota.info
    print(f"PropLine quota: {q.used}/{q.limit} used today")
    print(f"\n{DISCLAIMER}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Rank PrizePicks props by edge vs de-vigged sportsbook odds.")
    ap.add_argument("--league", action="append")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--all", action="store_true", help="Also list priced props that don't pass the thresholds")
    ap.add_argument("--no-db", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    raise SystemExit(asyncio.run(run(args.league, args.top, args.all, not args.no_db)))


if __name__ == "__main__":
    main()
