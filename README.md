# PrizePicks Edge Finder

A private Discord bot for a small group. It compares PrizePicks player-prop lines with sharp
sportsbook odds, removes the bookmaker's margin (the "vig") to get a fair win probability for each
side, and flags picks whose fair probability beats the PrizePicks break-even.

There is **no predictive model and no AI in the math**: every number comes from sportsbook prices.
The bot never calls a pick a "lock". Every reply carries:
*"Odds-based estimates, not guarantees. For entertainment. Play responsibly."*

Leagues: NBA, NFL, NHL, EPL, college basketball (CBB), college football (CFB) and tennis are priced.
- **CBB:** priced mostly from one-sided "N+" ladders (DraftKings, Courtside, Fliff), so these picks
  are tagged *estimated* like EPL and need extra edge. Books only cover a handful of games a day.
- **Tennis:** only "Total Games Won" is priced; Pinnacle posts it. Total Games, Total Sets and Tie
  Breaks are match totals with no player name on the book side, and Break Points Won is posted
  only by DFS apps, so those can't be priced.
- **UFC and boxing:** lines are fetched, but PropLine has no fighter stat props to price them with.
- **Off:** UCL, La Liga and Bundesliga are in `config.yaml` but turned off.
- **Esports and table tennis:** not supported. No free source posts sharp sportsbook prices for
  esports player props (checked 2026-12-18); the free feeds only copy DFS apps' own lines.

## Commands

All commands are slash commands, registered only in your server (`DISCORD_GUILD_ID`).

| Command | What it does |
|---|---|
| `/picks [league] [min_edge]` | Top picks by edge (fair win % minus break-even) |
| `/player <name>` | Every current prop for one player, with fair % and why a prop couldn't be priced |
| `/best [size 2-6] [auto\|power\|flex] [boost] [boost_on]` | Best entry of that size from any sport, with its expected value per $1. `boost:25` applies a +25% PrizePicks promo (to the whole payout, or `boost_on:profit` for winnings only) |
| `/gamelines [winners\|value\|parlay] [league] [legs] [book]` | Sportsbook moneyline/spread/total: each team's fair win %, prices that beat Pinnacle, or the chance a parlay of the likeliest winners all hits |
| `/results [days]` | Track record of everything the bot posted, graded against box scores |
| `/alerts on\|off [min_edge] [channel]` | Post each new pick at or above an edge once (default +3%) |
| `/status` | Data freshness, PropLine requests used today, match rate, grading and alerts |

## How it works

1. **Lines:** PrizePicks' partner API (`partner-api.prizepicks.com`). Standard lines only:
   goblin/demon lines and combos are skipped. Props starting more than 36 hours out are ignored.
2. **Odds:** [PropLine](https://prop-line.com), one request per league per refresh. DFS apps are
   excluded as price sources. Pinnacle has weight 3, other sharp books 2, everything else 1. Books
   that repost the same price feed count as one book. Broken quotes (e.g. -10000) are dropped.
3. **Fair probability:** each book's two-way price is de-vigged with the power method. A book
   posting a nearby line is translated to the PrizePicks line with a Poisson or normal model. The
   exceptions are "longest" props, which are priced only at the exact line. EPL props only have
   one-sided prices, so those use a measured book margin and must clear an extra 3% edge.
4. **Edge:** fair probability minus the lowest PrizePicks break-even (6-Flex, 54.21%).
   `payouts.yaml` holds the payout tables. **Check them against the app**, because PrizePicks
   changes them.
5. **Injuries, lineups and price movement (context, never in the math):** every 30 minutes the bot
   pulls PropLine's free injury reports (ESPN plus the NBA's official report) and starting lineups
   for NBA, NHL and NFL.
   - Players ruled out, or inactive in a confirmed lineup, are dropped.
   - Questionable or doubtful players are flagged and kept out of `/best` and alerts.
   - Picks whose teammate was ruled out in the last 24 hours get a 📰 flag, since lines can lag
     that news.
   - The bot also tracks how each pick's fair % moved over the last 90 minutes (📈/📉). It alerts
     on a passing pick whose fair % rose 3+ points even below the alert edge, the classic "stale
     PrizePicks line" signal.
6. **Grading:** about 4 hours after a game starts, posted picks are graded against PropLine's free
   player game log. A stat exactly on an integer line is a push. No box score after 48 hours is a
   void. A stat the feed doesn't report is marked "ungraded" and is never assumed to be 0.

Each league is refreshed on its own pace: every 10 minutes when one of its games starts within
6 hours, otherwise hourly (tennis at most every 30 minutes, since it plays around the clock). A
league whose board has no priceable stat costs no request. That stays inside PropLine's free 1,000
requests a day. Raw odds snapshots are kept 2 days and
PrizePicks snapshots 7 days. Picks, grades and entries are kept for good.

### `/gamelines`

PrizePicks has no team bets, so this is a separate sportsbook tool. Win chances come from
Pinnacle's moneyline with the vig removed, or from the average of 3+ books when Pinnacle has no
line. "Best price" only considers the books in `gamelines.books`; use `book:` for just yours.
Each call fetches at most one PropLine request per league, cached for 10 minutes. Without
`league:` it skips CBB and tennis (hundreds of games); name them to see them. The parlay view
shows the honest chance that every leg hits. It assumes the games are independent.

## 1. Create the Discord bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. **Bot** tab → **Reset Token** → copy it. This is `DISCORD_TOKEN`. Keep it secret.
3. **OAuth2 → URL Generator**: tick scopes `bot` and `applications.commands`, then bot permissions
   **View Channels**, **Send Messages**, **Embed Links**. Open the generated URL and add the bot to
   your server.
4. In Discord: **User Settings → Advanced → Developer Mode** on. Then right-click your server →
   **Copy Server ID** (this is `DISCORD_GUILD_ID`), and optionally right-click a channel →
   **Copy Channel ID** (`ALERTS_CHANNEL_ID`).

## 2. Get a PropLine API key

Sign up at [prop-line.com](https://prop-line.com) and copy your API key (`PROPLINE_API_KEY`). The
free plan (1,000 requests/day) is enough. If you upgrade, set `propline.plan: hobby` in
`config.yaml` for the higher daily limit.

## 3. Deploy on Railway

Railway builds the `Dockerfile` in this repo automatically, so no Railway config file is needed.
The default restart policy (restart on failure, up to 10 times) suits a bot. By default, Railway
also runs only one copy at a time, so you never get duplicate replies.

1. [railway.com](https://railway.com) → **New Project** → **GitHub repo** → pick this repository →
   **Add variables** (not "Deploy Now"; the bot exits until its variables are set).
2. On the project canvas, click **+ New** and add a **PostgreSQL** database.
3. Open the bot service → **Variables** and add:

   | Variable | Value |
   |---|---|
   | `DISCORD_TOKEN` | from step 1 |
   | `DISCORD_GUILD_ID` | your server ID |
   | `PROPLINE_API_KEY` | from step 2 |
   | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (use your Postgres service's name if you renamed it) |
   | `ALERTS_CHANNEL_ID` | optional; or run `/alerts on` in the channel you want later |

4. Click **Deploy** at the top of the canvas. In the deployment's logs, you should see
   `Synced 6 slash commands to guild …` and then `Refresh done: … priced, … passing` within a
   minute or two.
5. In Discord, run `/status`.

Tables are created on first start. New columns are added automatically on later deploys.

**Cost:** Railway's Hobby plan is $5/month and includes $5 of usage. A bot plus a small Postgres
should fit in or near that. Railway's Free plan can put idle apps to sleep, which would stop a bot,
so use Hobby. PropLine's free plan costs nothing.

## Environment variables

Secrets live only in environment variables. Never commit `.env`. `.env.example` lists every variable.

| Variable | Required | Notes |
|---|---|---|
| `DISCORD_TOKEN` | yes | Bot token |
| `DISCORD_GUILD_ID` | yes | Commands register only here. The bot refuses to start without it |
| `PROPLINE_API_KEY` | yes | Odds and grading |
| `DATABASE_URL` | no | Defaults to SQLite `./edgebot.db`. `postgres://` URLs are converted for psycopg 3 |
| `ALERTS_CHANNEL_ID` | no | If set, alerts start on in this channel |
| `APIFY_TOKEN` | no | Paid PrizePicks fallback. Not enabled |
| `ANTHROPIC_API_KEY` | no | Reserved for a later injury-news summary. Never used in the math |
| `LOG_LEVEL` | no | `INFO` by default |

## Run locally

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e ".[dev]"
cp .env.example .env            # fill in the values
.venv/bin/pytest -q             # tests
.venv/bin/python -m edgebot.bot # the bot
```

Handy CLIs (no Discord needed):

- `python -m edgebot.cli`: the PrizePicks board.
- `python -m edgebot.match_report`: how props matched to sportsbook markets.
- `python -m edgebot.picks_report [--all]`: ranked picks.

Or with Docker: `docker build -t prizepicks-edge . && docker run --env-file .env prizepicks-edge`.

## Configuration files

- `config.yaml`: leagues, book weights, thresholds, polling cadence, grading, alerts, retention.
- `payouts.yaml`: PrizePicks Power/Flex payout multipliers. **Check them in the app.**
- `stat_map.yaml`: PrizePicks stat → PropLine market. Unmatched stats are logged to the
  `unmatched_props` table so the map can grow.

## Troubleshooting

When a data source fails, the bot says so in `/status` instead of crashing.

- **PrizePicks "HTTP 429":** rate limited. The bot waits and keeps the last good board.
  Refreshes are at least 10 minutes apart, with 6 s between leagues.
- **PrizePicks "blocked by captcha":** `api.prizepicks.com` is behind a bot check. The bot uses the
  partner API first. If the partner API also starts failing from Railway's servers, `/status`
  will show it.
- **PropLine "daily quota guard":** the bot stops non-essential odds calls when 10% of the day's
  requests are left. The quota resets daily.
- **Commands don't appear:** check `DISCORD_GUILD_ID` and that the bot was invited with the
  `applications.commands` scope.

## Notes

- Fair probabilities are estimates from betting markets. Even a real +3% edge loses often, and
  results over a few dozen picks are mostly noise.
- `/results` settles `/best` entries the way PrizePicks rules read to us. A pushed or void leg
  drops the entry a size, and fewer than 2 legs refunds. The app's rules are the official ones.
- Planned, not built: an AI injury-news summary (display only, never changes the math) and
  closing-line-value tracking.
