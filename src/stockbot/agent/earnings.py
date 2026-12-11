"""Scheduled earnings dates from Alpha Vantage, refreshed once a day and stored locally."""

from __future__ import annotations

import csv
import io
import logging
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stockbot.db.models import EarningsDate
from stockbot.timeutil import NY, ensure_utc, utcnow

log = logging.getLogger(__name__)

URL = "https://www.alphavantage.co/query"


def fetch_csv(api_key: str, timeout: float = 30.0) -> str:
    q = urllib.parse.urlencode({"function": "EARNINGS_CALENDAR", "horizon": "3month", "apikey": api_key})
    with urllib.request.urlopen(f"{URL}?{q}", timeout=timeout) as r:
        return r.read().decode("utf-8")


def _d(v: str | None) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def _f(v: str | None) -> float | None:
    try:
        return float(v) if v not in (None, "", "None") else None
    except ValueError:
        return None


def parse(text: str) -> list[dict]:
    """Alpha Vantage returns CSV, or a JSON note when the key is bad or rate limited."""
    if text.lstrip().startswith("{"):
        raise RuntimeError(f"Alpha Vantage error: {text.strip()[:200]}")
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        sym, rd = (r.get("symbol") or "").strip().upper(), _d(r.get("reportDate"))
        if not sym or rd is None:
            continue
        tod = (r.get("timeOfTheDay") or "").strip().lower() or None
        rows.append({
            "symbol": sym, "report_date": rd, "fiscal_date_ending": _d(r.get("fiscalDateEnding")),
            "eps_estimate": _f(r.get("estimate")), "time_of_day": tod,
        })
    return rows


def refresh(session: Session, api_key: str, text: str | None = None) -> int:
    """Replace the stored calendar with a fresh pull. Returns rows stored."""
    rows = parse(text if text is not None else fetch_csv(api_key))
    if not rows:
        raise RuntimeError("Alpha Vantage returned an empty earnings calendar")
    seen = {}
    for r in rows:
        seen[(r["symbol"], r["report_date"])] = r
    session.execute(delete(EarningsDate))
    now = utcnow()
    session.add_all(EarningsDate(**r, fetched_at=now) for r in seen.values())
    session.commit()
    log.info("earnings calendar refreshed: %d upcoming reports", len(seen))
    return len(seen)


def last_refreshed(session: Session) -> datetime | None:
    v = session.scalar(select(func.max(EarningsDate.fetched_at)))
    return ensure_utc(v) if v else None


def refresh_if_stale(session: Session, api_key: str, now: datetime | None = None) -> bool:
    """Pull once per New York day. Quietly does nothing without a key."""
    if not api_key:
        return False
    now = now or utcnow()
    last = last_refreshed(session)
    if last and last.astimezone(NY).date() == now.astimezone(NY).date():
        return False
    try:
        refresh(session, api_key)
        return True
    except Exception as e:
        session.rollback()
        log.warning("could not refresh earnings calendar: %s", e)
        return False


def trading_days_between(start: date, end: date) -> int:
    """Weekdays from start (exclusive) to end (inclusive). Holidays ignored: close enough for a blackout."""
    if end <= start:
        return 0
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def upcoming(session: Session, symbols: list[str], now: datetime | None = None) -> dict[str, dict]:
    """Next scheduled report for each symbol: date, time of day, and trading days away."""
    if not symbols:
        return {}
    today = (now or utcnow()).astimezone(NY).date()
    stmt = (
        select(EarningsDate)
        .where(EarningsDate.symbol.in_(symbols), EarningsDate.report_date >= today)
        .order_by(EarningsDate.report_date)
    )
    out: dict[str, dict] = {}
    for e in session.scalars(stmt):
        if e.symbol not in out:
            out[e.symbol] = {
                "date": e.report_date.isoformat(),
                "time": e.time_of_day or "unknown",
                "trading_days_away": trading_days_between(today, e.report_date),
            }
    return out
