# PrizePicks Edge Finder — project notes

Private Discord bot that compares PrizePicks lines to de-vigged sportsbook odds
(PropLine API) and ranks picks by edge = fair win % − PrizePicks break-even.
No predictive model or LLM in the math. Never use "lock"/"guaranteed".

## Build phases (owner approves each phase before the next)
1. ✅ Skeleton, config, DB models, PrizePicks client (`python -m edgebot.cli`)
2. ✅ PropLine client + matching (`python -m edgebot.match_report`)
3. ✅ De-vig/edge math + tests (`python -m edgebot.picks_report [--all]`)
4. ✅ Discord bot `/picks` `/player` `/status` — live-tested 2026-12-17 (`python -m edgebot.bot`;
   needs DISCORD_TOKEN + DISCORD_GUILD_ID env vars)
5. ✅ Entry builder + `/best` (`pricing/entries.py`); bot logs the best 6-pick after each refresh
6. ✅ APScheduler jobs (refresh 10/60 min active/idle, 36h lookahead; grading hourly; daily pruning),
   `/alerts` (per-server on/off, min edge, channel; each pick alerted once), `/results`
7. ✅ Dockerfile + README (Railway Hobby + Postgres). Image built and run live against Postgres 16
   on 2026-12-17. **No railway.toml on purpose:** Railway's docs (checked 2026-12-17) say Config
   as Code is deprecated, new services can't opt in, and old files stop working 2027-01-01. Railway
   auto-builds the Dockerfile; default restart policy is On Failure x10, one deploy at a time.

## Owner decisions so far
- Goblin/demon lines: skipped for now (`lines.include_goblin_demon: false`).
- PropLine plan: **free** now; `propline.plan: hobby` later enables grading (results endpoint is 403 on free).
- Soccer: **EPL only**, priced with "Option A" (one-sided margin calibration, `pricing/one_sided.py`);
  UCL/La Liga/Bundesliga kept in config with `enabled: false`. EPL picks tagged estimated/one-sided
  and need `one_sided.extra_min_edge` more edge.
- Edge reference: **lowest break-even** (`edge_reference: best`, currently 6-Flex 54.21%).
- Ask the owner before adding any paid service.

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

## Quote hygiene (added 2026-12-17)
- `quote_sanity`: two-way quotes with |price| > 2000 or implied sum outside 0.98–1.15 are dropped
  (ProphetX posted Over -10000 / Under -230 on an NFL longest-rush prop).
- `book_groups`: bet99/elabet/sportzino repost one feed, as do the Kambi books; each group counts
  as one book for `min_books` and is averaged before weighting.
- `exact_line_only`: "longest" markets are never translated from other lines.

## Grading (Phase 6, verified 2026-12-17)
- Source: PropLine **free** player game log `GET /sports/{key}/players/{name}/games?limit=5`
  (1 request per player; unknown names return 200 with `player_id: null`). The Hobby-only
  results endpoint is NOT needed.
- PrizePicks stat -> box-score keys live in `grading/boxscore.py`. A stat missing from the feed is
  never assumed to be 0 (graded "ungraded"). NFL `tackles_assists` = solo + assisted.
- Exact hit on an integer line = push; no box score 48h after start = void.
- `/results` settles `/best` entries per PrizePicks rules as we understand them (pushed/void legs drop
  the entry a size; <2 legs refunds). Check the app for the official rules.

## Docker in a Claude cloud session
- Start the daemon with `dockerd &`. Builds need the proxy CA: copy /root/.ccr/ca-bundle.crt into
  the context, add it after FROM in a scratch copy of the Dockerfile, build with `--network host`
  and HTTPS_PROXY build args. Don't commit that change; Railway doesn't need it.

## /gamelines (added 2026-12-17, owner request)
- `gamelines.py`: sportsbook h2h/spreads/totals vs Pinnacle de-vig (consensus of 3+ books if no
  Pinnacle). Outcomes keyed by PropLine `side` (home/away/draw); DraftKings abbreviates team names.
- On-demand fetch, cached `gamelines.cache_minutes`; 1 PropLine request per league.

## Injuries, lineups, movement (added 2026-12-18, owner request)
- `news.py`: PropLine free `/sports/{key}/injuries` + `/lineups` (shapes verified 2026-12-18), every
  `news.refresh_minutes` for NBA/NHL/NFL (2 requests/league). Context only: never changes fair %.
  Ruled out / inactive in a confirmed lineup -> pick dropped; questionable/doubtful -> flagged and
  kept out of /best + alerts. Team codes differ per league between feeds (`news.TEAM_ALIASES`).
- `movement.py`: in-memory fair-% history per projection (resets on restart and when PrizePicks moves
  its line). Alerts also fire on passing picks whose fair % rose `movement.alert_min_move`.

## CBB, CFB, tennis + per-league cadence (added 2026-12-18, owner request)
- PrizePicks ids CBB 20, CFB 15, TENNIS 5. PropLine market keys and box-score keys are the same as
  NBA/NFL (YAML anchors in stat_map.yaml/config.yaml; `BOXSCORE_KEYS` aliases). Verified live.
- CBB books post mostly one-sided ladders -> `allow_one_sided: true` (Option A, as EPL).
- Tennis: only "Total Games Won" -> `player_games_won` (Pinnacle posts it; outcome description is the
  player). Grading key `games_w`. Tennis starts slip ("followed by"): `game_match_hours_by_league`.
- `pipeline.refresh(odds_cache=...)`: per-league odds cadence (`league_minutes`, `odds_due`);
  `LeagueConfig.active_minutes` caps tennis at 30. Cached leagues are priced as of their fetch time.
  Leagues with no mapped stat on the board make no request.
- Esports: PropLine esports props come only from DFS apps; free esports APIs found (Cito, KashRock,
  Flash Props) also mirror DFS boards, and Pinnacle's own API closed to the public in 2025.
  Table tennis has no player props. Not supported.
