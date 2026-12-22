"""The dashboard's "Run a pass now" button, and live pause/resume from the dashboard."""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient

from stockbot.agent import RunResult, execute_queued, queued_passes, request_pass
from stockbot.config import Settings
from stockbot.db import AgentRun, session_scope
from stockbot.timeutil import utcnow
from stockbot.web.app import create_app

from conftest import FakeBroker, make_profile
from test_live import web  # noqa: F401  (fixture)


def test_request_queues_once(session):
    run, why = request_pass(session, "rules", None)
    assert run is not None and why == "" and run.status == "queued" and run.slot.startswith("manual ")
    again, why = request_pass(session, "rules", None)
    assert again is None and why == "A pass is already queued."
    other, _ = request_pass(session, "claude", "m")  # other profiles aren't blocked
    assert other is not None
    assert [r.profile for r in queued_passes(session)] == ["rules", "claude"]


def test_queued_pass_runs_and_records(session):
    run, _ = request_pass(session, "rules", None)
    done = execute_queued(session, run, lambda: RunResult("ok", "Bought 1.", 0.0, {"x": 1}))
    assert done.status == "ok" and done.summary == "Bought 1."
    assert queued_passes(session) == []
    assert request_pass(session, "rules", None)[0] is not None  # free again once finished


def test_running_pass_blocks_and_stale_requests_expire(session):
    session.add(AgentRun(profile="rules", kind="trade", slot="2026-12-21 09:45", status="running", started_at=utcnow()))
    session.commit()
    assert request_pass(session, "rules", None) == (None, "A pass is already running.")
    old, _ = request_pass(session, "claude", None, now=utcnow() - timedelta(minutes=30))
    assert queued_passes(session) == []
    session.refresh(old)
    assert old.status == "skipped" and "expired" in old.summary


def _client(db_url, broker, **kw):
    prof = make_profile("rules", strategy="rules", name="Rules")
    return TestClient(create_app(Settings(database_url=db_url, **kw), brokers={"rules": broker}, profiles=[prof], market=None))


def test_button_queues_a_pass(db_url):
    c = _client(db_url, FakeBroker())
    page = c.get("/?p=rules").text
    assert "Run a pass now" in page and 'action="/pass/run"' in page
    r = c.post("/pass/run", data={"p": "rules"}, follow_redirects=True)
    assert "Pass requested" in r.text and "Pass queued…" in r.text
    r = c.post("/pass/run", data={"p": "rules"}, follow_redirects=True)
    assert "A pass is already queued." in r.text
    with session_scope(db_url) as s:
        assert s.query(AgentRun).filter_by(profile="rules", status="queued").count() == 1


def test_button_blocked_when_market_closed_or_agents_off(db_url):
    c = _client(db_url, FakeBroker(market_open=False))
    page = c.get("/?p=rules").text
    assert "The market is closed" in page and 'action="/pass/run"' not in page
    c = _client(db_url, FakeBroker(), agent_enabled=False)
    r = c.post("/pass/run", data={"p": "rules"}, follow_redirects=True)
    assert "Agents are turned off" in r.text
    with session_scope(db_url) as s:
        assert s.query(AgentRun).count() == 0


def test_live_pause_and_resume_from_dashboard(web):  # noqa: F811
    c, broker, _ = web
    c.follow_redirects = False
    page = c.get("/?p=live").text
    assert "⏸ Paused" in page and 'id="dlg-resume"' in page
    assert "The live account is paused. Resume it first." in page  # no live pass while paused
    r = c.post("/live/resume", data={"confirm": "LIVE", "back": "dashboard"})
    assert r.status_code == 303 and r.headers["location"].startswith("/?p=live&msg=Running")
    r = c.post("/live/pause", data={"back": "dashboard"})
    assert r.headers["location"].startswith("/?p=live&msg=Paused") and broker.cancelled == 1
    r = c.post("/live/resume", data={"confirm": "nope", "back": "dashboard"})
    assert r.headers["location"].startswith("/?p=live&err=")
    r = c.post("/live/pause", data={"back": "settings"})  # from the Settings section: it stays open
    assert r.headers["location"].startswith("/?p=live&view=settings&msg=Paused")


def test_live_money_listed_first(web):  # noqa: F811
    c, _, _ = web
    page = c.get("/?p=rules").text
    assert page.index("Live money</a>") < page.index("Rules (inherited)</a>")
    assert '<title>⏸ PAUSED · stockbot · Live money' in c.get("/").text  # opens on Live money by default


def test_settings_live_on_each_dashboard(web):  # noqa: F811
    c, _, _ = web
    c.follow_redirects = False
    page = c.get("/?p=rules").text
    assert "⚙ Settings" in page and 'id="settings" hidden' in page and 'action="/settings/save"' in page
    assert 'href="/settings' not in page  # no separate Settings tab any more
    page = c.get("/?p=rules&view=settings").text
    assert 'id="settings" >' in page and "Rules (inherited) settings" in page and 'http-equiv="refresh"' not in page
    r = c.post("/settings/save", data={"profile": "rules", "stop_loss_pct": "abc"})
    assert r.headers["location"].startswith("/?p=rules&view=settings&err=")
    assert c.get("/settings?p=live").headers["location"] == "/?p=live&view=settings"  # old links still land
    page = c.get("/?p=live&view=settings").text
    assert "Safety checks" in page and "Strategy it follows" in page and 'action="/settings/save"' not in page


def test_popup_start_and_status(db_url):
    from stockbot.db import Decision

    c = _client(db_url, FakeBroker())
    j = c.post("/pass/run", data={"p": "rules"}, headers={"X-Requested-With": "fetch"}).json()
    rid = j["id"]
    assert c.post("/pass/run", data={"p": "rules"}, headers={"X-Requested-With": "fetch"}).json() == {"error": "A pass is already queued."}
    st = c.get(f"/pass/status/{rid}").json()
    assert st["status"] == "queued" and st["actions"] == []
    with session_scope(db_url) as s:
        run = s.get(AgentRun, rid)

        def job():  # the pass records its decisions while it runs
            s.add_all([Decision(profile="rules", symbol="KKR", side="buy", notional=20.0, status="submitted", reason="Record earnings"),
                       Decision(profile="rules", symbol="SOAR", side="buy", notional=20.0, status="rejected", reason="(Blocked: cap)"),
                       Decision(profile="claude", symbol="X", side="buy", notional=5.0, status="submitted", reason="other profile")])
            s.flush()
            return RunResult("ok", "Placed: buy KKR $20.00.")

        execute_queued(s, run, job)
    st = c.get(f"/pass/status/{rid}").json()
    assert st["status"] == "ok" and "KKR" in st["summary"]
    assert [(a["symbol"], a["status"], a["amount"]) for a in st["actions"]] == [("KKR", "placed", "$20.00"), ("SOAR", "blocked", "$20.00")]
    assert c.get("/pass/status/999").status_code == 404
    assert "passStart(this); return false" in c.get("/?p=rules").text


# ---------------------------------------------------------------- preview, then approve


def _rotation_setup(session):
    from test_rotation import NOW as T, TightBroker, bought, hold, news
    from conftest import FakeMarket, ny

    for sym in ("LAG", "SAFE", "FRESH"):
        bought(session, "rules", sym, ny(2026, 12, 1, 10, 0))
    news(session, "FRESH", 4, ny(2026, 12, 15, 11, 0), 1)
    news(session, "NEWBUY", 5, T - timedelta(minutes=30), 2)
    broker = TightBroker([hold("LAG", 60), hold("SAFE", 60), hold("FRESH", 60)])
    return broker, FakeMarket(trend={"LAG": -0.02, "SAFE": 0.0, "SPY": 0.0, "FRESH": -0.03}), T


class NoStrategy:
    def propose(self, pi):
        raise AssertionError("an approved plan must not ask the strategy again")


def test_preview_places_nothing_then_approved_plan_is_placed(session):
    import json

    from stockbot.agent import run_trade
    from stockbot.agent.strategies.rules import RulesStrategy
    from stockbot.db import Decision
    from test_rotation import S, rules

    p = rules()
    broker, market, now = _rotation_setup(session)
    r = run_trade(session, S, p, broker, RulesStrategy(), market, now, preview=True)
    assert r.status == "awaiting" and broker.placed == [] and "until you approve" in r.summary
    assert [(x["symbol"], x["side"], x["status"]) for x in r.detail["preview"]] == [("LAG", "sell", "planned"), ("NEWBUY", "buy", "planned")]
    assert session.query(Decision).filter((Decision.symbol == "NEWBUY") | (Decision.side == "sell")).count() == 0  # nothing recorded yet
    plan = json.loads(json.dumps(r.detail["plan"]))  # it goes through the database as JSON

    r = run_trade(session, S, p, broker, NoStrategy(), market, now, plan=plan)
    assert r.status == "ok" and [(x[0], x[1]) for x in broker.placed] == [("LAG", "sell"), ("NEWBUY", "buy")]
    assert session.query(Decision).filter_by(symbol="NEWBUY", status="submitted").count() == 1


def test_approve_cancel_and_expiry(db_url):
    from stockbot.agent.runner import AWAITING, PLAN_TTL

    c = _client(db_url, FakeBroker())
    h = {"X-Requested-With": "fetch"}

    def waiting_plan(planned_at):
        rid = c.post("/pass/run", data={"p": "rules"}, headers=h).json()["id"]
        with session_scope(db_url) as s:
            run = s.get(AgentRun, rid)
            run.status, run.summary = AWAITING, "Plans 1 order."
            run.detail = {"plan": {}, "planned_at": planned_at.isoformat(),
                          "preview": [{"symbol": "KKR", "side": "buy", "amount": "$20.00", "status": "planned", "reason": "x"}]}
        return rid

    rid = waiting_plan(utcnow())
    st = c.get(f"/pass/status/{rid}").json()
    assert st["status"] == "awaiting" and st["plan"][0]["symbol"] == "KKR" and st["expires"]
    assert "Review plan" in c.get("/?p=rules").text
    assert c.post("/pass/run", data={"p": "rules"}, headers=h).json() == {"error": "A plan is waiting for your approval."}
    assert c.post(f"/pass/approve/{rid}").json() == {"ok": True}
    assert c.get(f"/pass/status/{rid}").json()["status"] == "approved"
    with session_scope(db_url) as s:
        assert [r.id for r in queued_passes(s)] == [rid]  # the agent loop picks it up to place it
        s.get(AgentRun, rid).status = "ok"

    rid = waiting_plan(utcnow())
    c.post(f"/pass/cancel/{rid}")
    st = c.get(f"/pass/status/{rid}").json()
    assert st["status"] == "skipped" and "Cancelled" in st["summary"]

    rid = waiting_plan(utcnow() - PLAN_TTL - timedelta(minutes=1))
    assert "expired" in c.post(f"/pass/approve/{rid}").json()["error"]
    assert c.get(f"/pass/status/{rid}").json()["status"] == "skipped"
