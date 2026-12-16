"""The owner's do-not-buy list. Applies to every profile and is enforced in agent/risk.py.

Two kinds of entries:
  - a ticker (AAPL)
  - a company name ("Alphabet"), which blocks every US ticker whose company name contains it as
    a whole word, so every share class is covered (GOOGL and GOOG) and new listings too.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from stockbot.db.models import ExcludedName, ExcludedSymbol, USAsset

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
MAX_NAME_MATCHES = 25  # a name that matches more than this is too broad to be what you meant

# Share-class boilerplate Alpaca appends to company names
_SUFFIXES = re.compile(
    r"\s+(Class [A-Z]\b.*|Common Stock.*|Ordinary Shares.*|American Depositary Shares.*|"
    r"Capital Stock.*|Common Shares.*|Shares of Beneficial Interest.*|Depositary Shares.*)$",
    re.IGNORECASE,
)


def short_name(name: str | None) -> str:
    """'Alphabet Inc. Class A Common Stock' -> 'Alphabet Inc.'"""
    if not name:
        return ""
    return _SUFFIXES.sub("", name).strip() or name


def _name_regex(pattern: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(pattern) + r"(?![A-Za-z0-9])", re.IGNORECASE)


def match_name(session: Session, pattern: str) -> list[tuple[str, str]]:
    """(symbol, short name) for every US-listed company whose name contains the pattern as a word."""
    rx = _name_regex(pattern)
    return sorted(
        (sym, short_name(name)) for sym, name in session.execute(select(USAsset.symbol, USAsset.name))
        if name and rx.search(name)
    )


def excluded(session: Session) -> set[str]:
    """Every ticker currently blocked, from both tickers and company names."""
    out = set(session.scalars(select(ExcludedSymbol.symbol)))
    patterns = list(session.scalars(select(ExcludedName.pattern)))
    if patterns:
        rxs = [_name_regex(p) for p in patterns]
        for sym, name in session.execute(select(USAsset.symbol, USAsset.name)):
            if name and any(rx.search(name) for rx in rxs):
                out.add(sym)
    return out


def listing(session: Session) -> list[tuple[ExcludedSymbol, str | None]]:
    """Excluded tickers with company names where known, alphabetical."""
    rows = session.execute(
        select(ExcludedSymbol, USAsset.name).outerjoin(USAsset, USAsset.symbol == ExcludedSymbol.symbol)
        .order_by(ExcludedSymbol.symbol)
    ).all()
    return [(e, short_name(name) or None) for e, name in rows]


def name_listing(session: Session) -> list[tuple[ExcludedName, list[tuple[str, str]]]]:
    """Excluded company names with the tickers each one currently covers."""
    return [(n, match_name(session, n.pattern)) for n in session.scalars(select(ExcludedName).order_by(ExcludedName.pattern))]


def search(session: Session, q: str, limit: int = 8) -> list[dict]:
    """Autocomplete: exact ticker, then tickers starting with q, then names containing a word starting with q."""
    q = q.strip()
    if not q:
        return []
    qu = q.upper()
    word = re.compile(r"(?<![A-Za-z0-9])" + re.escape(q), re.IGNORECASE)
    scored = []
    for sym, name in session.execute(select(USAsset.symbol, USAsset.name)):
        if sym == qu:
            rank = 0
        elif sym.startswith(qu):
            rank = 1
        elif name and word.search(name):
            rank = 2 if name.lower().startswith(q.lower()) else 3
        else:
            continue
        scored.append((rank, len(sym), sym, short_name(name)))
    scored.sort()
    return [{"symbol": sym, "name": nm} for _, _, sym, nm in scored[:limit]]


def add(session: Session, symbol: str, note: str = "") -> str:
    sym = symbol.strip().upper().lstrip("$")
    if not SYMBOL_RE.match(sym):
        raise ValueError(f"{symbol!r} doesn't look like a ticker symbol")
    if session.get(ExcludedSymbol, sym) is None:
        session.add(ExcludedSymbol(symbol=sym, note=(note or "").strip()[:200] or None))
        session.commit()
    return sym


def add_name(session: Session, pattern: str, note: str = "") -> tuple[str, list[tuple[str, str]]]:
    """Exclude by company name. Refuses names that match nothing or far too much."""
    pat = " ".join(pattern.split())
    if len(pat) < 3:
        raise ValueError("Company names need at least 3 characters")
    matches = match_name(session, pat)
    have_assets = session.scalar(select(USAsset.symbol).limit(1)) is not None
    if have_assets and not matches:
        raise ValueError(f"No US-listed company name contains \"{pat}\"")
    if len(matches) > MAX_NAME_MATCHES:
        raise ValueError(f"\"{pat}\" matches {len(matches)} companies; be more specific")
    if session.scalar(select(ExcludedName).where(ExcludedName.pattern.ilike(pat))) is None:
        session.add(ExcludedName(pattern=pat, note=(note or "").strip()[:200] or None))
        session.commit()
    return pat, matches


def remove(session: Session, symbol: str) -> None:
    row = session.get(ExcludedSymbol, symbol.strip().upper())
    if row is not None:
        session.delete(row)
        session.commit()


def remove_name(session: Session, name_id: int) -> str | None:
    row = session.get(ExcludedName, name_id)
    if row is None:
        return None
    pat = row.pattern
    session.delete(row)
    session.commit()
    return pat
