"""Gathers everything the dashboard shows. Kept separate from the web layer so it's testable."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stockbot.broker import (
    AccountSummary,
    Broker,
    Contributions,
    EquityPoint,
    Holding,
    MarketClock,
    OrderRow,
)
from stockbot.db.models import AgentRun, Article, Decision, ForwardReturn, Score, ScoreJob
from stockbot.timeutil import ensure_utc, utcnow

log = logging.getLogger(__name__)


@dataclass
class Signal:
    symbol: str
    sentiment: int
    relevance: str
    event_type: str
    novelty: str
    confidence: float
    rationale: str
    headline: str
    url: str | None
    source: str
    published_at: datetime


@dataclass
class Move:
    order: OrderRow
    decision: Decision | None


@dataclass
class Health:
    articles_total: int = 0
    articles_24h: int = 0
    latest_published: datetime | None = None
    latest_ingested: datetime | None = None
    latest_scored: datetime | None = None
    jobs: dict[str, int] = field(default_factory=dict)
    forward_returns: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class Dashboard:
    generated_at: datetime
    broker_error: str | None = None
    account: AccountSummary | None = None
    contributions: Contributions | None = None
    clock: MarketClock | None = None
    holdings: list[Holding] = field(default_factory=list)
    gainers: list[Holding] = field(default_factory=list)
    losers: list[Holding] = field(default_factory=list)
    equity: list[EquityPoint] = field(default_factory=list)
    moves: list[Move] = field(default_factory=list)
    holding_news: list[Signal] = field(default_factory=list)
    top_signals: list[Signal] = field(default_factory=list)
    health: Health = field(default_factory=Health)
    briefing: AgentRun | None = None
    older_briefings: list[AgentRun] = field(default_factory=list)
    last_trade_run: AgentRun | None = None
    decisions: list[Decision] = field(default_factory=list)
    spend: dict[str, float] = field(default_factory=dict)

    @property
    def total_unrealized(self) -> float:
        return sum(h.unrealized_pl for h in self.holdings)

    @property
    def total_cost(self) -> float:
        return sum(h.cost_basis for h in self.holdings)

    @property
    def all_time_pl(self) -> float | None:
        if not (self.account and self.contributions and self.contributions.amount > 0):
            return None
        return self.account.equity - self.contributions.amount

    @property
    def all_time_pct(self) -> float | None:
        pl = self.all_time_pl
        return None if pl is None else pl / self.contributions.amount


def _signals(session: Session, stmt) -> list[Signal]:
    return [
        Signal(
            symbol=s.symbol,
            sentiment=s.sentiment,
            relevance=s.relevance,
            event_type=s.event_type,
            novelty=s.novelty,
            confidence=s.confidence,
            rationale=s.rationale,
            headline=a.headline,
            url=a.url,
            source=a.source,
            published_at=ensure_utc(a.created_at),
        )
        for s, a in session.execute(stmt)
    ]


def holding_news(session: Session, symbols: list[str], days: int = 7, limit: int = 25) -> list[Signal]:
    if not symbols:
        return []
    since = utcnow() - timedelta(days=days)
    stmt = (
        select(Score, Article)
        .join(Article, Article.id == Score.article_id)
        .where(Score.symbol.in_(symbols), Score.relevance != "passing", Article.created_at >= since)
        .order_by(Article.created_at.desc())
        .limit(limit)
    )
    return _signals(session, stmt)


def top_signals(session: Session, hours: int = 48, min_abs: int = 3, limit: int = 15) -> list[Signal]:
    since = utcnow() - timedelta(hours=hours)
    stmt = (
        select(Score, Article)
        .join(Article, Article.id == Score.article_id)
        .where(
            Article.created_at >= since,
            Score.relevance == "primary",
            func.abs(Score.sentiment) >= min_abs,
        )
        .order_by(func.abs(Score.sentiment).desc(), Article.created_at.desc())
        .limit(limit)
    )
    return _signals(session, stmt)


def health(session: Session, clock: MarketClock | None, now: datetime) -> Health:
    h = Health()
    h.articles_total = session.scalar(select(func.count()).select_from(Article)) or 0
    h.articles_24h = (
        session.scalar(
            select(func.count()).select_from(Article).where(Article.created_at >= now - timedelta(hours=24))
        )
        or 0
    )
    latest = session.execute(select(func.max(Article.created_at), func.max(Article.ingested_at))).one()
    h.latest_published = ensure_utc(latest[0]) if latest[0] else None
    h.latest_ingested = ensure_utc(latest[1]) if latest[1] else None
    ls = session.scalar(select(func.max(Score.created_at)))
    h.latest_scored = ensure_utc(ls) if ls else None
    h.jobs = dict(session.execute(select(ScoreJob.status, func.count()).group_by(ScoreJob.status)).all())
    h.forward_returns = (
        session.scalar(select(func.count()).select_from(ForwardReturn).where(ForwardReturn.status == "ok")) or 0
    )

    if h.articles_total == 0:
        h.warnings.append("No articles yet. Check that the stream and scheduler containers are running.")
    elif clock and clock.is_open and h.latest_ingested and now - h.latest_ingested > timedelta(minutes=45):
        h.warnings.append("No new articles in 45+ minutes while the market is open. The stream may be down.")
    failed = h.jobs.get("failed", 0)
    done = h.jobs.get("done", 0)
    if failed and failed > max(5, done * 0.1):
        h.warnings.append(f"{failed} articles failed scoring. Check OPENAI_API_KEY and SCORER_MODEL.")
    return h


def build_dashboard(session: Session, broker: Broker | None, now: datetime | None = None) -> Dashboard:
    now = now or utcnow()
    d = Dashboard(generated_at=now)

    if broker is None:
        d.broker_error = "Alpaca keys aren't set, so account, holdings, and orders are hidden."
    else:
        try:
            d.account = broker.account()
            d.clock = broker.clock()
            d.holdings = sorted(broker.holdings(), key=lambda h: h.unrealized_plpc, reverse=True)
            d.equity = broker.equity_history("1M")
            orders = broker.orders(limit=50)
        except Exception as e:
            log.warning("broker unavailable: %s", e)
            d.broker_error = str(e)
            orders = []

        if d.account is not None:
            try:
                d.contributions = broker.contributions()
            except Exception as e:  # not worth failing the page over
                log.warning("could not load deposits for all-time gain/loss: %s", e)

        ids = [o.client_order_id for o in orders if o.by_bot]
        decisions = (
            {x.client_order_id: x for x in session.scalars(select(Decision).where(Decision.client_order_id.in_(ids)))}
            if ids
            else {}
        )
        d.moves = [Move(o, decisions.get(o.client_order_id)) for o in orders]

    d.gainers = [h for h in d.holdings if h.unrealized_plpc > 0][:5]
    d.losers = sorted([h for h in d.holdings if h.unrealized_plpc < 0], key=lambda h: h.unrealized_plpc)[:5]
    d.holding_news = holding_news(session, [h.symbol for h in d.holdings])
    d.top_signals = top_signals(session)
    d.health = health(session, d.clock, now)

    from stockbot.usage import spend_this_month

    briefings = list(session.scalars(
        select(AgentRun).where(AgentRun.kind == "briefing", AgentRun.status == "ok")
        .order_by(AgentRun.started_at.desc()).limit(8)
    ))
    d.briefing, d.older_briefings = (briefings[0], briefings[1:]) if briefings else (None, [])
    d.last_trade_run = session.scalars(
        select(AgentRun).where(AgentRun.kind == "trade").order_by(AgentRun.started_at.desc()).limit(1)
    ).first()
    d.decisions = list(session.scalars(
        select(Decision).where(Decision.created_at >= now - timedelta(days=7)).order_by(Decision.created_at.desc()).limit(30)
    ))
    d.spend = spend_this_month(session, now=now)
    return d


def equity_svg_path(points: list[EquityPoint], width: int = 640, height: int = 140, pad: int = 6) -> str:
    """SVG path data for a simple line chart, or '' if there isn't enough data."""
    vals = [p.equity for p in points]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    step = (width - 2 * pad) / (len(vals) - 1)
    coords = [
        (pad + i * step, pad + (height - 2 * pad) * (1 - (v - lo) / span)) for i, v in enumerate(vals)
    ]
    return "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in coords)


LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}


@dataclass
class LogPage:
    rows: list
    services: list[str]
    level: str
    service: str
    q: str
    limit: int
    errors_24h: int


def errors_last_24h(session: Session) -> int:
    from stockbot.db.models import LogEvent

    since = utcnow() - timedelta(hours=24)
    return session.scalar(
        select(func.count()).select_from(LogEvent).where(LogEvent.levelno >= 40, LogEvent.ts >= since)
    ) or 0


def load_logs(session: Session, level: str = "info", service: str = "", q: str = "", limit: int = 200) -> LogPage:
    from stockbot.db.models import LogEvent

    level = level if level in LEVELS else "info"
    limit = max(1, min(limit, 1000))
    stmt = select(LogEvent).where(LogEvent.levelno >= LEVELS[level])
    if service:
        stmt = stmt.where(LogEvent.service == service)
    if q:
        stmt = stmt.where(LogEvent.message.ilike(f"%{q}%"))
    rows = list(session.scalars(stmt.order_by(LogEvent.ts.desc(), LogEvent.id.desc()).limit(limit)))
    services = sorted(session.scalars(select(LogEvent.service).distinct()))
    return LogPage(rows, services, level, service, q, limit, errors_last_24h(session))
