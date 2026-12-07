"""Render what /picks, /player and /status would post, without connecting to Discord.

    PROPLINE_API_KEY=... python scripts/preview_embeds.py [player name]
"""
import asyncio
import sys
from collections import Counter
from datetime import datetime, timezone

from edgebot.bot import embeds
from edgebot.matching.stats import StatMap
from edgebot.pipeline import refresh
from edgebot.providers.lines import filter_props, make_lines_provider
from edgebot.providers.odds.propline import PropLineOddsProvider
from edgebot.settings import get_config, get_payouts, get_settings


def show(title, e):
    d = e.to_dict()
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}\n## {d.get('title', '')}")
    if d.get("description"):
        print(d["description"])
    for f in d.get("fields", []):
        print(f"\n[{f['name']}]\n{f['value']}")
    print(f"\n-- {d['footer']['text']}")


async def main(player):
    s, c, p = get_settings(), get_config(), get_payouts()
    lines = make_lines_provider(s, c)
    odds = PropLineOddsProvider(c, s.propline_api_key.get_secret_value())
    try:
        res = await refresh(c, p, StatMap.load(s.stat_map_path), lines, odds)
    finally:
        await lines.aclose(); await odds.aclose()
    now = datetime.now(timezone.utc)
    near = sum(1 for x in res.picks if not x.passes)
    show("/picks", embeds.picks_embed(res.passing, league=None, min_edge=None, refreshed_at=now, near_misses=near))
    name = player or (res.picks[0].prop.player_name if res.picks else "")
    fails = {f.matched.prop.projection_id: f.reason for f in res.failures}
    disp, rows = embeds.find_player_rows(name, res.matched, res.picks, fails)
    show(f"/player {name}", embeds.player_embed(disp, rows, now))
    q = odds.quota.info
    um = Counter(m.status.value for m in res.matched if not m.status.is_match)
    show("/status", embeds.status_embed(embeds.StatusInfo(
        sources=[embeds.SourceHealth("PrizePicks", now, now, None, f"{len(filter_props(res.board.props, c))} standard props"),
                 embeds.SourceHealth("PropLine", now, now, None, f"{sum(len(o.quotes) for o in res.odds.values())} quotes")],
        quota_used=q.used, quota_limit=q.limit, quota_remaining=q.remaining, unmatched=sum(um.values()),
        unmatched_by_reason=um, priced=len(res.picks), passing=len(res.passing))))


asyncio.run(main(" ".join(sys.argv[1:])))
