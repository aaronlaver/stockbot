# stockbot

Pulls market news from Alpaca, has an LLM score each article per ticker, then measures what
each stock actually did afterward. The point of this version is to answer one question with
data before any money is involved: **do the scores predict anything?**

```
Alpaca news (REST backfill or live websocket)
        |
        v
  articles + article_symbols        (Postgres)
        |
        v
  LLM scoring, structured output    -> scores, score_jobs
        |
        v
  Alpaca price bars                 -> forward_returns (1h, eod, 1d, 5d vs SPY)
        |
        v
  stockbot report                   (does sentiment line up with excess returns?)
```

## Setup with Docker

One compose project runs everything: PostGIS, a one-shot migration step, the live news
stream, and the scheduler.

```bash
cp .env.example .env
sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" .env
# fill in the Alpaca and OpenAI keys in .env
docker compose up -d --build
docker compose logs -f
```

| service | what it does |
|---|---|
| `postgis` | PostGIS 17, data in `/home/geoace/pg_data`, port 5434 on localhost only |
| `agent` | every active profile's trading passes, plus the daily briefing |
| `web` | dashboard at http://localhost:8050 |
| `migrate` | waits for the database to be healthy, applies migrations, exits |
| `stream` | live news websocket, stores and scores articles as they arrive |
| `scheduler` | every 15 minutes: fills ingest gaps, retries failed scores, computes forward returns |

`DATABASE_URL` is built from the `POSTGRES_*` values in `.env`, so the password lives in one
place. `stream` and `scheduler` can safely run side by side: each article is claimed before
it's sent to the LLM, so nothing gets scored (or billed) twice.

Database files live in `/home/geoace/pg_data` (set `PGDATA_DIR` in `.env` to change it), so
they survive rebuilds, `docker compose down`, and renaming this folder. To keep the database
after retiring stockbot, keep the `postgis` service and remove the rest.

**Running commands**

```bash
docker compose run --rm scheduler stockbot status
docker compose run --rm scheduler stockbot backfill --days 30
docker compose run --rm scheduler stockbot report --horizon 1d --relevance primary
docker compose run --rm scheduler stockbot report --horizon 1d --csv exports/1d.csv   # lands in ./exports
```

**Updating** after code changes: `docker compose up -d --build`. Migrations run automatically.

**Backups**: `scripts/backup.sh` writes a compressed `pg_dump` to `backups/` and keeps the
last 14. Run it nightly from cron, and point your off-machine backup at that folder.

## Profiles: strategies side by side

Up to three strategies run at once, each on **its own Alpaca paper account**, so cash,
positions, and results never mix, even when two profiles hold the same stock. Alpaca allows
3 paper accounts per login. Start each with the same balance (for example $200).

Profiles are defined in `profiles.toml` (schedule, limits, model, budget, options). Keys go in
`.env` under the names each profile lists. A profile trades only when it's `enabled = true`
**and** its keys are set. Edits to `profiles.toml` are picked up within a minute.

| Profile | Strategy | How it decides |
|---|---|---|
| `claude` (on) | Claude analyst | Reads the raw news itself (no sentiment scores), plus price confirmation (today, 5-day and 20-day moves vs SPY, volume vs normal, distance from the 50-day average, volatility), market mood, upcoming earnings, its positions and why it bought them, and a report card of its own past calls vs SPY. Looks for news-driven drift that price and volume confirm. |
| `rules` (off) | Inherited rules | Buys on news scored +4 or +5, sells holdings on -4 or -5. No AI decisions. Rotates out its weakest holding when a strong buy has no cash, uses a trailing stop on winners, and runs a morning review of overnight news. |
| `oneday` (off) | Rules, one-day hold | Same picks as Rules, but every holding is sold at the next morning's open and the day starts with fresh cash. An experiment: does recycling daily beat holding for the multi-day drift? Something sold at the open is only bought back on news newer than its original buy. Uses the expert slot's paper account. |
| `expert` (off) | Custom | Empty slot in `agent/strategies/custom.py` for an expert's decision rules. |

```bash
docker compose run --rm agent stockbot profiles                   # who's active
docker compose run --rm agent stockbot agent trade --profile claude  # one pass now (market must be open)
docker compose run --rm agent stockbot agent premarket --profile rules  # morning review now
docker compose run --rm agent stockbot agent guard --profile rules      # stop check now
docker compose run --rm agent stockbot agent briefing             # write the daily briefing now
docker compose run --rm agent stockbot earnings                   # refresh the earnings calendar now
```

**Every trading pass, for every profile:**

1. Guards: paper account only (profile accounts always use Alpaca's paper endpoint), market open.
2. Code-enforced exits, per profile: stop-loss (8% for Claude), trailing stop (Rules: armed at
   +10%, sells 5% off the high), the morning review's exits, and maximum hold (20 trading days).
3. The strategy proposes trades.
4. `agent/risk.py` applies the profile's hard limits:
   - Long only. Every trade must cite a real article about that stock.
   - Size caps per order (10%) and per stock (20%), and a 5% cash reserve.
   - Buy caps per pass and per day. Sells never count toward them, so selling never crowds out buying.
   - No same-day reversals.
   - Buys must be in the liquid candidate list (Claude profile).
   - No buys within 2 trading days of an earnings report.
5. Orders are placed, and every decision, placed or blocked, is recorded with its reason, its
   source article, and the stock and SPY prices at that moment (for the report card).

**News window.** The first pass of each day looks back to the previous pass (up to 96 hours),
so after-hours, overnight, and weekend news is never skipped.

**Rotation (Rules).** Sells happen only when they're needed. When a +4/+5 buy has no cash
behind it, the weakest holding is sold to fund it: no +3 or better story in the last 2 trading
days, and either lagging SPY over 3 trading days or held 5+ days with no fresh good news. The
weakest news goes first, then the one lagging SPY most. The buy must score higher than that
holding's latest news. At most one rotation per pass and 20% of account value per day. The buy
waits for the sale to fill (up to 30 seconds) and is capped by the cash actually available.

**Downtrend rule (Claude analyst).** While SPY is below its 50-day average, Claude may still buy,
but at most once per pass, at half its usual size, and only a stock beating SPY over the last 5
days. Enforced in code even if the model proposes more.

**Whole shares.** When Alpaca won't sell a stock in fractions, buys use as many whole shares as the
budget covers (with 1% headroom for the fill price), and skip it only if one share costs more.

**Selling at the open (`sell_at_open`).** At 9:20 to 9:28 ET every holding is queued to sell at
9:30. Whole-share positions go into the opening auction; Alpaca only accepts fractional shares as
day orders, so those are market orders that fill as trading starts. These sales don't count
toward the trade caps. `max_hold_days = 1` is the backup: anything the open sale missed is sold at
the first pass. Two enabled profiles can't share one Alpaca account; the second is turned off.

**Deal news (Rules).** Every score has a category (earnings, guidance, analyst rating,
acquisition target, acquirer, other merger news, stock offering, capital markets, contract or
partnership, product, legal or regulatory, management, market or sector, other). Rules uses it:
- No buys of a company with a takeover offer in the last 30 days. Its price has already jumped
  toward the offer. Buying the acquirer is still allowed.
- A holding that becomes a takeover target (new-style scores only) is sold at the next pass, taking the jump instead of
  holding for the small spread until the deal closes.
- No buys for 3 trading days after a company announces a stock offering (dilution).
Each is a setting in the Settings tab. Scores from before categories were split (prompt v2) used
one merger category for both sides; a strongly positive one (+4/+5) counts as the target.

**Morning review (Rules)** at 9:00 AM ET checks every holding for overnight news since the last
close, its pre-market gap, and earnings today or tomorrow. Exit at open: overnight news of -4
or worse, or a gap down of 5%+ with negative news. Watch: a gap with no news behind it (those
tend to recover), negative news, or earnings. The first pass sells the exits. The dashboard shows
the review, and it notes when SPY is down enough pre-market to pause buys at the open.

**Free-fall protection (all profiles).**
- Buys and rotation pause while SPY is down 3%+ today, or the profile's account is down 5%+
  today. Sells, stop-losses, and trailing stops keep working. The pause lifts by itself once the
  drop recovers past the limit, and resets the next day. A dashboard banner says when it's on.
- Stops are checked every 15 minutes between passes (9:45 to 3:55 ET), not only on the three
  passes, so a fast drop is acted on within minutes. No AI, no buys. Needs a stop-loss or
  trailing stop set.
- Exchange-wide trading halts: orders placed during a halt wait or are rejected, and buys after a
  sale that didn't fill are skipped and logged.

**Earnings calendar.** With `ALPHAVANTAGE_API_KEY` set, upcoming report dates are pulled from
Alpha Vantage once a day (one call, free tier). Without it, earnings blackouts are off.

**Daily briefing** at 4:20 PM ET covers every active profile against SPY in plain English.

**Spend.** Every LLM call is logged with its profile, tokens, and cost. Each Claude-driven
profile has its own monthly budget in `profiles.toml`, and `AGENT_MONTHLY_BUDGET_USD` caps all
agent and briefing spend together. Scoring is tracked separately. The dashboard shows all three.

**Settings tab** (`/settings`): every profile's limits are editable in the browser: on/off,
pass times, trade caps, order and stock size caps, cash reserve, stop-loss, trailing stop, max
days held, stop-check interval, free-fall pause limits, earnings blackout, morning review, the
Claude profile's AI budget, and the rules profile's score thresholds, buy size, and rotation. `profiles.toml` holds the defaults; dashboard changes are stored in the database and
override it, take effect at the next pass, and are listed in a change history so results can be
read against the rules in force at the time. "Reset to profiles.toml" removes a profile's
overrides. API key names, strategy, and model stay in the file. Set `WEB_PASSWORD`, since this
page controls how the bots trade.

**Exclude list** (`/exclude` on the dashboard): companies no profile will buy, whatever the
news says. Add or remove a ticker with an optional note. Enforced in `agent/risk.py` before any
order goes out, and excluded names are dropped from what the strategies consider. A profile that
already holds an excluded stock can still sell it.

**Live money (optional).** Your real Alpaca account, kept apart from the paper profiles:
- It has no strategy of its own. It runs one paper profile's strategy and settings on its own money
  (pick which in Settings → Live money). It doesn't copy that profile's trades. Switching keeps
  current holdings unless you tick "Sell everything when switching" and type SELL.
- It starts paused. Resuming takes typing LIVE, needs WEB_PASSWORD set, and resets the loss limit to
  the account value at that moment. Paused means nothing runs at all, stops included, and pausing
  cancels open orders. "Sell everything and pause" is the emergency exit.
- Locks and caps live in `.env`, never the browser: `LIVE_TRADING=true` is required for any order,
  `LIVE_MAX_ORDER_USD` and `LIVE_MAX_DAILY_BUY_USD` cap buys in dollars on top of the followed
  profile's percentages, and it pauses itself after losing `LIVE_MAX_LOSS_USD` or
  `LIVE_MAX_LOSS_PCT`, after 3 failed orders in a row, or if Alpaca says the account isn't active.
  It won't buy (sells continue) while shorting is on, the margin multiplier isn't 1, or no articles
  have arrived for 45 minutes during market hours.
- Only the live slot, with the `LIVE_` keys, ever reaches Alpaca's real-money endpoint; every paper
  profile is hard-wired to paper, and a paper profile pointed at a real account refuses to trade.
- Colors: live pages are blue with a "Live money" strip, paper pages are amber, and a paused live
  account is grey and striped. A chip in the header shows the live account's state on every page.
- From the shell: `docker compose run --rm agent stockbot live status`, or `... stockbot live pause`.

**Compare page** (`/compare`) charts each profile's return against SPY buy-and-hold on the same
axes, with a scoreboard: value, today, period return, edge over SPY, trades, blocked trades, and
AI cost. A strategy has to beat the SPY line to be worth running.

## Dashboard

Open http://localhost:8050 on the machine running the containers. It refreshes every minute and shows:

- **Account**: value and today's change; all-time gain/loss (account value minus what you've
  deposited, or minus the starting balance on a paper account); gain/loss on what you hold now;
  cash. A badge shows paper vs. live money and whether the market is open.
- **Leaderboard**: your holdings with the biggest gains and losses, plus today's move.
- **Holdings**: shares, average cost, price, value, and gain/loss for each position.
- **Recent moves**: the last 50 orders. Orders the bot places show the reason, the sentiment
  score, and a link to the article behind them. Anything you trade by hand shows as manual.
- **News on your holdings**: scored articles about things you own from the last week, each
  linked to the source article with the model's one-line reasoning.
- **Strongest signals**: the most positive and negative primary news from the last 48 hours.
- **Bot health**: article counts, when the last article arrived and was scored, and warnings
  if the stream looks stalled or scoring is failing.

The **Logs** tab shows log lines from every container (stream, scheduler, web), newest first,
with filters for level, service, and text. Errors are highlighted with the traceback behind a
"Details" toggle, and the tab shows a red count when there have been errors in the last 24
hours. Logs are kept 14 days (`LOG_RETENTION_DAYS`). Full output is still in
`docker compose logs`.

The port is bound to localhost. To reach it from another machine, use an SSH tunnel
(`ssh -L 8050:localhost:8050 you@host`) rather than opening the port. Set `WEB_PASSWORD` in
`.env` to require a password as well.

## Setup without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # uncomment the 127.0.0.1:5434 DATABASE_URL line
stockbot init-db
```

Paper-trading Alpaca keys are fine. News and IEX price data are included with a free account.

## Daily use (commands)

```bash
stockbot backfill --days 30          # seed history (one request per day of news)
stockbot score --limit 500           # LLM scores, oldest first
stockbot evaluate                    # forward returns once the market data exists
stockbot report --horizon 1d
stockbot report --horizon 1d --relevance primary --novelty new --csv exports/1d.csv
stockbot status
```

Without Docker, `stockbot loop` runs a full cycle every 15 minutes (or use `stockbot run`
from cron). Each cycle ingests anything new since the last article, scores it, and fills in
any forward returns that are now knowable. The live websocket scores articles as they arrive:

```bash
stockbot stream                      # all symbols
stockbot stream --symbols AAPL,NVDA --no-score
```

## How it works

**Ingest** (`ingest/news.py`). Alpaca's news feed already tags ticker symbols, so there is no
scraping or regex. Benzinga also covers European and Asian companies (VOW3, 005930, 8058...).
Those are stored but skipped for scoring, evaluation, and trading, using a list of tradable US
listings that the scheduler refreshes from Alpaca once a day (`stockbot assets` to force it). Articles are upserted by Alpaca's ID, and later edits from Alpaca replace
the stored copy. HTML is stripped to plain text.

**Scoring** (`scoring/`). Works with Claude, OpenAI, or Mistral (`SCORER_PROVIDER` in `.env`,
default Claude Haiku 5.5). Every provider uses its native structured-output mode against the
same Pydantic schema, so the model can only return valid fields. No `eval`, no bracket
repair. Article text is capped at `MAX_CONTENT_CHARS` (4,000 by default), which keeps the
headline and lead paragraphs and cuts cost by more than half. The article is passed as escaped JSON and the
system prompt tells the model to treat it as untrusted data. Per symbol it returns:

| field | values |
|---|---|
| sentiment | -5 to 5, expected effect over the next 1 to 5 trading days |
| relevance | primary, secondary, passing |
| event_type | earnings, guidance, analyst_rating, merger_acquisition, product, legal_regulatory, management, capital_markets, macro, other |
| novelty | new, update, rehash |
| confidence | 0 to 1 |
| rationale | one or two sentences |

Each article gets a `score_jobs` row per prompt version with status `done`, `failed`, or
`skipped`. Failures retry on later runs up to `MAX_SCORE_ATTEMPTS`. Articles tagging more than
`MAX_SYMBOLS_PER_ARTICLE` tickers are skipped as market roundups. Model output for tickers that
weren't asked about is dropped.

**Evaluation** (`evaluation/forward_returns.py`). Entry is what a bot could actually have done:
news during market hours enters at the open of the next 1-minute bar; news outside market hours
enters at the next session's open (so overnight gaps you couldn't trade aren't counted). Exits
at 1 hour, end of day, next day close, and 5th day close. SPY is entered and exited at the same
times, and `excess_ret` is the difference. A horizon is only written once it's fully in the
past, so the scheduler fills them in over the following week.

**Report** (`evaluation/report.py`). Buckets sentiment and shows count, mean and median excess
return, standard error, hit rate, the Spearman rank correlation, and the strong-positive minus
strong-negative spread. Filter by relevance, novelty, confidence, or prompt version.

### Reading the report

- A real signal shows mean excess return rising from the negative buckets to the positive ones,
  with the spread larger than about two standard errors on each end.
- Spearman correlations around 0.02 to 0.05 are normal for anything real in markets. A large
  number on a small sample is almost always noise.
- Under a few hundred pairs per horizon, don't conclude anything.
- If nothing shows up at 1d or 5d but something shows up at 1h, the information is being priced
  in quickly, and speed (the websocket) matters more than the prompt.

## Changing the prompt

Bump `PROMPT_VERSION` in `scoring/schema.py` whenever the prompt or schema changes. The new
version scores new articles only; articles an earlier version already scored keep that score, so
a prompt change doesn't rescore (and pay for) the whole history. `stockbot report --prompt-version v3`
shows one version's results.

## Schema changes

```bash
# edit src/stockbot/db/models.py, then:
alembic revision --autogenerate -m "describe the change"
stockbot init-db
```

## Tests

```bash
pytest
```

Tests use SQLite and fake news, scorer, and price sources, so they need no keys or network.
The evaluation tests cover entry timing, weekends, the Christmas holiday, late-session news,
and data that isn't ready yet.

## Costs and limits

- Rough scoring cost at ~1,000 articles a day (December 2026 list prices): Claude Haiku 5.5
  about $15/month, Mistral Small 4 about $20, GPT-5.4 nano about $30. Check the article count
  in Bot health after a day for your real volume.
- To switch providers, change `SCORER_PROVIDER` (and the matching key) and restart. Each score
  records the model that made it, so data from different models stays separable.
- To compare models fairly, bump `PROMPT_VERSION` when you switch, let the new one collect for a
  few weeks, and compare periods with `stockbot report --prompt-version`.
- Alpaca's free market data plan is rate limited. The client backs off on rate-limit errors,
  and the evaluator caches bars within a run.
- IEX data covers a slice of total volume. Fine for measuring direction; switch
  `ALPACA_DATA_FEED=sip` if you get a paid data plan.

## Roadmap

1. Collect a few weeks of data and read the report. **Stop here if there's no signal.**
2. Strategy module: turn scores into target positions with explicit rules.
3. Risk module: cash-account limits (settled funds only, no shorting), max position size,
   daily loss stop, kill switch.
4. Paper trading through Alpaca's trading API, with every order and fill logged.
5. Live trading only after paper results match the backtest.
