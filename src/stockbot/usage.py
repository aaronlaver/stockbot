"""What every LLM call cost, so the dashboard can show monthly spend and the agent can stay on budget."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from stockbot.timeutil import NY, UTC, utcnow

log = logging.getLogger(__name__)

# USD per million tokens (input, output), list prices as of December 2026.
# Unknown models are recorded with cost 0 and a warning, so add new models here.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "gpt-5.4-nano": (0.20, 1.25),
    "gpt-5.4-mini": (0.75, 4.50),
    "gpt-4o-mini": (0.15, 0.60),
    "mistral-small-latest": (0.15, 0.60),
    "mistral-large-latest": (0.70, 2.10),
}


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int


def cost_usd(model: str, usage: TokenUsage) -> float:
    price = PRICES.get(model)
    if price is None:
        log.warning("no price on file for model %r; recording cost as $0", model)
        return 0.0
    return (usage.input_tokens * price[0] + usage.output_tokens * price[1]) / 1_000_000


def record(session: Session, purpose: str, provider: str, model: str, usage: TokenUsage | None,
           profile: str | None = None) -> float:
    """Add one row to llm_usage (caller commits). Returns the cost."""
    from stockbot.db.models import LLMUsage

    if usage is None:
        return 0.0
    cost = cost_usd(model, usage)
    session.execute(
        insert(LLMUsage).values(
            ts=utcnow(), purpose=purpose, profile=profile, provider=provider, model=model,
            input_tokens=usage.input_tokens, output_tokens=usage.output_tokens, cost_usd=cost,
        )
    )
    return cost


def month_start(now: datetime | None = None) -> datetime:
    local = (now or utcnow()).astimezone(NY)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def spend_this_month(session: Session, purposes: tuple[str, ...] | None = None, now: datetime | None = None) -> dict[str, float]:
    """Cost so far this calendar month (New York time), by purpose."""
    from stockbot.db.models import LLMUsage

    stmt = (
        select(LLMUsage.purpose, func.coalesce(func.sum(LLMUsage.cost_usd), 0.0))
        .where(LLMUsage.ts >= month_start(now))
        .group_by(LLMUsage.purpose)
    )
    if purposes:
        stmt = stmt.where(LLMUsage.purpose.in_(purposes))
    return {p: float(c) for p, c in session.execute(stmt)}


def spend_this_month_for(session: Session, profile: str | None = None, purposes: tuple[str, ...] | None = None,
                         now: datetime | None = None) -> float:
    from stockbot.db.models import LLMUsage

    stmt = select(func.coalesce(func.sum(LLMUsage.cost_usd), 0.0)).where(LLMUsage.ts >= month_start(now))
    if profile is not None:
        stmt = stmt.where(LLMUsage.profile == profile)
    if purposes:
        stmt = stmt.where(LLMUsage.purpose.in_(purposes))
    return float(session.scalar(stmt) or 0.0)
