from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Optional

import typer
from sqlalchemy import func, select

from stockbot.config import Settings, get_settings
from stockbot.db import Article, ForwardReturn, Score, ScoreJob, migrate, session_scope
from stockbot.timeutil import ensure_utc, utcnow

app = typer.Typer(help="stockbot: news in, scores out, and proof of whether the scores mean anything.")
log = logging.getLogger("stockbot")


def _setup(settings: Settings, service: str = "cli") -> None:
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore", "urllib3", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    from stockbot.dblog import DatabaseLogHandler

    root = logging.getLogger()
    if not any(isinstance(h, DatabaseLogHandler) for h in root.handlers):
        root.addHandler(DatabaseLogHandler(settings.database_url, service, settings.db_log_level.upper()))


def _symbols(value: Optional[str]) -> list[str] | None:
    if not value:
        return None
    return [s.strip().upper() for s in value.split(",") if s.strip()]


def _parse_date(value: str) -> datetime:
    return ensure_utc(datetime.fromisoformat(value))


def _news_source(s: Settings):
    from stockbot.ingest import AlpacaNewsSource

    s.require_alpaca()
    return AlpacaNewsSource(s.alpaca_api_key, s.alpaca_secret_key)


def _scorer(s: Settings):
    from stockbot.scoring import make_scorer

    scorer = make_scorer(s)
    log.info("scoring with %s / %s", scorer.provider, scorer.model_name)
    return scorer


def _prices(s: Settings):
    from stockbot.evaluation import AlpacaPriceSource

    s.require_alpaca()
    return AlpacaPriceSource(s.alpaca_api_key, s.alpaca_secret_key, feed=s.alpaca_data_feed)


def _ingest_range(s: Settings, start: datetime, end: datetime, symbols: list[str] | None) -> tuple[int, int]:
    from stockbot.ingest import upsert_articles

    source = _news_source(s)
    total_new = total_upd = 0
    cursor = start
    while cursor < end:  # one day per request keeps responses and failures small
        chunk_end = min(cursor + timedelta(days=1), end)
        items = source.fetch(cursor, chunk_end, symbols)
        with session_scope(s.database_url) as session:
            new, upd = upsert_articles(session, items)
        total_new += new
        total_upd += upd
        cursor = chunk_end
    return total_new, total_upd


@app.command("init-db")
def init_db() -> None:
    """Create or upgrade the database schema."""
    s = get_settings()
    _setup(s, "migrate")
    migrate(s.database_url)
    typer.echo("Database is at the latest schema.")


@app.command()
def backfill(
    days: Annotated[int, typer.Option(help="How many days back from now")] = 3,
    start: Annotated[Optional[str], typer.Option(help="ISO start, overrides --days")] = None,
    end: Annotated[Optional[str], typer.Option(help="ISO end, default now")] = None,
    symbols: Annotated[Optional[str], typer.Option(help="Comma-separated tickers, default all")] = None,
) -> None:
    """Pull historical news from Alpaca into the database."""
    s = get_settings()
    _setup(s)
    end_dt = _parse_date(end) if end else utcnow()
    start_dt = _parse_date(start) if start else end_dt - timedelta(days=days)
    new, upd = _ingest_range(s, start_dt, end_dt, _symbols(symbols))
    typer.echo(f"Articles: {new} new, {upd} updated.")


@app.command()
def score(limit: Annotated[int, typer.Option(help="Max articles this run")] = 100) -> None:
    """Score articles that haven't been scored (or failed and can retry)."""
    from stockbot.scoring import run_scoring

    s = get_settings()
    _setup(s)
    scorer = _scorer(s)
    with session_scope(s.database_url) as session:
        stats = run_scoring(session, scorer, s.max_symbols_per_article, s.max_score_attempts, limit)
    typer.echo(f"Scored {stats.scored}, failed {stats.failed}, skipped {stats.skipped}.")


@app.command()
def evaluate(limit: Annotated[int, typer.Option(help="Max article/symbol pairs this run")] = 500) -> None:
    """Fill in forward returns for scored articles once the market data exists."""
    from stockbot.evaluation import run_evaluation

    s = get_settings()
    _setup(s)
    prices = _prices(s)
    with session_scope(s.database_url) as session:
        n = run_evaluation(session, prices, s.benchmark_symbol, limit)
    typer.echo(f"Wrote {n} forward-return rows.")


@app.command()
def report(
    horizon: Annotated[str, typer.Option(help="1h, eod, 1d, or 5d")] = "1d",
    relevance: Annotated[Optional[str], typer.Option(help="e.g. primary or primary,secondary")] = None,
    novelty: Annotated[Optional[str], typer.Option(help="e.g. new or new,update")] = None,
    min_confidence: Annotated[float, typer.Option()] = 0.0,
    prompt_version: Annotated[Optional[str], typer.Option()] = None,
    csv: Annotated[Optional[Path], typer.Option(help="Also write the joined rows to this CSV")] = None,
) -> None:
    """Show whether sentiment scores line up with what stocks did next."""
    from stockbot.evaluation import build_report, export_csv, format_report, load_rows

    s = get_settings()
    _setup(s)
    rel = relevance.split(",") if relevance else None
    nov = novelty.split(",") if novelty else None
    with session_scope(s.database_url) as session:
        rows = load_rows(session, horizon, prompt_version, rel, nov, min_confidence)
    filters = {k: v for k, v in
               {"relevance": rel, "novelty": nov, "min_confidence": min_confidence or None,
                "prompt_version": prompt_version}.items() if v}
    typer.echo(format_report(build_report(rows, horizon, filters)))
    if csv:
        export_csv(rows, csv)
        typer.echo(f"\nWrote {len(rows)} rows to {csv}")


@app.command()
def run(
    first_run_days: Annotated[int, typer.Option(help="Backfill window when the DB is empty")] = 3,
    score_limit: Annotated[int, typer.Option()] = 200,
    eval_limit: Annotated[int, typer.Option()] = 500,
) -> None:
    """One full cycle: ingest new news, score it, evaluate. Safe to run from cron."""
    s = get_settings()
    _setup(s, "scheduler")
    _cycle(s, first_run_days, score_limit, eval_limit)


@app.command()
def loop(
    interval: Annotated[int, typer.Option(help="Seconds between cycle starts")] = 900,
    first_run_days: Annotated[int, typer.Option(help="Backfill window when the DB is empty")] = 3,
    score_limit: Annotated[int, typer.Option()] = 200,
    eval_limit: Annotated[int, typer.Option()] = 500,
) -> None:
    """Run a full cycle every --interval seconds, forever. A failed cycle is logged, not fatal."""
    import signal
    import threading

    s = get_settings()
    _setup(s, "scheduler")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    log.info("loop starting, interval %ss", interval)
    while not stop.is_set():
        started = time.monotonic()
        try:
            _cycle(s, first_run_days, score_limit, eval_limit)
        except Exception:
            log.exception("cycle failed; will retry next interval")
        stop.wait(max(0.0, interval - (time.monotonic() - started)))
    log.info("loop stopped")


@app.command("wait-db")
def wait_db(timeout: Annotated[int, typer.Option(help="Seconds to keep trying")] = 120) -> None:
    """Block until the database accepts connections (used at container start)."""
    from sqlalchemy import text

    from stockbot.db import get_engine

    s = get_settings()
    _setup(s)
    deadline = time.monotonic() + timeout
    while True:
        try:
            with get_engine(s.database_url).connect() as conn:
                conn.execute(text("select 1"))
            typer.echo("Database is reachable.")
            return
        except Exception as e:
            if time.monotonic() > deadline:
                typer.echo(f"Database not reachable after {timeout}s: {str(e).splitlines()[0]}", err=True)
                raise typer.Exit(1)
            log.info("waiting for database: %s", str(e).splitlines()[0])
            time.sleep(2)


def _cycle(s: Settings, first_run_days: int, score_limit: int, eval_limit: int) -> None:
    from stockbot.evaluation import run_evaluation
    from stockbot.ingest import latest_article_time
    from stockbot.scoring import run_scoring

    now = utcnow()
    with session_scope(s.database_url) as session:
        latest = latest_article_time(session)
    # Overlap by an hour so articles Alpaca publishes late or updates are picked up
    start = latest - timedelta(hours=1) if latest else now - timedelta(days=first_run_days)
    new, upd = _ingest_range(s, start, now, None)
    log.info("ingest: %d new, %d updated", new, upd)

    with session_scope(s.database_url) as session:
        stats = run_scoring(session, _scorer(s), s.max_symbols_per_article, s.max_score_attempts, score_limit)
    log.info(
        "score: %d scored, %d failed, %d skipped, %d handled by another process",
        stats.scored, stats.failed, stats.skipped, stats.busy,
    )

    with session_scope(s.database_url) as session:
        n = run_evaluation(session, _prices(s), s.benchmark_symbol, eval_limit)
    log.info("evaluate: %d forward-return rows written", n)

    from stockbot.dblog import prune_logs

    pruned = prune_logs(s.database_url, s.log_retention_days)
    if pruned:
        log.info("pruned %d log lines older than %d days", pruned, s.log_retention_days)


@app.command()
def stream(
    symbols: Annotated[Optional[str], typer.Option(help="Comma-separated tickers, default all")] = None,
    score_live: Annotated[bool, typer.Option("--score/--no-score", help="Score each article on arrival")] = True,
) -> None:
    """Listen to Alpaca's real-time news websocket and store (and optionally score) articles."""
    from stockbot.ingest import upsert_articles
    from stockbot.scoring import score_article

    s = get_settings()
    _setup(s, "stream")
    source = _news_source(s)
    scorer = _scorer(s) if score_live else None

    def on_item(item) -> None:
        with session_scope(s.database_url) as session:
            new, _ = upsert_articles(session, [item])
            session.commit()
            log.info("news %s [%s] %s", item.id, ",".join(item.symbols), item.headline[:100])
            if scorer and new:
                article = session.get(Article, item.id)
                score_article(
                    session, article, scorer, s.max_symbols_per_article, max_attempts=s.max_score_attempts
                )

    source.stream(on_item, _symbols(symbols) or ["*"])


@app.command()
def web(
    host: Annotated[str, typer.Option()] = "0.0.0.0",
    port: Annotated[int, typer.Option()] = 8000,
) -> None:
    """Serve the dashboard."""
    import uvicorn

    from stockbot.web.app import create_app

    s = get_settings()
    _setup(s, "web")
    uvicorn.run(create_app(s), host=host, port=port, log_level=s.log_level.lower())


def _agent_parts(s: Settings):
    from stockbot.agent import ClaudeAgentLLM
    from stockbot.broker import AlpacaBroker

    if not s.anthropic_api_key:
        raise RuntimeError("ANTHROPIC_API_KEY must be set for the agent")
    llm = ClaudeAgentLLM(s.anthropic_api_key, s.agent_model)
    broker = (
        AlpacaBroker(s.alpaca_api_key, s.alpaca_secret_key, paper=s.alpaca_paper)
        if s.alpaca_api_key and s.alpaca_secret_key
        else None
    )
    return llm, broker


@app.command("agent")
def agent_once(
    kind: Annotated[str, typer.Argument(help="trade or briefing")] = "trade",
) -> None:
    """Run one agent pass right now (outside the schedule). Trades only if the market is open."""
    from stockbot.agent import execute

    if kind not in ("trade", "briefing"):
        raise typer.BadParameter("kind must be trade or briefing")
    s = get_settings()
    _setup(s, "agent")
    llm, broker = _agent_parts(s)
    with session_scope(s.database_url) as session:
        run = execute(session, s, broker, llm, kind, f"manual-{utcnow():%Y%m%d-%H%M%S}")
        typer.echo(f"{run.status}: {run.summary}  (cost ${run.cost_usd:.4f})")
        if kind == "briefing" and run.detail:
            typer.echo("\n" + run.detail.get("body", ""))


@app.command("agent-loop")
def agent_loop(
    check_every: Annotated[int, typer.Option(help="Seconds between schedule checks")] = 60,
) -> None:
    """Run the agent on its schedule (AGENT_TRADE_TIMES, AGENT_BRIEFING_TIME), forever."""
    import signal
    import threading

    from stockbot.agent import done_slots, due_slots, execute
    from stockbot.timeutil import NY

    s = get_settings()
    _setup(s, "agent")
    if not s.agent_enabled:
        log.info("AGENT_ENABLED is false; agent is idle")
    llm, broker = _agent_parts(s)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("agent scheduled: trades at %s, briefing at %s (New York), model %s, budget $%.2f/month",
             s.agent_trade_times, s.agent_briefing_time, s.agent_model, s.agent_monthly_budget_usd)

    trading_days: dict = {}
    while not stop.is_set():
        if s.agent_enabled:
            try:
                now = utcnow()
                day = now.astimezone(NY).date()
                if day not in trading_days:
                    trading_days.clear()
                    trading_days[day] = broker.is_trading_day(day) if broker else day.weekday() < 5
                with session_scope(s.database_url) as session:
                    for kind, slot in due_slots(now, s, trading_days[day], done_slots(session, day)):
                        execute(session, s, broker, llm, kind, slot)
            except Exception:
                log.exception("agent schedule check failed")
        stop.wait(check_every)
    log.info("agent stopped")


@app.command()
def status() -> None:
    """Counts of what's in the database."""
    s = get_settings()
    _setup(s)
    with session_scope(s.database_url) as session:
        articles = session.scalar(select(func.count()).select_from(Article))
        latest = session.scalar(select(func.max(Article.created_at)))
        jobs = dict(session.execute(select(ScoreJob.status, func.count()).group_by(ScoreJob.status)).all())
        scores = session.scalar(select(func.count()).select_from(Score))
        fwd = dict(
            session.execute(
                select(ForwardReturn.horizon, func.count())
                .where(ForwardReturn.status == "ok")
                .group_by(ForwardReturn.horizon)
            ).all()
        )
    typer.echo(f"Articles: {articles} (latest {latest})")
    typer.echo(f"Score jobs: {jobs or 'none'}")
    typer.echo(f"Symbol scores: {scores}")
    typer.echo(f"Forward returns (ok): {fwd or 'none'}")


if __name__ == "__main__":
    app()
