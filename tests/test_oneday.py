"""The one-day-hold variant of Rules: sell everything at the next open, buy fresh during the day."""

from datetime import timedelta

from stockbot.agent import execute, run_open_exit
from stockbot.agent.profiles import Profile, one_per_account
from stockbot.agent.runner import due_slots
from stockbot.broker import Holding
from stockbot.db import Decision

from conftest import FakeMarket, ny
from test_rotation import S, TightBroker, bought, news, pass_, rules

OPEN = ny(2026, 12, 17, 9, 22)  # Thursday, before the open
FIRST = ny(2026, 12, 17, 9, 45)


def oneday(**kw):
    return rules(options={"sell_at_open": True}, **kw)


def h(sym, qty, price=10.0, entry=9.0):
    return Holding(sym, qty, entry, price, qty * price, qty * entry, qty * (price - entry), price / entry - 1, 0.0)


class PreOpenBroker(TightBroker):
    def clock(self):
        c = super().clock()
        c.is_open = False
        return c


def test_scheduled_only_in_the_window_and_only_for_one_day_profiles():
    p, plain = oneday(), rules()
    assert ("rules", "open_exit", "2026-12-17 09:20") in due_slots(OPEN, [p], "16:20", True, set())
    assert not any(k == "open_exit" for _, k, _ in due_slots(OPEN, [plain], "16:20", True, set()))
    assert not any(k == "open_exit" for _, k, _ in due_slots(ny(2026, 12, 17, 9, 29), [p], "16:20", True, set()))
    assert due_slots(OPEN, [p], "16:20", True, {("rules", "open_exit", "2026-12-17 09:20")}) == []


def test_sells_everything_whole_shares_in_the_auction(session):
    broker = PreOpenBroker([h("WHOLE", 3), h("FRAC", 1.75)])
    run = execute(session, "rules", "open_exit", "2026-12-17 09:20", None,
                  lambda: run_open_exit(session, S, oneday(), broker, OPEN))
    assert sorted((x[0], x[1], x[3]) for x in broker.placed) == [("FRAC", "sell", 1.75), ("WHOLE", "sell", 3)]
    assert broker.at_open == ["WHOLE"]
    reasons = {d.symbol: d.reason for d in session.query(Decision)}
    assert "opening auction" in reasons["WHOLE"] and "sold at the open" in reasons["FRAC"]
    assert run.summary.startswith("Selling 2 holdings at the open")


def test_rebuys_only_on_news_newer_than_the_original_buy(session):
    p = oneday()
    bought(session, "rules", "OLD", ny(2026, 12, 16, 12, 30))
    bought(session, "rules", "NEWS", ny(2026, 12, 16, 12, 30))
    news(session, "OLD", 5, ny(2026, 12, 16, 12, 0), 1)  # the story it bought on yesterday
    news(session, "NEWS", 5, ny(2026, 12, 16, 12, 0), 2)
    news(session, "NEWS", 5, ny(2026, 12, 17, 7, 0), 3)  # fresh story this morning
    run_open_exit(session, S, p, PreOpenBroker([h("OLD", 2), h("NEWS", 2)]), OPEN)
    session.commit()

    broker = TightBroker([], cash=200.0)
    run = pass_(session, p, broker, FakeMarket(), now=FIRST, slot="2026-12-17 09:45")
    assert [x[0] for x in broker.placed if x[1] == "buy"] == ["NEWS"]  # not blocked as a same-day reversal
    assert "OLD (sold at the open, no news since it was bought)" not in run.summary  # OLD's story is outside the window anyway


def test_open_sales_dont_use_up_the_trade_cap(session):
    p = oneday(max_trades_per_run=1, max_trades_per_day=1)
    run_open_exit(session, S, p, PreOpenBroker([h("A", 2), h("B", 2), h("C", 2)]), OPEN)
    session.commit()
    news(session, "NEW", 5, FIRST - timedelta(minutes=30), 1)
    broker = TightBroker([], cash=200.0)
    pass_(session, p, broker, FakeMarket(), now=FIRST, slot="2026-12-17 09:45")
    assert [x[0] for x in broker.placed if x[1] == "buy"] == ["NEW"]


def test_two_profiles_cant_share_an_account():
    a = Profile(id="oneday", name="", strategy="rules", enabled=True, alpaca_key_env="EXPERT_ALPACA_API_KEY")
    b = Profile(id="expert", name="", strategy="custom", enabled=True, alpaca_key_env="EXPERT_ALPACA_API_KEY")
    one_per_account([a, b])
    assert a.enabled and not b.enabled
