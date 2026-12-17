"""The real-money account.

It has no strategy of its own: it runs the strategy and settings of one paper profile (the one it
"follows") on its own money. It starts paused, and only the owner can resume it, by typing LIVE.
While paused nothing runs at all: no buys, no sells, no stops.

Nothing is ever ordered unless LIVE_TRADING=true in .env (the master lock). Hard caps also come
from .env (LIVE_MAX_ORDER_USD, LIVE_MAX_DAILY_BUY_USD, LIVE_MAX_LOSS_USD, LIVE_MAX_LOSS_PCT), never
the browser. It pauses itself, with the reason on the dashboard, when:
  - the account has lost LIVE_MAX_LOSS_USD or LIVE_MAX_LOSS_PCT since it was last resumed
  - several orders in a row failed
  - Alpaca says the account isn't active
and it won't buy (sells still run) while shorting is enabled, the margin multiplier is above 1,
or the news feed has stalled during market hours.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from stockbot.agent.profiles import Profile
from stockbot.config import Settings
from stockbot.db.models import Decision, LiveState, SettingChange
from stockbot.timeutil import utcnow

log = logging.getLogger(__name__)

LIVE_ID = "live"
KEY_ENV, SECRET_ENV = "LIVE_ALPACA_API_KEY", "LIVE_ALPACA_SECRET_KEY"
FOLLOWABLE = ("rules", "claude")
ERROR_STREAK = 3  # failed orders in a row that pause it
STALL_MINUTES = 45  # no new articles this long during market hours: no live buys (same as the dashboard warning)


def has_keys() -> bool:
    return bool(os.environ.get(KEY_ENV) and os.environ.get(SECRET_ENV))


def state(session: Session) -> LiveState:
    st = session.get(LiveState, 1)
    if st is None:
        st = LiveState(id=1, status="paused", reason="Not started yet.", changed_at=utcnow())
        session.add(st)
        session.commit()
    return st


def followable(profiles: list[Profile]) -> list[Profile]:
    return [p for p in profiles if p.strategy in FOLLOWABLE and not p.live]


def build(st: LiveState, profiles: list[Profile], s: Settings) -> Profile | None:
    """The live profile: the followed profile's strategy and settings on the live account."""
    options = followable(profiles)
    src = next((p for p in options if p.id == st.follows), None) or (options[0] if options else None)
    if src is None:
        return None
    return dataclasses.replace(
        src, id=LIVE_ID, name="Live money", live=True,
        description=f"Real money, running the {src.name} strategy and settings.",
        enabled=st.status == "running" and st.follows == src.id,
        alpaca_key_env=KEY_ENV, alpaca_secret_env=SECRET_ENV,
        options=dict(src.options),
        max_order_usd=s.live_max_order_usd, max_daily_buy_usd=s.live_max_daily_buy_usd,
        trade_times=src.trade_times,
    )


def _log(session: Session, key: str, old, new) -> None:
    import json

    session.add(SettingChange(profile=LIVE_ID, key=key, old_value=json.dumps(old), new_value=json.dumps(new)))


def pause(session: Session, reason: str, broker=None) -> LiveState:
    """Stop everything. Cancels orders still waiting to fill."""
    st = state(session)
    if st.status != "paused":
        _log(session, "live_status", st.status, "paused")
    st.status, st.reason, st.changed_at = "paused", reason, utcnow()
    session.commit()
    log.warning("[live] paused: %s", reason)
    if broker is not None:
        try:
            broker.cancel_open_orders()
        except Exception as e:
            log.warning("[live] couldn't cancel open orders: %s", e)
    return st


def resume(session: Session, equity: float | None) -> LiveState:
    """Run again. The loss limit counts from the account value right now."""
    st = state(session)
    if st.follows is None:
        raise ValueError("Pick a profile to follow first.")
    _log(session, "live_status", st.status, "running")
    st.status, st.reason, st.changed_at = "running", None, utcnow()
    st.baseline_equity, st.baseline_at = equity, utcnow()
    session.commit()
    return st


def follow(session: Session, profile_id: str) -> LiveState:
    st = state(session)
    if st.follows != profile_id:
        _log(session, "live_follows", st.follows, profile_id)
        st.follows, st.changed_at = profile_id, utcnow()
        session.commit()
    return st


def sell_everything(session: Session, broker, reason: str) -> list[str]:
    """Market-sell every holding (queued for the open if the market is closed). Returns symbols."""
    import uuid

    try:
        broker.cancel_open_orders()
    except Exception as e:
        log.warning("[live] couldn't cancel open orders: %s", e)
    out = []
    for h in broker.holdings():
        if h.qty <= 0:
            continue
        d = Decision(profile=LIVE_ID, symbol=h.symbol, side="sell", qty=h.qty, ref_price=h.current_price or None,
                     reason=f"Exit: {reason}", client_order_id=f"sb-live-{uuid.uuid4().hex[:16]}", status="proposed")
        session.add(d)
        session.flush()
        try:
            broker.place_order(h.symbol, "sell", d.client_order_id, qty=h.qty)
            d.status = "submitted"
            out.append(h.symbol)
        except Exception as e:
            d.status, d.reason = "error", f"{d.reason} (Order failed: {e})"
    session.commit()
    return out


def auto_pause_reason(session: Session, s: Settings, broker, account) -> str | None:
    """Conditions that stop the live account entirely until the owner looks at it."""
    st = state(session)
    if getattr(account, "status", "ACTIVE").upper() != "ACTIVE":
        return f"Alpaca reports the account as {account.status}."
    if st.baseline_equity:
        lost = st.baseline_equity - account.equity
        limits = [x for x in (s.live_max_loss_usd, st.baseline_equity * s.live_max_loss_pct) if x and x > 0]
        if limits and lost >= min(limits):
            return (f"Loss limit: down ${lost:,.2f} since it was last resumed "
                    f"(${st.baseline_equity:,.2f} → ${account.equity:,.2f}, limit ${min(limits):,.2f}).")
    recent = list(session.scalars(select(Decision.status).where(
        Decision.profile == LIVE_ID, Decision.status.in_(("submitted", "error")))
        .order_by(Decision.created_at.desc()).limit(ERROR_STREAK)))
    if len(recent) == ERROR_STREAK and all(x == "error" for x in recent):
        return f"The last {ERROR_STREAK} orders failed. Check the Logs tab."
    return None


def buy_block_reason(session: Session, broker, now: datetime | None = None) -> str | None:
    """Conditions that stop live buying (sells continue) until they're fixed."""
    try:
        cfg = broker.account_config()
    except Exception as e:
        return f"couldn't read the account settings from Alpaca ({e})"
    if cfg.get("shorting_enabled"):
        return "shorting is turned on in the Alpaca account; turn it off under Configuration"
    mult = cfg.get("max_margin_multiplier")
    if mult not in (None, "", "1", 1, 1.0):
        return f"the margin multiplier is {mult}; set Max Margin Multiplier to 1 in Alpaca"
    from sqlalchemy import func

    from stockbot.db.models import Article
    from stockbot.ingest.watchdog import market_hours
    from stockbot.timeutil import ensure_utc

    now = now or utcnow()
    if market_hours(now):
        last = session.scalar(select(func.max(Article.ingested_at)))
        if last is None or now - ensure_utc(last) > timedelta(minutes=STALL_MINUTES):
            return f"the news feed has stalled (no new articles in {STALL_MINUTES}+ minutes)"
    return None


def gate(session: Session, s: Settings, broker) -> str | None:
    """Why a live job must not place orders right now, or None. Checked before every live job."""
    if getattr(broker, "paper", True):
        return "the live profile is connected to a paper account; check LIVE_ALPACA_API_KEY"
    st = state(session)
    if st.status != "running":
        return f"paused: {st.reason or 'resume it from Settings'}"
    if not s.live_trading:
        return "live trading is locked (set LIVE_TRADING=true in .env when you're ready)"
    if not s.web_password:
        return "set WEB_PASSWORD before trading real money, since the dashboard controls it"
    return None


def preflight(session: Session, s: Settings, broker, now: datetime | None = None) -> tuple[str | None, str | None]:
    """Before a live pass: (why it was just paused, why buys are blocked). Pauses on a hard problem."""
    try:
        account = broker.account()
    except Exception as e:
        return None, f"couldn't read the live account ({e})"
    why = auto_pause_reason(session, s, broker, account)
    if why:
        pause(session, why, broker)
        return why, None
    return None, buy_block_reason(session, broker, now)
