"""Event categories: takeover targets and stock offerings in the Rules strategy, and scoring versions."""

from datetime import timedelta

from stockbot.db import Decision, Score, ScoreJob
from stockbot.ingest import upsert_articles
from stockbot.scoring import pending_articles
from stockbot.scoring.schema import PROMPT_VERSION, is_acquisition_target

from conftest import FakeMarket, make_item, ny
from test_rotation import NOW, TightBroker, bought, hold, news, pass_, rules


def test_target_detection_handles_old_scores():
    assert is_acquisition_target("acquisition_target", 2)
    assert not is_acquisition_target("acquirer", 5)
    assert is_acquisition_target("merger_acquisition", 5)  # v2 score, strongly positive: the target
    assert not is_acquisition_target("merger_acquisition", 1)  # v2, mild: likely the buyer
    assert not is_acquisition_target("merger_acquisition", 5, legacy=False)  # never enough to sell on


def test_rules_skips_takeover_targets_but_buys_acquirers(session):
    news(session, "TGT", 5, NOW - timedelta(minutes=30), 1, event_type="acquisition_target")
    news(session, "BUYR", 4, NOW - timedelta(minutes=25), 2, event_type="acquirer")
    broker = TightBroker([], cash=200.0)
    run = pass_(session, rules(), broker, FakeMarket())
    assert [x[0] for x in broker.placed if x[1] == "buy"] == ["BUYR"]
    assert "Not buying TGT (being acquired" in run.summary


def test_target_news_days_ago_still_blocks_a_new_good_story(session):
    news(session, "TGT", 5, NOW - timedelta(days=6), 1, event_type="acquisition_target")
    news(session, "TGT", 5, NOW - timedelta(minutes=20), 2, event_type="earnings")
    broker = TightBroker([], cash=200.0)
    pass_(session, rules(), broker, FakeMarket())
    assert broker.placed == []


def test_old_style_merger_scores_never_trigger_a_sale(session):
    """A +5 in the old merger bucket can be a partnership or the company buying something (MU, Dec 17)."""
    bought(session, "rules", "TGT", ny(2026, 12, 10, 10, 0))
    upsert_articles(session, [make_item(1, symbols=("TGT",), created=ny(2026, 12, 15, 18, 0), headline="TGT to be acquired")])
    session.add(Score(article_id=1, symbol="TGT", prompt_version="v2", model="old", sentiment=5, relevance="primary",
                      event_type="merger_acquisition", novelty="new", confidence=0.9, rationale="takeover"))  # old-style score
    session.commit()
    broker = TightBroker([hold("TGT", 60, entry=100, price=130)], cash=100.0)
    pass_(session, rules(), broker, FakeMarket())
    assert not any(x[1] == "sell" for x in broker.placed)


def test_rules_sells_a_holding_that_becomes_a_target(session):
    bought(session, "rules", "TGT", ny(2026, 12, 10, 10, 0))
    news(session, "TGT", 4, ny(2026, 12, 15, 18, 0), 1, event_type="acquisition_target")
    broker = TightBroker([hold("TGT", 60, entry=100, price=130)], cash=100.0)
    pass_(session, rules(), broker, FakeMarket())
    assert [(x[0], x[1]) for x in broker.placed] == [("TGT", "sell")]
    d = session.query(Decision).filter_by(symbol="TGT", side="sell").one()
    assert d.status == "submitted" and "being acquired" in d.reason


def test_old_style_merger_scores_still_block_buys(session):
    upsert_articles(session, [make_item(1, symbols=("TGT",), created=NOW - timedelta(days=3), headline="TGT deal")])
    session.add(Score(article_id=1, symbol="TGT", prompt_version="v2", model="old", sentiment=5, relevance="primary",
                      event_type="merger_acquisition", novelty="new", confidence=0.9, rationale="takeover"))
    session.commit()
    news(session, "TGT", 5, NOW - timedelta(minutes=20), 2)
    broker = TightBroker([], cash=200.0)
    pass_(session, rules(), broker, FakeMarket())
    assert broker.placed == []


def test_target_rules_can_be_turned_off(session):
    bought(session, "rules", "TGT", ny(2026, 12, 10, 10, 0))
    news(session, "TGT", 5, NOW - timedelta(minutes=30), 1, event_type="acquisition_target")
    news(session, "TG2", 5, NOW - timedelta(minutes=30), 2, event_type="acquisition_target")
    broker = TightBroker([hold("TGT", 20)], cash=200.0)
    p = rules(options={"skip_acquisition_targets": False, "sell_acquisition_targets": False})
    pass_(session, p, broker, FakeMarket())
    assert not any(x[1] == "sell" for x in broker.placed)
    assert "TG2" in [x[0] for x in broker.placed if x[1] == "buy"]


def test_no_buys_right_after_a_stock_offering(session):
    news(session, "DIL", -1, ny(2026, 12, 14, 8, 0), 1, event_type="stock_offering")  # Monday
    news(session, "DIL", 5, NOW - timedelta(minutes=20), 2)  # good news Wednesday
    news(session, "OLD", -1, ny(2026, 12, 9, 8, 0), 3, event_type="stock_offering")  # 5 trading days back
    news(session, "OLD", 5, NOW - timedelta(minutes=20), 4)
    broker = TightBroker([], cash=200.0)
    run = pass_(session, rules(), broker, FakeMarket())
    assert [x[0] for x in broker.placed if x[1] == "buy"] == ["OLD"]
    assert "DIL (just announced a stock offering)" in run.summary


def test_new_prompt_version_does_not_rescore_history(session):
    upsert_articles(session, [make_item(1), make_item(2)])
    session.add(ScoreJob(article_id=1, prompt_version="v2", status="done", attempts=1))
    session.commit()
    assert [a.id for a in pending_articles(session, 6, 10)] == [2]
    assert PROMPT_VERSION == "v3"
