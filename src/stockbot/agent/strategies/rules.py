"""Profile 1: the inherited logic, taken literally. Strong news score means buy or sell. No LLM call.

Options (profiles.toml, [profiles.<id>.options]):
  buy_threshold = 4        sentiment at or above this buys
  sell_threshold = -4      sentiment at or below this sells a holding
  min_confidence = 0.5
  buy_pct = 0.10           of account value per buy (the risk caps still apply)
  lookback_hours = 4       only news newer than this (and newer than the previous pass)
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from stockbot.agent.risk import Idea
from stockbot.agent.schema import TradeIdea
from stockbot.agent.strategies.base import PassInput, Proposal
from stockbot.db.models import AgentRun, Article, Score
from stockbot.timeutil import ensure_utc


class RulesStrategy:
    def propose(self, pi: PassInput) -> Proposal:
        o = pi.profile.options
        buy_at, sell_at = int(o.get("buy_threshold", 4)), int(o.get("sell_threshold", -4))
        min_conf = float(o.get("min_confidence", 0.5))
        buy_pct = float(o.get("buy_pct", 0.10))
        since = pi.now - timedelta(hours=float(o.get("lookback_hours", 4)))
        last = pi.session.scalar(
            select(AgentRun.started_at)
            .where(AgentRun.profile == pi.profile.id, AgentRun.kind == "trade", AgentRun.status == "ok")
            .order_by(AgentRun.started_at.desc()).limit(1)
        )
        if last is not None:
            since = max(since, ensure_utc(last))

        rows = pi.session.execute(
            select(Score, Article)
            .join(Article, Article.id == Score.article_id)
            .where(Article.created_at >= since, Score.relevance == "primary", Score.confidence >= min_conf)
            .order_by(Article.created_at)
        ).all()

        held = {h.symbol for h in pi.holdings}
        best: dict[str, tuple[Score, Article]] = {}
        for s, a in rows:
            if s.symbol in pi.exiting:
                continue
            cur = best.get(s.symbol)
            if cur is None or abs(s.sentiment) > abs(cur[0].sentiment):
                best[s.symbol] = (s, a)

        ideas, by_article = [], {}
        for sym, (s, a) in best.items():
            by_article.setdefault(a.id, set()).add(sym)
            if s.sentiment >= buy_at:
                ideas.append(Idea(TradeIdea(
                    symbol=sym, action="buy", amount_usd=round(pi.account.equity * buy_pct, 2), sell_fraction=0,
                    reason=f"Rule: news scored {s.sentiment:+d} ({s.event_type.replace('_', ' ')}).",
                    article_ids=[a.id], confidence=s.confidence,
                )))
            elif s.sentiment <= sell_at and sym in held:
                ideas.append(Idea(TradeIdea(
                    symbol=sym, action="sell", amount_usd=0, sell_fraction=1.0,
                    reason=f"Rule: news scored {s.sentiment:+d} ({s.event_type.replace('_', ' ')}).",
                    article_ids=[a.id], confidence=s.confidence,
                )))
        lead = f"{len(rows)} scored articles since the last pass; {len(ideas)} met the rules."
        return Proposal(ideas=ideas, lead=lead, valid_article_ids=set(by_article), symbols_by_article=by_article)
