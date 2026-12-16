"""Stories tagged with a ticker but about a different company are kept out of buy decisions."""

from datetime import timedelta

from stockbot import assets
from stockbot.agent import execute, run_trade
from stockbot.agent.strategies.base import PassInput
from stockbot.agent.strategies.claude import ClaudeStrategy
from stockbot.agent.strategies.rules import RulesStrategy
from stockbot.assets import names_company
from stockbot.ingest import upsert_articles

from conftest import FakeBroker, FakeMarket, make_item, make_profile
from test_rotation import NOW, S, TightBroker, hold, news, rules


def test_names_company():
    assert names_company("Criteo gets takeover bid", "CRTO", "Criteo S.A.") is True
    assert names_company("Shares of $CRTO jump", "CRTO", "Criteo S.A.") is True
    assert names_company("Valeo cuts outlook on weak auto demand", "VC", "Visteon Corporation") is False
    assert names_company("Meta launches new glasses", "META", "Meta Platforms, Inc.") is True
    # generic words alone don't count as naming the company
    assert names_company("First quarter bank results", "FBNC", "First Bancorp") is None or \
        names_company("First quarter bank results", "FBNC", "First Bancorp") is False
    assert names_company("Anything", "ZZZ", None) is None


def seed_names(session):
    rows = [{"symbol": s, "name": n, "exchange": "NASDAQ", "tradable": True, "fractionable": True}
            for s, n in [("VC", "Visteon Corporation Common Stock"), ("CRTO", "Criteo S.A. American Depositary Shares")]]
    rows += [{"symbol": f"F{i}", "name": f"Filler {i} Corp", "exchange": "NYSE", "tradable": True, "fractionable": True}
             for i in range(1000)]
    assets.refresh(session, rows)


def test_rules_skips_buys_on_stories_about_another_company(session):
    seed_names(session)
    news(session, "VC", 5, NOW - timedelta(minutes=30), 1, headline="Valeo raises guidance")
    news(session, "CRTO", 5, NOW - timedelta(minutes=20), 2, headline="Criteo wins major contract")
    broker = TightBroker([], cash=200.0)
    p = rules()
    execute(session, p.id, "trade", "2026-12-16 10:00", None,
            lambda: run_trade(session, S, p, broker, RulesStrategy(), FakeMarket(), NOW))
    assert [x[0] for x in broker.placed if x[1] == "buy"] == ["CRTO"]


def test_claude_keeps_off_name_stories_out_of_candidates(session):
    seed_names(session)
    upsert_articles(session, [
        make_item(1, symbols=("VC",), created=NOW - timedelta(hours=1), headline="Valeo raises guidance"),
        make_item(2, symbols=("CRTO",), created=NOW - timedelta(hours=1), headline="Criteo wins major contract"),
    ])
    session.commit()
    b = FakeBroker(holdings=[])
    pi = PassInput(session, S, make_profile("claude", "claude"), b.account(), [], NOW, FakeMarket(), set())
    st = ClaudeStrategy(llm=None)
    news_by = st._news(pi)
    assert (1, "VC") in st._off_name and (2, "CRTO") not in st._off_name
    assert set(news_by) == {"VC", "CRTO"}  # still loaded (so a holding can see it), but not a candidate


def test_claude_prompt_has_only_on_name_candidates(session):
    import json

    from stockbot.agent.schema import TradePlan
    from test_agent import FakeLLM

    seed_names(session)
    upsert_articles(session, [
        make_item(1, symbols=("VC",), created=NOW - timedelta(hours=1), headline="Valeo raises guidance"),
        make_item(2, symbols=("CRTO",), created=NOW - timedelta(hours=1), headline="Criteo wins major contract"),
    ])
    session.commit()
    llm = FakeLLM(TradePlan(market_view="quiet", trades=[], no_trade_reason="nothing"))
    b = FakeBroker(holdings=[])
    pi = PassInput(session, S, make_profile("claude", "claude"), b.account(), [], NOW, FakeMarket(), set())
    ClaudeStrategy(llm=llm).propose(pi)
    ctx = json.loads(llm.prompts[0].split("\n", 1)[1])
    assert [c["symbol"] for c in ctx["candidates"]] == ["CRTO"]
