"""Hard limits on what the agent can do. The model proposes; this code decides what actually runs."""

from __future__ import annotations

from dataclasses import dataclass

from stockbot.agent.schema import TradeIdea
from stockbot.broker import AccountSummary, AssetInfo, Holding
from stockbot.config import Settings


@dataclass
class Verdict:
    idea: TradeIdea
    approved: bool
    note: str  # why rejected, or what was adjusted
    notional: float | None = None  # buys
    qty: float | None = None  # sells
    article_ids: list[int] | None = None


@dataclass
class RiskState:
    account: AccountSummary
    holdings: dict[str, Holding]
    market_open: bool
    paper: bool
    trades_today: int
    bought_today: set[str]
    sold_today: set[str]
    valid_article_ids: set[int]
    symbols_by_article: dict[int, set[str]]


def review(ideas: list[TradeIdea], state: RiskState, s: Settings, asset_lookup) -> list[Verdict]:
    """Check every idea. Approved buys reduce available cash for the ones after them."""
    out: list[Verdict] = []
    cash = state.account.cash
    reserve = state.account.equity * s.risk_min_cash_pct
    approved_count = 0

    for idea in ideas:
        sym = idea.symbol.strip().upper()
        idea = idea.model_copy(update={"symbol": sym})

        def reject(note: str) -> None:
            out.append(Verdict(idea, False, note))

        if not state.paper:
            reject("live trading is disabled; stockbot only trades the paper account")
            continue
        if not state.market_open:
            reject("market is closed")
            continue
        if approved_count >= s.risk_max_trades_per_run:
            reject(f"limit of {s.risk_max_trades_per_run} trades per run reached")
            continue
        if state.trades_today + approved_count >= s.risk_max_trades_per_day:
            reject(f"limit of {s.risk_max_trades_per_day} trades per day reached")
            continue
        cited = [a for a in idea.article_ids if a in state.valid_article_ids and sym in state.symbols_by_article.get(a, set())]
        if not cited:
            reject("no supporting article about this stock among the signals provided")
            continue

        if idea.action == "buy":
            if sym in state.sold_today:
                reject("sold earlier today; not buying it back the same day")
                continue
            try:
                asset: AssetInfo = asset_lookup(sym)
            except Exception as e:
                reject(f"could not look up {sym}: {e}")
                continue
            if not asset.tradable or not asset.fractionable:
                reject(f"{sym} can't be bought in dollar amounts on Alpaca")
                continue
            amount = max(0.0, float(idea.amount_usd))
            notes = []
            caps = {
                "per-order cap": state.account.equity * s.risk_max_order_pct,
                "cash reserve": cash - reserve,
                "per-stock cap": state.account.equity * s.risk_max_position_pct
                - (state.holdings[sym].market_value if sym in state.holdings else 0.0),
            }
            for name, cap in caps.items():
                if amount > cap:
                    amount = max(0.0, cap)
                    notes.append(f"reduced to ${amount:,.2f} by the {name}")
            amount = round(amount, 2)
            if amount < s.risk_min_order_usd:
                reject("; ".join(notes) or f"amount under ${s.risk_min_order_usd:.2f} minimum")
                continue
            cash -= amount
            approved_count += 1
            out.append(Verdict(idea, True, "; ".join(notes), notional=amount, article_ids=cited))

        else:  # sell
            held = state.holdings.get(sym)
            if held is None or held.qty <= 0:
                reject(f"not holding {sym}")
                continue
            if sym in state.bought_today:
                reject("bought earlier today; not selling it the same day")
                continue
            frac = min(1.0, max(0.0, float(idea.sell_fraction)))
            if frac <= 0:
                reject("sell fraction was 0")
                continue
            qty = held.qty if frac >= 0.99 else round(held.qty * frac, 6)
            if qty * held.current_price < s.risk_min_order_usd and frac < 0.99:
                reject(f"sale would be under ${s.risk_min_order_usd:.2f}")
                continue
            approved_count += 1
            out.append(Verdict(idea, True, "", qty=qty, article_ids=cited))
    return out
