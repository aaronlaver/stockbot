"""Profile 1: the inherited logic, taken literally. Strong news score means buy or sell. No LLM call.

Options (profiles.toml [profiles.<id>.options], or the Settings tab):
  buy_threshold = 4        sentiment at or above this buys
  sell_threshold = -4      sentiment at or below this sells a holding
  min_confidence = 0.5
  buy_pct = 0.10           of account value per buy (the risk caps still apply)
  lookback_hours = 4       later passes look back this far (and no further than the previous pass).
                           The first pass of the day reaches back to the previous pass, so news
                           from after yesterday's last pass and overnight is never skipped.

Rotation (only when a qualifying buy has no cash to fund it):
  rotation = true          sell the weakest holding to fund the buy
  rotation_day_pct = 0.20  most of account value sold for rotation in one day
  rotation_trend_days = 3  compare each holding with SPY over this many trading days
  rotation_stale_days = 5  held this long with no good news counts as stale
  rotation_quiet_days = 2  a +3 or better story this recent protects a holding

A holding can be rotated out only if it has had no +3 or better story in rotation_quiet_days,
and it is either lagging SPY over rotation_trend_days or stale. Among those, the one with the
weakest latest news goes first, then the one lagging SPY most. The buy must score higher than
that holding's latest news. One rotation per pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from stockbot.agent.earnings import trading_days_between
from stockbot.agent.risk import Idea
from stockbot.agent.schema import TradeIdea
from stockbot.agent.strategies.base import PassInput, Proposal
from stockbot.db.models import AgentRun, Article, Decision, Score
from stockbot.timeutil import NY, ensure_utc

MAX_FIRST_PASS_HOURS = 96  # a long weekend; older news is already priced in


@dataclass
class Candidate:
    symbol: str
    market_value: float
    latest_score: int  # latest primary news since purchase, 0 if none
    rel_return: float | None  # vs SPY over the trend window
    held_days: int
    reason: str


def trading_days_back(day: date, n: int) -> date:
    d = day
    while n > 0:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


class RulesStrategy:
    def propose(self, pi: PassInput) -> Proposal:
        o = pi.profile.options
        buy_at, sell_at = int(o.get("buy_threshold", 4)), int(o.get("sell_threshold", -4))
        min_conf = float(o.get("min_confidence", 0.5))
        buy_pct = float(o.get("buy_pct", 0.10))
        since = ensure_utc(self._since(pi, float(o.get("lookback_hours", 4))))

        rows = pi.session.execute(
            select(Score, Article)
            .join(Article, Article.id == Score.article_id)
            .where(Article.created_at >= since, Score.relevance == "primary", Score.confidence >= min_conf)
            .order_by(Article.created_at)
        ).all()

        from stockbot.assets import is_us, us_symbols
        from stockbot.exclusions import excluded as excluded_symbols

        known = us_symbols(pi.session)
        skip = excluded_symbols(pi.session)
        held = {h.symbol for h in pi.holdings}
        from stockbot.assets import article_text, company_names, names_company

        names = company_names(pi.session, {s.symbol for s, _ in rows})
        best: dict[str, tuple[Score, Article]] = {}
        for s, a in rows:
            if s.symbol in pi.exiting or not is_us(s.symbol, known):
                continue
            # A buy needs a story that actually names the company; bad news still counts for sells
            if s.sentiment > 0 and names_company(article_text(a), s.symbol, names.get(s.symbol)) is False:
                continue
            cur = best.get(s.symbol)
            if cur is None or abs(s.sentiment) > abs(cur[0].sentiment):
                best[s.symbol] = (s, a)

        deals = self._deal_news(pi, min_conf, held | set(best))
        sells, buys, by_article = [], [], {}
        # A holding that becomes a takeover target: take the jump now. What's left is a small
        # spread until the deal closes, with a big drop if it falls through.
        if bool(o.get("sell_acquisition_targets", True)):
            for sym in sorted(held - pi.exiting):
                if sym in deals["target_sell"]:
                    aid = deals["target_sell"][sym]
                    sells.append(Idea(TradeIdea(
                        symbol=sym, action="sell", amount_usd=0, sell_fraction=1.0,
                        reason="Rule: being acquired. The price has already jumped toward the offer; "
                               "holding on risks a drop if the deal falls through.",
                        article_ids=[aid], confidence=1.0,
                    )))
        selling = {i.trade.symbol for i in sells}
        blocked: list[str] = []
        # One-day hold: something sold at today's open is only bought back on news that came out
        # after it was bought, not on the story that bought it the first time.
        resold = self._sold_at_open(pi) if bool(o.get("sell_at_open")) else {}
        # Sells first (they free up cash), then the strongest news, then the newest. The per-run
        # trade cap keeps whatever ranks highest, so the order decides what gets bought.
        ranked = sorted(best.items(), key=lambda kv: (kv[1][0].sentiment > 0, -abs(kv[1][0].sentiment),
                                                      -ensure_utc(kv[1][1].created_at).timestamp()))
        for sym, (s, a) in ranked:
            by_article.setdefault(a.id, set()).add(sym)
            if sym in selling:
                continue
            if s.sentiment >= buy_at and sym not in skip:
                why = self._deal_block(o, sym, deals)
                if not why and sym in resold and ensure_utc(a.created_at) <= resold[sym]:
                    why = "sold at the open, no news since it was bought"
                if why:
                    blocked.append(f"{sym} ({why})")
                    continue
                buys.append((s, Idea(TradeIdea(
                    symbol=sym, action="buy", amount_usd=round(pi.account.equity * buy_pct, 2), sell_fraction=0,
                    reason=f"Rule: news scored {s.sentiment:+d} ({s.event_type.replace('_', ' ')}).",
                    article_ids=[a.id], confidence=s.confidence,
                ))))
            elif s.sentiment <= sell_at and sym in held:
                sells.append(Idea(TradeIdea(
                    symbol=sym, action="sell", amount_usd=0, sell_fraction=1.0,
                    reason=f"Rule: news scored {s.sentiment:+d} ({s.event_type.replace('_', ' ')}).",
                    article_ids=[a.id], confidence=s.confidence,
                )))

        for i in sells:
            for aid in i.trade.article_ids:
                by_article.setdefault(aid, set()).add(i.trade.symbol)
        ideas = list(sells)
        rotation_notes: list[str] = []
        if buys and bool(o.get("rotation", True)):
            ideas += self._fund_buys(pi, sells, buys, min_conf, rotation_notes)
        else:
            ideas += [i for _, i in buys]

        n_rot = sum(1 for i in ideas if i.rotation)
        lead = (f"{len(rows)} scored articles since {ensure_utc(since).astimezone(NY):%b %-d %-I:%M %p}; "
                f"{len(sells) + len(buys)} met the rules"
                + (f", plus {n_rot} rotation sale to fund a buy" if n_rot else "") + "."
                + (f" Not buying {', '.join(blocked)}." if blocked else ""))
        detail = {"rotation": rotation_notes} if rotation_notes else {}
        if blocked:
            detail["deal_blocks"] = blocked
        return Proposal(ideas=ideas, lead=lead, valid_article_ids=set(by_article), symbols_by_article=by_article,
                        detail=detail)

    # ------------------------------------------------------------ deal news

    def _deal_news(self, pi: PassInput, min_conf: float, symbols: set[str]) -> dict[str, dict[str, int]]:
        """Recent takeover-target and stock-offering stories for these symbols: {kind: {symbol: article_id}}."""
        from stockbot.scoring.schema import is_acquisition_target

        o = pi.profile.options
        # "target": blocks buys (old-style scores count). "target_sell": sells (new-style scores only).
        out: dict[str, dict[str, int]] = {"target": {}, "target_sell": {}, "offering": {}}
        if not symbols:
            return out
        target_days = int(o.get("acquisition_lookback_days", 30))
        offering_days = int(o.get("offering_no_buy_days", 3))
        oldest = pi.now - timedelta(days=max(target_days, offering_days * 7 // 5 + 3))
        offering_since = None
        if offering_days:  # start of the day N trading days ago
            day = trading_days_back(pi.now.astimezone(NY).date(), offering_days)
            offering_since = datetime.combine(day, time(0), tzinfo=NY)
        for sc, created in pi.session.execute(
            select(Score, Article.created_at).join(Article, Article.id == Score.article_id)
            .where(Score.symbol.in_(sorted(symbols)), Article.created_at >= oldest,
                   Score.relevance != "passing", Score.confidence >= min_conf)
            .order_by(Article.created_at)
        ):
            when = ensure_utc(created)
            if is_acquisition_target(sc.event_type, sc.sentiment) and when >= pi.now - timedelta(days=target_days):
                out["target"][sc.symbol] = sc.article_id
                if is_acquisition_target(sc.event_type, sc.sentiment, legacy=False):
                    out["target_sell"][sc.symbol] = sc.article_id
            elif sc.event_type == "stock_offering" and offering_since is not None and when >= offering_since:
                out["offering"][sc.symbol] = sc.article_id
        return out

    @staticmethod
    def _sold_at_open(pi: PassInput) -> dict[str, datetime]:
        """Symbols sold at today's open, mapped to when they were last bought."""
        from stockbot.agent.runner import OPEN_PREFIX, ny_day_start

        start = ensure_utc(ny_day_start(pi.now))
        sold = set(pi.session.scalars(select(Decision.symbol).where(
            Decision.profile == pi.profile.id, Decision.side == "sell", Decision.created_at >= start,
            Decision.client_order_id.like(f"{OPEN_PREFIX}%"))))
        out = {}
        for sym in sold:
            last = pi.session.scalar(select(Decision.created_at).where(
                Decision.profile == pi.profile.id, Decision.symbol == sym, Decision.side == "buy",
                Decision.status == "submitted", Decision.created_at < start).order_by(Decision.created_at.desc()).limit(1))
            if last is not None:
                out[sym] = ensure_utc(last)
        return out

    @staticmethod
    def _deal_block(o: dict, sym: str, deals: dict[str, dict[str, int]]) -> str | None:
        if bool(o.get("skip_acquisition_targets", True)) and sym in deals["target"]:
            return "being acquired, the jump has already happened"
        if sym in deals["offering"]:
            return "just announced a stock offering"
        return None

    # ------------------------------------------------------------ news window

    def _since(self, pi: PassInput, lookback_hours: float):
        last = pi.session.scalar(
            select(AgentRun.started_at)
            .where(AgentRun.profile == pi.profile.id, AgentRun.kind == "trade", AgentRun.status == "ok")
            .order_by(AgentRun.started_at.desc()).limit(1)
        )
        window = pi.now - timedelta(hours=lookback_hours)
        if last is None:
            return window
        last = ensure_utc(last)
        today = pi.now.astimezone(NY).date()
        if last.astimezone(NY).date() < today:  # first pass today: everything since the last pass
            return max(last, pi.now - timedelta(hours=MAX_FIRST_PASS_HOURS))
        return max(window, last)

    # ------------------------------------------------------------ rotation

    def _fund_buys(self, pi: PassInput, sells: list[Idea], buys: list[tuple[Score, Idea]], min_conf: float,
                   notes: list[str]) -> list[Idea]:
        p, o = pi.profile, pi.profile.options
        eq = pi.account.equity
        holdings = {h.symbol: h for h in pi.holdings}
        freed = sum(holdings[i.trade.symbol].market_value for i in sells if i.trade.symbol in holdings)
        freed += sum(holdings[s].market_value for s in pi.exiting if s in holdings)
        cash = pi.account.cash - eq * p.min_cash_pct + freed

        start = ensure_utc(pi.now.astimezone(NY).replace(hour=0, minute=0, second=0, microsecond=0))
        today = list(pi.session.scalars(select(Decision).where(
            Decision.profile == p.id, Decision.created_at >= start, Decision.status == "submitted")))
        buys_today = sum(1 for d in today if d.side == "buy")
        bought_today = {d.symbol for d in today if d.side == "buy"}
        rotated_today = sum((d.qty or 0) * (d.ref_price or 0) for d in today if d.reason.startswith("Rotate:"))
        turnover_left = eq * float(o.get("rotation_day_pct", 0.20)) - rotated_today

        out: list[Idea] = []
        rotated = False
        candidates: list[Candidate] | None = None
        for score, idea in buys:
            amount = min(idea.trade.amount_usd, eq * p.max_order_pct)
            if amount <= cash:
                cash -= amount
                out.append(idea)
                continue
            buys_used = len(out)  # only buys count toward the caps
            if rotated:
                out.append(idea)  # the risk review will size it down or skip it
                continue
            if buys_used + 1 > p.max_trades_per_run or buys_today + buys_used + 1 > p.max_trades_per_day:
                notes.append(f"{idea.trade.symbol}: no cash, and no buys left this pass to rotate into.")
                out.append(idea)
                continue
            if candidates is None:
                exclude = {i.trade.symbol for i in sells} | pi.exiting | bought_today | {i.trade.symbol for _, i in buys}
                candidates = self._candidates(pi, [h for s, h in holdings.items() if s not in exclude], min_conf)
            weak = [c for c in candidates if c.latest_score < score.sentiment]
            if not weak:
                notes.append(f"{idea.trade.symbol}: no cash, and no holding is weak enough to rotate out.")
                out.append(idea)
                continue
            c = weak[0]
            need = amount - max(cash, 0.0)
            frac = 1.0 if need >= 0.5 * c.market_value or c.market_value - need < 5 else min(1.0, need * 1.03 / c.market_value)
            sale = c.market_value * frac
            if sale > turnover_left:
                notes.append(f"{idea.trade.symbol}: selling {c.symbol} would pass today's rotation limit.")
                out.append(idea)
                continue
            out.append(Idea(TradeIdea(
                symbol=c.symbol, action="sell", amount_usd=0, sell_fraction=round(frac, 4),
                reason=f"Rotate: {'sold' if frac >= 0.99 else 'trimmed'} to fund {idea.trade.symbol} "
                       f"(news {score.sentiment:+d}). {c.reason}",
                article_ids=list(idea.trade.article_ids), confidence=1.0,
            ), rotation=True))
            out.append(idea)
            notes.append(f"Rotated {c.symbol} into {idea.trade.symbol}. {c.reason}")
            candidates.remove(c)
            turnover_left -= sale
            cash += sale - amount
            rotated = True  # one rotation per pass
        return out

    def _candidates(self, pi: PassInput, holdings, min_conf: float) -> list[Candidate]:
        """Holdings that can be rotated out, weakest first."""
        from stockbot.agent.strategies.claude import position_opened

        o = pi.profile.options
        trend_days = int(o.get("rotation_trend_days", 3))
        stale_days = int(o.get("rotation_stale_days", 5))
        quiet_days = int(o.get("rotation_quiet_days", 2))
        today = pi.now.astimezone(NY).date()
        bench = pi.settings.benchmark_symbol
        syms = [h.symbol for h in holdings]
        if not syms:
            return []

        rel: dict[str, float] = {}
        if pi.market is not None:
            try:
                bars = pi.market.daily(syms + [bench], days=trend_days + 10)
                spy_now = pi.market.snapshots([bench]).get(bench)

                def past_close(sym):
                    closes = [b.close for b in bars.get(sym, []) if b.day < today]
                    return closes[-trend_days] if len(closes) >= trend_days else None

                spy_then = past_close(bench)
                if spy_now and spy_then:
                    spy_ret = spy_now.price / spy_then - 1
                    for h in holdings:
                        then = past_close(h.symbol)
                        if then:
                            rel[h.symbol] = h.current_price / then - 1 - spy_ret
            except Exception:
                pass

        quiet_since = trading_days_back(today, quiet_days)
        out = []
        for h in holdings:
            opened = position_opened(pi.session, pi.profile.id, h.symbol)
            opened_at = ensure_utc(opened.created_at) if opened else pi.now - timedelta(days=30)
            held = trading_days_between(opened_at.astimezone(NY).date(), today)
            scores = list(pi.session.execute(
                select(Score.sentiment, Article.created_at).join(Article, Article.id == Score.article_id)
                .where(Score.symbol == h.symbol, Score.relevance == "primary", Score.confidence >= min_conf,
                       Article.created_at >= ensure_utc(opened_at))
                .order_by(Article.created_at)
            ).all())
            recent_good = any(sent >= 3 and ensure_utc(ts).astimezone(NY).date() > quiet_since for sent, ts in scores)
            if recent_good:
                continue
            latest = scores[-1][0] if scores else 0
            r = rel.get(h.symbol)
            lagging = r is not None and r < 0
            good_since = [ts for sent, ts in scores if sent >= 3]
            stale = held >= stale_days and not any(
                ensure_utc(ts).astimezone(NY).date() > trading_days_back(today, stale_days) for ts in good_since)
            if not (lagging or stale):
                continue
            why = []
            if lagging:
                why.append(f"{r * 100:+.1f}% vs SPY over {trend_days} days")
            if stale:
                why.append(f"held {held} days with no fresh good news")
            why.append(f"latest news {latest:+d}" if scores else "no news since buying")
            out.append(Candidate(h.symbol, h.market_value, latest, r, held,
                                 f"{h.symbol} was the weakest holding: " + ", ".join(why) + "."))
        out.sort(key=lambda c: (c.latest_score, c.rel_return if c.rel_return is not None else 0.0))
        return out
