"""Does the score predict anything? Bucket sentiment and compare forward excess returns."""

from __future__ import annotations

import csv
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from stockbot.db.models import Article, ForwardReturn, Score

BUCKETS: list[tuple[str, int, int]] = [
    ("strong neg (-5..-3)", -5, -3),
    ("neg (-2..-1)", -2, -1),
    ("neutral (0)", 0, 0),
    ("pos (1..2)", 1, 2),
    ("strong pos (3..5)", 3, 5),
]


@dataclass
class Row:
    article_id: int
    symbol: str
    created_at: object
    headline: str
    sentiment: int
    relevance: str
    event_type: str
    novelty: str
    confidence: float
    excess_ret: float
    ret: float


@dataclass
class BucketStats:
    label: str
    n: int
    mean_excess: float | None
    median_excess: float | None
    stderr: float | None
    hit_rate: float | None  # share where excess return sign matches sentiment sign


@dataclass
class SignalReport:
    horizon: str
    n: int
    spearman: float | None
    long_short_spread: float | None  # mean excess (strong pos) - mean excess (strong neg)
    buckets: list[BucketStats] = field(default_factory=list)
    filters: dict = field(default_factory=dict)


def load_rows(
    session: Session,
    horizon: str,
    prompt_version: str | None = None,
    relevance: list[str] | None = None,
    novelty: list[str] | None = None,
    min_confidence: float = 0.0,
) -> list[Row]:
    stmt = (
        select(Score, ForwardReturn, Article.headline, Article.created_at)
        .join(
            ForwardReturn,
            (ForwardReturn.article_id == Score.article_id) & (ForwardReturn.symbol == Score.symbol),
        )
        .join(Article, Article.id == Score.article_id)
        .where(ForwardReturn.horizon == horizon, ForwardReturn.status == "ok")
        .where(Score.confidence >= min_confidence)
    )
    if prompt_version:
        stmt = stmt.where(Score.prompt_version == prompt_version)
    if relevance:
        stmt = stmt.where(Score.relevance.in_(relevance))
    if novelty:
        stmt = stmt.where(Score.novelty.in_(novelty))
    return [
        Row(
            article_id=s.article_id,
            symbol=s.symbol,
            created_at=created,
            headline=headline,
            sentiment=s.sentiment,
            relevance=s.relevance,
            event_type=s.event_type,
            novelty=s.novelty,
            confidence=s.confidence,
            excess_ret=f.excess_ret,
            ret=f.ret,
        )
        for s, f, headline, created in session.execute(stmt)
        if f.excess_ret is not None
    ]


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(x: list[float], y: list[float]) -> float | None:
    if len(x) < 3:
        return None
    rx, ry = _ranks(x), _ranks(y)
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx == 0 or vy == 0:
        return None
    return cov / math.sqrt(vx * vy)


def _bucket_stats(label: str, rows: list[Row]) -> BucketStats:
    ex = [r.excess_ret for r in rows]
    n = len(ex)
    if n == 0:
        return BucketStats(label, 0, None, None, None, None)
    signed = [r for r in rows if r.sentiment != 0]
    hit = (
        sum(1 for r in signed if (r.excess_ret > 0) == (r.sentiment > 0)) / len(signed)
        if signed
        else None
    )
    return BucketStats(
        label=label,
        n=n,
        mean_excess=statistics.fmean(ex),
        median_excess=statistics.median(ex),
        stderr=statistics.stdev(ex) / math.sqrt(n) if n > 1 else None,
        hit_rate=hit,
    )


def build_report(rows: list[Row], horizon: str, filters: dict | None = None) -> SignalReport:
    buckets = []
    by_label: dict[str, BucketStats] = {}
    for label, lo, hi in BUCKETS:
        stats = _bucket_stats(label, [r for r in rows if lo <= r.sentiment <= hi])
        buckets.append(stats)
        by_label[label] = stats
    top, bottom = by_label[BUCKETS[-1][0]], by_label[BUCKETS[0][0]]
    spread = (
        top.mean_excess - bottom.mean_excess
        if top.mean_excess is not None and bottom.mean_excess is not None
        else None
    )
    return SignalReport(
        horizon=horizon,
        n=len(rows),
        spearman=spearman([r.sentiment for r in rows], [r.excess_ret for r in rows]),
        long_short_spread=spread,
        buckets=buckets,
        filters=filters or {},
    )


def _pct(v: float | None, digits: int = 2) -> str:
    return "n/a" if v is None else f"{v * 100:+.{digits}f}%"


def format_report(rep: SignalReport) -> str:
    lines = [
        f"Horizon: {rep.horizon}   pairs: {rep.n}   filters: {rep.filters or 'none'}",
        f"Spearman (sentiment vs excess return): "
        f"{'n/a' if rep.spearman is None else f'{rep.spearman:+.3f}'}",
        f"Strong pos minus strong neg (mean excess): {_pct(rep.long_short_spread)}",
        "",
        f"{'bucket':<22}{'n':>6}{'mean xs':>11}{'median xs':>11}{'+/- 1se':>10}{'hit rate':>10}",
    ]
    for b in rep.buckets:
        hit = "n/a" if b.hit_rate is None else f"{b.hit_rate * 100:.0f}%"
        lines.append(
            f"{b.label:<22}{b.n:>6}{_pct(b.mean_excess):>11}{_pct(b.median_excess):>11}"
            f"{_pct(b.stderr):>10}{hit:>10}"
        )
    if rep.n < 300:
        lines += ["", f"Note: {rep.n} pairs is too few to trust. Aim for several hundred per horizon."]
    return "\n".join(lines)


def export_csv(rows: list[Row], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            ["article_id", "symbol", "created_at", "headline", "sentiment", "relevance",
             "event_type", "novelty", "confidence", "ret", "excess_ret"]
        )
        for r in rows:
            w.writerow(
                [r.article_id, r.symbol, r.created_at, r.headline, r.sentiment, r.relevance,
                 r.event_type, r.novelty, f"{r.confidence:.2f}", f"{r.ret:.6f}", f"{r.excess_ret:.6f}"]
            )
