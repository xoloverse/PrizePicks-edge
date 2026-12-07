# PrizePicks Edge Finder — project notes

Private Discord bot that compares PrizePicks lines to de-vigged sportsbook odds
(PropLine API) and ranks picks by edge = fair win % − PrizePicks break-even.
No predictive model or LLM in the math. Never use "lock"/"guaranteed".

## Build phases (owner approves each phase before the next)
1. ✅ Skeleton, config, DB models, PrizePicks client (`python -m edgebot.cli`)
2. ✅ PropLine client + matching (`python -m edgebot.match_report`)
3. ✅ De-vig/edge math + tests (`python -m edgebot.picks_report [--all]`)
4. ✅ Discord bot `/picks` `/player` `/status` — live-tested in the owner's server 2026-12-07
   (start with `python -m edgebot.bot`; needs DISCORD_TOKEN + DISCORD_GUILD_ID env vars; the bot must be
   invited with `bot` + `applications.commands` scopes or command sync fails with 403/50001)
5. ✅ Entry builder (`entries.py`) + `/best [size] [entry_type] [league]` — live-tested 2026-12-07. Ranks by exact EV from payouts.yaml (unverified defaults!); one prop per
   player, 2+ teams, ≤ `max_legs_per_game` per game; legs assumed independent. Posted entries → `entries` table.
6. ⬜ Scheduler (APScheduler, active/idle cadence, 36h lookahead), alerts, grading, `/results`,
   DB retention pruning (odds_snapshots grows ~20k rows/refresh)
7. ⬜ Dockerfile, railway.toml, README (Railway Hobby + Postgres)
   + confirm game start times against a second, direct source (2026-12-07: `/picks` showed 9:10 PM ET and
   `/player` 9:00 PM ET for the same game; both read PrizePicks `start_time` per projection)

## Owner decisions so far
- Goblin/demon lines: skipped for now (`lines.include_goblin_demon: false`).
- PropLine plan: **free** now; `propline.plan: hobby` later enables grading (results endpoint is 403 on free).
- Soccer: **EPL only**, priced with "Option A" (one-sided margin calibration, `pricing/one_sided.py`);
  UCL/La Liga/Bundesliga kept in config with `enabled: false`. EPL picks tagged estimated/one-sided
  and need `one_sided.extra_min_edge` more edge.
- Edge reference: **lowest break-even** (`edge_reference: best`, currently 6-Flex 54.21%).
- Ask the owner before adding any paid service.
- payouts.yaml stays unverified (owner OK with that, 2026-12-07). Priority is the best picks: rank and
  filter picks on fair win % / edge; entry EVs are secondary.

## Verified data facts (2026-12-06)
- PrizePicks: `partner-api.prizepicks.com/projections?league_id=..` works; `api.prizepicks.com` is
  DataDome-captcha'd. 2s between league requests caused HTTP 429; 6s is fine.
- PropLine: base `https://api.prop-line.com/v1`, header `X-API-Key`; `/sports/{key}/odds?markets=a,b`
  returns all events for a league in ONE request (1 quota unit). X-Daily-* quota headers lag across
  servers → QuotaTracker keeps the max. Pinnacle posts NBA/NFL/NHL player props. DFS books are excluded
  as price sources (`excluded_books`). Soccer player props are one-sided only.

## Running in a Claude cloud session
- Venv: `uv venv -p python3.12 .venv && uv pip install -p .venv -e ".[dev]"`; tests: `.venv/bin/pytest -q`.
- The PropLine key is a network secret injected by the proxy; run CLIs with
  `PROPLINE_API_KEY=proxy-injected` (any placeholder). Never print or commit real keys.
- Discord hosts (`discord.com`, `gateway.discord.gg`) are allowed in the Default environment.
