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

Two compose projects: a standalone PostGIS database in `deploy/postgis/` (its own volume and
network, nothing shared with other databases on the machine) and the app in the repo root.

**1. Database** (once)

```bash
cd deploy/postgis
cp .env.example .env
sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 24)/" .env
docker compose up -d
docker compose ps                 # wait for "healthy"
```

Data lives in the named volume `stockbot_pgdata`, so it survives container rebuilds and
`docker compose down`. Only `docker compose down -v` deletes it. Port 5434 is published on
127.0.0.1 only, for psql, QGIS, or DBeaver on this machine.

**2. App**

```bash
cd ../..
cp .env.example .env
# Fill in Alpaca and OpenAI keys, and copy the POSTGRES_PASSWORD from
# deploy/postgis/.env into DATABASE_URL (host stays stockbot-postgis)
docker compose up -d --build
docker compose logs -f
```

That starts three containers:

| service | what it does |
|---|---|
| `migrate` | waits for the database, applies migrations, exits |
| `stream` | live news websocket, stores and scores articles as they arrive |
| `scheduler` | every 15 minutes: fills ingest gaps, retries failed scores, computes forward returns |

`stream` and `scheduler` can safely run side by side. Each article is claimed before it's sent
to the LLM, so nothing gets scored (or billed) twice.

**Running commands**

```bash
docker compose run --rm scheduler stockbot status
docker compose run --rm scheduler stockbot backfill --days 30
docker compose run --rm scheduler stockbot report --horizon 1d --relevance primary
docker compose run --rm scheduler stockbot report --horizon 1d --csv exports/1d.csv   # lands in ./exports
```

**Updating** after code changes: `docker compose up -d --build`. Migrations run automatically.

**Backups**: `deploy/postgis/backup.sh` writes a compressed `pg_dump` to
`deploy/postgis/backups/` and keeps the last 14. Run it nightly from cron, and point your
regular off-machine backup at that folder.

## Setup without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # use the 127.0.0.1:5434 DATABASE_URL line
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
scraping or regex. Articles are upserted by Alpaca's ID, and later edits from Alpaca replace
the stored copy. HTML is stripped to plain text.

**Scoring** (`scoring/`). Uses OpenAI structured outputs against a Pydantic schema at
temperature 0. No `eval`, no bracket repair. The article is passed as escaped JSON and the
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

Bump `PROMPT_VERSION` in `scoring/schema.py` whenever the prompt or schema changes. Every
article becomes eligible for scoring again under the new version, old scores are kept, and
`stockbot report --prompt-version v2` compares versions on the same articles.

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

- Scoring with `gpt-4o-mini` runs roughly a few hundredths of a cent per article. A busy news
  day across all tickers is around a thousand articles. Restrict with `--symbols` if needed.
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
