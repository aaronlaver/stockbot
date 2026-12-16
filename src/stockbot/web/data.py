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
from stockbot.timeutil import NY, UTC as UTC_, ensure_utc, utcnow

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
    morning: AgentRun | None = None
    older_briefings: list[AgentRun] = field(default_factory=list)
    last_trade_run: AgentRun | None = None
    buy_pause: str | None = None  # free-fall protection tripped on today's latest pass
    decisions: list[Decision] = field(default_factory=list)
    spend: dict[str, float] = field(default_factory=dict)
    profile_spend: float = 0.0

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
    from stockbot.scoring.schema import PROMPT_VERSION

    h.jobs = dict(session.execute(
        select(ScoreJob.status, func.count()).where(ScoreJob.prompt_version == PROMPT_VERSION).group_by(ScoreJob.status)
    ).all())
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
        sample = session.scalar(
            select(ScoreJob.last_error).where(ScoreJob.prompt_version == PROMPT_VERSION, ScoreJob.status == "failed")
            .order_by(ScoreJob.updated_at.desc()).limit(1)
        )
        h.warnings.append(
            f"{failed} articles failed scoring. Check SCORER_PROVIDER, its API key, and SCORER_MODEL in .env. "
            f"Latest error: {(sample or 'unknown')[:200]}"
        )
    return h


def build_dashboard(session: Session, broker: Broker | None, now: datetime | None = None,
                    profile_id: str = "claude") -> Dashboard:
    now = now or utcnow()
    d = Dashboard(generated_at=now)

    if broker is None:
        d.broker_error = "This profile has no Alpaca keys yet, so account, holdings, and orders are hidden."
    else:
        try:
            d.account = broker.account()
            d.clock = broker.clock()
            d.holdings = sorted(broker.holdings(), key=lambda h: h.unrealized_plpc, reverse=True)
            # Skip the $0 days before the account was funded
            d.equity = with_live_point([pt for pt in broker.equity_history("1M") if pt.equity > 0],
                                       d.account.equity, now)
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
        select(AgentRun).where(AgentRun.kind == "trade", AgentRun.profile == profile_id)
        .order_by(AgentRun.started_at.desc()).limit(1)
    ).first()
    if d.last_trade_run is not None and d.last_trade_run.detail and \
            ensure_utc(d.last_trade_run.started_at).astimezone(NY).date() == now.astimezone(NY).date():
        d.buy_pause = d.last_trade_run.detail.get("buy_pause")
    d.morning = session.scalars(
        select(AgentRun).where(AgentRun.kind == "premarket", AgentRun.profile == profile_id, AgentRun.status == "ok")
        .order_by(AgentRun.started_at.desc()).limit(1)
    ).first()
    d.decisions = list(session.scalars(
        select(Decision).where(Decision.profile == profile_id, Decision.created_at >= now - timedelta(days=7))
        .order_by(Decision.created_at.desc()).limit(30)
    ))
    d.spend = spend_this_month(session, now=now)
    from stockbot.usage import spend_this_month_for

    d.profile_spend = spend_this_month_for(session, profile_id, ("agent",), now)
    return d


def with_live_point(points: list[EquityPoint], equity: float, now: datetime) -> list[EquityPoint]:
    """Alpaca's daily history stops at the last close, so end the line at the live account value.
    Replaces any point already dated today so there is one per day."""
    if equity <= 0:
        return points
    from stockbot.timeutil import NY as _NY

    today = now.astimezone(_NY).date()
    kept = [pt for pt in points if pt.ts.astimezone(_NY).date() < today]
    return kept + [EquityPoint(now, equity)]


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


# ---------------------------------------------------------------- comparison


@dataclass
class CompareRow:
    profile: object
    value: float | None = None
    day_pct: float | None = None
    total_pct: float | None = None  # since the first point in the history window
    trades_30d: int = 0
    blocked_30d: int = 0
    ai_cost_month: float = 0.0
    series: list[tuple[datetime, float]] = field(default_factory=list)  # (ts, % return)
    error: str | None = None


def build_compare(session: Session, profiles, brokers: dict, spy_bars: list | None, now: datetime | None = None,
                  period: str = "1M") -> tuple[list[CompareRow], list[tuple[datetime, float]]]:
    from stockbot.usage import spend_this_month_for

    now = now or utcnow()
    rows = []
    start_ts = None
    for p in profiles:
        r = CompareRow(profile=p)
        since = now - timedelta(days=30)
        r.trades_30d = session.scalar(select(func.count()).select_from(Decision).where(
            Decision.profile == p.id, Decision.status == "submitted", Decision.created_at >= since)) or 0
        r.blocked_30d = session.scalar(select(func.count()).select_from(Decision).where(
            Decision.profile == p.id, Decision.status == "rejected", Decision.created_at >= since)) or 0
        r.ai_cost_month = spend_this_month_for(session, p.id, None, now)
        b = brokers.get(p.id)
        if b is not None:
            try:
                acct = b.account()
                r.value, r.day_pct = acct.equity, acct.day_change_pct
                hist = with_live_point([pt for pt in b.equity_history(period) if pt.equity > 0], acct.equity, now)
                if hist:
                    base = hist[0].equity
                    r.series = [(pt.ts, pt.equity / base - 1) for pt in hist]
                    r.total_pct = acct.equity / base - 1
                    start_ts = min(start_ts, hist[0].ts) if start_ts else hist[0].ts
            except Exception as e:
                r.error = str(e)
        rows.append(r)

    spy_series: list[tuple[datetime, float]] = []
    if spy_bars and start_ts is not None:
        from stockbot.timeutil import NY as _NY
        start_day = start_ts.astimezone(_NY).date()
        bars = [b for b in spy_bars if b.day >= start_day]
        if bars:
            base = bars[0].close
            spy_series = [(datetime.combine(b.day, datetime.min.time(), tzinfo=_NY), b.close / base - 1) for b in bars]
    return rows, spy_series


def multi_line_svg(series: dict[str, list[tuple[datetime, float]]], width: int = 900, height: int = 260,
                   pad: int = 28) -> dict:
    """Paths for several % return lines on shared axes, plus a zero line and y labels."""
    pts = [(t, v) for s in series.values() for t, v in s]
    if len(pts) < 2:
        return {}
    t0 = min(t for t, _ in pts).timestamp()
    t1 = max(t for t, _ in pts).timestamp()
    lo = min(0.0, min(v for _, v in pts))
    hi = max(0.0, max(v for _, v in pts))
    span_t = (t1 - t0) or 1
    span_v = (hi - lo) or 0.01

    def xy(t, v):
        x = pad + (width - 2 * pad) * (t.timestamp() - t0) / span_t
        y = pad + (height - 2 * pad) * (1 - (v - lo) / span_v)
        return x, y

    paths = {}
    for name, s in series.items():
        if len(s) >= 2:
            paths[name] = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in (xy(t, v) for t, v in s))
    zero_y = xy(datetime.fromtimestamp(t0, tz=UTC_), 0.0)[1]
    return {"paths": paths, "zero_y": zero_y, "hi": hi, "lo": lo, "width": width, "height": height, "pad": pad,
            "start": datetime.fromtimestamp(t0, tz=UTC_), "end": datetime.fromtimestamp(t1, tz=UTC_)}
