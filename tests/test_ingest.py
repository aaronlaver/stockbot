from datetime import timedelta

from alpaca.data.models.news import News
from sqlalchemy import func, select

from stockbot.db import Article, ArticleSymbol
from stockbot.ingest import NewsItem, html_to_text, latest_article_time, upsert_articles

from conftest import make_item, ny


def test_html_to_text_strips_tags_and_scripts():
    html = "<p>Apple <b>beat</b> estimates.</p><script>alert(1)</script><ul><li>EPS $2.10</li></ul>"
    assert html_to_text(html) == "Apple beat estimates.\nEPS $2.10"
    assert html_to_text("  plain   text ") == "plain text"


def test_from_alpaca_news_object():
    news = News(
        raw_data={
            "id": 4242,
            "headline": " Nvidia guides higher ",
            "source": "benzinga",
            "url": "https://example.com/a",
            "summary": "<p>Short</p>",
            "created_at": "2026-12-02T15:00:00Z",
            "updated_at": "2026-12-02T15:05:00Z",
            "symbols": ["nvda", "AMD", "NVDA"],
            "author": "Someone",
            "content": "<p>Body</p>",
            "images": [],
        }
    )
    item = NewsItem.from_alpaca(news)
    assert item.id == 4242
    assert item.headline == "Nvidia guides higher"
    assert item.symbols == ("AMD", "NVDA")
    assert item.content == "Body"
    assert item.created_at.utcoffset() == timedelta(0)
    assert "content" not in item.raw


def test_upsert_is_idempotent_and_applies_updates(session):
    assert upsert_articles(session, [make_item(1), make_item(2, symbols=("MSFT", "GOOG"))]) == (2, 0)
    session.commit()
    assert upsert_articles(session, [make_item(1)]) == (0, 0)

    later = ny(2026, 12, 2, 11, 0)
    updated = make_item(1, symbols=("AAPL", "TSLA"), updated=later, headline="Corrected")
    assert upsert_articles(session, [updated]) == (0, 1)
    session.commit()

    art = session.get(Article, 1)
    assert art.headline == "Corrected"
    assert art.symbol_list == ["AAPL", "TSLA"]
    assert session.scalar(select(func.count()).select_from(ArticleSymbol)) == 4
    assert latest_article_time(session) == ny(2026, 12, 2, 10, 0)


def test_stream_watchdog():
    from stockbot.ingest.watchdog import stalled
    t = ny(2026, 12, 15, 11, 0)
    assert stalled(t - timedelta(minutes=25), t - timedelta(hours=1), t)
    assert not stalled(t - timedelta(minutes=5), t - timedelta(hours=1), t)          # recent news
    assert not stalled(t - timedelta(minutes=25), t - timedelta(minutes=10), t)      # just restarted
    night = ny(2026, 12, 15, 21, 0)
    assert not stalled(night - timedelta(hours=3), night - timedelta(hours=5), night)  # after hours
    sat = ny(2026, 12, 19, 11, 0)
    assert not stalled(sat - timedelta(hours=3), sat - timedelta(hours=5), sat)        # weekend
