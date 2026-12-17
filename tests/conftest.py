from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from sqlalchemy.orm import Session, sessionmaker

from stockbot.db import get_engine, migrate
from stockbot.evaluation.prices import DailyBar, MinuteBar, session_bounds_utc
from stockbot.ingest import NewsItem
from stockbot.scoring.schema import ArticleInput, SymbolAssessment
from stockbot.timeutil import NY, UTC


@pytest.fixture
def db_url(tmp_path) -> str:
    url = f"sqlite:///{tmp_path / 'test.sqlite'}"
    migrate(url)
    return url


@pytest.fixture
def session(db_url) -> Session:
    s = sessionmaker(bind=get_engine(db_url), expire_on_commit=False)()
    yield s
    s.close()


def ny(y, m, d, hh, mm, ss=0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=NY).astimezone(UTC)


def make_item(id_: int, symbols=("AAPL",), created=None, updated=None, headline="Headline") -> NewsItem:
    created = created or ny(2026, 12, 2, 10, 0)
    return NewsItem(
        id=id_,
        headline=headline,
        source="benzinga",
        created_at=created,
        updated_at=updated or created,
        symbols=tuple(symbols),
        summary="summary",
        content="body text",
    )


class FakeScorer:
    model_name = "fake-model"
    provider = "fake"
    last_usage = None

    def __init__(self, sentiment: int = 2, fail: bool = False, extra_symbol: str | None = None,
                 event_type: str = "earnings"):
        self.sentiment = sentiment
        self.event_type = event_type
        self.fail = fail
        self.extra_symbol = extra_symbol
        self.calls: list[ArticleInput] = []

    def assess(self, article: ArticleInput) -> list[SymbolAssessment]:
        self.calls.append(article)
        if self.fail:
            raise RuntimeError("boom")
        syms = list(article.symbols) + ([self.extra_symbol] if self.extra_symbol else [])
        return [
            SymbolAssessment(
                symbol=s.lower(),  # runner should normalize case
                sentiment=self.sentiment,
                relevance="primary",
                event_type=self.event_type,
                novelty="new",
                confidence=1.7,  # out of range on purpose; should clamp to 1.0
                rationale="test",
            )
            for s in syms
        ]


def weekdays(start: date, end: date, holidays=(date(2026, 12, 25),)) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


class FakePrices:
    """Prices follow p(t) = base * (1 + drift_per_min * minutes since anchor), so returns are predictable."""

    ANCHOR = ny(2026, 11, 30, 9, 30)

    def __init__(self, drifts: dict[str, float], missing: set[str] | None = None):
        self.drifts = drifts
        self.missing = missing or set()
        self.days = weekdays(date(2026, 11, 30), date(2027, 1, 31))

    def p(self, symbol: str, ts: datetime) -> float:
        minutes = (ts - self.ANCHOR).total_seconds() / 60
        return 100.0 * (1 + self.drifts[symbol] * minutes)

    def minute_bars(self, symbol: str, day: date) -> list[MinuteBar]:
        if symbol in self.missing or day not in self.days:
            return []
        o, c = session_bounds_utc(day)
        bars, t = [], o
        while t < c:
            bars.append(MinuteBar(t, self.p(symbol, t), self.p(symbol, t + timedelta(minutes=1))))
            t += timedelta(minutes=1)
        return bars

    def daily_bars(self, symbol: str, start: date, end: date) -> list[DailyBar]:
        if symbol in self.missing:
            return []
        out = []
        for d in self.days:
            if start <= d <= end:
                o, c = session_bounds_utc(d)
                out.append(DailyBar(d, self.p(symbol, o), self.p(symbol, c)))
        return out


from stockbot.broker import AccountSummary, EquityPoint, Holding, MarketClock, OrderRow


class FakeBroker:
    paper = True

    def __init__(self, holdings=None, orders=None, fail=False, market_open=True):
        self.market_open = market_open
        self.placed = []
        self.at_open = []
        self._holdings = holdings if holdings is not None else [
            Holding("NVDA", 2, 120.0, 138.0, 276.0, 240.0, 36.0, 0.15, 0.021),
            Holding("AAPL", 1, 230.0, 225.4, 225.4, 230.0, -4.6, -0.02, -0.004),
            Holding("F", 10, 11.0, 10.12, 101.2, 110.0, -8.8, -0.08, 0.011),
        ]
        self._orders = orders or []
        self.fail = fail

    def _check(self):
        if self.fail:
            from stockbot.broker import BrokerError
            raise BrokerError("Alpaca request failed: 401 unauthorized")

    def account(self):
        self._check()
        return AccountSummary(True, "ACTIVE", 1005.0, 995.0, 402.4, 402.4, 602.6)

    def holdings(self):
        self._check()
        return list(self._holdings)

    def orders(self, limit=50):
        self._check()
        return list(self._orders)

    def clock(self):
        self._check()
        return MarketClock(self.market_open, ny(2026, 12, 14, 9, 30), ny(2026, 12, 11, 16, 0))

    def asset(self, symbol):
        from stockbot.broker import AssetInfo
        return AssetInfo(symbol, True, symbol != "BRK.A")

    def is_trading_day(self, day):
        return day.weekday() < 5

    def place_order(self, symbol, side, client_order_id, notional=None, qty=None, at_open=False):
        self.placed.append((symbol, side, notional, qty, client_order_id))
        if at_open:
            self.at_open.append(symbol)
        return make_order(symbol, side, client_order_id, filled=False)

    fill_status = "filled"  # what order_status reports for every order
    config = {"shorting_enabled": False, "max_margin_multiplier": "1", "trading_suspended": False}
    cancelled = 0

    def account_config(self):
        return dict(self.config)

    def cancel_open_orders(self):
        self.cancelled += 1

    def order_status(self, client_order_id):
        return self.fill_status

    def contributions(self):
        self._check()
        return None

    def equity_history(self, period="1M"):
        self._check()
        return [EquityPoint(ny(2026, 11, d, 16, 0), 1000 + d) for d in range(10, 30)]


def make_order(symbol, side, client_id, filled=True):
    t = ny(2026, 12, 11, 10, 5)
    return OrderRow(
        id=f"o-{client_id}", client_order_id=client_id, symbol=symbol, side=side, qty=1, notional=None,
        filled_qty=1 if filled else 0, filled_avg_price=100.0 if filled else None,
        status="filled" if filled else "new", order_type="market", submitted_at=t, filled_at=t if filled else None,
    )


from stockbot.agent.market import Bar, Snap
from stockbot.agent.profiles import Profile


class FakeMarket:
    """Every symbol trades at $100 with 1M shares/day, except overrides."""

    def __init__(self, prices=None, volumes=None, trend=None):
        self.prices = prices or {}
        self.volumes = volumes or {}
        self.trend = trend or {}  # daily drift per symbol

    def snapshots(self, symbols):
        out = {}
        for s in symbols:
            px = self.prices.get(s, 100.0)
            out[s] = Snap(px, px / 1.01, self.volumes.get(s, 1_000_000) * 0.6)
        return out

    def daily(self, symbols, days=90):
        from datetime import date, timedelta
        out = {}
        for s in symbols:
            px, drift = self.prices.get(s, 100.0), self.trend.get(s, 0.0)
            bars, d = [], date(2026, 12, 10)
            for i in range(80):
                while d.weekday() >= 5:
                    d -= timedelta(days=1)
                bars.append(Bar(d, px / (1 + drift) ** (i + 1), self.volumes.get(s, 1_000_000)))
                d -= timedelta(days=1)
            out[s] = list(reversed(bars))
        return out


def make_profile(pid="claude", strategy="claude", **kw):
    base = dict(id=pid, name=pid.title(), strategy=strategy, enabled=True,
                alpaca_key_env="X_KEY", alpaca_secret_env="X_SECRET")
    base.update(kw)
    return Profile(**base)
