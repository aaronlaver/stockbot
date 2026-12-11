import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from stockbot.agent import execute, due_slots, budget_left
from stockbot.agent.schema import Briefing, TradeIdea, TradePlan
from stockbot.config import Settings
from stockbot.db import AgentRun, Decision, LLMUsage
from stockbot.ingest import upsert_articles
from stockbot.scoring import run_scoring
from stockbot.timeutil import utcnow
from stockbot.usage import TokenUsage

from conftest import FakeBroker, FakeScorer, make_item, ny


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


S = Settings(database_url="sqlite://", alpaca_paper=True, agent_monthly_budget_usd=5.0)


@pytest.fixture
def seeded(session):
    now = utcnow()
    upsert_articles(session, [
        make_item(1, symbols=("AMD",), created=now - timedelta(hours=1), headline="AMD wins cloud order"),
        make_item(2, symbols=("AAPL",), created=now - timedelta(hours=2), headline="Apple faces EU probe"),
    ])
    session.commit()
    run_scoring(session, FakeScorer(sentiment=4), 6, 3)
    return session


def test_trade_pass_places_and_blocks(seeded):
    broker = FakeBroker()  # equity $1,005, cash $402.40
    llm = FakeLLM(plan(
        idea("AMD", amount=500, ids=(1,)),         # too big: cut to 10% of equity = $100.50
        idea("TSLA", amount=20, ids=(99,)),         # not in the signals
        idea("AAPL", "sell", 0, 0.5, ids=(2,)),     # sells half the AAPL position
        idea("MSFT", "sell", 0, 1.0, ids=(1,)),     # not held, and article 1 isn't about MSFT
    ))
    run = execute(seeded, S, broker, llm, "trade", "2026-12-11 09:45")
    assert run.status == "ok"
    assert broker.placed[0][:3] == ("AMD", "buy", 100.5)
    assert broker.placed[1][:2] == ("AAPL", "sell") and broker.placed[1][3] == 0.5
    assert len(broker.placed) == 2

    ds = {d.symbol: d for d in seeded.scalars(select(Decision))}
    assert ds["AMD"].status == "submitted" and "reduced to $100.50" in ds["AMD"].reason
    assert ds["AMD"].article.headline == "AMD wins cloud order" and ds["AMD"].score.sentiment == 4
    assert ds["AMD"].client_order_id.startswith("sb-")
    assert ds["TSLA"].status == "rejected" and "no supporting article" in ds["TSLA"].reason
    assert ds["MSFT"].status == "rejected"
    assert "Placed: buy AMD $100.50; sell AAPL 0.5 shares." in run.summary

    usage = seeded.scalars(select(LLMUsage).where(LLMUsage.purpose == "agent")).one()
    assert usage.cost_usd == pytest.approx((8000 * 2 + 600 * 10) / 1e6)
    assert "AMD wins cloud order" in llm.prompts[0] and '"long_only": true' in llm.prompts[0]


def test_same_day_reversal_and_caps(seeded):
    broker = FakeBroker()
    s = S.model_copy(update={"risk_max_trades_per_run": 1})
    execute(seeded, s, broker, FakeLLM(plan(idea("AMD", amount=10), idea("AMD", amount=10))), "trade", "a")
    assert len(broker.placed) == 1
    blocked = seeded.scalars(select(Decision).where(Decision.status == "rejected")).one()
    assert "1 trades per run" in blocked.reason
    # Selling AMD later the same day is blocked as churn (pretend we now hold it)
    from stockbot.broker import Holding
    broker._holdings.append(Holding("AMD", 0.1, 100, 100, 10, 10, 0, 0, 0))
    execute(seeded, S, broker, FakeLLM(plan(idea("AMD", "sell", 0, 1.0))), "trade", "b")
    assert len(broker.placed) == 1


def test_guards_skip_without_calling_claude(seeded):
    llm = FakeLLM(plan(idea("AMD")))
    assert execute(seeded, S.model_copy(update={"alpaca_paper": False}), FakeBroker(), llm, "trade", "live").status == "skipped"
    assert execute(seeded, S, FakeBroker(market_open=False), llm, "trade", "closed").summary == "Market is closed."
    assert execute(seeded, S.model_copy(update={"agent_monthly_budget_usd": 0}), FakeBroker(), llm, "trade", "broke").status == "skipped"
    assert llm.prompts == []


def test_failed_call_is_logged_and_billed(seeded):
    run = execute(seeded, S, FakeBroker(), FakeLLM(fail=True), "trade", "x")
    assert run.status == "error" and "overloaded" in run.summary
    assert run.cost_usd == pytest.approx(1000 * 2 / 1e6)
    assert budget_left(seeded, S) == pytest.approx(5.0 - 0.002)


def test_slot_runs_once(seeded):
    llm = FakeLLM(plan())
    assert execute(seeded, S, FakeBroker(), llm, "trade", "2026-12-11 09:45").status == "ok"
    assert execute(seeded, S, FakeBroker(), llm, "trade", "2026-12-11 09:45") is None
    assert len(llm.prompts) == 1


def test_schedule():
    s = Settings(agent_trade_times="09:45,12:30", agent_briefing_time="16:20")
    assert due_slots(ny(2026, 12, 11, 9, 50), s, True, set()) == [("trade", "2026-12-11 09:45")]
    assert due_slots(ny(2026, 12, 11, 9, 50), s, True, {("trade", "2026-12-11 09:45")}) == []
    assert due_slots(ny(2026, 12, 11, 10, 30), s, True, set()) == []  # past the 30 min grace
    assert due_slots(ny(2026, 12, 11, 21, 0), s, True, set()) == [("briefing", "2026-12-11 16:20")]
    assert due_slots(ny(2026, 12, 12, 9, 50), s, False, set()) == []  # weekend / holiday


def test_briefing_and_dashboard(db_url, seeded):
    from fastapi.testclient import TestClient
    from stockbot.web.app import create_app

    llm = FakeLLM(Briefing(headline="Quiet day, small gain", body="Your account rose $10.\nThe bot bought AMD."))
    run = execute(seeded, S, FakeBroker(), llm, "briefing", "2026-12-11 16:20")
    assert run.status == "ok" and run.detail["headline"] == "Quiet day, small gain"
    assert '"change_today_usd": 10.0' in llm.prompts[0]

    execute(seeded, S, FakeBroker(), FakeLLM(plan(idea("AMD", amount=25))), "trade", "2026-12-11 09:45")
    page = TestClient(create_app(Settings(database_url=db_url), broker=FakeBroker())).get("/").text
    for text in ("Quiet day, small gain", "The bot bought AMD.", "Agent decisions", "Placed", "AMD wins cloud order",
                 "Agent spend this month", "of $5.00"):
        assert text in page, text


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
