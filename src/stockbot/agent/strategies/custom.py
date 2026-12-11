"""Profile 3: empty slot for an expert's rules.

Fill in propose() with the decision points. Everything a strategy might need is on PassInput:
account, holdings, the database session (articles, scores, earnings calendar), and market data
(snapshots and daily bars with features from agent/market.py). Return Idea(TradeIdea(...)) items;
the pipeline applies the profile's limits, stop-loss, time stop, and earnings blackout, places the
orders, and records each decision with its reason.

Every buy or sell must cite at least one article id (put it in valid_article_ids and
symbols_by_article), so each trade traces back to the news behind it. If the expert's method
isn't news-driven, relax that check in risk.py for this profile.
"""

from __future__ import annotations

from stockbot.agent.strategies.base import PassInput, Proposal


class CustomStrategy:
    def propose(self, pi: PassInput) -> Proposal:
        return Proposal(ideas=[], lead="Custom strategy not written yet; holding.")
