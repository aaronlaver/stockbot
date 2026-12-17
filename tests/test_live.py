"""The real-money account: it follows a paper profile's strategy, starts paused, and every order
passes a gate (running, unlocked in .env, password set, real endpoint) and hard dollar caps."""

import dataclasses
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from stockbot import live
from stockbot.agent import execute, run_trade
from stockbot.agent.strategies.rules import RulesStrategy
from stockbot.broker import AccountSummary
from stockbot.config import Settings
from stockbot.db import Decision, SettingChange
from stockbot.web.app import create_app

from conftest import FakeMarket, make_profile
from test_rotation import NOW, TightBroker, news, rules

READY = dict(alpaca_paper=True, live_trading=True, web_password="pw", live_max_order_usd=25.0,
             live_max_daily_buy_usd=50.0, live_max_loss_usd=20.0, live_max_loss_pct=0.10)


class LiveBroker(TightBroker):
    """A real-money account (paper = False) with $200 and no holdings by default."""

    paper = False

    def __init__(self, holdings=None, cash=190.0, equity=200.0, status="ACTIVE"):
        super().__init__(holdings or [], cash=cash)
        self.equity, self.status = equity, status

    def account(self):
        a = super().account()
        return dataclasses.replace(a, paper=False, status=self.status, equity=self.equity, last_equity=self.equity)


def live_profile(session, s, follows="rules"):
    st = live.state(session)
    st.follows = follows
    session.commit()
    return live.build(st, [rules(max_trades_per_run=5)], s)


def running(session, s, equity=200.0):
    live.resume(session, equity)
    return live.build(live.state(session), [rules(max_trades_per_run=5)], s)


def pass_live(session, s, p, broker, slot="2026-12-16 10:00"):
    return execute(session, p.id, "trade", slot, None,
                   lambda: run_trade(session, s, p, broker, RulesStrategy(), FakeMarket(), NOW))


# ---------------------------------------------------------------- the live profile

def test_starts_paused_and_follows_a_paper_profile(session):
    s = Settings(**READY)
    st = live.state(session)
    assert st.status == "paused" and st.follows is None
    p = live_profile(session, s)
    assert p.id == "live" and p.live and p.strategy == "rules" and not p.enabled
    assert p.alpaca_key_env == "LIVE_ALPACA_API_KEY" and p.options["buy_threshold"] == 4
    assert p.max_order_usd == 25 and p.max_daily_buy_usd == 50
    assert running(session, s).enabled
    assert live.followable([rules(), make_profile("claude"), make_profile("expert", "custom"), p]) \
        == [rules(), make_profile("claude")]


def test_only_the_live_profile_gets_the_real_endpoint(monkeypatch):
    from stockbot.agent import service

    made = []
    monkeypatch.setattr(service, "AlpacaBroker", lambda k, s, paper: made.append(paper) or object())
    monkeypatch.setenv("LIVE_ALPACA_API_KEY", "k")
    monkeypatch.setenv("LIVE_ALPACA_SECRET_KEY", "s")
    monkeypatch.setenv("X_KEY", "k")
    monkeypatch.setenv("X_SECRET", "s")
    from stockbot.db import LiveState

    lp = live.build(LiveState(id=1, status="paused", follows="rules"), [rules()], Settings())
    service.profile_broker(lp)
    service.profile_broker(rules())  # paper profile
    sneaky = dataclasses.replace(rules(), live=True)  # flagged live but not the live slot's keys
    service.profile_broker(sneaky)
    assert made == [False, True, True]


# ---------------------------------------------------------------- the gate

@pytest.mark.parametrize("change, expect", [
    ({}, "paused"),
    ({"live_trading": False}, "locked"),
    ({"web_password": ""}, "WEB_PASSWORD"),
])
def test_gate_blocks_orders(session, change, expect):
    s = Settings(**{**READY, **change})
    p = live_profile(session, s)
    if expect != "paused":
        p = running(session, s)
    news(session, "GOOD", 5, NOW - timedelta(minutes=20), 1)
    broker = LiveBroker()
    run = pass_live(session, s, p, broker)
    assert run.status == "skipped" and expect in run.summary and broker.placed == []


def test_live_profile_on_paper_keys_is_refused(session):
    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    paper = TightBroker([], cash=190.0)
    run = pass_live(session, s, p, paper)
    assert run.status == "skipped" and "paper account" in run.summary and paper.placed == []


def test_paper_profile_on_a_real_account_is_refused(session):
    broker = LiveBroker()
    run = execute(session, "rules", "trade", "2026-12-16 10:00", None,
                  lambda: run_trade(session, Settings(**READY), rules(), broker, RulesStrategy(), FakeMarket(), NOW))
    assert run.status == "skipped" and broker.placed == []


# ---------------------------------------------------------------- caps

def test_dollar_caps_from_env(session):
    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    p = dataclasses.replace(p, options={**p.options, "buy_pct": 0.30})  # $60 wanted per buy
    for i, sym in enumerate(("AAA", "BBB", "CCC")):
        news(session, sym, 5, NOW - timedelta(minutes=30 - i), 10 + i)
    broker = LiveBroker(cash=1000.0, equity=1000.0)
    run = pass_live(session, s, p, broker)
    buys = [(x[0], x[2]) for x in broker.placed if x[1] == "buy"]
    assert [n for _, n in buys] == [25.0, 25.0]  # $25 per order, $50 per day
    assert "live daily cap (.env)" in run.summary or "buys" in run.summary
    reasons = " ".join(d.reason for d in session.query(Decision).filter_by(profile="live"))
    assert "live per-order cap (.env)" in reasons


def test_daily_cap_counts_earlier_buys(session):
    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    session.add(Decision(profile="live", symbol="OLD", side="buy", status="submitted", notional=45.0,
                         reason="Rule: earlier", created_at=NOW - timedelta(minutes=5), client_order_id="x1"))
    session.commit()
    news(session, "NEW", 5, NOW - timedelta(minutes=20), 1)
    broker = LiveBroker(cash=1000.0, equity=1000.0)
    pass_live(session, s, p, broker, slot="2026-12-16 12:30")
    assert [(x[0], x[2]) for x in broker.placed if x[1] == "buy"] == [("NEW", 5.0)]


# ---------------------------------------------------------------- pausing itself

def test_loss_limit_pauses_and_cancels_orders(session):
    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s, equity=200.0)
    pass_live(session, s, p, LiveBroker(equity=181.0))  # down $19: under both $20 and 10% of $200
    assert live.state(session).status == "running"
    broker = LiveBroker(equity=179.5)
    run = pass_live(session, s, p, broker, slot="2026-12-16 12:30")
    st = live.state(session)
    assert st.status == "paused" and st.reason.startswith("Loss limit") and broker.cancelled == 1
    assert "paused itself" in run.summary


def test_pct_loss_limit_applies_when_smaller(session):
    s = Settings(**{**READY, "live_max_loss_usd": 100.0})
    live_profile(session, s)
    p = running(session, s, equity=150.0)  # 10% = $15
    pass_live(session, s, p, LiveBroker(equity=134.0))
    assert live.state(session).status == "paused"


def test_inactive_account_and_failed_orders_pause_it(session):
    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    pass_live(session, s, p, LiveBroker(status="ACCOUNT_CLOSED"))
    assert "ACCOUNT_CLOSED" in live.state(session).reason

    p = running(session, s)
    for i in range(3):
        session.add(Decision(profile="live", symbol=f"E{i}", side="buy", status="error", reason="Order failed",
                             created_at=NOW - timedelta(minutes=10 - i), client_order_id=f"e{i}"))
    session.commit()
    pass_live(session, s, p, LiveBroker(), slot="2026-12-16 12:30")
    assert "orders failed" in live.state(session).reason


def test_shorting_on_blocks_buys_but_not_sells(session):
    from stockbot.broker import Holding

    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    news(session, "BAD", -5, NOW - timedelta(minutes=25), 1)
    news(session, "GOOD", 5, NOW - timedelta(minutes=20), 2)
    session.add(Decision(profile="live", symbol="BAD", side="buy", status="submitted", notional=20.0, reason="Rule",
                         created_at=NOW - timedelta(days=3), client_order_id="b1"))
    session.commit()
    broker = LiveBroker([Holding("BAD", 2, 10, 10, 20, 20, 0, 0, 0)])
    broker.config = {**broker.config, "shorting_enabled": True}
    run = pass_live(session, s, p, broker)
    assert [(x[0], x[1]) for x in broker.placed] == [("BAD", "sell")]
    assert "shorting is turned on" in run.summary


# ---------------------------------------------------------------- the dashboard

@pytest.fixture
def web(db_url, monkeypatch):
    monkeypatch.setenv("LIVE_ALPACA_API_KEY", "k")
    monkeypatch.setenv("LIVE_ALPACA_SECRET_KEY", "s")
    s = Settings(database_url=db_url, **READY)
    from stockbot.db import session_scope

    with session_scope(db_url) as session:
        lp = live_profile(session, s)
    broker = LiveBroker()
    profiles = [rules(name="Rules (inherited)"), lp]
    c = TestClient(create_app(s, brokers={"rules": TightBroker([]), "live": broker}, profiles=profiles, market=None))
    c.auth = ("", "pw")
    return c, broker, db_url


def test_resume_needs_typed_live(web):
    c, broker, db_url = web
    r = c.post("/live/resume", data={"confirm": "live"}, follow_redirects=True)
    assert "Type LIVE to resume" in r.text
    r = c.post("/live/resume", data={"confirm": "LIVE"}, follow_redirects=True)
    assert "Running. The loss limit counts from $200.00" in r.text
    from stockbot.db import session_scope

    with session_scope(db_url) as session:
        assert live.state(session).status == "running"
        assert session.query(SettingChange).filter_by(profile="live", key="live_status").count() == 1


def test_pause_cancels_orders(web):
    c, broker, db_url = web
    c.post("/live/resume", data={"confirm": "LIVE"})
    r = c.post("/live/pause", follow_redirects=True)
    assert "Paused." in r.text and broker.cancelled == 1


def test_switching_keeps_holdings_unless_sell_is_confirmed(web):
    from stockbot.broker import Holding

    c, broker, _ = web
    broker._holdings = [Holding("XYZ", 2, 10, 10, 20, 20, 0, 0, 0)]
    r = c.post("/live/follow", data={"profile": "rules"}, follow_redirects=True)
    assert "Current holdings were kept" in r.text and broker.placed == []
    r = c.post("/live/follow", data={"profile": "rules", "sell_all": "on"}, follow_redirects=True)
    assert "Type SELL" in r.text and broker.placed == []
    r = c.post("/live/follow", data={"profile": "rules", "sell_all": "on", "confirm_sell": "SELL"}, follow_redirects=True)
    assert "Sold 1 holding: XYZ" in r.text and broker.placed[0][:2] == ("XYZ", "sell")


def test_themes(web):
    c, broker, _ = web
    assert 'data-theme="paper"' in c.get("/?p=rules").text
    page = c.get("/?p=live").text
    assert 'data-theme="paused"' in page and "Live money · paused" in page and "icon-paused.svg" in page
    c.post("/live/resume", data={"confirm": "LIVE"})
    page = c.get("/?p=live").text
    assert 'data-theme="live"' in page and "Live money · following Rules (inherited)" in page
    assert "● Live · Rules (inherited)" in c.get("/compare").text  # the header chip on every page
    settings_page = c.get("/settings?p=live").text
    assert "Safety checks" in settings_page and "Hard limits" in settings_page and 'id="dlg-resume"' in settings_page


def test_stalled_news_blocks_live_buys(session):
    from stockbot.db import Article

    s = Settings(**READY)
    live_profile(session, s)
    p = running(session, s)
    news(session, "GOOD", 5, NOW - timedelta(minutes=20), 1)
    session.query(Article).update({Article.ingested_at: NOW - timedelta(minutes=50)})
    session.commit()
    broker = LiveBroker()
    run = pass_live(session, s, p, broker)
    assert broker.placed == [] and "news feed has stalled" in run.summary
