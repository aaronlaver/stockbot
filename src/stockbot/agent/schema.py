"""What the agent must return. Structured output, so Claude can only produce these fields."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class TradeIdea(BaseModel):
    symbol: str
    action: Literal["buy", "sell"]
    amount_usd: float = Field(description="Dollars to spend. Buys only; use 0 for sells.")
    sell_fraction: float = Field(
        description="Share of the current position to sell, 0 to 1 (1 = sell all). Sells only; use 0 for buys."
    )
    reason: str = Field(description="One or two plain-English sentences a non-trader can follow.")
    article_ids: list[int] = Field(description="IDs of the signals that support this trade. At least one.")
    confidence: float = Field(description="0 to 1")


class TradePlan(BaseModel):
    market_view: str = Field(description="One or two sentences on what today's news means for this portfolio.")
    trades: list[TradeIdea] = Field(description="Empty if nothing is worth doing. Doing nothing is often right.")
    no_trade_reason: str = Field(description="If trades is empty, why. Otherwise an empty string.")


class Briefing(BaseModel):
    headline: str = Field(description="One line, under 12 words.")
    body: str = Field(description="Under 200 words, plain English, short paragraphs. No markdown headers.")
