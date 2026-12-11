"""Price data access. Everything is regular-session only, timestamps in UTC."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Protocol

from stockbot.timeutil import NY, UTC, ensure_utc

log = logging.getLogger(__name__)

SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)


@dataclass(frozen=True)
class MinuteBar:
    ts: datetime  # bar start, UTC
    open: float
    close: float


@dataclass(frozen=True)
class DailyBar:
    day: date  # New York trading date
    open: float
    close: float


class PriceSource(Protocol):
    def minute_bars(self, symbol: str, day: date) -> list[MinuteBar]:
        """Regular-session 1-minute bars for one NY trading date, sorted by time."""
        ...

    def daily_bars(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        """Daily bars with start <= day <= end, sorted by day."""
        ...


def in_regular_session(ts: datetime) -> bool:
    t = ensure_utc(ts).astimezone(NY).time()
    return SESSION_OPEN <= t < SESSION_CLOSE


def session_bounds_utc(day: date) -> tuple[datetime, datetime]:
    o = datetime.combine(day, SESSION_OPEN, tzinfo=NY).astimezone(UTC)
    c = datetime.combine(day, SESSION_CLOSE, tzinfo=NY).astimezone(UTC)
    return o, c


class AlpacaPriceSource:
    """Alpaca market data with simple in-memory caching for one run."""

    def __init__(self, api_key: str, secret_key: str, feed: str = "iex") -> None:
        from alpaca.data.enums import DataFeed
        from alpaca.data.historical import StockHistoricalDataClient

        self._client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
        self._feed = DataFeed(feed)
        self._minute_cache: dict[tuple[str, date], list[MinuteBar]] = {}
        self._daily_cache: dict[tuple[str, date, date], list[DailyBar]] = {}

    def _bars(self, symbol: str, timeframe, start: datetime, end: datetime):
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest

        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            feed=self._feed,
            adjustment=Adjustment.ALL,
        )
        result = self._client.get_stock_bars(req)
        return result.data.get(symbol, [])

    def minute_bars(self, symbol: str, day: date) -> list[MinuteBar]:
        key = (symbol, day)
        if key not in self._minute_cache:
            from alpaca.data.timeframe import TimeFrame

            start, end = session_bounds_utc(day)
            bars = self._bars(symbol, TimeFrame.Minute, start, end)
            self._minute_cache[key] = [
                MinuteBar(ensure_utc(b.timestamp), float(b.open), float(b.close))
                for b in bars
                if in_regular_session(b.timestamp)
            ]
        return self._minute_cache[key]

    def daily_bars(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        key = (symbol, start, end)
        if key not in self._daily_cache:
            from alpaca.data.timeframe import TimeFrame

            s = datetime.combine(start, time(0), tzinfo=NY)
            e = datetime.combine(end + timedelta(days=1), time(0), tzinfo=NY)
            bars = self._bars(symbol, TimeFrame.Day, s, e)
            self._daily_cache[key] = [
                DailyBar(ensure_utc(b.timestamp).astimezone(NY).date(), float(b.open), float(b.close))
                for b in bars
            ]
        return self._daily_cache[key]
