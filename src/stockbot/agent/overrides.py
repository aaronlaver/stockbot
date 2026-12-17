"""Profile settings edited from the dashboard. profiles.toml holds the defaults; anything changed
in the Settings tab is stored in the database and layered on top. Every change is logged."""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from stockbot.agent.profiles import Profile
from stockbot.db.models import ProfileOverride, SettingChange

log = logging.getLogger(__name__)

TIMES_RE = re.compile(r"^\s*([01]?\d|2[0-3]):[0-5]\d(\s*,\s*([01]?\d|2[0-3]):[0-5]\d)*\s*$")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str  # bool | int | pct | usd | times | signed_int
    help: str = ""
    lo: float | None = None
    hi: float | None = None
    strategies: tuple[str, ...] | None = None  # None = every strategy
    option: bool = False  # lives in profile.options

    def applies(self, p: Profile) -> bool:
        return self.strategies is None or p.strategy in self.strategies

    def get(self, p: Profile):
        if self.option:
            return p.options.get(self.key, OPTION_DEFAULTS.get(self.key))
        return getattr(p, self.key)

    def set(self, p: Profile, value) -> None:
        if self.option:
            p.options[self.key] = value
        else:
            setattr(p, self.key, value)

    def parse(self, raw: str | None):
        """Form text to a stored value. Raises ValueError with a readable message."""
        if self.kind == "bool":
            return raw in ("on", "true", "1", "yes")
        raw = (raw or "").strip()
        if raw == "":
            raise ValueError(f"{self.label} can't be blank")
        if self.kind == "times":
            if not TIMES_RE.match(raw):
                raise ValueError(f"{self.label} must look like 09:45,12:30,15:30")
            return ",".join(t.strip().zfill(5) for t in raw.split(","))
        try:
            num = float(raw)
        except ValueError:
            raise ValueError(f"{self.label} must be a number") from None
        if self.lo is not None and num < self.lo or self.hi is not None and num > self.hi:
            raise ValueError(f"{self.label} must be between {self._fmt(self.lo)} and {self._fmt(self.hi)}")
        if self.kind in ("int", "signed_int"):
            if num != int(num):
                raise ValueError(f"{self.label} must be a whole number")
            return int(num)
        if self.kind == "pct":
            return round(num / 100, 6)  # shown as percent, stored as a fraction
        return round(num, 2)

    def display(self, value) -> str:
        if self.kind == "bool":
            return "on" if value else "off"
        if self.kind == "pct":
            return f"{float(value) * 100:g}%"
        if self.kind == "usd":
            return f"${float(value):,.2f}"
        return str(value)

    def form_value(self, value) -> str:
        if self.kind == "pct":
            return f"{float(value) * 100:g}"
        return "" if value is None else str(value)

    def _fmt(self, v):
        if v is None:
            return ""
        return f"{v:g}%" if self.kind == "pct" else f"{v:g}"


OPTION_DEFAULTS = {"sell_at_open": False, "skip_acquisition_targets": True, "sell_acquisition_targets": True, "offering_no_buy_days": 3, 
    "buy_threshold": 4, "sell_threshold": -4, "buy_pct": 0.10,
    "rotation": True, "rotation_day_pct": 0.20, "rotation_trend_days": 3, "rotation_stale_days": 5,
    "rotation_quiet_days": 2,
}

FIELDS: list[Field] = [
    Field("enabled", "Trading on", "bool", "Off stops new passes. Holdings stay as they are."),
    Field("trade_times", "Pass times (New York)", "times", "Comma-separated, trading days only."),
    Field("max_trades_per_run", "Max buys per pass", "int", "Sells never count, so selling can't crowd out buying.", 0, 50),
    Field("max_trades_per_day", "Max buys per day", "int", "", 0, 200),
    Field("max_order_pct", "Max per order", "pct", "Share of account value.", 0.5, 100),
    Field("max_position_pct", "Max per stock", "pct", "Share of account value, including what's held.", 0.5, 100),
    Field("min_cash_pct", "Cash to keep", "pct", "Always left uninvested.", 0, 95),
    Field("stop_loss_pct", "Stop-loss", "pct", "Sell everything once a holding is down this much. 0 = off.", 0, 90),
    Field("max_hold_days", "Max days held", "int", "Trading days, then sell. 0 = off.", 0, 500),
    Field("trail_trigger_pct", "Trailing stop starts at", "pct", "Gain from cost that arms the trailing stop. 0 = off.", 0, 500),
    Field("trail_pct", "Trailing stop distance", "pct", "Once armed, sell if it falls this far from its high.", 0.5, 50),
    Field("guard_minutes", "Check stops every", "int", "Minutes between passes. 0 = only on passes.", 0, 120),
    Field("market_drop_pause_pct", "Pause buys if SPY falls", "pct", "Down this much today: no buys or rotation; sells continue. 0 = off.", 0, 50),
    Field("daily_loss_pause_pct", "Pause buys if account falls", "pct", "Down this much today: no buys or rotation; sells continue. 0 = off.", 0, 50),
    Field("earnings_blackout_days", "No buys before earnings", "int", "Trading days before a report. 0 = off.", 0, 20),
    Field("premarket_review", "Morning review", "bool", "Checks overnight news and pre-market gaps on every holding before the open."),
    Field("premarket_time", "Morning review time", "times", "New York time, before 9:30."),
    Field("premarket_gap_pct", "Exit on gap down of", "pct", "With negative overnight news. A gap with no news is held.", 1, 50),
    Field("premarket_earnings_exit", "Sell before earnings", "bool", "Morning review sells holdings that report today or tomorrow."),
    Field("monthly_budget_usd", "AI budget per month", "usd", "", 0, 500, strategies=("claude",)),
    Field("buy_threshold", "Buy at score", "signed_int", "News score that triggers a buy.", 1, 5, ("rules",), True),
    Field("sell_threshold", "Sell at score", "signed_int", "News score that sells a holding.", -5, -1, ("rules",), True),
    Field("buy_pct", "Size of each buy", "pct", "Share of account value per buy.", 0.5, 100, ("rules",), True),
    Field("rotation", "Rotate to fund buys", "bool", "When a qualifying buy has no cash, sell the weakest holding to fund it.",
          strategies=("rules",), option=True),
    Field("sell_at_open", "Sell everything at the next open", "bool",
          "One-day hold: every holding is sold at the 9:30 open, then the day's passes buy fresh.",
          strategies=("rules",), option=True),
    Field("skip_acquisition_targets", "Don't buy takeover targets", "bool",
          "Skip a stock with a takeover offer in the last 30 days. Buying the acquirer is still allowed.",
          strategies=("rules",), option=True),
    Field("sell_acquisition_targets", "Sell holdings that get a takeover offer", "bool",
          "Take the jump at the next pass instead of holding for the small spread until the deal closes.",
          strategies=("rules",), option=True),
    Field("offering_no_buy_days", "No buys after a stock offering", "int",
          "Trading days after a company announces it's selling new shares. 0 = off.", 0, 30, ("rules",), True),
    Field("rotation_day_pct", "Max rotated per day", "pct", "Share of account value sold for rotation per day.", 0, 100, ("rules",), True),
    Field("rotation_trend_days", "Trend window", "int", "Trading days used to compare a holding with SPY.", 1, 20, ("rules",), True),
    Field("rotation_stale_days", "Stale after", "int", "Trading days held with no fresh good news.", 1, 60, ("rules",), True),
    Field("rotation_quiet_days", "Protected by good news for", "int", "Trading days a +3 or better story shields a holding.", 0, 20, ("rules",), True),
]
BY_KEY = {f.key: f for f in FIELDS}

# How the Settings page groups fields. Anything not listed lands in the last group.
GROUPS: list[tuple[str, tuple[str, ...]]] = [
    ("Schedule", ("enabled", "trade_times", "monthly_budget_usd")),
    ("Buying rules", ("buy_threshold", "sell_threshold", "buy_pct", "skip_acquisition_targets",
                      "sell_acquisition_targets", "offering_no_buy_days", "earnings_blackout_days")),
    ("Trade limits", ("max_trades_per_run", "max_trades_per_day", "max_order_pct", "max_position_pct", "min_cash_pct")),
    ("Selling and stops", ("sell_at_open", "stop_loss_pct", "trail_trigger_pct", "trail_pct", "max_hold_days",
                           "guard_minutes")),
    ("Rotation", ("rotation", "rotation_day_pct", "rotation_trend_days", "rotation_stale_days", "rotation_quiet_days")),
    ("Market drops", ("market_drop_pause_pct", "daily_loss_pause_pct")),
    ("Morning review", ("premarket_review", "premarket_time", "premarket_gap_pct", "premarket_earnings_exit")),
]


def grouped(items: list[dict]) -> list[tuple[str, list[dict]]]:
    """Settings-page fields ({"f": Field, ...}) in their groups, empty groups dropped."""
    by_key = {x["f"].key: x for x in items}
    out, used = [], set()
    for title, keys in GROUPS:
        xs = [by_key[k] for k in keys if k in by_key]
        used.update(x["f"].key for x in xs)
        if xs:
            out.append((title, xs))
    rest = [x for x in items if x["f"].key not in used]
    if rest:
        out.append(("Other", rest))
    return out


def overrides_for(session: Session) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for o in session.scalars(select(ProfileOverride)):
        out.setdefault(o.profile, {})[o.key] = (o.value or {}).get("v")
    return out


def apply(profiles: list[Profile], session: Session) -> list[Profile]:
    """Return copies of the profiles with dashboard overrides applied."""
    ov = overrides_for(session)
    out = []
    for p in profiles:
        q = copy.deepcopy(p)
        for key, value in ov.get(p.id, {}).items():
            f = BY_KEY.get(key)
            if f is not None and f.applies(q):
                f.set(q, value)
        out.append(q)
    return out


def save(session: Session, defaults: Profile, form: dict[str, str]) -> list[tuple[str, object, object]]:
    """Apply a submitted settings form for one profile. Values equal to the file's default drop
    their override. Returns (key, old, new) for each change. Validates everything before saving."""
    current = apply([defaults], session)[0]
    parsed: dict[str, object] = {}
    errors = []
    for f in FIELDS:
        if not f.applies(defaults):
            continue
        if f.kind != "bool" and f.key not in form:
            continue
        try:
            parsed[f.key] = f.parse(form.get(f.key))
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise ValueError("; ".join(errors))
    if "max_order_pct" in parsed and "max_position_pct" in parsed and parsed["max_order_pct"] > parsed["max_position_pct"]:
        raise ValueError("Max per order can't be bigger than max per stock")

    changes = []
    for key, new in parsed.items():
        f = BY_KEY[key]
        old = f.get(current)
        if _same(old, new):
            continue
        default = f.get(defaults)
        if _same(default, new):
            session.execute(delete(ProfileOverride).where(ProfileOverride.profile == defaults.id, ProfileOverride.key == key))
        else:
            row = session.get(ProfileOverride, (defaults.id, key))
            if row is None:
                session.add(ProfileOverride(profile=defaults.id, key=key, value={"v": new}))
            else:
                row.value = {"v": new}
        session.add(SettingChange(profile=defaults.id, key=key, old_value=json.dumps(old), new_value=json.dumps(new)))
        changes.append((key, old, new))
    session.commit()
    for key, old, new in changes:
        log.info("[%s] setting %s changed from %s to %s", defaults.id, key, old, new)
    return changes


def reset(session: Session, defaults: Profile) -> int:
    """Drop every dashboard override for a profile, logging each one."""
    rows = list(session.scalars(select(ProfileOverride).where(ProfileOverride.profile == defaults.id)))
    for o in rows:
        f = BY_KEY.get(o.key)
        session.add(SettingChange(profile=defaults.id, key=o.key, old_value=json.dumps((o.value or {}).get("v")),
                                  new_value=json.dumps(f.get(defaults) if f else None)))
        session.delete(o)
    session.commit()
    if rows:
        log.info("[%s] settings reset to profiles.toml (%d overrides removed)", defaults.id, len(rows))
    return len(rows)


def recent_changes(session: Session, limit: int = 40) -> list[SettingChange]:
    return list(session.scalars(select(SettingChange).order_by(SettingChange.ts.desc()).limit(limit)))


def _same(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return False
    return a == b
