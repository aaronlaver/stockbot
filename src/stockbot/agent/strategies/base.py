"""What a strategy gets and must return. The pipeline handles everything else (exits, limits, orders)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from sqlalchemy.orm import Session

from stockbot.agent.market import MarketData
from stockbot.agent.profiles import Profile
from stockbot.agent.risk import Idea
from stockbot.broker import AccountSummary, Holding
from stockbot.config import Settings


@dataclass
class PassInput:
    session: Session
    settings: Settings
    profile: Profile
    account: AccountSummary
    holdings: list[Holding]
    now: datetime
    market: MarketData | None
    exiting: set[str]  # symbols the pipeline is already selling (stop-loss, time stop)


@dataclass
class Proposal:
    ideas: list[Idea]
    lead: str = ""  # one or two sentences for the run summary
    skip_reason: str | None = None  # set to skip the pass (e.g. over budget) without trading
    valid_article_ids: set[int] = field(default_factory=set)
    symbols_by_article: dict[int, set[str]] = field(default_factory=dict)
    universe: set[str] | None = None
    earnings_days_away: dict[str, int] = field(default_factory=dict)
    ref_prices: dict[str, float] = field(default_factory=dict)
    cost: float = 0.0
    detail: dict = field(default_factory=dict)


class Strategy(Protocol):
    def propose(self, pi: PassInput) -> Proposal: ...
