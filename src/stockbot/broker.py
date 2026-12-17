"""Read-only view of the Alpaca brokerage account: balances, positions, orders, history."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from stockbot.timeutil import ensure_utc

log = logging.getLogger(__name__)

# Orders placed by stockbot carry this prefix in client_order_id, so the UI can
# match them to the decision (article + score) that caused them.
BOT_ORDER_PREFIX = "sb-"


class BrokerError(RuntimeError):
    pass


@dataclass(frozen=True)
class AccountSummary:
    paper: bool
    status: str
    equity: float
    last_equity: float  # equity at the previous close
    cash: float
    buying_power: float
    positions_value: float

    @property
    def is_new(self) -> bool:
        """No previous close yet (funded today), so there's no meaningful 'today' change."""
        return self.last_equity <= 0

    @property
    def day_change(self) -> float:
        return 0.0 if self.is_new else self.equity - self.last_equity

    @property
    def day_change_pct(self) -> float | None:
        return None if self.is_new else self.day_change / self.last_equity


@dataclass(frozen=True)
class Holding:
    symbol: str
    qty: float
    avg_entry_price: float
    current_price: float
    market_value: float
    cost_basis: float
    unrealized_pl: float
    unrealized_plpc: float
    intraday_plpc: float  # today's move


@dataclass(frozen=True)
class OrderRow:
    id: str
    client_order_id: str
    symbol: str
    side: str
    qty: float | None
    notional: float | None
    filled_qty: float
    filled_avg_price: float | None
    status: str
    order_type: str
    submitted_at: datetime | None
    filled_at: datetime | None

    @property
    def by_bot(self) -> bool:
        return self.client_order_id.startswith(BOT_ORDER_PREFIX)

    @property
    def when(self) -> datetime | None:
        return self.filled_at or self.submitted_at


@dataclass(frozen=True)
class MarketClock:
    is_open: bool
    next_open: datetime
    next_close: datetime


@dataclass(frozen=True)
class EquityPoint:
    ts: datetime
    equity: float


@dataclass(frozen=True)
class Contributions:
    """Money you put in (minus money taken out), used to work out all-time gain/loss."""

    amount: float
    since: datetime | None
    basis: str  # "deposits" (real transfers) or "starting balance" (paper accounts)


@dataclass(frozen=True)
class AssetInfo:
    symbol: str
    tradable: bool
    fractionable: bool


class Broker(Protocol):
    def account(self) -> AccountSummary: ...
    def holdings(self) -> list[Holding]: ...
    def orders(self, limit: int = 50) -> list[OrderRow]: ...
    def clock(self) -> MarketClock: ...
    def equity_history(self, period: str = "1M") -> list[EquityPoint]: ...
    def contributions(self) -> Contributions | None: ...
    def asset(self, symbol: str) -> AssetInfo: ...
    def is_trading_day(self, day) -> bool: ...
    def place_order(
        self, symbol: str, side: str, client_order_id: str, notional: float | None = None, qty: float | None = None,
        at_open: bool = False,
    ) -> OrderRow: ...
    def order_status(self, client_order_id: str) -> str: ...
    def account_config(self) -> dict: ...
    def cancel_open_orders(self) -> None: ...


def _f(v) -> float:
    return float(v) if v not in (None, "") else 0.0


def _opt(v) -> float | None:
    return float(v) if v not in (None, "") else None


def _enum(v) -> str:
    return str(getattr(v, "value", v) or "")


class AlpacaBroker:
    def __init__(self, api_key: str, secret_key: str, paper: bool = True) -> None:
        from alpaca.trading.client import TradingClient

        self.paper = paper
        self._client = TradingClient(api_key=api_key, secret_key=secret_key, paper=paper)

    def _call(self, fn, *args):
        try:
            return fn(*args)
        except Exception as e:
            raise BrokerError(f"Alpaca request failed: {e}") from e

    def account(self) -> AccountSummary:
        a = self._call(self._client.get_account)
        return AccountSummary(
            paper=self.paper,
            status=_enum(a.status),
            equity=_f(a.equity),
            last_equity=_f(a.last_equity),
            cash=_f(a.cash),
            buying_power=_f(a.buying_power),
            positions_value=_f(a.long_market_value) + _f(a.short_market_value),
        )

    def holdings(self) -> list[Holding]:
        return [
            Holding(
                symbol=p.symbol,
                qty=_f(p.qty),
                avg_entry_price=_f(p.avg_entry_price),
                current_price=_f(p.current_price),
                market_value=_f(p.market_value),
                cost_basis=_f(p.cost_basis),
                unrealized_pl=_f(p.unrealized_pl),
                unrealized_plpc=_f(p.unrealized_plpc),
                intraday_plpc=_f(p.unrealized_intraday_plpc),
            )
            for p in self._call(self._client.get_all_positions)
        ]

    def orders(self, limit: int = 50) -> list[OrderRow]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        req = GetOrdersRequest(status=QueryOrderStatus.ALL, limit=limit, nested=False)
        return [
            OrderRow(
                id=str(o.id),
                client_order_id=o.client_order_id or "",
                symbol=o.symbol or "",
                side=_enum(o.side),
                qty=_opt(o.qty),
                notional=_opt(o.notional),
                filled_qty=_f(o.filled_qty),
                filled_avg_price=_opt(o.filled_avg_price),
                status=_enum(o.status),
                order_type=_enum(o.order_type or o.type),
                submitted_at=ensure_utc(o.submitted_at) if o.submitted_at else None,
                filled_at=ensure_utc(o.filled_at) if o.filled_at else None,
            )
            for o in self._call(self._client.get_orders, req)
        ]

    def clock(self) -> MarketClock:
        c = self._call(self._client.get_clock)
        return MarketClock(c.is_open, ensure_utc(c.next_open), ensure_utc(c.next_close))

    def equity_history(self, period: str = "1M") -> list[EquityPoint]:
        from alpaca.trading.requests import GetPortfolioHistoryRequest

        h = self._call(
            self._client.get_portfolio_history, GetPortfolioHistoryRequest(period=period, timeframe="1D")
        )
        from datetime import timezone

        return [
            EquityPoint(datetime.fromtimestamp(ts, tz=timezone.utc), float(eq))
            for ts, eq in zip(h.timestamp or [], h.equity or [])
            if eq is not None
        ]

    def contributions(self) -> Contributions | None:
        """Net deposits from account activity. Paper accounts have none, so fall back to the
        account's first recorded value."""
        rows: list[dict] = []
        token = None
        for _ in range(20):  # 2,000 transfers is plenty
            params = {"activity_types": "CSD,CSW,JNLC", "page_size": 100, "direction": "asc"}
            if token:
                params["page_token"] = token
            page = self._call(self._client.get, "/account/activities", params) or []
            rows.extend(page)
            if len(page) < 100:
                break
            token = page[-1].get("id")
        if rows:
            amount = sum(_f(r.get("net_amount")) for r in rows)
            first = rows[0].get("date") or rows[0].get("transaction_time")
            since = None
            if first:
                since = ensure_utc(datetime.fromisoformat(str(first).replace("Z", "+00:00")))
            return Contributions(amount, since, "deposits")

        from alpaca.trading.requests import GetPortfolioHistoryRequest

        h = self._call(self._client.get_portfolio_history, GetPortfolioHistoryRequest(period="all"))
        if not h.base_value:
            return None
        since = None
        if h.base_value_asof:
            since = ensure_utc(datetime.fromisoformat(str(h.base_value_asof)))
        return Contributions(float(h.base_value), since, "starting balance")

    def asset(self, symbol: str) -> AssetInfo:
        a = self._call(self._client.get_asset, symbol)
        return AssetInfo(a.symbol, bool(a.tradable), bool(a.fractionable))

    def is_trading_day(self, day) -> bool:
        from alpaca.trading.requests import GetCalendarRequest

        days = self._call(self._client.get_calendar, GetCalendarRequest(start=day, end=day))
        return any(c.date == day for c in days)

    def place_order(
        self, symbol: str, side: str, client_order_id: str, notional: float | None = None, qty: float | None = None,
        at_open: bool = False,
    ) -> OrderRow:
        """Market order, good for the day. Buys by dollar amount, sells by share count.
        at_open: a market-on-open order that fills in the 9:30 opening auction (submit before 9:28)."""
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        if (notional is None) == (qty is None):
            raise ValueError("give exactly one of notional or qty")
        req = MarketOrderRequest(
            symbol=symbol,
            side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.OPG if at_open else TimeInForce.DAY,
            client_order_id=client_order_id,
            notional=round(notional, 2) if notional is not None else None,
            qty=qty,
        )
        return self._row(self._call(self._client.submit_order, req), symbol, client_order_id)

    def account_config(self) -> dict:
        """The account's own trading settings: whether shorting is on, the margin multiplier."""
        c = self._call(self._client.get_account_configurations)
        return {"shorting_enabled": not bool(getattr(c, "no_shorting", False)),
                "max_margin_multiplier": str(getattr(c, "max_margin_multiplier", "") or ""),
                "trading_suspended": bool(getattr(c, "suspend_trade", False))}

    def cancel_open_orders(self) -> None:
        self._call(self._client.cancel_orders)

    def order_status(self, client_order_id: str) -> str:
        """Alpaca status of one order: new, partially_filled, filled, canceled, rejected..."""
        o = self._call(self._client.get_order_by_client_id, client_order_id)
        return _enum(o.status)

    @staticmethod
    def _row(o, symbol: str, client_order_id: str) -> OrderRow:
        return OrderRow(
            id=str(o.id), client_order_id=o.client_order_id or client_order_id, symbol=o.symbol or symbol,
            side=_enum(o.side), qty=_opt(o.qty), notional=_opt(o.notional), filled_qty=_f(o.filled_qty),
            filled_avg_price=_opt(o.filled_avg_price), status=_enum(o.status),
            order_type=_enum(o.order_type or o.type),
            submitted_at=ensure_utc(o.submitted_at) if o.submitted_at else None,
            filled_at=ensure_utc(o.filled_at) if o.filled_at else None,
        )
