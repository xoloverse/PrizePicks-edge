"""Phase 2 CLI: fetch PrizePicks + PropLine, match them, report match rate by league.

    python -m edgebot.match_report [--league NBA ...] [--no-db] [--show 10]
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .cli import save_snapshot
from .db import init_db, session_scope
from .db.models import OddsSnapshot, PlayerAlias, SourceStatus, UnmatchedProp
from .matching.matcher import MatchedProp, MatchStatus, PropMatcher
from .matching.names import NameMatcher
from .matching.stats import StatMap
from .providers.lines import filter_props, make_lines_provider
from .providers.odds import OddsResult
from .providers.odds.propline import PropLineOddsProvider
from .settings import get_config, get_settings

log = logging.getLogger("edgebot")

COLS = [MatchStatus.EXACT_LINE, MatchStatus.OTHER_LINE, MatchStatus.ONE_SIDED_ONLY,
        MatchStatus.NO_PLAYER, MatchStatus.NO_MARKET, MatchStatus.NO_EVENT, MatchStatus.NO_STAT_MAP]
SHORT = {MatchStatus.EXACT_LINE: "exact", MatchStatus.OTHER_LINE: "oth.ln", MatchStatus.ONE_SIDED_ONLY: "1side",
         MatchStatus.NO_PLAYER: "noPlyr", MatchStatus.NO_MARKET: "noMkt", MatchStatus.NO_EVENT: "noEvt",
         MatchStatus.NO_STAT_MAP: "noMap"}


def load_aliases(use_db: bool) -> dict[str, dict[str, str]]:
    if not use_db:
        return {}
    out: dict[str, dict[str, str]] = defaultdict(dict)
    with session_scope() as s:
        for a in s.query(PlayerAlias).all():
            out[a.league][a.pp_name] = a.book_name
    return out


def _upsert_unmatched(s, rows: list[dict]) -> None:
    if not rows:
        return
    dialect = s.bind.dialect.name
    ins = pg_insert if dialect == "postgresql" else sqlite_insert
    stmt = ins(UnmatchedProp).values(rows).on_conflict_do_nothing(
        index_elements=["league", "player_name", "stat_type", "reason"])
    s.execute(stmt)


def save_results(results: list[MatchedProp], odds: dict[str, OddsResult], provider: PropLineOddsProvider,
                 max_line_diff: float) -> None:
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        unmatched = [
            {"league": m.prop.league, "player_name": m.prop.player_name, "stat_type": m.prop.stat_type,
             "reason": m.status.value, "seen_at": now}
            for m in results if not m.status.is_match
        ]
        seen = set()
        dedup = []
        for r in unmatched:
            k = (r["league"], r["player_name"], r["stat_type"], r["reason"])
            if k not in seen:
                seen.add(k)
                dedup.append(r)
        _upsert_unmatched(s, dedup)

        stored = set()
        for m in results:
            if not m.status.is_match:
                continue
            for q in m.quotes:
                if abs(q.line - m.prop.effective_line) > max_line_diff:
                    continue  # only lines the edge math can use
                k = (q.event_id, q.book, q.market, q.player_name, q.side, q.line)
                if k in stored:
                    continue
                stored.add(k)
                s.add(OddsSnapshot(
                    fetched_at=odds[m.prop.league].fetched_at, provider=provider.name, league=m.prop.league,
                    event_id=q.event_id, commence_time=m.event.commence_time, home_team=m.event.home_team,
                    away_team=m.event.away_team, book=q.book, market=q.market, player_name=q.player_name,
                    side=q.side, line=q.line, price_american=q.price_american, book_last_update=q.last_update,
                ))

        st = s.query(SourceStatus).filter_by(source=provider.name).one_or_none()
        if st is None:
            st = SourceStatus(source=provider.name)
            s.add(st)
        errors = {k: v for r in odds.values() for k, v in r.errors.items()}
        st.last_attempt_at = now
        if any(r.quotes for r in odds.values()):
            st.last_success_at = now
        st.last_error = "; ".join(f"{k}: {v}" for k, v in errors.items()) or None
        st.requests_used = provider.quota.info.used
        st.requests_remaining = provider.quota.info.remaining


def print_report(results: list[MatchedProp], odds: dict[str, OddsResult], show: int) -> None:
    by_league: dict[str, Counter] = defaultdict(Counter)
    for m in results:
        by_league[m.prop.league][m.status] += 1

    print("\nMatch rate by league (standard, not-started PrizePicks props)")
    print("  exact = book Over+Under at the same line; oth.ln = two-way prices only at other lines")
    header = f"  {'League':<11}{'props':>6} " + "".join(f"{SHORT[c]:>8}" for c in COLS) + f"{'match%':>8}{'exact%':>8}"
    print(header)
    tot = Counter()
    for league, c in sorted(by_league.items()):
        n = sum(c.values())
        tot.update(c)
        matched = c[MatchStatus.EXACT_LINE] + c[MatchStatus.OTHER_LINE]
        print(f"  {league:<11}{n:>6} " + "".join(f"{c[s]:>8}" for s in COLS)
              + f"{100 * matched / n:>7.1f}%{100 * c[MatchStatus.EXACT_LINE] / n:>7.1f}%")
    n = sum(tot.values())
    if n:
        matched = tot[MatchStatus.EXACT_LINE] + tot[MatchStatus.OTHER_LINE]
        print(f"  {'TOTAL':<11}{n:>6} " + "".join(f"{tot[s]:>8}" for s in COLS)
              + f"{100 * matched / n:>7.1f}%{100 * tot[MatchStatus.EXACT_LINE] / n:>7.1f}%")

    # Of mapped props only (excludes stats we deliberately don't map)
    mapped = [m for m in results if m.status != MatchStatus.NO_STAT_MAP]
    if mapped:
        mm = sum(m.status.is_match for m in mapped)
        print(f"\n  Of props whose stat is mapped: {mm}/{len(mapped)} matched ({100 * mm / len(mapped):.1f}%)")

    for league in sorted(by_league):
        lr = [m for m in results if m.prop.league == league]
        print(f"\n--- {league}")
        o = odds.get(league)
        if o:
            books = Counter(q.book for q in o.quotes)
            pre = [e for e in o.events if not e.live]
            print(f"  odds: {len(pre)} pregame events, {len(o.quotes)} quotes from {len(books)} books"
                  + (f"  ERROR: {o.errors}" if o.errors else ""))
            if "pinnacle" in books:
                print(f"  pinnacle quotes: {books['pinnacle']}")
        unmapped = Counter(m.prop.stat_type for m in lr if m.status == MatchStatus.NO_STAT_MAP)
        if unmapped:
            print("  Unmapped stats: " + ", ".join(f"{s} ({n})" for s, n in unmapped.most_common(show)))
        for status in (MatchStatus.NO_PLAYER, MatchStatus.NO_MARKET, MatchStatus.NO_EVENT, MatchStatus.ONE_SIDED_ONLY):
            ex = [m for m in lr if m.status == status]
            if ex:
                c = Counter(m.prop.stat_type for m in ex)
                print(f"  {status.value}: " + ", ".join(f"{s} ({n})" for s, n in c.most_common(6)))
                if status == MatchStatus.NO_PLAYER:
                    players = sorted({m.prop.player_name for m in ex})
                    print("    players: " + ", ".join(players[:show]) + (" ..." if len(players) > show else ""))
        fuzzy = sorted({(m.prop.player_name, m.book_player_name) for m in lr if m.name_via == "fuzzy"})
        if fuzzy:
            print("  fuzzy name matches (check these): " + "; ".join(f"{a} -> {b}" for a, b in fuzzy[:show]))
        books_exact = [len(m.two_way_books_at(m.prop.effective_line)) for m in lr if m.status == MatchStatus.EXACT_LINE]
        if books_exact:
            pin = sum("pinnacle" in m.two_way_books_at(m.prop.effective_line) for m in lr if m.status == MatchStatus.EXACT_LINE)
            books_exact.sort()
            print(f"  exact-line matches: median {books_exact[len(books_exact) // 2]} two-way books per prop, "
                  f"Pinnacle on {pin}/{len(books_exact)}")


async def run(leagues: list[str] | None, use_db: bool, show: int) -> int:
    settings = get_settings()
    config = get_config()
    stat_map = StatMap.load(settings.stat_map_path)
    if use_db:
        init_db(settings.database_url)

    lines = make_lines_provider(settings, config)
    try:
        board = await lines.fetch_board(leagues or config.enabled_leagues)
    finally:
        await lines.aclose()
    props = filter_props(board.props, config)
    if use_db:
        save_snapshot(board, board.props, lines.name)
    if board.errors:
        print("PrizePicks errors:", board.errors)

    key = settings.propline_api_key.get_secret_value() if settings.propline_api_key else ""
    odds_provider = PropLineOddsProvider(config, key)
    odds: dict[str, OddsResult] = {}
    aliases = load_aliases(use_db)
    results: list[MatchedProp] = []
    try:
        by_league: dict[str, list] = defaultdict(list)
        for p in props:
            by_league[p.league].append(p)
        for league, lp in by_league.items():
            markets = stat_map.markets_for(league)
            odds[league] = await odds_provider.fetch_league_odds(league, markets) if markets else OddsResult()
            matcher = PropMatcher(stat_map, NameMatcher(aliases.get(league), config.matching.fuzzy_threshold))
            results.extend(matcher.match_league(lp, odds[league].events, odds[league].quotes))
    finally:
        await odds_provider.aclose()

    if use_db:
        save_results(results, odds, odds_provider, config.thresholds.max_line_diff)
    print_report(results, odds, show)
    q = odds_provider.quota.info
    print(f"\nPropLine quota: {q.used}/{q.limit} used today, {q.remaining} left"
          + (f", resets {q.reset_at:%Y-%m-%d %H:%M} UTC" if q.reset_at else ""))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="Match PrizePicks props to PropLine odds and report match rates.")
    ap.add_argument("--league", action="append")
    ap.add_argument("--no-db", action="store_true")
    ap.add_argument("--show", type=int, default=12)
    args = ap.parse_args()
    logging.basicConfig(level=get_settings().log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    raise SystemExit(asyncio.run(run(args.league, not args.no_db, args.show)))


if __name__ == "__main__":
    main()
