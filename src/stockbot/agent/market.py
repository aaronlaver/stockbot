"""Price and volume features for the strategies: trend, relative volume, extension, volatility,
and overall market mood. Pure functions over bars, plus an Alpaca-backed data source."""

from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Protocol

from stockbot.timeutil import NY, ensure_utc

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Bar:
    day: date
    close: float
    volume: float


@dataclass(frozen=True)
class Snap:
    """Right now: latest price, today's volume so far, yesterday's close."""

    price: float
    prev_close: float
    day_volume: float


class MarketData(Protocol):
    def snapshots(self, symbols: list[str]) -> dict[str, Snap]: ...
    def daily(self, symbols: list[str], days: int = 90) -> dict[str, list[Bar]]: ...


@dataclass(frozen=True)
class Features:
    symbol: str
    price: float
    day_pct: float
    ret_5d: float | None
    ret_20d: float | None
    vs_spy_5d: float | None
    vs_spy_20d: float | None
    pct_vs_50dma: float | None
    rel_volume: float | None  # today's volume vs 20-day average, adjusted for time of day
    volatility_20d: float | None  # annualized, from daily closes
    avg_dollar_volume_20d: float | None

    def to_dict(self) -> dict:
        def pct(v):
            return None if v is None else round(v * 100, 2)

        return {
            "price": round(self.price, 2),
            "today_pct": pct(self.day_pct),
            "5d_pct": pct(self.ret_5d),
            "20d_pct": pct(self.ret_20d),
            "5d_vs_spy_pct": pct(self.vs_spy_5d),
            "20d_vs_spy_pct": pct(self.vs_spy_20d),
            "pct_above_50d_avg": pct(self.pct_vs_50dma),
            "volume_vs_normal": None if self.rel_volume is None else round(self.rel_volume, 2),
            "volatility_annual_pct": pct(self.volatility_20d),
        }


def _ret(closes: list[float], n: int, price: float) -> float | None:
    """Return over the last n sessions, using the live price as today's close."""
    if len(closes) < n:
        return None
    base = closes[-n]
    return price / base - 1 if base else None


def session_fraction(now: datetime) -> float:
    """How much of today's regular session has elapsed (0.05 .. 1)."""
    local = ensure_utc(now).astimezone(NY)
    open_ = datetime.combine(local.date(), time(9, 30), tzinfo=NY)
    frac = (local - open_).total_seconds() / (6.5 * 3600)
    return min(1.0, max(0.05, frac))


def compute_features(symbol: str, snap: Snap, bars: list[Bar], spy_snap: Snap | None, spy_bars: list[Bar],
                     now: datetime) -> Features:
    today = ensure_utc(now).astimezone(NY).date()
    hist = [b for b in bars if b.day < today]  # completed sessions only
    closes = [b.close for b in hist]
    spy_closes = [b.close for b in spy_bars if b.day < today]
    price = snap.price

    r5, r20 = _ret(closes, 5, price), _ret(closes, 20, price)
    s5 = _ret(spy_closes, 5, spy_snap.price) if spy_snap else None
    s20 = _ret(spy_closes, 20, spy_snap.price) if spy_snap else None

    ma50 = statistics.fmean(closes[-50:]) if len(closes) >= 50 else None
    vols = [b.volume for b in hist[-20:]]
    avg_vol = statistics.fmean(vols) if len(vols) >= 10 else None
    rel_vol = (snap.day_volume / (avg_vol * session_fraction(now))) if avg_vol else None
    dollar_vol = statistics.fmean(b.close * b.volume for b in hist[-20:]) if len(hist) >= 10 else None

    vol = None
    if len(closes) >= 21:
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 20, len(closes)) if closes[i - 1] > 0]
        if len(rets) > 2:
            vol = statistics.stdev(rets) * math.sqrt(252)

    return Features(
        symbol=symbol,
        price=price,
        day_pct=price / snap.prev_close - 1 if snap.prev_close else 0.0,
        ret_5d=r5,
        ret_20d=r20,
        vs_spy_5d=r5 - s5 if r5 is not None and s5 is not None else None,
        vs_spy_20d=r20 - s20 if r20 is not None and s20 is not None else None,
        pct_vs_50dma=price / ma50 - 1 if ma50 else None,
        rel_volume=rel_vol,
        volatility_20d=vol,
        avg_dollar_volume_20d=dollar_vol,
    )


def market_regime(spy: Features) -> dict:
    """Plain summary of market mood from SPY."""
    trend = "unknown"
    if spy.pct_vs_50dma is not None:
        trend = "uptrend (SPY above its 50-day average)" if spy.pct_vs_50dma > 0 else "downtrend (SPY below its 50-day average)"
    calm = "unknown"
    if spy.volatility_20d is not None:
        v = spy.volatility_20d
        calm = "calm" if v < 0.15 else "normal" if v < 0.25 else "volatile"
    return {"trend": trend, "volatility": calm, "spy": spy.to_dict()}


class AlpacaMarketData:
    def __init__(self, api_key: str, secret_key: str, feed: str = "iex") -> None:
        from alpaca.data.enums import DataFeed
        from alpaca.data.historical import StockHistoricalDataClient

        self._client = StockHistoricalDataClient(api_key=api_key, secret_key=secret_key)
        self._feed = DataFeed(feed)

    def snapshots(self, symbols: list[str]) -> dict[str, Snap]:
        from alpaca.data.requests import StockSnapshotRequest

        out: dict[str, Snap] = {}
        for i in range(0, len(symbols), 100):
            chunk = symbols[i : i + 100]
            try:
                res = self._client.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=chunk, feed=self._feed))
            except Exception as e:
                log.warning("snapshot request failed for %d symbols: %s", len(chunk), e)
                continue
            for sym, s in res.items():
                price = (s.latest_trade.price if s.latest_trade else None) or (s.daily_bar.close if s.daily_bar else None)
                prev = s.previous_daily_bar.close if s.previous_daily_bar else None
                if price and prev:
                    out[sym] = Snap(float(price), float(prev), float(s.daily_bar.volume) if s.daily_bar else 0.0)
        return out

    def daily(self, symbols: list[str], days: int = 90) -> dict[str, list[Bar]]:
        from alpaca.data.enums import Adjustment
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        out: dict[str, list[Bar]] = {}
        start = datetime.now(NY) - timedelta(days=days * 7 // 5 + 10)
        for i in range(0, len(symbols), 100):
            chunk = symbols[i : i + 100]
            try:
                res = self._client.get_stock_bars(
                    StockBarsRequest(symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=start,
                                     feed=self._feed, adjustment=Adjustment.ALL)
                )
            except Exception as e:
                log.warning("daily bars request failed for %d symbols: %s", len(chunk), e)
                continue
            for sym, bars in res.data.items():
                out[sym] = [Bar(ensure_utc(b.timestamp).astimezone(NY).date(), float(b.close), float(b.volume)) for b in bars]
        return out
