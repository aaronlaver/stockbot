import json
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from stockbot.agent import ALL, done_slots, due_slots, execute, load_profiles, run_briefing, run_trade
from stockbot.agent import earnings as earn
from stockbot.agent.market import Snap, compute_features
from stockbot.agent.schema import Briefing, TradeIdea, TradePlan
from stockbot.agent.strategies.claude import ClaudeStrategy
from stockbot.agent.strategies.rules import RulesStrategy
from stockbot.broker import Holding
from stockbot.config import Settings
from stockbot.db import Decision, EarningsDate, LLMUsage
from stockbot.ingest import upsert_articles
from stockbot.scoring import run_scoring
from stockbot.timeutil import utcnow
from stockbot.usage import TokenUsage

from conftest import FakeBroker, FakeMarket, FakeScorer, make_item, make_profile, ny

S = Settings(database_url="sqlite://", alpaca_paper=True, agent_monthly_budget_usd=5.0)


class FakeLLM:
    provider = "anthropic"
    model_name = "claude-sonnet-5-5"

    def __init__(self, result=None, fail=False):
        self.result, self.fail, self.prompts = result, fail, []

    def structured(self, system, user, output_type, max_tokens=3000):
        self.prompts.append(user)
        if self.fail:
            e = RuntimeError("overloaded")
            e.usage = TokenUsage(1000, 0)
            raise e
        return self.result, TokenUsage(8000, 600)


def idea(symbol, action="buy", amount=50.0, frac=0.0, ids=(1,)):
    return TradeIdea(symbol=symbol, action=action, amount_usd=amount, sell_fraction=frac,
                     reason=f"{action} {symbol} on news", article_ids=list(ids), confidence=0.7)


def plan(*trades):
    return TradePlan(market_view="Mixed day.", trades=list(trades), no_trade_reason="" if trades else "Nothing material.")


@pytest.fixture
def seeded(session):
    now = utcnow()
    upsert_articles(session, [
        make_item(1, symbols=("AMD",), created=now - timedelta(hours=1), headline="AMD wins cloud order"),
        make_item(2, symbols=("AAPL",), created=now - timedelta(hours=2), headline="Apple faces EU probe"),
        make_item(3, symbols=("PENNY",), created=now - timedelta(hours=1), headline="Penny stock news"),
    ])
    session.commit()
    run_scoring(session, FakeScorer(sentiment=4), 6, 3)
    return session


UPTREND = {"SPY": 0.002}  # SPY gently above its 50-day average, so the downtrend rule stays out of the way


def trade(session, profile, strategy, broker=None, market=None):
    broker = broker or FakeBroker()
    market = market or FakeMarket(prices={"PENNY": 3.0}, trend=UPTREND)
    return broker, execute(session, profile.id, "trade", "2026-12-11 09:45", None,
                           lambda: run_trade(session, S, profile, broker, strategy, market))


# ---------------------------------------------------------------- Claude analyst (profile 2)


def test_claude_profile_reads_raw_news_not_scores(seeded):
    prof = make_profile("claude", "claude", stop_loss_pct=0.08, earnings_blackout_days=2)
    llm = FakeLLM(plan(
        idea("AMD", amount=500, ids=(1,)),       # cut to 10% of $1,005
        idea("PENNY", amount=10, ids=(3,)),      # $3 stock: not in the liquid candidate list
        idea("AAPL", "sell", 0, 0.5, ids=(2,)),  # trims half the AAPL holding
    ))
    broker, run = trade(seeded, prof, ClaudeStrategy(llm))
    assert run.status == "ok", run.summary
    ctx = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert [c["symbol"] for c in ctx["candidates"]] == ["AMD"]  # PENNY filtered, AAPL is a holding
    amd = ctx["candidates"][0]
    assert amd["news"][0]["headline"] == "AMD wins cloud order"
    assert "sentiment" not in json.dumps(ctx)  # no scores shown to profile 2
    assert set(amd["price_action"]) >= {"today_pct", "5d_vs_spy_pct", "volume_vs_normal", "pct_above_50d_avg"}
    assert ctx["market"]["trend"].startswith(("uptrend", "downtrend"))
    assert ctx["limits"]["automatic_stop_loss_pct"] == 8

    # Ford sits at -8% in the fake account, so the code-enforced stop-loss sells it first
    assert [(p[0], p[1]) for p in broker.placed] == [("F", "sell"), ("AMD", "buy"), ("AAPL", "sell")]
    assert broker.placed[1][2] == 100.5
    ds = {d.symbol: d for d in seeded.scalars(select(Decision))}
    assert ds["PENNY"].status == "rejected" and "liquid candidates" in ds["PENNY"].reason
    assert ds["AMD"].profile == "claude" and ds["AMD"].ref_price == 100.0 and ds["AMD"].ref_spy_price == 100.0
    assert ds["AMD"].article.headline == "AMD wins cloud order"
    usage = seeded.scalars(select(LLMUsage).where(LLMUsage.purpose == "agent")).one()
    assert usage.profile == "claude"


def test_earnings_blackout_blocks_buy(seeded):
    from stockbot.timeutil import NY
    today = utcnow().astimezone(NY).date()
    d = today + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    seeded.add(EarningsDate(symbol="AMD", report_date=d, time_of_day="post-market"))
    seeded.commit()
    prof = make_profile("claude", "claude", earnings_blackout_days=2)
    llm = FakeLLM(plan(idea("AMD", amount=20, ids=(1,))))
    broker, _ = trade(seeded, prof, ClaudeStrategy(llm))
    assert broker.placed == []
    assert "reports earnings in 1 trading day" in seeded.scalars(select(Decision)).one().reason
    assert '"next_earnings": {"date"' in llm.prompts[0]


def test_report_card_scores_past_calls(seeded):
    seeded.add(Decision(profile="claude", symbol="AMD", side="buy", notional=20, status="submitted",
                        reason="earlier buy", ref_price=80.0, ref_spy_price=100.0,
                        created_at=utcnow() - timedelta(days=5)))
    seeded.commit()
    llm = FakeLLM(plan())
    trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(llm))
    card = json.loads(llm.prompts[0].split("\n", 1)[1])["report_card"]
    assert card["summary"]["decisions_scored"] == 1 and card["summary"]["good_call_rate_pct"] == 100
    assert card["recent"][0]["verdict"] == "good call"  # +25% vs SPY flat


def test_budget_and_paper_guards(seeded):
    llm = FakeLLM(plan(idea("AMD")))
    _, run = trade(seeded, make_profile("claude", "claude", monthly_budget_usd=0), ClaudeStrategy(llm))
    assert run.status == "skipped" and "monthly budget" in run.summary
    live = FakeBroker()
    live.paper = False
    _, run = trade(seeded, make_profile("c2", "claude"), ClaudeStrategy(llm), broker=live)
    assert run.status == "skipped" and "paper" in run.summary
    _, run = trade(seeded, make_profile("c3", "claude"), ClaudeStrategy(llm), broker=FakeBroker(market_open=False))
    assert run.summary == "Market is closed."
    assert llm.prompts == []


def test_failed_llm_call_is_billed(seeded):
    _, run = trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(FakeLLM(fail=True)))
    assert run.status == "error" and "overloaded" in run.summary
    assert run.cost_usd == pytest.approx(1000 * 2 / 1e6)


# ---------------------------------------------------------------- exits and rules (profile 1)


def test_stop_loss_and_time_stop_run_without_the_strategy(seeded):
    broker = FakeBroker(holdings=[
        Holding("F", 10, 11.0, 9.9, 99.0, 110.0, -11.0, -0.10, -0.01),    # -10%: stop-loss
        Holding("COST", 0.1, 900, 905, 90.5, 90.0, 0.5, 0.005, 0.0),      # held 30 days: time stop
        Holding("NVDA", 1, 100, 101, 101, 100, 1, 0.01, 0.0),             # fine
    ])
    seeded.add(Decision(profile="rules", symbol="COST", side="buy", status="submitted", reason="old",
                        created_at=utcnow() - timedelta(days=30)))
    seeded.commit()
    prof = make_profile("rules", "rules", stop_loss_pct=0.08, max_hold_days=20, max_trades_per_run=0)
    trade(seeded, prof, RulesStrategy(), broker=broker)
    assert {(p[0], p[1]) for p in broker.placed} == {("F", "sell"), ("COST", "sell")}
    reasons = {d.symbol: d.reason for d in seeded.scalars(select(Decision).where(Decision.status == "submitted",
                                                                                   Decision.side == "sell"))}
    assert reasons["F"].startswith("Exit: stop-loss") and reasons["COST"].startswith("Exit: held")


def test_rules_profile_trades_on_scores(seeded):
    broker = FakeBroker()
    prof = make_profile("rules", "rules", options={"buy_pct": 0.05})
    _, run = trade(seeded, prof, RulesStrategy(), broker=broker)
    bought = {p[0]: p[2] for p in broker.placed}
    assert bought["AMD"] == 50.25  # 5% of $1,005
    assert "PENNY" in bought  # the rules profile has no liquidity filter, by design
    assert all(d.profile == "rules" for d in seeded.scalars(select(Decision)))
    # Next pass only looks at news newer than this pass
    broker2 = FakeBroker()
    seeded.query(Decision).delete()
    execute(seeded, "rules", "trade", "2026-12-11 12:30", None,
            lambda: run_trade(seeded, S, prof, broker2, RulesStrategy(), FakeMarket()))
    assert broker2.placed == []


def test_profiles_are_tracked_separately(seeded):
    a, b = FakeBroker(), FakeBroker()
    execute(seeded, "rules", "trade", "2026-12-11 09:45", None,
            lambda: run_trade(seeded, S, make_profile("rules", "rules"), a, RulesStrategy(), FakeMarket()))
    execute(seeded, "claude", "trade", "2026-12-11 09:45", None,
            lambda: run_trade(seeded, S, make_profile("claude", "claude"), b,
                              ClaudeStrategy(FakeLLM(plan(idea("AMD", amount=20)))), FakeMarket(trend=UPTREND)))
    by_profile = {}
    for d in seeded.scalars(select(Decision).where(Decision.symbol == "AMD")):
        by_profile.setdefault(d.profile, []).append(d)
    assert set(by_profile) == {"rules", "claude"}  # same stock, each profile's own decision
    assert a.placed and b.placed and a.placed[0][4] != b.placed[0][4]
    assert a.placed[0][4].startswith("sb-rules-") and b.placed[0][4].startswith("sb-claude-")


# ---------------------------------------------------------------- schedule, briefing, profiles file


def test_schedule_and_slots():
    profs = [make_profile("claude", "claude", trade_times="09:45,12:30"), make_profile("rules", "rules", trade_times="09:45")]
    due = due_slots(ny(2026, 12, 11, 9, 50), profs, "16:20", True, set())
    assert due == [("claude", "trade", "2026-12-11 09:45"), ("rules", "trade", "2026-12-11 09:45")]
    assert due_slots(ny(2026, 12, 11, 10, 30), profs, "16:20", True, set()) == []
    assert due_slots(ny(2026, 12, 11, 21, 0), profs, "16:20", True, set()) == [(ALL, "briefing", "2026-12-11 16:20")]
    assert due_slots(ny(2026, 12, 12, 9, 50), profs, "16:20", False, set()) == []


def test_slot_claim_is_per_profile(session):
    from stockbot.agent import RunResult
    calls = []
    job = lambda: calls.append(1) or RunResult("ok", "done")
    assert execute(session, "claude", "trade", "2026-12-11 09:45", None, job).status == "ok"
    assert execute(session, "claude", "trade", "2026-12-11 09:45", None, job) is None
    assert execute(session, "rules", "trade", "2026-12-11 09:45", None, job).status == "ok"
    assert len(calls) == 2
    assert done_slots(session, date(2026, 12, 11)) == {("claude", "trade", "2026-12-11 09:45"),
                                                       ("rules", "trade", "2026-12-11 09:45")}


def test_briefing_covers_every_profile(seeded):
    profs = [make_profile("claude", "claude", name="Claude analyst"), make_profile("rules", "rules", name="Rules")]
    llm = FakeLLM(Briefing(headline="Both bots flat", body="Nothing much happened."))
    r = run_briefing(seeded, S, profs, {"claude": FakeBroker(), "rules": FakeBroker()}, llm, 0.004)
    assert r.status == "ok" and r.detail["headline"] == "Both bots flat"
    payload = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert [p["name"] for p in payload["portfolios"]] == ["Claude analyst", "Rules"]
    assert payload["spy_today_pct"] == 0.4


def test_profiles_toml(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "profiles.toml"
    dst = tmp_path / "profiles.toml"
    shutil.copy(src, dst)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    monkeypatch.delenv("RULES_ALPACA_API_KEY", raising=False)
    profs = {p.id: p for p in load_profiles(Settings(profiles_file=str(dst)))}
    assert set(profs) == {"claude", "rules", "oneday", "expert"}
    assert profs["claude"].active and not profs["rules"].active and not profs["expert"].enabled
    assert profs["oneday"].options["sell_at_open"] is True and profs["oneday"].max_hold_days == 1
    assert profs["claude"].stop_loss_pct == 0.08 and profs["rules"].options["buy_threshold"] == 4
    # No file: one Claude profile on the main keys
    only = load_profiles(Settings(profiles_file=str(tmp_path / "missing.toml")))
    assert [p.id for p in only] == ["claude"]


# ---------------------------------------------------------------- earnings + market features


CSV = """symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay
AMD,Advanced Micro Devices,2027-01-28,2026-12-31,1.02,USD,post-market
AAPL,Apple,2027-01-29,2026-12-31,,USD,
AAPL,Apple,2027-01-29,2026-12-31,,USD,
"""


def test_earnings_calendar(session):
    assert earn.refresh(session, "k", text=CSV) == 2
    up = earn.upcoming(session, ["AMD", "AAPL", "MSFT"], now=ny(2027, 1, 26, 10, 0))
    assert up["AMD"] == {"date": "2027-01-28", "time": "post-market", "trading_days_away": 2}
    assert up["AAPL"]["time"] == "unknown" and "MSFT" not in up
    with pytest.raises(RuntimeError, match="Alpha Vantage error"):
        earn.parse('{"Information": "rate limit"}')
    assert earn.refresh_if_stale(session, "", ny(2027, 1, 26, 10, 0)) is False


def test_price_features():
    m = FakeMarket(trend={"UP": 0.01, "SPY": 0.0})
    bars = m.daily(["UP", "SPY"])
    snap = m.snapshots(["UP", "SPY"])
    f = compute_features("UP", snap["UP"], bars["UP"], snap["SPY"], bars["SPY"], ny(2026, 12, 11, 16, 0))
    assert f.ret_5d == pytest.approx(1.01 ** 5 - 1, rel=1e-6)
    assert f.vs_spy_5d == pytest.approx(f.ret_5d)
    assert f.pct_vs_50dma > 0.2  # steady 1%/day climb sits well above its 50-day average
    assert f.rel_volume == pytest.approx(0.6)  # 60% of normal volume by the close
    assert f.avg_dollar_volume_20d > 0


def test_openai_agent_llm_request_shape():
    import httpx2
    from openai import OpenAI
    from stockbot.agent import OpenAIAgentLLM

    sink = {}

    def handler(request):
        sink.update(json.loads(request.content))
        body = {"market_view": "Calm.", "trades": [], "no_trade_reason": "Nothing material."}
        return httpx2.Response(200, json={
            "id": "r", "object": "response", "created_at": 1, "status": "completed", "model": "gpt-5.4-mini",
            "output": [{"type": "message", "id": "m", "status": "completed", "role": "assistant",
                        "content": [{"type": "output_text", "text": json.dumps(body), "annotations": []}]}],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "top_p": 1,
            "usage": {"input_tokens": 500, "output_tokens": 20, "total_tokens": 520,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
            "text": {"format": {"type": "json_schema", "name": "TradePlan", "schema": {}, "strict": True}}})

    llm = OpenAIAgentLLM("k", "gpt-5.4-mini")
    llm._client = OpenAI(api_key="k", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    out, usage = llm.structured("sys", "ctx", TradePlan)
    assert out.no_trade_reason == "Nothing material." and usage == TokenUsage(500, 20)
    assert sink["instructions"] == "sys" and sink["text"]["format"]["strict"] is True


def test_claude_agent_llm_request_shape():
    import httpx2
    from anthropic import Anthropic
    from stockbot.agent import ClaudeAgentLLM

    sink = {}

    def handler(request):
        sink.update(json.loads(request.content))
        body = {"market_view": "Calm.", "trades": [], "no_trade_reason": "Nothing material."}
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": json.dumps(body)}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 5000, "output_tokens": 80}})

    llm = ClaudeAgentLLM("k", "claude-sonnet-5-5")
    llm._client = Anthropic(api_key="k", http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    out, usage = llm.structured("sys", "ctx", TradePlan)
    assert out.no_trade_reason == "Nothing material." and usage == TokenUsage(5000, 80)
    assert sink["model"] == "claude-sonnet-5-5" and sink["system"] == "sys"


# ---------------------------------------------------------------- dashboard


def test_dashboard_profiles_and_compare(db_url, seeded):
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app

    profs = [make_profile("claude", "claude", name="Claude analyst"), make_profile("rules", "rules", name="Rules (inherited)"),
             make_profile("expert", "custom", name="Expert", enabled=False)]
    brokers = {"claude": FakeBroker(), "rules": FakeBroker()}
    execute(seeded, ALL, "briefing", "2026-12-11 16:20", None,
            lambda: run_briefing(seeded, S, profs[:2], brokers, FakeLLM(Briefing(headline="Quiet day", body="Line one.")), 0.0))
    execute(seeded, "rules", "trade", "2026-12-11 09:45", None,
            lambda: run_trade(seeded, S, profs[1], brokers["rules"], RulesStrategy(), FakeMarket()))
    app = create_app(Settings(database_url=db_url), brokers=brokers, profiles=profs, market=FakeMarket())
    c = TestClient(app)

    page = c.get("/?p=rules").text
    assert "Rules (inherited) decisions" in page and "Quiet day" in page and "Rule: news scored +4" in page
    claude_page = c.get("/?p=claude").text
    assert "Rule: news scored" not in claude_page  # rules decisions don't leak into the Claude view
    assert "Expert" in claude_page and "(off)" in claude_page

    cmp = c.get("/compare").text
    assert "Scoreboard" in cmp and "SPY buy and hold" in cmp and "Claude analyst" in cmp and "Rules (inherited)" in cmp
    assert "<path" in cmp


def test_shortlist_does_not_reward_coverage_volume(session):
    """Ten roundup-style mentions of a mega-cap must not beat one story about a smaller company."""
    now = utcnow()
    items = [make_item(100 + i, symbols=("NVDA", "AMD"), created=now - timedelta(minutes=30 + i),
                       headline=f"Chip stocks mixed {i}") for i in range(10)]
    items.append(make_item(200, symbols=("SMID",), created=now - timedelta(hours=3), headline="SMID wins state contract"))
    upsert_articles(session, items)
    session.commit()
    llm = FakeLLM(plan())
    trade(session, make_profile("claude", "claude", options={"max_candidates": 1}), ClaudeStrategy(llm))
    ctx = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert [c["symbol"] for c in ctx["candidates"]] == ["SMID"]


def test_specific_story_listed_first_for_a_stock(session):
    now = utcnow()
    upsert_articles(session, [
        make_item(1, symbols=("AMD", "NVDA"), created=now - timedelta(minutes=5), headline="Chip roundup"),
        make_item(2, symbols=("AMD",), created=now - timedelta(hours=2), headline="AMD raises guidance"),
    ])
    session.commit()
    llm = FakeLLM(plan())
    trade(session, make_profile("claude", "claude"), ClaudeStrategy(llm))
    amd = [c for c in json.loads(llm.prompts[0].split("\n", 1)[1])["candidates"] if c["symbol"] == "AMD"][0]
    assert [n["headline"] for n in amd["news"]] == ["AMD raises guidance", "Chip roundup"]


def test_exclude_list_blocks_buys_for_every_profile(seeded):
    from stockbot import exclusions
    exclusions.add(seeded, " amd ", "not for me")
    # Claude: AMD never reaches the shortlist, and a buy is blocked in code anyway
    llm = FakeLLM(plan(idea("AMD", amount=20, ids=(1,))))
    broker, _ = trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(llm))
    ctx = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert "AMD" not in [c["symbol"] for c in ctx["candidates"]]
    assert not any(p[0] == "AMD" for p in broker.placed)
    blocked = seeded.scalars(select(Decision).where(Decision.symbol == "AMD")).one()
    assert "AMD is on your exclude list" in blocked.reason
    # Rules: no AMD buy proposed at all
    rules_broker = FakeBroker()
    execute(seeded, "rules", "trade", "2026-12-11 09:45", None,
            lambda: run_trade(seeded, S, make_profile("rules", "rules"), rules_broker, RulesStrategy(), FakeMarket()))
    assert not any(p[0] == "AMD" for p in rules_broker.placed)


def test_exclude_list_allows_selling_a_held_stock(seeded):
    from stockbot import exclusions
    exclusions.add(seeded, "AAPL")
    broker, _ = trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(FakeLLM(plan(idea("AAPL", "sell", 0, 1.0, ids=(2,))))))
    assert ("AAPL", "sell") in [(p[0], p[1]) for p in broker.placed]


def test_exclude_page(db_url):
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app

    c = TestClient(create_app(Settings(database_url=db_url), brokers={"claude": FakeBroker()},
                              profiles=[make_profile("claude", "claude", name="Claude analyst")], market=None))
    r = c.post("/exclude/add", data={"symbol": "aapl", "note": "privacy stance"}, follow_redirects=True)
    assert "AAPL added" in r.text and "privacy stance" in r.text
    assert "Currently held by Claude analyst" in r.text  # FakeBroker holds AAPL
    assert "doesn&#39;t look like a ticker" in c.post("/exclude/add", data={"symbol": "not a ticker!"}, follow_redirects=True).text
    r = c.post("/exclude/remove", data={"symbol": "AAPL"}, follow_redirects=True)
    assert "AAPL removed" in r.text and "No tickers excluded." in r.text


def test_rules_orders_sells_then_strongest_then_newest(session):
    now = utcnow()
    upsert_articles(session, [
        make_item(1, symbols=("OLD4",), created=now - timedelta(hours=3)),
        make_item(2, symbols=("NEW4",), created=now - timedelta(hours=1)),
        make_item(3, symbols=("BIG5",), created=now - timedelta(hours=2)),
    ])
    session.commit()
    from stockbot.scoring import score_article
    from stockbot.db import Article
    for aid, sent in ((1, 4), (2, 4), (3, 5)):
        score_article(session, session.get(Article, aid), FakeScorer(sentiment=sent), 6)
    broker = FakeBroker()
    execute(session, "rules", "trade", "2026-12-11 09:45", None,
            lambda: run_trade(session, S, make_profile("rules", "rules", max_trades_per_run=2), broker, RulesStrategy(), FakeMarket()))
    assert [p[0] for p in broker.placed] == ["BIG5", "NEW4"]  # +5 first, then the newer +4; OLD4 blocked


def test_new_account_has_no_fake_day_change():
    from stockbot.broker import AccountSummary
    a = AccountSummary(True, "ACTIVE", 200.0, 0.0, 200.0, 200.0, 0.0)
    assert a.is_new and a.day_change == 0.0 and a.day_change_pct is None
    b = AccountSummary(True, "ACTIVE", 201.0, 200.0, 1.0, 1.0, 200.0)
    assert not b.is_new and b.day_change == 1.0


def test_dashboard_rereads_profiles_each_request(db_url, tmp_path):
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app
    cfg = tmp_path / "profiles.toml"
    cfg.write_text("""
[profiles.claude]
name = "Claude analyst"
strategy = "claude"
enabled = true

[profiles.rules]
name = "Rules"
strategy = "rules"
enabled = false
""")
    c = TestClient(create_app(Settings(database_url=db_url, profiles_file=str(cfg)), market=None))
    assert "This profile is off" in c.get("/?p=rules").text
    cfg.write_text(cfg.read_text().replace("enabled = false", "enabled = true"))
    assert "This profile is off" not in c.get("/?p=rules").text  # picked up without restarting


# ---------------------------------------------------------------- downtrend rule (Claude)

def _with_msft(session):
    upsert_articles(session, [make_item(4, symbols=("MSFT",), created=utcnow() - timedelta(hours=1), headline="Microsoft wins deal")])
    session.commit()
    run_scoring(session, FakeScorer(sentiment=4), 6, 3)


def test_downtrend_allows_one_half_size_buy_that_beats_spy(seeded):
    """SPY below its 50-day average: one buy at most, half size, and only if it's beating SPY."""
    _with_msft(seeded)
    down = FakeMarket(trend={"SPY": -0.002, "AMD": 0.004, "MSFT": -0.004})
    llm = FakeLLM(plan(idea("AMD", amount=100), idea("MSFT", amount=100, ids=(4,))))
    broker, run = trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(llm), market=down)
    assert [(p[0], p[2]) for p in broker.placed if p[1] == "buy"] == [("AMD", 50.25)]  # half of 10% of $1,005
    assert "skipped MSFT, not beating SPY over 5 days" in run.summary and "AMD cut to half size" in run.summary
    ctx = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert ctx["limits"]["max_buys_this_run"] == 1 and ctx["limits"]["max_per_buy_in_downtrend_usd"] == 50.25


def test_downtrend_keeps_only_the_most_confident_buy(seeded):
    _with_msft(seeded)
    down = FakeMarket(trend={"SPY": -0.002, "AMD": 0.004, "MSFT": 0.004})
    a, b = idea("AMD", amount=20), idea("MSFT", amount=20, ids=(4,))
    b.confidence = 0.9
    broker, run = trade(seeded, make_profile("claude", "claude"), ClaudeStrategy(FakeLLM(plan(a, b))), market=down)
    assert [p[0] for p in broker.placed if p[1] == "buy"] == ["MSFT"]
    assert "skipped AMD, one buy per pass" in run.summary


def test_uptrend_leaves_claude_alone(seeded):
    _with_msft(seeded)
    broker, _ = trade(seeded, make_profile("claude", "claude"),
                      ClaudeStrategy(FakeLLM(plan(idea("AMD", amount=20), idea("MSFT", amount=20, ids=(4,))))))
    assert sorted(p[0] for p in broker.placed if p[1] == "buy") == ["AMD", "MSFT"]


# ---------------------------------------------------------------- whole shares

class WholeShareBroker(FakeBroker):
    def asset(self, symbol):
        from stockbot.broker import AssetInfo
        return AssetInfo(symbol, True, symbol not in ("CHEAP", "PRICEY"))


def test_whole_shares_when_alpaca_wont_sell_fractions(session):
    from test_rotation import NOW, news

    news(session, "CHEAP", 5, NOW - timedelta(minutes=30), 1)
    news(session, "PRICEY", 5, NOW - timedelta(minutes=25), 2)
    broker = WholeShareBroker(holdings=[])
    m = FakeMarket(prices={"CHEAP": 3.5, "PRICEY": 400.0})
    execute(session, "rules", "trade", "2026-12-16 10:00", None,
            lambda: run_trade(session, S, make_profile("rules", "rules"), broker, RulesStrategy(), m, NOW))
    placed = [(p[0], p[2], p[3]) for p in broker.placed if p[1] == "buy"]
    # 10% of $1,005 = $100.50 -> 28 shares at $3.50 (with 1% headroom), never a dollar amount
    assert placed == [("CHEAP", None, 28.0)]
    d = {x.symbol: x for x in session.scalars(select(Decision))}
    assert d["CHEAP"].qty == 28 and d["CHEAP"].notional == 98.0 and "28 whole shares" in d["CHEAP"].reason
    assert d["PRICEY"].status == "rejected" and "one share ($400.00) is more than" in d["PRICEY"].reason
