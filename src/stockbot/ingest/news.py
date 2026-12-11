"""Pull news from Alpaca (historical backfill and live websocket) and store it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stockbot.db.models import Article, ArticleSymbol
from stockbot.timeutil import ensure_utc

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NewsItem:
    id: int
    headline: str
    source: str
    created_at: datetime
    updated_at: datetime
    symbols: tuple[str, ...]
    summary: str = ""
    content: str = ""  # plain text
    url: str | None = None
    author: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_alpaca(cls, news: Any) -> "NewsItem":
        """Accepts an alpaca.data.models.news.News object or the raw dict the API returns."""
        d = news if isinstance(news, dict) else news.model_dump(mode="json")
        created = _parse_dt(d["created_at"])
        return cls(
            id=int(d["id"]),
            headline=(d.get("headline") or "").strip(),
            source=d.get("source") or "unknown",
            created_at=created,
            updated_at=_parse_dt(d.get("updated_at") or created),
            symbols=tuple(sorted({s.strip().upper() for s in d.get("symbols") or [] if s.strip()})),
            summary=html_to_text(d.get("summary") or ""),
            content=html_to_text(d.get("content") or ""),
            url=d.get("url"),
            author=d.get("author"),
            raw={k: v for k, v in d.items() if k != "content"},
        )


def _parse_dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return ensure_utc(v)
    return ensure_utc(datetime.fromisoformat(str(v).replace("Z", "+00:00")))


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "table", "ul", "ol"}
    _SKIP = {"script", "style"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    if "<" not in html:
        return " ".join(html.split())
    p = _TextExtractor()
    p.feed(html)
    lines = (" ".join(line.split()) for line in "".join(p.parts).splitlines())
    return "\n".join(line for line in lines if line)


# ---------------------------------------------------------------- storage


def upsert_articles(session: Session, items: Iterable[NewsItem]) -> tuple[int, int]:
    """Insert new articles and refresh ones Alpaca has since updated. Returns (inserted, updated)."""
    inserted = updated = 0
    for item in items:
        existing = session.get(Article, item.id)
        if existing is None:
            session.add(_to_article(item))
            inserted += 1
        elif item.updated_at > ensure_utc(existing.updated_at):
            existing.headline = item.headline
            existing.summary = item.summary
            existing.content = item.content
            existing.url = item.url
            existing.author = item.author
            existing.updated_at = item.updated_at
            existing.raw = item.raw
            have = {s.symbol for s in existing.symbols}
            for sym in item.symbols:
                if sym not in have:
                    existing.symbols.append(ArticleSymbol(symbol=sym))
            updated += 1
    session.flush()
    return inserted, updated


def _to_article(item: NewsItem) -> Article:
    return Article(
        id=item.id,
        source=item.source,
        headline=item.headline,
        summary=item.summary,
        content=item.content,
        url=item.url,
        author=item.author,
        created_at=item.created_at,
        updated_at=item.updated_at,
        raw=item.raw,
        symbols=[ArticleSymbol(symbol=s) for s in item.symbols],
    )


def latest_article_time(session: Session) -> datetime | None:
    value = session.scalar(select(func.max(Article.created_at)))
    return ensure_utc(value) if value else None


# ---------------------------------------------------------------- sources


class NewsSource(Protocol):
    def fetch(
        self, start: datetime, end: datetime, symbols: Sequence[str] | None = None
    ) -> list[NewsItem]: ...


class AlpacaNewsSource:
    def __init__(self, api_key: str, secret_key: str) -> None:
        from alpaca.data.historical.news import NewsClient

        self._api_key = api_key
        self._secret_key = secret_key
        self._client = NewsClient(api_key=api_key, secret_key=secret_key)

    def fetch(
        self, start: datetime, end: datetime, symbols: Sequence[str] | None = None
    ) -> list[NewsItem]:
        from alpaca.data.requests import NewsRequest

        req = NewsRequest(
            start=start,
            end=end,
            symbols=",".join(symbols) if symbols else None,
            include_content=True,
            exclude_contentless=False,
            sort="asc",
        )
        news_set = self._client.get_news(req)
        items = [NewsItem.from_alpaca(n) for n in news_set.data.get("news", [])]
        log.info("fetched %d articles from Alpaca (%s to %s)", len(items), start, end)
        return items

    def stream(self, on_item: Callable[[NewsItem], None], symbols: Sequence[str] = ("*",)) -> None:
        """Blocking. Calls on_item (in a worker thread) for every article that arrives."""
        from alpaca.data.live.news import NewsDataStream

        stream = NewsDataStream(api_key=self._api_key, secret_key=self._secret_key)

        async def handler(news: Any) -> None:
            try:
                item = NewsItem.from_alpaca(news)
                await asyncio.to_thread(on_item, item)
            except Exception:  # never let one bad message kill the stream
                log.exception("failed to handle streamed article")

        stream.subscribe_news(handler, *symbols)
        log.info("streaming news for %s", ", ".join(symbols))
        stream.run()
