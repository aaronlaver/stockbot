import base64

from fastapi.testclient import TestClient

from stockbot.config import Settings
from stockbot.db import Decision, Score
from stockbot.ingest import upsert_articles
from stockbot.scoring import run_scoring
from stockbot.timeutil import utcnow
from stockbot.web.app import create_app
from stockbot.web.data import build_dashboard, equity_svg_path

from conftest import FakeBroker, FakeScorer, make_item, make_order


def _seed_scored(session):
    now = utcnow()
    upsert_articles(session, [
        make_item(1, symbols=("NVDA",), created=now, headline="Nvidia raises guidance"),
        make_item(2, symbols=("TSLA",), created=now, headline="Tesla recalls vehicles"),
    ])
    session.commit()
    run_scoring(session, FakeScorer(sentiment=4), 6, 3)


def test_dashboard_data_with_broker(session):
    _seed_scored(session)
    score = session.query(Score).filter_by(symbol="NVDA").one()
    session.add(Decision(profile="claude", client_order_id="sb-1", symbol="NVDA", side="buy", qty=1,
                         reason="Strong positive earnings news", article_id=1, score_id=score.id, status="submitted"))
    session.commit()
    broker = FakeBroker(orders=[make_order("NVDA", "buy", "sb-1"), make_order("AAPL", "sell", "manual-1")])

    d = build_dashboard(session, broker, profile_id="claude")
    assert [h.symbol for h in d.gainers] == ["NVDA"]
    assert [h.symbol for h in d.losers] == ["F", "AAPL"]  # worst first
    assert d.moves[0].decision.reason == "Strong positive earnings news"
    assert d.moves[0].decision.article.headline == "Nvidia raises guidance"
    assert d.moves[1].decision is None and not d.moves[1].order.by_bot
    assert [s.symbol for s in d.holding_news] == ["NVDA"]  # TSLA isn't held
    assert {s.symbol for s in d.top_signals} == {"NVDA", "TSLA"}
    assert round(d.total_unrealized, 2) == 22.6


def test_broker_failure_still_shows_news(session):
    _seed_scored(session)
    d = build_dashboard(session, FakeBroker(fail=True))
    assert "401" in d.broker_error and d.account is None
    assert len(d.top_signals) == 2


def test_equity_path():
    assert equity_svg_path([]) == ""
    path = equity_svg_path(FakeBroker().equity_history())
    assert path.startswith("M") and path.count("L") == 19


def _client(db_url, broker, **kw):
    from conftest import make_profile
    prof = make_profile()
    return TestClient(create_app(Settings(database_url=db_url, **kw), brokers={"claude": broker} if broker else {},
                                 profiles=[prof], market=None))


def test_page_renders(db_url, session):
    _seed_scored(session)
    r = _client(db_url, FakeBroker(orders=[make_order("NVDA", "buy", "sb-9")])).get("/")
    assert r.status_code == 200
    for text in ("Paper account", "Leaderboard", "NVDA", "Nvidia raises guidance", "Recent moves",
                 "Placed by stockbot (no reasoning recorded)", "Bot health"):
        assert text in r.text, text


def test_page_renders_without_alpaca(db_url):
    r = _client(db_url, None).get("/")
    assert r.status_code == 200
    assert "no Alpaca keys yet" in r.text and "No articles yet" in r.text


def test_password(db_url):
    c = _client(db_url, None, web_password="hunter2")
    assert c.get("/").status_code == 401
    assert c.get("/healthz").status_code == 200
    good = base64.b64encode(b"me:hunter2").decode()
    assert c.get("/", headers={"Authorization": f"Basic {good}"}).status_code == 200


def test_all_time_gain_loss(session):
    from stockbot.broker import Contributions

    class B(FakeBroker):
        def contributions(self):
            return Contributions(900.0, None, "deposits")

    d = build_dashboard(session, B())
    assert d.all_time_pl == 105.0 and round(d.all_time_pct, 4) == 0.1167


def test_logs_captured_and_shown(db_url):
    import logging

    from stockbot.dblog import DatabaseLogHandler, prune_logs

    lg = logging.getLogger("stockbot.test")
    h = DatabaseLogHandler(db_url, "scheduler")
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        lg.info("ingest: 12 new, 0 updated")
        try:
            raise ValueError("bad thing")
        except ValueError:
            lg.exception("cycle failed; will retry next interval")
        logging.getLogger("sqlalchemy.engine").addHandler(h)
        logging.getLogger("sqlalchemy.engine").warning("should be skipped")
    finally:
        lg.removeHandler(h)
        logging.getLogger("sqlalchemy.engine").removeHandler(h)

    c = _client(db_url, None)
    r = c.get("/logs")
    assert r.status_code == 200
    assert "ingest: 12 new" in r.text and "ValueError: bad thing" in r.text
    assert "should be skipped" not in r.text
    assert '<span class="count"' in r.text  # error badge in the nav

    errors_only = c.get("/logs", params={"level": "error"}).text
    assert "cycle failed" in errors_only and "ingest: 12 new" not in errors_only
    assert "ingest" in c.get("/logs", params={"q": "INGEST"}).text
    assert prune_logs(db_url, keep_days=1) == 0


def test_failed_scoring_warning_ignores_old_prompt_versions(session):
    from stockbot.db import ScoreJob
    from stockbot.scoring import PROMPT_VERSION
    upsert_articles(session, [make_item(i) for i in range(1, 31)])
    for i in range(1, 21):
        session.add(ScoreJob(article_id=i, prompt_version="v1", status="failed", attempts=3, last_error="OPENAI_API_KEY must be set"))
    session.commit()
    assert not any("failed scoring" in w for w in build_dashboard(session, None).health.warnings)
    for i in range(21, 31):
        session.add(ScoreJob(article_id=i, prompt_version=PROMPT_VERSION, status="failed", attempts=1, last_error="Anthropic request failed: 401 invalid x-api-key"))
    session.commit()
    w = [w for w in build_dashboard(session, None).health.warnings if "failed scoring" in w][0]
    assert w.startswith("10 articles") and "401 invalid x-api-key" in w


def test_chart_ends_at_live_value():
    from datetime import datetime, timezone

    from stockbot.broker import EquityPoint
    from stockbot.web.data import with_live_point

    now = datetime(2026, 12, 16, 17, 15, tzinfo=timezone.utc)  # 12:15 ET
    hist = [EquityPoint(datetime(2026, 12, 11, 5, tzinfo=timezone.utc), 200.0),
            EquityPoint(datetime(2026, 12, 15, 5, tzinfo=timezone.utc), 199.59),
            EquityPoint(datetime(2026, 12, 16, 5, tzinfo=timezone.utc), 199.59)]  # stale "today" point
    out = with_live_point(hist, 202.73, now)
    assert [p.equity for p in out] == [200.0, 199.59, 202.73] and out[-1].ts == now


def test_icons_are_served_without_the_password(db_url):
    from fastapi.testclient import TestClient

    from stockbot.config import Settings
    from stockbot.web.app import create_app

    from conftest import FakeBroker, make_profile

    c = TestClient(create_app(Settings(database_url=db_url, web_password="pw"), brokers={"claude": FakeBroker()},
                              profiles=[make_profile("claude", "claude")], market=None))
    assert c.get("/").status_code == 401
    for path in ("/static/icon.svg", "/static/apple-touch-icon.png", "/static/manifest.webmanifest", "/favicon.ico"):
        assert c.get(path).status_code == 200, path
    page = c.get("/", auth=("", "pw")).text
    assert 'rel="icon" href="/static/icon-paper.svg"' in page and 'class="brand"' in page and 'data-theme="paper"' in page
