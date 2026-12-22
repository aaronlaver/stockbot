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
    from stockbot import assets

    now = utcnow()
    with session_scope(s.database_url) as session:
        assets.refresh_if_stale(session, s.alpaca_api_key, s.alpaca_secret_key, now)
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

    import os
    import threading

    from stockbot.ingest.watchdog import STALL_MINUTES, stalled

    started = utcnow()
    last_seen = {"at": started}

    def watchdog() -> None:
        """A websocket can go quiet without disconnecting. If nothing arrives for a while during
        market hours, exit so Docker restarts the container with a fresh connection."""
        while True:
            threading.Event().wait(60)
            now = utcnow()
            if stalled(last_seen["at"], started, now):
                log.warning("no news for %d+ minutes during market hours; restarting the stream", STALL_MINUTES)
                logging.shutdown()
                os._exit(3)

    threading.Thread(target=watchdog, daemon=True, name="stream-watchdog").start()

    def on_item(item) -> None:
        last_seen["at"] = utcnow()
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


def _spy_day_pct(s: Settings, market) -> float | None:
    if market is None:
        return None
    try:
        snap = market.snapshots([s.benchmark_symbol]).get(s.benchmark_symbol)
        return snap.price / snap.prev_close - 1 if snap and snap.prev_close else None
    except Exception:
        return None


def _run_trade_job(session, s: Settings, p, market, now=None, **mode):
    from stockbot.agent import RunResult, run_trade
    from stockbot.agent.service import profile_broker, strategy_for

    broker = profile_broker(p)
    if broker is None:
        return lambda: RunResult("skipped", f"No Alpaca keys for profile {p.id} ({p.alpaca_key_env}).")
    return lambda: run_trade(session, s, p, broker, strategy_for(p, s), market, now, **mode)


def _run_premarket_job(session, s: Settings, p, market, now=None):
    from stockbot.agent import RunResult, run_premarket
    from stockbot.agent.service import profile_broker

    broker = profile_broker(p)
    if broker is None:
        return lambda: RunResult("skipped", f"No Alpaca keys for profile {p.id} ({p.alpaca_key_env}).")
    return lambda: run_premarket(session, s, p, broker, market, now)


def _run_guard_job(session, s: Settings, p, market, now=None):
    from stockbot.agent import RunResult, run_guard
    from stockbot.agent.service import profile_broker

    broker = profile_broker(p)
    if broker is None:
        return lambda: RunResult("skipped", f"No Alpaca keys for profile {p.id} ({p.alpaca_key_env}).")
    return lambda: run_guard(session, s, p, broker, market, now)


def _run_open_exit_job(session, s: Settings, p, now=None):
    from stockbot.agent import RunResult, run_open_exit
    from stockbot.agent.service import profile_broker

    broker = profile_broker(p)
    if broker is None:
        return lambda: RunResult("skipped", f"No Alpaca keys for profile {p.id} ({p.alpaca_key_env}).")
    return lambda: run_open_exit(session, s, p, broker, now)


def _run_briefing_job(session, s: Settings, profiles, market):
    from stockbot.agent import run_briefing
    from stockbot.agent.service import briefing_llm, profile_broker

    brokers = {p.id: b for p in profiles if (b := profile_broker(p)) is not None}
    return lambda: run_briefing(session, s, profiles, brokers, briefing_llm(s), _spy_day_pct(s, market))


@app.command("profiles")
def list_profiles() -> None:
    """Show configured profiles and whether each one is ready to trade."""
    from stockbot.agent.service import all_profiles

    s = get_settings()
    for p in all_profiles(s):
        state = "ACTIVE" if p.active else ("enabled, missing keys" if p.enabled else "off")
        typer.echo(f"{p.id:<10} {p.name:<24} strategy={p.strategy:<7} {state:<22} trades at {p.trade_times}")


@app.command("live")
def live_cmd(
    action: Annotated[str, typer.Argument(help="status or pause")] = "status",
) -> None:
    """The real-money account. 'pause' stops everything and cancels open orders. Resume from Settings."""
    from stockbot import live
    from stockbot.agent.service import all_profiles, profile_broker

    s = get_settings()
    if action not in ("status", "pause"):
        raise typer.BadParameter("action must be status or pause (resume from the dashboard's Settings tab)")
    lp = next((p for p in all_profiles(s) if p.live), None)
    broker = profile_broker(lp) if lp else None
    with session_scope(s.database_url) as session:
        if action == "pause":
            live.pause(session, "Paused from the command line.", broker)
        st = live.state(session)
        typer.echo(f"Live: {st.status}" + (f" ({st.reason})" if st.reason else ""))
        typer.echo(f"Follows: {st.follows or 'nothing yet'} · trading {'unlocked' if s.live_trading else 'locked in .env'}")
        if broker is not None:
            try:
                a = broker.account()
                typer.echo(f"Account: ${a.equity:,.2f} value, ${a.cash:,.2f} cash, {'PAPER keys!' if broker.paper else 'live endpoint'}")
            except Exception as e:
                typer.echo(f"Account: couldn't read it ({e})")
        else:
            typer.echo("Account: no LIVE_ALPACA_API_KEY / LIVE_ALPACA_SECRET_KEY in .env")


@app.command("agent")
def agent_once(
    kind: Annotated[str, typer.Argument(help="trade, premarket (morning review), guard (stop check), open_exit (sell at the open), or briefing")] = "trade",
    profile: Annotated[Optional[str], typer.Option(help="Profile id for a trade pass or review (default: first enabled)")] = None,
) -> None:
    """Run one pass right now, outside the schedule. Trades only if the market is open."""
    from stockbot.agent import ALL, execute, get_profile
    from stockbot.agent.service import all_profiles, market_data

    if kind not in ("trade", "premarket", "guard", "open_exit", "briefing"):
        raise typer.BadParameter("kind must be trade, premarket, guard, open_exit, or briefing")
    s = get_settings()
    _setup(s, "agent")
    profiles = all_profiles(s)
    market = market_data(s)
    slot = f"manual-{utcnow():%Y%m%d-%H%M%S}"
    with session_scope(s.database_url) as session:
        if kind == "trade":
            p = get_profile(profiles, profile)
            run = execute(session, p.id, "trade", slot, p.model if p.strategy == "claude" else None,
                          _run_trade_job(session, s, p, market))
        elif kind == "open_exit":
            p = get_profile(profiles, profile)
            run = execute(session, p.id, "open_exit", slot, None, _run_open_exit_job(session, s, p))
        elif kind == "guard":
            p = get_profile(profiles, profile)
            run = execute(session, p.id, "guard", slot, None, _run_guard_job(session, s, p, market))
        elif kind == "premarket":
            p = get_profile(profiles, profile)
            run = execute(session, p.id, "premarket", slot, None, _run_premarket_job(session, s, p, market))
            for h in (run.detail or {}).get("holdings", []):
                typer.echo(f"  {h['symbol']:6} {h['verdict']:5} {h['reason']}")
        else:
            run = execute(session, ALL, "briefing", slot, s.agent_model,
                          _run_briefing_job(session, s, [p for p in profiles if p.active], market))
        typer.echo(f"[{run.profile}] {run.status}: {run.summary}  (cost ${run.cost_usd:.4f})")
        if kind == "briefing" and run.detail:
            typer.echo("\n" + run.detail.get("body", ""))


@app.command("agent-loop")
def agent_loop(
    check_every: Annotated[int, typer.Option(help="Seconds between schedule checks")] = 60,
) -> None:
    """Run every active profile and the daily briefing on schedule, forever."""
    import signal
    import threading

    from stockbot.agent import done_slots, due_slots, execute, execute_queued, queued_passes
    from stockbot.agent import earnings as earn
    from stockbot.agent.service import all_profiles, market_data, profile_broker
    from stockbot.timeutil import NY

    s = get_settings()
    _setup(s, "agent")
    market = market_data(s)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    profiles = all_profiles(s)
    for p in profiles:
        state = "active" if p.active else ("enabled but missing Alpaca keys" if p.enabled else "off")
        log.info("profile %s (%s, %s): %s, trades at %s", p.id, p.name, p.strategy, state, p.trade_times)
    if not s.alphavantage_api_key:
        log.warning("ALPHAVANTAGE_API_KEY not set: no earnings calendar, so earnings blackouts are off")

    trading_days: dict = {}
    while not stop.is_set():
        if s.agent_enabled:
            try:
                profiles = all_profiles(s)  # picks up edits to profiles.toml without a restart
                active = [p for p in profiles if p.active]
                now = utcnow()
                day = now.astimezone(NY).date()
                if day not in trading_days:
                    trading_days.clear()
                    b = next((profile_broker(p) for p in active), None)
                    trading_days[day] = b.is_trading_day(day) if b else day.weekday() < 5
                with session_scope(s.database_url) as session:
                    if trading_days[day]:
                        earn.refresh_if_stale(session, s.alphavantage_api_key, now)
                    by_id = {p.id: p for p in active}
                    for pid, kind, slot in due_slots(now, active, s.agent_briefing_time, trading_days[day],
                                                     done_slots(session, day)):
                        if kind == "trade":
                            p = by_id[pid]
                            execute(session, pid, kind, slot, p.model if p.strategy == "claude" else None,
                                    _run_trade_job(session, s, p, market))
                        elif kind == "premarket":
                            execute(session, pid, kind, slot, None, _run_premarket_job(session, s, by_id[pid], market))
                        elif kind == "guard":
                            execute(session, pid, kind, slot, None, _run_guard_job(session, s, by_id[pid], market))
                        elif kind == "open_exit":
                            execute(session, pid, kind, slot, None, _run_open_exit_job(session, s, by_id[pid]))
                        elif active:
                            execute(session, pid, kind, slot, s.agent_model,
                                    _run_briefing_job(session, s, active, market))
                    for run in queued_passes(session, now):  # "Run a pass now" from the dashboard
                        p = by_id.get(run.profile)
                        if p is None:
                            run.status, run.summary = "skipped", "On-demand pass skipped: this profile is off or has no Alpaca keys."
                            session.commit()
                            continue
                        # a new request gets a plan for you to approve; an approved plan gets placed
                        mode = {"plan": (run.detail or {}).get("plan") or {}} if run.status == "approved" else {"preview": True}
                        execute_queued(session, run, _run_trade_job(session, s, p, market, **mode))
            except Exception:
                log.exception("agent schedule check failed")
        stop.wait(check_every)
    log.info("agent stopped")


@app.command("assets")
def assets_refresh() -> None:
    """Reload the list of tradable US stocks from Alpaca now."""
    from stockbot import assets

    s = get_settings()
    _setup(s)
    s.require_alpaca()
    with session_scope(s.database_url) as session:
        n = assets.refresh(session, assets.fetch(s.alpaca_api_key, s.alpaca_secret_key))
    typer.echo(f"Stored {n} US-listed symbols.")


@app.command("earnings")
def earnings_refresh() -> None:
    """Pull the earnings calendar from Alpha Vantage now."""
    from stockbot.agent import earnings as earn

    s = get_settings()
    _setup(s)
    if not s.alphavantage_api_key:
        raise typer.BadParameter("set ALPHAVANTAGE_API_KEY in .env first")
    with session_scope(s.database_url) as session:
        n = earn.refresh(session, s.alphavantage_api_key)
    typer.echo(f"Stored {n} upcoming earnings reports.")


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
