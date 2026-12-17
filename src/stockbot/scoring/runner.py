"""Find articles that need scoring, score them, and record the outcome per article.

Safe to run from more than one process at once (for example the live stream and the
scheduled loop): a process claims an article by marking its job "running" before calling
the LLM, and a claim abandoned by a crashed process becomes retryable after a timeout.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from stockbot.db.models import Article, Score, ScoreJob
from stockbot.scoring.prompt import Scorer, reconcile
from stockbot.scoring.schema import PROMPT_VERSION, ArticleInput
from stockbot.timeutil import ensure_utc, utcnow
from stockbot import usage as llm_usage
from stockbot.assets import is_us, us_symbols

log = logging.getLogger(__name__)

STALE_CLAIM = timedelta(minutes=10)


@dataclass
class ScoreStats:
    scored: int = 0
    failed: int = 0
    skipped: int = 0
    busy: int = 0


def pending_articles(
    session: Session, max_attempts: int, limit: int, prompt_version: str = PROMPT_VERSION
) -> list[Article]:
    """Articles with no job for this prompt version, or a retryable one. Oldest first."""
    stale = utcnow() - STALE_CLAIM
    # A new prompt version scores new articles only: anything an earlier version already scored keeps
    # that score, so changing the prompt doesn't rescore (and pay for) the whole history.
    other = aliased(ScoreJob)
    scored_before = exists().where(other.article_id == Article.id, other.prompt_version != prompt_version,
                                   other.status == "done")
    stmt = (
        select(Article)
        .outerjoin(
            ScoreJob,
            and_(ScoreJob.article_id == Article.id, ScoreJob.prompt_version == prompt_version),
        )
        .where(
            or_(
                ScoreJob.article_id.is_(None),
                ScoreJob.status == "pending",
                and_(ScoreJob.status == "failed", ScoreJob.attempts < max_attempts),
                and_(ScoreJob.status == "running", ScoreJob.updated_at < stale),
            ),
            ~scored_before,
        )
        .order_by(Article.created_at)
        .limit(limit)
    )
    return list(session.scalars(stmt))


def _claim(session: Session, article_id: int, prompt_version: str, max_attempts: int | None) -> ScoreJob | None:
    """Mark the job running and commit. Returns None if another process holds or finished it."""
    job = session.get(ScoreJob, (article_id, prompt_version), populate_existing=True)
    if job is None:
        job = ScoreJob(article_id=article_id, prompt_version=prompt_version, status="pending", attempts=0)
        session.add(job)
    else:
        claimable = (
            job.status == "pending"
            or (job.status == "failed" and (max_attempts is None or job.attempts < max_attempts))
            or (job.status == "running" and ensure_utc(job.updated_at) < utcnow() - STALE_CLAIM)
        )
        if not claimable:
            return None
    job.status = "running"
    job.updated_at = utcnow()
    try:
        session.commit()
    except IntegrityError:  # another process created the job first
        session.rollback()
        return None
    return job


def _record_usage(session: Session, scorer: Scorer) -> None:
    llm_usage.record(
        session, "score", getattr(scorer, "provider", "unknown"), scorer.model_name,
        getattr(scorer, "last_usage", None),
    )


def _finish(session: Session, job: ScoreJob, status: str, error: str | None) -> str:
    job.status, job.last_error = status, error
    session.commit()
    return status


def score_article(
    session: Session,
    article: Article,
    scorer: Scorer,
    max_symbols: int,
    prompt_version: str = PROMPT_VERSION,
    max_attempts: int | None = None,
) -> str:
    """Score one article. Returns the outcome: done, failed, skipped, or busy."""
    job = _claim(session, article.id, prompt_version, max_attempts)
    if job is None:
        return "busy"

    tagged = article.symbol_list
    if not tagged:
        return _finish(session, job, "skipped", "no symbols")
    if len(tagged) > max_symbols:
        return _finish(session, job, "skipped", f"{len(tagged)} symbols > max {max_symbols}")
    known = us_symbols(session)
    symbols = tuple(sym for sym in tagged if is_us(sym, known))
    if not symbols:
        return _finish(session, job, "skipped", "no US-listed symbols")

    article_input = ArticleInput(
        article_id=article.id,
        headline=article.headline,
        summary=article.summary or "",
        content=article.content or "",
        symbols=symbols,
        published_at=ensure_utc(article.created_at),
    )
    job.attempts += 1
    session.commit()
    try:
        assessments = reconcile(symbols, scorer.assess(article_input))
        if not assessments:
            raise RuntimeError("model returned no usable assessments")
    except Exception as e:
        _record_usage(session, scorer)
        log.warning("scoring failed for article %s (attempt %d): %s", article.id, job.attempts, e)
        return _finish(session, job, "failed", str(e)[:2000])

    _record_usage(session, scorer)

    # Replace any partial results from an earlier attempt
    session.execute(
        delete(Score).where(Score.article_id == article.id, Score.prompt_version == prompt_version)
    )
    for a in assessments:
        session.add(
            Score(
                article_id=article.id,
                symbol=a.symbol,
                prompt_version=prompt_version,
                model=scorer.model_name,
                sentiment=a.sentiment,
                relevance=a.relevance,
                event_type=a.event_type,
                novelty=a.novelty,
                confidence=a.confidence,
                rationale=a.rationale,
            )
        )
    try:
        return _finish(session, job, "done", None)
    except IntegrityError:
        session.rollback()
        log.info("article %s was scored by another process; keeping theirs", article.id)
        return "busy"


def run_scoring(
    session: Session, scorer: Scorer, max_symbols: int, max_attempts: int, limit: int = 100
) -> ScoreStats:
    stats = ScoreStats()
    for article in pending_articles(session, max_attempts, limit):
        status = score_article(session, article, scorer, max_symbols, max_attempts=max_attempts)
        if status == "done":
            stats.scored += 1
        elif status == "failed":
            stats.failed += 1
        elif status == "busy":
            stats.busy += 1
        else:
            stats.skipped += 1
    log.info("scoring: %s", stats)
    return stats
