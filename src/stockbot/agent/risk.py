"""Hard limits on what any strategy can do. Strategies propose; this code decides what actually runs."""

from __future__ import annotations

from dataclasses import dataclass, field

from stockbot.agent.profiles import Profile
from stockbot.agent.schema import TradeIdea
from stockbot.broker import AccountSummary, AssetInfo, Holding


@dataclass
class Idea:
    trade: TradeIdea
    forced: bool = False  # code-enforced exit (stop-loss, time stop): skips article and count limits
    rotation: bool = False  # sold to fund a stronger buy: cites the buy's article


@dataclass
class Verdict:
    idea: Idea
    approved: bool
    note: str  # why rejected, or what was adjusted
    notional: float | None = None  # buys
    qty: float | None = None  # sells
    article_ids: list[int] = field(default_factory=list)

    @property
    def trade(self) -> TradeIdea:
        return self.idea.trade


@dataclass
class RiskState:
    account: AccountSummary
    holdings: dict[str, Holding]
    market_open: bool
    paper: bool
    trades_today: int  # buys placed earlier today
    bought_today: set[str]
    sold_today: set[str]
    valid_article_ids: set[int]
    symbols_by_article: dict[int, set[str]]
    universe: set[str] | None = None  # if set, buys must be in it
    earnings_days_away: dict[str, int] = field(default_factory=dict)
    excluded: set[str] = field(default_factory=set)  # owner's do-not-buy list
    buy_pause: str | None = None  # free-fall protection: why buys (and rotation) are paused
    live_ok: bool = False  # the real-money profile, already through stockbot.live.gate()
    live_bought_today_usd: float = 0.0  # for the .env daily cap


def review(ideas: list[Idea], state: RiskState, p: Profile, asset_lookup) -> list[Verdict]:
    """Check every idea in order. Approved buys reduce the cash available to the ones after them."""
    out: list[Verdict] = []
    cash = state.account.cash
    eq = state.account.equity
    reserve = eq * p.min_cash_pct
    approved = 0
    live_spent = 0.0
    selling: set[str] = set()

    for item in ideas:
        t = item.trade.model_copy(update={"symbol": item.trade.symbol.strip().upper()})
        item = Idea(t, item.forced, item.rotation)
        sym = t.symbol

        def reject(note: str) -> None:
            out.append(Verdict(item, False, note))

        if not state.paper and not (state.live_ok and p.live):
            reject("real-money trading is only allowed for the live profile")
            continue
        if not state.market_open:
            reject("market is closed")
            continue

        if t.action == "sell":
            held = state.holdings.get(sym)
            if held is None or held.qty <= 0:
                reject(f"not holding {sym}")
                continue
            if sym in selling:
                reject(f"already selling {sym} this run")
                continue
            if item.rotation and state.buy_pause:
                reject(f"not rotating, buys are paused: {state.buy_pause}")
                continue
            if not item.forced:
                if sym in state.bought_today:
                    reject("bought earlier today; not selling it the same day")
                    continue
                if not item.rotation and not _cited(t, state):
                    reject("no supporting article about this stock among the news provided")
                    continue
            frac = 1.0 if item.forced else min(1.0, max(0.0, float(t.sell_fraction)))
            if frac <= 0:
                reject("sell fraction was 0")
                continue
            qty = held.qty if frac >= 0.99 else round(held.qty * frac, 6)
            if frac < 0.99 and qty * held.current_price < p.min_order_usd:
                reject(f"sale would be under ${p.min_order_usd:.2f}")
                continue
            selling.add(sym)  # sells never count toward the buy caps
            cash += qty * held.current_price  # proceeds; the runner waits for the fill before buying
            out.append(Verdict(item, True, "", qty=qty, article_ids=_cited(t, state)))
            continue

        # buy
        if state.buy_pause:
            reject(f"buys paused: {state.buy_pause}")
            continue
        if sym in state.excluded:
            reject(f"{sym} is on your exclude list")
            continue
        if approved >= p.max_trades_per_run:
            reject(f"limit of {p.max_trades_per_run} buys per pass reached")
            continue
        if state.trades_today + approved >= p.max_trades_per_day:
            reject(f"limit of {p.max_trades_per_day} buys per day reached")
            continue
        if state.universe is not None and sym not in state.universe:
            reject(f"{sym} isn't in today's list of liquid candidates")
            continue
        cited = _cited(t, state)
        if not cited:
            reject("no supporting article about this stock among the news provided")
            continue
        if sym in state.sold_today or sym in selling:
            reject("sold today; not buying it back the same day")
            continue
        days = state.earnings_days_away.get(sym)
        if p.earnings_blackout_days and days is not None and days <= p.earnings_blackout_days:
            reject(f"reports earnings in {days} trading day{'s' if days != 1 else ''}; too close to buy")
            continue
        try:
            asset: AssetInfo = asset_lookup(sym)
        except Exception as e:
            reject(f"could not look up {sym}: {e}")
            continue
        if not asset.tradable or not asset.fractionable:
            reject(f"{sym} can't be bought in dollar amounts on Alpaca")
            continue
        amount = max(0.0, float(t.amount_usd))
        notes = []
        caps = {
            "per-order cap": eq * p.max_order_pct,
            "cash reserve": cash - reserve,
            "per-stock cap": eq * p.max_position_pct - (state.holdings[sym].market_value if sym in state.holdings else 0.0),
        }
        if p.live:  # hard dollar caps from .env, on top of the followed profile's percentages
            caps["live per-order cap (.env)"] = p.max_order_usd
            caps["live daily cap (.env)"] = p.max_daily_buy_usd - state.live_bought_today_usd - live_spent
        for name, cap in caps.items():
            if amount > cap:
                amount = max(0.0, cap)
                notes.append(f"reduced to ${amount:,.2f} by the {name}")
        amount = round(amount, 2)
        if amount < p.min_order_usd:
            reject("; ".join(notes) or f"amount under ${p.min_order_usd:.2f} minimum")
            continue
        cash -= amount
        live_spent += amount
        approved += 1
        out.append(Verdict(item, True, "; ".join(notes), notional=amount, article_ids=cited))
    return out


def _cited(t: TradeIdea, state: RiskState) -> list[int]:
    return [a for a in t.article_ids if a in state.valid_article_ids and t.symbol in state.symbols_by_article.get(a, set())]
