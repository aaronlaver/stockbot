"""Which symbols are US stocks Alpaca can trade. Benzinga's feed also tags European and Asian
listings (VOW3, 005930, 8058...), which can't be priced or traded here, so they're skipped
for scoring, evaluation, and trading."""

from __future__ import annotations

import logging
import time
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from stockbot.db.models import USAsset
from stockbot.timeutil import NY, ensure_utc, utcnow

log = logging.getLogger(__name__)

# Exchanges we count as "listed". OTC names often lack usable price data on the free feed.
LISTED = {"NYSE", "NASDAQ", "AMEX", "ARCA", "NYSEARCA", "BATS"}

_cache: dict[str, tuple[float, frozenset[str]]] = {}  # per database URL
CACHE_SECONDS = 600


def fetch(api_key: str, secret_key: str) -> list[dict]:
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import AssetClass, AssetStatus
    from alpaca.trading.requests import GetAssetsRequest

    client = TradingClient(api_key=api_key, secret_key=secret_key, paper=True)
    assets = client.get_all_assets(GetAssetsRequest(status=AssetStatus.ACTIVE, asset_class=AssetClass.US_EQUITY))
    out = []
    for a in assets:
        exch = str(getattr(a.exchange, "value", a.exchange) or "")
        if exch in LISTED and a.tradable:
            out.append({"symbol": a.symbol.upper(), "name": (a.name or "")[:256], "exchange": exch,
                        "tradable": bool(a.tradable), "fractionable": bool(a.fractionable)})
    return out


def refresh(session: Session, rows: list[dict]) -> int:
    if len(rows) < 1000:  # a real US list is ~10k; don't wipe a good list with a bad response
        raise RuntimeError(f"asset list looks wrong ({len(rows)} symbols); keeping the old one")
    session.execute(delete(USAsset))
    now = utcnow()
    session.add_all(USAsset(**r, refreshed_at=now) for r in {r["symbol"]: r for r in rows}.values())
    session.commit()
    _cache.pop(_key(session), None)
    log.info("US asset list refreshed: %d listed, tradable symbols", len(rows))
    return len(rows)


def refresh_if_stale(session: Session, api_key: str, secret_key: str, now: datetime | None = None) -> bool:
    if not (api_key and secret_key):
        return False
    now = now or utcnow()
    last = session.scalar(select(func.max(USAsset.refreshed_at)))
    if last and ensure_utc(last).astimezone(NY).date() == now.astimezone(NY).date():
        return False
    try:
        refresh(session, fetch(api_key, secret_key))
        return True
    except Exception as e:
        session.rollback()
        log.warning("could not refresh US asset list: %s", e)
        return False


def us_symbols(session: Session) -> frozenset[str] | None:
    """The set of US symbols, or None if the list hasn't been loaded yet (then nothing is filtered)."""
    key = _key(session)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    syms = frozenset(session.scalars(select(USAsset.symbol)))
    if not syms:
        _cache.pop(key, None)
        return None
    _cache[key] = (time.monotonic(), syms)
    return syms


def _key(session: Session) -> str:
    return str(session.get_bind().url)


def is_us(symbol: str, known: frozenset[str] | None) -> bool:
    return known is None or symbol in known
