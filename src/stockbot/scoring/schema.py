"""Structured output schema the LLM must return. Change PROMPT_VERSION whenever this or the prompt changes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

PROMPT_VERSION = "v2"  # v2: article text capped at MAX_CONTENT_CHARS (default 4,000)

Sentiment = Literal[-5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5]
Relevance = Literal["primary", "secondary", "passing"]
Novelty = Literal["new", "update", "rehash"]
EventType = Literal[
    "earnings",
    "guidance",
    "analyst_rating",
    "merger_acquisition",
    "product",
    "legal_regulatory",
    "management",
    "capital_markets",
    "macro",
    "other",
]


class SymbolAssessment(BaseModel):
    symbol: str = Field(description="Ticker exactly as given in the input list")
    sentiment: Sentiment = Field(
        description="Likely effect of this news on the stock over the next 1-5 trading days. "
        "-5 strongly negative, 0 neutral or unclear, 5 strongly positive."
    )
    relevance: Relevance = Field(
        description="primary: the article is mainly about this company. secondary: meaningfully "
        "discussed. passing: only mentioned."
    )
    event_type: EventType
    novelty: Novelty = Field(
        description="new: first report of material information. update: development on a known "
        "story. rehash: recap, opinion, or already-known information."
    )
    confidence: float = Field(description="0.0 to 1.0, your confidence in the sentiment call")
    rationale: str = Field(description="One or two sentences explaining the call")


class ArticleAssessment(BaseModel):
    assessments: list[SymbolAssessment]


@dataclass(frozen=True)
class ArticleInput:
    article_id: int
    headline: str
    summary: str
    content: str
    symbols: tuple[str, ...]
    published_at: datetime
