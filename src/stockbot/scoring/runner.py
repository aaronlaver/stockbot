"""Find articles that need scoring, score them, and record the outcome per article."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from stockbot.db.models import Article, Score, ScoreJob
from stockbot.scoring.openai_scorer import Scorer, reconcile
from stockbot.scoring.schema import PROMPT_VERSION, ArticleInput
from stockbot.timeutil import ensure_utc

log = logging.getLogger(__name__)


@dataclass
class ScoreStats:
    scored: int = 0
    failed: int = 0
    skipped: int = 0


def pending_articles(
    session: Session, max_attempts: int, limit: int, prompt_version: str = PROMPT_VERSION
) -> list[Article]:
    """Articles with no job for this prompt version, or a retryable one. Oldest first."""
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
            )
        )
        .order_by(Article.created_at)
        .limit(limit)
    )
    return list(session.scalars(stmt))


def _job(session: Session, article_id: int, prompt_version: str) -> ScoreJob:
    job = session.get(ScoreJob, (article_id, prompt_version))
    if job is None:
        job = ScoreJob(article_id=article_id, prompt_version=prompt_version, status="pending", attempts=0)
        session.add(job)
    return job


def score_article(
    session: Session,
    article: Article,
    scorer: Scorer,
    max_symbols: int,
    prompt_version: str = PROMPT_VERSION,
) -> str:
    """Score one article and commit. Returns the job status: done, failed, or skipped."""
    job = _job(session, article.id, prompt_version)
    symbols = tuple(article.symbol_list)

    if not symbols:
        job.status, job.last_error = "skipped", "no symbols"
        session.commit()
        return job.status
    if len(symbols) > max_symbols:
        job.status, job.last_error = "skipped", f"{len(symbols)} symbols > max {max_symbols}"
        session.commit()
        return job.status

    article_input = ArticleInput(
        article_id=article.id,
        headline=article.headline,
        summary=article.summary or "",
        content=article.content or "",
        symbols=symbols,
        published_at=ensure_utc(article.created_at),
    )
    job.attempts += 1
    try:
        assessments = reconcile(symbols, scorer.assess(article_input))
        if not assessments:
            raise RuntimeError("model returned no usable assessments")
    except Exception as e:
        job.status, job.last_error = "failed", str(e)[:2000]
        session.commit()
        log.warning("scoring failed for article %s (attempt %d): %s", article.id, job.attempts, e)
        return job.status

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
    job.status, job.last_error = "done", None
    session.commit()
    return job.status


def run_scoring(
    session: Session, scorer: Scorer, max_symbols: int, max_attempts: int, limit: int = 100
) -> ScoreStats:
    stats = ScoreStats()
    for article in pending_articles(session, max_attempts, limit):
        status = score_article(session, article, scorer, max_symbols)
        if status == "done":
            stats.scored += 1
        elif status == "failed":
            stats.failed += 1
        else:
            stats.skipped += 1
    log.info("scoring: %s", stats)
    return stats
