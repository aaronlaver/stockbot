from datetime import timedelta

import pytest
from sqlalchemy import select

from stockbot.db import ForwardReturn
from stockbot.evaluation import build_report, compute, load_rows, run_evaluation, spearman
from stockbot.ingest import upsert_articles
from stockbot.scoring import run_scoring

from conftest import FakePrices, FakeScorer, make_item, ny

LATER = ny(2027, 1, 20, 12, 0)  # far enough out that every horizon is knowable


def test_intraday_article_entry_and_horizons():
    prices = FakePrices({"AAPL": 0.0001, "SPY": 0.00002})
    created = ny(2026, 12, 2, 10, 0, 30)  # Wednesday, mid-session
    res = compute(created, "AAPL", prices, "SPY", now=LATER)

    entry = ny(2026, 12, 2, 10, 1)  # first bar starting at/after 10:00:30
    one_h = res["1h"]
    assert one_h.status == "ok" and one_h.entry_at == entry
    assert one_h.exit_at == entry + timedelta(hours=1)
    assert one_h.ret == pytest.approx(prices.p("AAPL", entry + timedelta(hours=1)) / prices.p("AAPL", entry) - 1)
    assert one_h.excess_ret == pytest.approx(one_h.ret - one_h.bench_ret)

    assert res["eod"].exit_at == ny(2026, 12, 2, 16, 0)
    assert res["1d"].exit_at == ny(2026, 12, 3, 16, 0)
    assert res["5d"].exit_at == ny(2026, 12, 9, 16, 0)


def test_weekend_article_enters_monday_open_and_skips_holiday():
    prices = FakePrices({"AAPL": 0.0001, "SPY": 0.0})
    created = ny(2026, 12, 18, 18, 0)  # Friday after the close
    res = compute(created, "AAPL", prices, "SPY", now=LATER)
    assert res["eod"].entry_at == ny(2026, 12, 21, 9, 30)
    # 5 trading days after Mon 12/21, skipping Fri 12/25: 22, 23, 24, 28, 29
    assert res["5d"].exit_at == ny(2026, 12, 29, 16, 0)


def test_late_session_article_has_no_1h_but_has_eod():
    prices = FakePrices({"AAPL": 0.0001, "SPY": 0.0})
    res = compute(ny(2026, 12, 2, 15, 30), "AAPL", prices, "SPY", now=LATER)
    assert res["1h"].status == "no_data"
    assert res["eod"].status == "ok"


def test_not_ready_until_session_closes():
    prices = FakePrices({"AAPL": 0.0001, "SPY": 0.0})
    created = ny(2026, 12, 2, 10, 0)
    assert compute(created, "AAPL", prices, "SPY", now=ny(2026, 12, 2, 14, 0)) == {}
    partial = compute(created, "AAPL", prices, "SPY", now=ny(2026, 12, 3, 12, 0))
    assert set(partial) == {"1h", "eod"}


def test_symbol_without_bars_is_marked_no_data():
    prices = FakePrices({"AAPL": 0.0, "SPY": 0.0}, missing={"AAPL"})
    res = compute(ny(2026, 12, 2, 10, 0), "AAPL", prices, "SPY", now=LATER)
    assert {r.status for r in res.values()} == {"no_data"} and len(res) == 4


def test_spearman():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert spearman([1, 1, 1], [1, 2, 3]) is None


def test_end_to_end_pipeline_and_report(session):
    upsert_articles(
        session,
        [
            make_item(1, symbols=("UP",), created=ny(2026, 12, 2, 10, 0)),
            make_item(2, symbols=("DOWN",), created=ny(2026, 12, 3, 11, 0)),
            make_item(3, symbols=("UP",), created=ny(2026, 12, 4, 10, 0)),
        ],
    )
    session.commit()
    run_scoring(session, FakeScorer(sentiment=4), 6, 3)
    prices = FakePrices({"UP": 0.0002, "DOWN": -0.0002, "SPY": 0.0})

    assert run_evaluation(session, prices, "SPY", now=LATER) == 12
    assert run_evaluation(session, prices, "SPY", now=LATER) == 0  # nothing left to do

    rows = load_rows(session, "1d")
    assert len(rows) == 3
    rep = build_report(rows, "1d")
    strong_pos = rep.buckets[-1]
    assert strong_pos.n == 3
    assert strong_pos.hit_rate == pytest.approx(2 / 3)  # DOWN was scored +4 but fell
    assert session.scalars(select(ForwardReturn).where(ForwardReturn.status != "ok")).all() == []


def test_foreign_symbols_marked_done_without_price_calls(session):
    from stockbot import assets

    assets.refresh(session, [{"symbol": s, "name": "", "exchange": "NYSE", "tradable": True, "fractionable": True}
                             for s in ["UP", "SPY"] + [f"X{i}" for i in range(1200)]])
    upsert_articles(session, [make_item(1, symbols=("VOW3",)), make_item(2, symbols=("UP",))])
    session.commit()
    # Score them directly (the scorer would skip VOW3; older data may still hold such scores)
    from stockbot.db import Score
    for aid, sym in ((1, "VOW3"), (2, "UP")):
        session.add(Score(article_id=aid, symbol=sym, prompt_version="v1", model="m", sentiment=2, relevance="primary",
                          event_type="other", novelty="new", confidence=0.5, rationale=""))
    session.commit()

    class Spy(FakePrices):
        asked = set()
        def minute_bars(self, symbol, day):
            self.asked.add(symbol)
            return super().minute_bars(symbol, day)

    prices = Spy({"UP": 0.0001, "SPY": 0.0})
    assert run_evaluation(session, prices, "SPY", now=LATER) == 8
    assert "VOW3" not in prices.asked
    rows = session.scalars(select(ForwardReturn).where(ForwardReturn.symbol == "VOW3")).all()
    assert {r.status for r in rows} == {"no_data"} and len(rows) == 4
    assert run_evaluation(session, prices, "SPY", now=LATER) == 0  # nothing retried
