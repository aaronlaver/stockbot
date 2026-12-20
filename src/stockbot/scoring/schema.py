"""Structured output schema the LLM must return. Change PROMPT_VERSION whenever this or the prompt changes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

PROMPT_VERSION = "v3"  # v3: event types split (acquisition target vs acquirer, stock offerings, contracts)
# Earlier versions, kept for reading old scores: v2 capped article text at MAX_CONTENT_CHARS.
# A new version only scores articles that no earlier version scored; history isn't rescored.

Sentiment = Literal[-5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5]
Relevance = Literal["primary", "secondary", "passing"]
Novelty = Literal["new", "update", "rehash"]
EventType = Literal[
    "earnings",
    "guidance",
    "analyst_rating",
    "acquisition_target",
    "acquirer",
    "merger_other",
    "stock_offering",
    "capital_markets",
    "contract_partnership",
    "product",
    "legal_regulatory",
    "management",
    "macro",
    "other",
]
EVENT_TYPE_HELP = (
    "The kind of news, for THIS symbol. acquisition_target: this company is being bought or got a "
    "takeover offer. acquirer: this company is buying another. merger_other: mergers of equals, "
    "spin-offs, divestitures, deal updates. stock_offering: this company is selling new shares or "
    "convertible notes (dilution). capital_markets: buybacks, dividends, debt. contract_partnership: "
    "customer contracts, partnerships, licensing. product: launches, trial results, approvals of a "
    "product. legal_regulatory: lawsuits, investigations, regulation. macro: market or sector news."
)

# Old (v2) scores used merger_acquisition for both sides of a deal; a strongly positive one is
# almost always the company being bought.
LEGACY_TARGET_TYPE, LEGACY_TARGET_MIN_SENTIMENT = "merger_acquisition", 4


def is_acquisition_target(event_type: str, sentiment: int, legacy: bool = True) -> bool:
    """legacy=True also counts strongly positive old-style merger scores. Only use that where a false
    match is cheap (skipping a buy), never to sell: a big partnership or a company buying something
    else can score +4 in the old merger bucket too."""
    return event_type == "acquisition_target" or (
        legacy and event_type == LEGACY_TARGET_TYPE and sentiment >= LEGACY_TARGET_MIN_SENTIMENT)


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
    event_type: EventType = Field(description=EVENT_TYPE_HELP)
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
