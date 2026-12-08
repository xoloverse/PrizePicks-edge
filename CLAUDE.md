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
6. 🟡 On-demand refresh (no background polling: `/picks` `/player` `/best` `/track` refresh first when data is older
   than `polling.max_age_minutes`, ~40s; 36h lookahead in `pipeline.py`), grading (`grading.py`, hourly APScheduler job),
   `/results` (`results.py`), daily pruning (`retention.py`) — built and unit-tested; **live Discord test pending**
   + `/track legs:"Siakam U23.5 Pts, ..." entry_type stake to_win` (`tracking.py`): logs the owner's own
   entries (any board line incl. demon/goblin, priced at their line, EV at their real payout); graded with the
   rest, shown in /results under "Your entries", never mixed into the bot's record.
7. ⬜ Dockerfile, railway.toml, README (Railway Hobby + Postgres)
   + confirm game start times against a second, direct source (2026-12-07: `/picks` showed 9:10 PM ET and
   `/player` 9:00 PM ET for the same game; both read PrizePicks `start_time` per projection)

## Owner decisions so far
- No unprompted posts: `/alerts` and the background refresh were removed 2026-12-07 (owner: picks only when asked).
- Goblin/demon lines: skipped for now (`lines.include_goblin_demon: false`).
- PropLine plan: **free**. Grading does NOT need Hobby: it uses the free `/scores` + `/events/{id}/stats`
  endpoints (the paid `/results` endpoint is 403 on free and isn't used). Owner asked to "build grading for later";
  it turned out to work on free, so it's on (`grading.enabled`).
- Soccer: **EPL + UCL** (UCL added 2026-12-08), priced with "Option A" (one-sided margin calibration,
  `pricing/one_sided.py`); La Liga/Bundesliga kept in config with `enabled: false`. Soccer picks are tagged
  estimated/one-sided (overs only) and need `one_sided.extra_min_edge` more edge. Soccer box scores use
  goals/assists/shots/shots_on_target/saves (`grading.STAT_OVERRIDES`).
- Edge reference: **lowest break-even** (`edge_reference: best`, currently 6-Flex 54.21%).
- Ask the owner before adding any paid service.
- Times shown in Pacific (`display_timezone: America/Los_Angeles`); the owner's PrizePicks app is in PT.
- Real slip 2026-12-06: 6-pick Power paid 55.75× (payouts.yaml says 37.5×) — payouts vary by lineup.
- payouts.yaml stays unverified (owner OK with that, 2026-12-07). Priority is the best picks: rank and
  filter picks on fair win % / edge; entry EVs are secondary.

## Verified data facts (2026-12-06)
- PrizePicks: `partner-api.prizepicks.com/projections?league_id=..` works; `api.prizepicks.com` is
  DataDome-captcha'd. 2s between league requests caused HTTP 429; 6s is fine.
- PropLine: base `https://api.prop-line.com/v1`, header `X-API-Key`; `/sports/{key}/odds?markets=a,b`
  returns all events for a league in ONE request (1 quota unit). Full schema: `GET /openapi.json` (free). X-Daily-* quota headers lag across
  servers → QuotaTracker keeps the max. Pinnacle posts NBA/NFL/NHL player props. DFS books are excluded
  as price sources (`excluded_books`). Soccer player props are one-sided only.

## Verified grading facts (2026-12-07)
- `/sports/{s}/scores?days_from=N`: status `upcoming | in_progress | final`. `/events/{id}/stats`: rows of
  {player_name, team_abbr, stat_type, stat_value}; zeros are listed, DNP players are absent (→ void), team rows
  have an empty name, NHL names are abbreviated ("C. McDavid"). stat_type = market minus `player_`/`goalie_`,
  except NHL points → `points_nhl` (`grading.STAT_OVERRIDES`).

## Running in a Claude cloud session
- Venv: `uv venv -p python3.12 .venv && uv pip install -p .venv -e ".[dev]"`; tests: `.venv/bin/pytest -q`.
- The PropLine key is a network secret injected by the proxy; run CLIs with
  `PROPLINE_API_KEY=proxy-injected` (any placeholder). Never print or commit real keys.
- Discord hosts (`discord.com`, `gateway.discord.gg`) are allowed in the Default environment, but Discord's
  regional resume hosts (`gateway-us-east1-*.discord.gg`) are not: run the bot with `DISCORD_PIN_GATEWAY=true`
  or it can't reconnect after a gateway drop (seen 2026-12-07).
