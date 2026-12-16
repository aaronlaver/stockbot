"""Which symbols are US stocks Alpaca can trade. Benzinga's feed also tags European and Asian
listings (VOW3, 005930, 8058...), which can't be priced or traded here, so they're skipped
for scoring, evaluation, and trading."""

from __future__ import annotations

import re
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


# ---------------------------------------------------------------- does a story name the company?

# Words too common in company names to identify one
_GENERIC = frozenset("""
inc incorporated corp corporation co company companies ltd limited plc llc lp holdings holding group
the and of de sa nv ag se trust fund etf shares share class common stock ordinary depositary american
international global national united first new general capital financial bancorp bank banc energy
technologies technology systems solutions services industries partners resources therapeutics
pharmaceuticals biosciences sciences health healthcare medical brands enterprises acquisition corp.
""".split())
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]+")


def company_names(session: Session, symbols) -> dict[str, str]:
    """Short company names for these symbols ('Alphabet Inc.'), where known."""
    from stockbot.exclusions import short_name

    symbols = list(symbols)
    if not symbols:
        return {}
    return {s: short_name(n) for s, n in session.execute(
        select(USAsset.symbol, USAsset.name).where(USAsset.symbol.in_(symbols))) if n}


def name_words(name: str) -> list[str]:
    return [w for w in (m.group(0).strip("'-").lower() for m in _WORD.finditer(name))
            if len(w) >= 3 and w not in _GENERIC]


def names_company(text: str, symbol: str, name: str | None) -> bool | None:
    """True if the text mentions the ticker or a distinctive word of the company's name, False if
    it mentions neither (likely a story about a different company that was tagged with this
    ticker), None if we don't know the company's name."""
    if re.search(r"(?<![A-Za-z0-9])\$?" + re.escape(symbol) + r"(?![A-Za-z0-9])", text):
        return True
    if not name:
        return None
    words = name_words(name)
    if not words:
        return None
    low = text.lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", low) for w in words)


def article_text(a) -> str:
    return " ".join(x for x in (a.headline, a.summary or "", (a.content or "")[:3000]) if x)
