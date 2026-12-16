"""Free-fall protection: buy pauses on a SPY drop or account loss, and stop checks between passes."""

from datetime import timedelta

from stockbot.agent import execute, run_guard, run_trade
from stockbot.agent.market import Snap
from stockbot.agent.runner import buy_pause, due_slots, guard_slot
from stockbot.agent.strategies.rules import RulesStrategy
from stockbot.broker import AccountSummary
from stockbot.db import Decision

from conftest import FakeMarket, make_profile, ny
from test_rotation import S, NOW, TightBroker, bought, hold, news, rules


class CrashMarket(FakeMarket):
    """SPY (or any symbol listed) is down `drop` from yesterday's close."""

    def __init__(self, drop=0.04, **kw):
        super().__init__(**kw)
        self.drop = drop

    def snapshots(self, symbols):
        out = super().snapshots(symbols)
        for s in symbols:
            if s == "SPY":
                out[s] = Snap(100.0 * (1 - self.drop), 100.0, 1_000_000)
        return out


def acct(day_pct):
    eq = 200.0
    return AccountSummary(True, "ACTIVE", eq, eq / (1 + day_pct), 50.0, 50.0, 150.0)


def test_pause_triggers():
    p = rules()
    assert buy_pause(p, acct(0.0), FakeMarket())[0] is None
    why, spy = buy_pause(p, acct(0.0), CrashMarket(0.035))
    assert "SPY is down 3.5% today" in why and round(spy, 3) == -0.035
    why, _ = buy_pause(p, acct(-0.06), FakeMarket())
    assert "this account is down 6.0% today" in why
    off = rules(market_drop_pause_pct=0, daily_loss_pause_pct=0)
    assert buy_pause(off, acct(-0.5), CrashMarket(0.2))[0] is None


def test_crash_blocks_buys_and_rotation_but_bad_news_and_stops_still_sell(session):
    p = rules(stop_loss_pct=0.08)
    for sym in ("LAG", "BAD", "SINK"):
        bought(session, "rules", sym, ny(2026, 12, 1, 10, 0))
    news(session, "BAD", -5, NOW - timedelta(minutes=40), 1)
    news(session, "NEWBUY", 5, NOW - timedelta(minutes=30), 2)
    broker = TightBroker([hold("LAG", 60), hold("BAD", 60), hold("SINK", 55, entry=100, price=88)], cash=5.0)

    run = execute(session, p.id, "trade", "2026-12-16 10:00", None,
                  lambda: run_trade(session, S, p, broker, RulesStrategy(), CrashMarket(0.04), NOW))
    sells = sorted(x[0] for x in broker.placed if x[1] == "sell")
    assert sells == ["BAD", "SINK"]  # news sell + stop-loss; LAG not rotated out
    assert not any(x[1] == "buy" for x in broker.placed)
    assert run.summary.startswith("Buys paused: SPY is down 4.0% today")
    assert run.detail["buy_pause"].startswith("SPY is down")
    blocked = {d.symbol: d.reason for d in session.query(Decision).filter_by(status="rejected")}
    assert "buys paused" in blocked["NEWBUY"]


def test_guard_sells_on_stop_without_buying(session):
    p = rules(stop_loss_pct=0.08)
    news(session, "NEWBUY", 5, NOW - timedelta(minutes=5), 1)  # a guard check never buys
    broker = TightBroker([hold("OK", 60), hold("SINK", 55, entry=100, price=90)], cash=80.0)
    run = execute(session, p.id, "guard", "2026-12-16 10:15", None,
                  lambda: run_guard(session, S, p, broker, FakeMarket(), NOW))
    assert [(x[0], x[1]) for x in broker.placed] == [("SINK", "sell")]
    assert "stop-loss" in session.query(Decision).filter_by(symbol="SINK").one().reason

    quiet = TightBroker([hold("OK", 60)], cash=80.0)
    run = execute(session, p.id, "guard", "2026-12-16 10:30", None,
                  lambda: run_guard(session, S, p, quiet, FakeMarket(), NOW))
    assert run.status == "skipped" and quiet.placed == []


def test_guard_needs_a_stop_to_do_anything(session):
    p = rules(stop_loss_pct=0, trail_trigger_pct=0)
    r = run_guard(session, S, p, TightBroker([hold("SINK", 50, price=50)]), FakeMarket(), NOW)
    assert r.status == "skipped" and "No stop-loss or trailing stop" in r.summary


def test_guard_schedule():
    assert guard_slot(ny(2026, 12, 16, 9, 40), 15) is None
    assert guard_slot(ny(2026, 12, 16, 10, 7), 15).strftime("%H:%M") == "10:00"
    assert guard_slot(ny(2026, 12, 16, 15, 52), 15).strftime("%H:%M") == "15:45"
    assert guard_slot(ny(2026, 12, 16, 15, 56), 15) is None

    p = rules(stop_loss_pct=0.08, trade_times="09:45,12:30,15:30")
    due = due_slots(ny(2026, 12, 16, 11, 3), [p], "16:20", True, set())
    assert ("rules", "guard", "2026-12-16 11:00") in due
    assert due_slots(ny(2026, 12, 16, 11, 3), [p], "16:20", True, {("rules", "guard", "2026-12-16 11:00")}) == []
    # no guard in the slot a scheduled pass already covers
    assert not any(k == "guard" for _, k, _ in due_slots(ny(2026, 12, 16, 12, 31), [p], "16:20", True, set()))
    # nothing to guard without stops
    bare = rules(stop_loss_pct=0, trail_trigger_pct=0)
    assert not any(k == "guard" for _, k, _ in due_slots(ny(2026, 12, 16, 11, 3), [bare], "16:20", True, set()))


def test_claude_first_pass_reaches_back_over_the_weekend(session):
    from stockbot.agent.strategies.base import PassInput
    from stockbot.agent.strategies.claude import ClaudeStrategy
    from stockbot.db import AgentRun

    from conftest import FakeBroker, make_item
    from stockbot.ingest import upsert_articles

    monday = ny(2026, 12, 14, 9, 45)
    session.add(AgentRun(profile="claude", kind="trade", slot="2026-12-11 15:30", status="ok",
                         started_at=ny(2026, 12, 11, 15, 30)))
    upsert_articles(session, [make_item(1, symbols=("NVDA",), created=ny(2026, 12, 11, 18, 0))])  # Friday evening
    session.commit()
    b = FakeBroker()
    pi = PassInput(session, S, make_profile("claude", "claude"), b.account(), b.holdings(), monday, FakeMarket(), set())
    assert "NVDA" in ClaudeStrategy(llm=None)._news(pi)
