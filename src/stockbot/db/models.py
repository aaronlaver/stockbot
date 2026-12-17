from datetime import date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from stockbot.timeutil import utcnow

JSONType = JSON().with_variant(JSONB(), "postgresql")
# BIGINT on Postgres, INTEGER on SQLite (so SQLite autoincrement still works)
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")
TZ = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class Article(Base):
    """One news article as delivered by the Alpaca (Benzinga) news feed."""

    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    source: Mapped[str] = mapped_column(String(64))
    headline: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text, default="")
    content: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(TZ, index=True)
    updated_at: Mapped[datetime] = mapped_column(TZ)
    ingested_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)
    raw: Mapped[dict] = mapped_column(JSONType, default=dict)

    symbols: Mapped[list["ArticleSymbol"]] = relationship(
        back_populates="article", cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def symbol_list(self) -> list[str]:
        return sorted(s.symbol for s in self.symbols)


class ArticleSymbol(Base):
    __tablename__ = "article_symbols"

    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True, index=True)

    article: Mapped[Article] = relationship(back_populates="symbols")


class ScoreJob(Base):
    """Scoring status per article per prompt version, so failures retry and successes don't repeat."""

    __tablename__ = "score_jobs"

    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    prompt_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TZ, default=utcnow, onupdate=utcnow)


class Score(Base):
    """The LLM's structured assessment of one symbol in one article."""

    __tablename__ = "scores"
    __table_args__ = (UniqueConstraint("article_id", "symbol", "prompt_version"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"), index=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    prompt_version: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    sentiment: Mapped[int] = mapped_column(Integer)  # -5 .. 5
    relevance: Mapped[str] = mapped_column(String(16))  # primary | secondary | passing
    event_type: Mapped[str] = mapped_column(String(32))
    novelty: Mapped[str] = mapped_column(String(16))  # new | update | rehash
    confidence: Mapped[float] = mapped_column(Float)  # 0 .. 1
    rationale: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class ForwardReturn(Base):
    """What the stock actually did after the article, versus the benchmark."""

    __tablename__ = "forward_returns"
    __table_args__ = (Index("ix_forward_returns_symbol_horizon", "symbol", "horizon"),)

    article_id: Mapped[int] = mapped_column(
        ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True
    )
    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    horizon: Mapped[str] = mapped_column(String(8), primary_key=True)  # 1h | eod | 1d | 5d
    status: Mapped[str] = mapped_column(String(16))  # ok | no_data
    entry_at: Mapped[datetime | None] = mapped_column(TZ)
    entry_price: Mapped[float | None] = mapped_column(Float)
    exit_at: Mapped[datetime | None] = mapped_column(TZ)
    exit_price: Mapped[float | None] = mapped_column(Float)
    ret: Mapped[float | None] = mapped_column(Float)
    bench_ret: Mapped[float | None] = mapped_column(Float)
    excess_ret: Mapped[float | None] = mapped_column(Float)
    computed_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class Decision(Base):
    """Why the bot placed (or would place) an order. Linked to the article and score behind it.

    Written by the trading module (not built yet). The dashboard matches these to Alpaca
    orders via client_order_id, so every bot trade shows its reasoning and source article.
    """

    __tablename__ = "decisions"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    profile: Mapped[str] = mapped_column(String(32), default="claude", server_default="claude", index=True)
    created_at: Mapped[datetime] = mapped_column(TZ, default=utcnow, index=True)
    client_order_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    # Prices when the decision was made, so the bot's report card can score it later
    ref_price: Mapped[float | None] = mapped_column(Float)
    ref_spy_price: Mapped[float | None] = mapped_column(Float)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    side: Mapped[str] = mapped_column(String(8))  # buy | sell
    qty: Mapped[float | None] = mapped_column(Float)
    notional: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # proposed | submitted | rejected
    reason: Mapped[str] = mapped_column(Text)
    article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="SET NULL"))
    score_id: Mapped[int | None] = mapped_column(ForeignKey("scores.id", ondelete="SET NULL"))

    article: Mapped[Article | None] = relationship(lazy="joined")
    score: Mapped[Score | None] = relationship(lazy="joined")


class LogEvent(Base):
    """Application log lines from every container, so the dashboard can show them."""

    __tablename__ = "logs"
    __table_args__ = (Index("ix_logs_service_ts", "service", "ts"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(TZ, default=utcnow, index=True)
    levelno: Mapped[int] = mapped_column(Integer, index=True)
    level: Mapped[str] = mapped_column(String(10))
    service: Mapped[str] = mapped_column(String(32))
    logger: Mapped[str] = mapped_column(String(128))
    message: Mapped[str] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)  # traceback, if any


class LLMUsage(Base):
    """Tokens and dollars for every LLM call."""

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(TZ, default=utcnow, index=True)
    purpose: Mapped[str] = mapped_column(String(16))  # score | agent | briefing
    profile: Mapped[str | None] = mapped_column(String(32), index=True)
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float)


class AgentRun(Base):
    """One scheduled (or manual) agent run: a trading pass or the daily briefing."""

    __tablename__ = "agent_runs"
    __table_args__ = (UniqueConstraint("profile", "kind", "slot", name="uq_agent_runs_profile_kind_slot"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    profile: Mapped[str] = mapped_column(String(32), default="claude", server_default="claude", index=True)
    kind: Mapped[str] = mapped_column(String(16))  # trade | premarket | guard | briefing
    slot: Mapped[str] = mapped_column(String(32))  # e.g. "2026-12-11 09:45", or "manual-<ts>"
    started_at: Mapped[datetime] = mapped_column(TZ, default=utcnow, index=True)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | ok | skipped | error
    summary: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[dict | None] = mapped_column(JSONType)
    model: Mapped[str | None] = mapped_column(String(64))
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)


class EarningsDate(Base):
    """Scheduled earnings reports (Alpha Vantage), refreshed daily."""

    __tablename__ = "earnings_calendar"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    report_date: Mapped[date] = mapped_column(Date, primary_key=True)
    fiscal_date_ending: Mapped[date | None] = mapped_column(Date)
    eps_estimate: Mapped[float | None] = mapped_column(Float)
    time_of_day: Mapped[str | None] = mapped_column(String(16))  # pre-market | post-market | unknown
    fetched_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class USAsset(Base):
    """US stocks Alpaca can trade, refreshed daily. Anything else in the news is skipped."""

    __tablename__ = "us_assets"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(256))
    exchange: Mapped[str | None] = mapped_column(String(16))
    tradable: Mapped[bool] = mapped_column(default=True)
    fractionable: Mapped[bool] = mapped_column(default=False)
    refreshed_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class ExcludedSymbol(Base):
    """Companies the owner won't buy, for any profile. Managed from the dashboard."""

    __tablename__ = "excluded_symbols"

    symbol: Mapped[str] = mapped_column(String(16), primary_key=True)
    note: Mapped[str | None] = mapped_column(String(200))
    added_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class ProfileOverride(Base):
    """A profile setting changed from the dashboard. Layered over profiles.toml."""

    __tablename__ = "profile_overrides"

    profile: Mapped[str] = mapped_column(String(32), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONType)  # {"v": <value>}
    updated_at: Mapped[datetime] = mapped_column(TZ, default=utcnow, onupdate=utcnow)


class SettingChange(Base):
    """Audit trail of dashboard setting changes, so results can be read in context."""

    __tablename__ = "setting_changes"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(TZ, default=utcnow, index=True)
    profile: Mapped[str] = mapped_column(String(32), index=True)
    key: Mapped[str] = mapped_column(String(64))
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)


class ExcludedName(Base):
    """Exclude by company name: blocks every US ticker whose company name contains this as a word,
    so all share classes (GOOGL and GOOG) and future listings are covered."""

    __tablename__ = "excluded_names"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    pattern: Mapped[str] = mapped_column(String(100), unique=True)
    note: Mapped[str | None] = mapped_column(String(200))
    added_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)


class LiveState(Base):
    """The real-money account: one row. Paused by default; resuming needs the owner to type LIVE."""

    __tablename__ = "live_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16), default="paused")  # running | paused
    follows: Mapped[str | None] = mapped_column(String(32))  # paper profile whose strategy it runs
    reason: Mapped[str | None] = mapped_column(Text)  # why it's paused
    changed_at: Mapped[datetime] = mapped_column(TZ, default=utcnow)
    baseline_equity: Mapped[float | None] = mapped_column(Float)  # loss limit counts from here
    baseline_at: Mapped[datetime | None] = mapped_column(TZ)
