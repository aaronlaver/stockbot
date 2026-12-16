"""Measure what each stock did after an article, versus the benchmark.

Entry rule (what a bot could realistically have done):
  - News during regular hours: buy at the open of the first 1-minute bar that starts at or
    after the article's timestamp.
  - News outside regular hours: buy at the open of the next regular session.
    (Any overnight gap is not captured, because you could not have traded it in a cash account
    at regular hours.)
Horizons:
  - 1h:  close 60 minutes after entry (no_data if that crosses the session close)
  - eod: close of the entry day
  - 1d:  close of the next trading day
  - 5d:  close of the 5th trading day after entry
The benchmark is entered and exited at the same times.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stockbot.db.models import Article, ForwardReturn, Score
from stockbot.evaluation.prices import DailyBar, MinuteBar, PriceSource, session_bounds_utc
from stockbot.timeutil import NY, ensure_utc, utcnow

log = logging.getLogger(__name__)

HORIZONS = ("1h", "eod", "1d", "5d")
DAY_OFFSETS = {"eod": 0, "1d": 1, "5d": 5}
CALENDAR_LOOKAHEAD_DAYS = 14
SETTLE_AFTER_CLOSE = time(16, 15)  # give the data feed a few minutes after the bell


@dataclass(frozen=True)
class HorizonResult:
    horizon: str
    status: str  # ok | no_data
    entry_at: datetime | None = None
    entry_price: float | None = None
    exit_at: datetime | None = None
    exit_price: float | None = None
    ret: float | None = None
    bench_ret: float | None = None

    @property
    def excess_ret(self) -> float | None:
        if self.ret is None or self.bench_ret is None:
            return None
        return self.ret - self.bench_ret


def _no_data(h: str) -> HorizonResult:
    return HorizonResult(horizon=h, status="no_data")


def _closed_days(calendar: list[DailyBar], now: datetime) -> list[date]:
    now_ny = ensure_utc(now).astimezone(NY)
    out = []
    for bar in calendar:
        if bar.day < now_ny.date() or (bar.day == now_ny.date() and now_ny.time() >= SETTLE_AFTER_CLOSE):
            out.append(bar.day)
    return out


def _first_bar_at_or_after(bars: list[MinuteBar], ts: datetime) -> MinuteBar | None:
    return next((b for b in bars if b.ts >= ts), None)


def _last_bar_ending_by(bars: list[MinuteBar], ts: datetime) -> MinuteBar | None:
    candidates = [b for b in bars if b.ts + timedelta(minutes=1) <= ts]
    return candidates[-1] if candidates else None


def _daily_close(bars: list[DailyBar], day: date) -> float | None:
    return next((b.close for b in bars if b.day == day), None)


def compute(
    created_at: datetime,
    symbol: str,
    prices: PriceSource,
    benchmark: str,
    now: datetime | None = None,
) -> dict[str, HorizonResult]:
    """Return results for every horizon that is ready. Horizons not yet knowable are omitted."""
    now = ensure_utc(now or utcnow())
    created = ensure_utc(created_at)
    created_day = created.astimezone(NY).date()

    calendar = prices.daily_bars(benchmark, created_day, created_day + timedelta(days=CALENDAR_LOOKAHEAD_DAYS))
    closed = _closed_days(calendar, now)
    trading_days = [d for d in closed if d >= created_day]
    if not trading_days:
        return {}

    # Find the entry bar
    entry_day: date | None = None
    entry_bar: MinuteBar | None = None
    for day in trading_days:
        if day == created_day and created >= session_bounds_utc(day)[1]:
            continue  # published after the close; entry is the next session
        bars = prices.minute_bars(symbol, day)
        if not bars:
            # Market was open (benchmark traded) but this symbol had no bars on the feed
            return {h: _no_data(h) for h in HORIZONS}
        entry_bar = _first_bar_at_or_after(bars, created) if day == created_day else bars[0]
        if entry_bar is not None:
            entry_day = day
            break
    if entry_day is None or entry_bar is None:
        return {}  # article came after the last closed session; wait for the next one

    bench_bar = _first_bar_at_or_after(prices.minute_bars(benchmark, entry_day), entry_bar.ts)
    if bench_bar is None:
        return {h: _no_data(h) for h in HORIZONS}

    results: dict[str, HorizonResult] = {}

    # 1h
    target = entry_bar.ts + timedelta(hours=1)
    _, session_close = session_bounds_utc(entry_day)
    if target > session_close:
        results["1h"] = _no_data("1h")
    else:
        exit_bar = _last_bar_ending_by(prices.minute_bars(symbol, entry_day), target)
        bench_exit = _last_bar_ending_by(prices.minute_bars(benchmark, entry_day), target)
        if exit_bar is None or bench_exit is None:
            results["1h"] = _no_data("1h")
        else:
            results["1h"] = HorizonResult(
                horizon="1h",
                status="ok",
                entry_at=entry_bar.ts,
                entry_price=entry_bar.open,
                exit_at=exit_bar.ts + timedelta(minutes=1),
                exit_price=exit_bar.close,
                ret=exit_bar.close / entry_bar.open - 1,
                bench_ret=bench_exit.close / bench_bar.open - 1,
            )

    # Day-based horizons
    idx = closed.index(entry_day)
    sym_daily = prices.daily_bars(symbol, entry_day, entry_day + timedelta(days=CALENDAR_LOOKAHEAD_DAYS))
    bench_daily = prices.daily_bars(benchmark, entry_day, entry_day + timedelta(days=CALENDAR_LOOKAHEAD_DAYS))
    for h, offset in DAY_OFFSETS.items():
        if idx + offset >= len(closed):
            continue  # not ready yet
        exit_day = closed[idx + offset]
        px = _daily_close(sym_daily, exit_day)
        bpx = _daily_close(bench_daily, exit_day)
        if px is None or bpx is None:
            results[h] = _no_data(h)
            continue
        _, exit_at = session_bounds_utc(exit_day)
        results[h] = HorizonResult(
            horizon=h,
            status="ok",
            entry_at=entry_bar.ts,
            entry_price=entry_bar.open,
            exit_at=exit_at,
            exit_price=px,
            ret=px / entry_bar.open - 1,
            bench_ret=bpx / bench_bar.open - 1,
        )
    return results


def pending_pairs(session: Session, limit: int) -> list[tuple[int, str, datetime]]:
    """(article_id, symbol, created_at) for scored pairs still missing at least one horizon."""
    done = (
        select(ForwardReturn.article_id, ForwardReturn.symbol, func.count().label("n"))
        .group_by(ForwardReturn.article_id, ForwardReturn.symbol)
        .subquery()
    )
    stmt = (
        select(Score.article_id, Score.symbol, Article.created_at)
        .join(Article, Article.id == Score.article_id)
        .outerjoin(done, (done.c.article_id == Score.article_id) & (done.c.symbol == Score.symbol))
        .where(func.coalesce(done.c.n, 0) < len(HORIZONS))
        .distinct()
        .order_by(Article.created_at)
        .limit(limit)
    )
    return [(a, s, ensure_utc(c)) for a, s, c in session.execute(stmt)]


def run_evaluation(
    session: Session,
    prices: PriceSource,
    benchmark: str,
    limit: int = 500,
    now: datetime | None = None,
) -> int:
    """Fill in any newly knowable forward returns. Returns the number of rows written."""
    from stockbot.assets import is_us, us_symbols

    written = 0
    known = us_symbols(session)
    for article_id, symbol, created_at in pending_pairs(session, limit):
        if not is_us(symbol, known):  # foreign listing: Alpaca has no prices, so mark it done
            have = set(session.scalars(select(ForwardReturn.horizon).where(
                ForwardReturn.article_id == article_id, ForwardReturn.symbol == symbol)))
            for h in HORIZONS:
                if h not in have:
                    session.add(ForwardReturn(article_id=article_id, symbol=symbol, horizon=h, status="no_data"))
                    written += 1
            session.commit()
            continue
        have = set(
            session.scalars(
                select(ForwardReturn.horizon).where(
                    ForwardReturn.article_id == article_id, ForwardReturn.symbol == symbol
                )
            )
        )
        try:
            results = compute(created_at, symbol, prices, benchmark, now)
        except Exception:
            log.exception("evaluation failed for article %s %s", article_id, symbol)
            continue
        for h, r in results.items():
            if h in have:
                continue
            session.add(
                ForwardReturn(
                    article_id=article_id,
                    symbol=symbol,
                    horizon=h,
                    status=r.status,
                    entry_at=r.entry_at,
                    entry_price=r.entry_price,
                    exit_at=r.exit_at,
                    exit_price=r.exit_price,
                    ret=r.ret,
                    bench_ret=r.bench_ret,
                    excess_ret=r.excess_ret,
                )
            )
            written += 1
        session.commit()
    log.info("evaluation: wrote %d forward-return rows", written)
    return written
