"""Rules profile: rotation, trailing stop, morning review, overnight news window, and fill waiting."""

from datetime import date, timedelta

from stockbot.agent import execute, run_premarket, run_trade
from stockbot.agent import runner
from stockbot.agent.runner import due_slots, forced_exits, trailing_exits, wait_for_fills
from stockbot.agent.strategies.rules import RulesStrategy
from stockbot.broker import AccountSummary, Holding
from stockbot.config import Settings
from stockbot.db import AgentRun, Decision, EarningsDate
from stockbot.ingest import upsert_articles
from stockbot.scoring import run_scoring

from conftest import FakeBroker, FakeMarket, FakeScorer, make_item, make_profile, ny

S = Settings(database_url="sqlite://", alpaca_paper=True)
NOW = ny(2026, 12, 16, 10, 0)  # Wednesday


def news(session, sym, sentiment, created, id_, headline=None, event_type="earnings"):
    upsert_articles(session, [make_item(id_, symbols=(sym,), created=created, headline=headline or f"{sym} story {id_}")])
    session.commit()
    run_scoring(session, FakeScorer(sentiment=sentiment, event_type=event_type), 6, 3)


def bought(session, profile, sym, when, price=100.0):
    session.add(Decision(profile=profile, symbol=sym, side="buy", status="submitted", reason="Rule: bought",
                         notional=20.0, ref_price=price, created_at=when, client_order_id=f"b-{profile}-{sym}"))
    session.commit()


def hold(sym, value, entry=100.0, price=100.0):
    qty = value / price
    return Holding(sym, qty, entry, price, value, qty * entry, value - qty * entry, price / entry - 1, 0.0)


class TightBroker(FakeBroker):
    """$200 account with $5 cash after the reserve, so any buy needs a rotation."""

    def __init__(self, holdings, cash=15.0, **kw):
        super().__init__(holdings=holdings, **kw)
        self.cash = cash

    def place_order(self, symbol, side, client_order_id, notional=None, qty=None, at_open=False):
        out = super().place_order(symbol, side, client_order_id, notional, qty, at_open)
        if side == "sell" and self.fill_status == "filled":
            h = next(x for x in self._holdings if x.symbol == symbol)
            self.cash += qty * h.current_price
        return out

    def account(self):
        eq = self.cash + sum(h.market_value for h in self._holdings)
        return AccountSummary(True, "ACTIVE", eq, eq, self.cash, self.cash, eq - self.cash)


def rules(**kw):
    opts = {"buy_threshold": 4, "sell_threshold": -4, "buy_pct": 0.10, "rotation": True, **kw.pop("options", {})}
    base = {"max_trades_per_run": 5, "max_trades_per_day": 10, "min_cash_pct": 0.05, **kw}
    return make_profile("rules", "rules", options=opts, **base)


def pass_(session, p, broker, market, now=NOW, slot="2026-12-16 10:00"):
    run = execute(session, p.id, "trade", slot, None,
                  lambda: run_trade(session, S, p, broker, RulesStrategy(), market, now))
    run.started_at = now  # execute() stamps the real clock; keep the test's timeline
    session.commit()
    return run


# ---------------------------------------------------------------- rotation


def test_rotation_sells_the_weakest_holding_to_fund_a_strong_buy(session):
    p = rules()
    for sym in ("LAG", "SAFE", "FRESH"):
        bought(session, "rules", sym, ny(2026, 12, 1, 10, 0))
    news(session, "FRESH", 4, ny(2026, 12, 15, 11, 0), 1)       # good news yesterday: protected
    news(session, "NEWBUY", 5, NOW - timedelta(minutes=30), 2)  # the buy that needs cash
    broker = TightBroker([hold("LAG", 60), hold("SAFE", 60), hold("FRESH", 60)])
    # LAG fell vs SPY over 3 days; SAFE kept pace; both bought 11+ trading days ago (stale)
    market = FakeMarket(trend={"LAG": -0.02, "SAFE": 0.0, "SPY": 0.0, "FRESH": -0.03})

    run = pass_(session, p, broker, market)
    assert run.status == "ok", run.summary
    sides = [(x[0], x[1]) for x in broker.placed]
    assert sides == [("LAG", "sell"), ("NEWBUY", "buy")]  # FRESH lags more but is protected by its +4
    sell = session.query(Decision).filter_by(symbol="LAG", side="sell").one()
    assert sell.reason.startswith("Rotate: trimmed to fund NEWBUY (news +5).") and "vs SPY" in sell.reason
    buy = session.query(Decision).filter_by(symbol="NEWBUY").one()
    assert buy.status == "submitted" and buy.notional > 15
    assert "plus 1 rotation sale" in run.summary


def test_no_rotation_when_buy_is_not_stronger_or_cap_is_used(session):
    p = rules(options={"rotation_day_pct": 0.20})
    bought(session, "rules", "MEH", ny(2026, 12, 1, 10, 0))
    news(session, "MEH", 4, ny(2026, 12, 8, 10, 0), 1)  # latest +4, old enough not to protect it
    news(session, "NEWBUY", 4, NOW - timedelta(minutes=30), 2)
    broker = TightBroker([hold("MEH", 180)])
    pass_(session, p, broker, FakeMarket(trend={"MEH": -0.02}))
    assert not [x for x in broker.placed if x[1] == "sell"]  # +4 buy isn't stronger than MEH's +4

    news(session, "BIG", 5, NOW + timedelta(minutes=20), 3)
    broker2 = TightBroker([hold("MEH", 180)])
    pass_(session, p, broker2, FakeMarket(trend={"MEH": -0.02}), now=NOW + timedelta(minutes=30), slot="2026-12-16 10:30")
    assert ("MEH", "sell") in [(x[0], x[1]) for x in broker2.placed]
    sell = session.query(Decision).filter_by(symbol="MEH", side="sell").one()
    assert "trimmed" in sell.reason  # $20 needed from a $180 position: trims, doesn't dump it

    # Today's rotations now count against the 20% daily cap ($38 of a ~$195 account)
    sell.ref_price, sell.qty = 100.0, 0.36
    session.commit()
    news(session, "HUGE", 5, NOW + timedelta(minutes=50), 4)
    broker3 = TightBroker([hold("MEH", 160)])
    run = pass_(session, p, broker3, FakeMarket(trend={"MEH": -0.02}), now=NOW + timedelta(hours=1), slot="2026-12-16 11:00")
    assert not [x for x in broker3.placed if x[1] == "sell"]
    assert "rotation limit" in str(run.detail)


def test_buys_wait_for_sells_to_fill(session, monkeypatch):
    p = rules()
    bought(session, "rules", "LAG", ny(2026, 12, 1, 10, 0))
    news(session, "NEWBUY", 5, NOW - timedelta(minutes=30), 1)
    broker = TightBroker([hold("LAG", 180)])
    broker.fill_status = "new"  # the sale never fills
    monkeypatch.setattr(runner, "FILL_TIMEOUT", 0)
    pass_(session, p, broker, FakeMarket(trend={"LAG": -0.02}))
    assert [(x[0], x[1]) for x in broker.placed] == [("LAG", "sell"), ("NEWBUY", "buy")]
    buy = session.query(Decision).filter_by(symbol="NEWBUY").one()
    assert buy.notional < 6 and "cash available after sales" in buy.reason  # only the real cash on hand


def test_wait_for_fills():
    b = FakeBroker()
    assert wait_for_fills(b, ["a", "b"], timeout=0)
    b.fill_status = "canceled"
    assert not wait_for_fills(b, ["a"], timeout=5)
    b.fill_status = "new"
    assert not wait_for_fills(b, ["a"], timeout=0, sleep=lambda s: None)


# ---------------------------------------------------------------- news window


def test_first_pass_of_the_day_sees_overnight_news(session):
    p = rules()
    session.add(AgentRun(profile="rules", kind="trade", slot="2026-12-15 15:30", status="ok",
                         started_at=ny(2026, 12, 15, 15, 30), cost_usd=0))
    session.commit()
    news(session, "OVER", 5, ny(2026, 12, 15, 18, 0), 1)  # after-hours, 16 hours before the pass
    broker = FakeBroker(holdings=[])
    pass_(session, p, broker, FakeMarket(), now=ny(2026, 12, 16, 9, 45), slot="2026-12-16 09:45")
    assert ("OVER", "buy") in [(x[0], x[1]) for x in broker.placed]


# ---------------------------------------------------------------- trailing stop


def test_trailing_stop(session):
    p = rules(trail_trigger_pct=0.10, trail_pct=0.05)
    bought(session, "rules", "GRAL", ny(2026, 12, 1, 10, 0))
    market = FakeMarket(prices={"GRAL": 120.0})  # closed at $120 every day since the buy
    falling = hold("GRAL", 113, entry=100.0, price=113.0)  # peaked +20%, now 5.8% off the high
    out = trailing_exits(session, p, [falling], NOW, market)
    assert "Peaked +20.0% above cost, now 5.8% below that high (+13.0% from cost)" in out["GRAL"]
    assert not trailing_exits(session, p, [hold("GRAL", 116, entry=100.0, price=116.0)], NOW, market)  # 3.3% off
    assert not trailing_exits(session, p, [hold("GRAL", 100, entry=112.0, price=100.0)], NOW, market)  # never armed
    assert not trailing_exits(session, rules(trail_trigger_pct=0.0), [falling], NOW, market)
    assert [i.trade.symbol for i in forced_exits(session, p, [falling], NOW, market)] == ["GRAL"]


# ---------------------------------------------------------------- morning review


def test_morning_review_verdicts_and_sale_at_open(session):
    p = rules(premarket_review=True, premarket_gap_pct=0.05)
    pre = ny(2026, 12, 16, 9, 0)
    news(session, "BAD", -5, ny(2026, 12, 15, 20, 0), 1, "BAD guidance cut")
    news(session, "DROP", -2, ny(2026, 12, 16, 7, 0), 2, "DROP downgraded")
    news(session, "OLD", -5, ny(2026, 12, 15, 11, 0), 3)  # before yesterday's close: not overnight
    news(session, "GOOD", 4, ny(2026, 12, 16, 6, 0), 4, "GOOD wins contract")
    session.add(EarningsDate(symbol="EARN", report_date=date(2026, 12, 17), time_of_day="post-market"))
    session.commit()
    holdings = [hold(s, 20) for s in ("BAD", "DROP", "GAP", "EARN", "GOOD", "OLD")]
    broker = FakeBroker(holdings=holdings, market_open=False)
    market = FakeMarket(trend={"DROP": -0.06, "GAP": -0.07})  # last close above today's price: gaps down

    run = execute(session, "rules", "premarket", "2026-12-16 09:00", None,
                  lambda: run_premarket(session, S, p, broker, market, pre))
    v = {h["symbol"]: h for h in run.detail["holdings"]}
    assert v["BAD"]["verdict"] == "exit" and "BAD guidance cut" in v["BAD"]["reason"]
    assert v["DROP"]["verdict"] == "exit" and v["DROP"]["gap_pct"] == -6.0
    assert v["GAP"]["verdict"] == "watch" and "no news" in v["GAP"]["reason"]
    assert v["EARN"]["verdict"] == "watch" and "tomorrow" in v["EARN"]["reason"]
    assert v["GOOD"]["verdict"] == "ok" and v["GOOD"]["article"]["headline"] == "GOOD wins contract"
    assert v["OLD"]["verdict"] == "ok"
    assert "Selling at the open: BAD, DROP." in run.summary and broker.placed == []  # never trades itself

    exits = forced_exits(session, p, holdings, ny(2026, 12, 16, 9, 45), None)
    assert sorted(i.trade.symbol for i in exits) == ["BAD", "DROP"]
    assert exits[0].trade.reason.startswith("Exit: morning review,")

    p2 = rules(premarket_review=True, premarket_earnings_exit=True)
    run2 = run_premarket(session, S, p2, broker, market, pre)
    assert {h["symbol"]: h["verdict"] for h in run2.detail["holdings"]}["EARN"] == "exit"


def test_morning_review_is_scheduled():
    p = rules(premarket_review=True, premarket_time="09:00")
    due = due_slots(ny(2026, 12, 16, 9, 5), [p], "16:20", True, set())
    assert ("rules", "premarket", "2026-12-16 09:00") in due
    assert not due_slots(ny(2026, 12, 16, 9, 5), [rules()], "16:20", True, set())


def test_sells_dont_use_up_the_buy_cap(session):
    p = rules(max_trades_per_run=2, max_trades_per_day=2)
    for i, sym in enumerate(("BAD1", "BAD2", "BAD3")):
        bought(session, "rules", sym, ny(2026, 12, 10, 10, 0))
        news(session, sym, -5, NOW - timedelta(minutes=40), 10 + i)
    for i, sym in enumerate(("GOOD1", "GOOD2", "GOOD3")):
        news(session, sym, 5, NOW - timedelta(minutes=30 - i), 20 + i)
    broker = TightBroker([hold("BAD1", 20), hold("BAD2", 20), hold("BAD3", 20)], cash=150.0)
    run = pass_(session, p, broker, FakeMarket())
    assert sorted(x[0] for x in broker.placed if x[1] == "sell") == ["BAD1", "BAD2", "BAD3"]
    assert len([x for x in broker.placed if x[1] == "buy"]) == 2
    assert "limit of 2 buys per pass reached" in run.summary
