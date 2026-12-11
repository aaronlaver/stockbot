"""Strategy profiles. Each profile trades its own Alpaca paper account, so cash, positions,
and results stay separate even when two profiles hold the same stock.

Profiles live in profiles.toml (non-secret settings). API keys stay in .env, and each profile
names the environment variables that hold its keys."""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from stockbot.config import Settings

log = logging.getLogger(__name__)

STRATEGIES = ("rules", "claude", "custom")


@dataclass
class Profile:
    id: str
    name: str
    strategy: str
    enabled: bool = False
    description: str = ""
    alpaca_key_env: str = ""
    alpaca_secret_env: str = ""
    trade_times: str = "09:45,12:30,15:30"
    # LLM (claude strategy only)
    provider: str = "anthropic"
    model: str = "claude-sonnet-5-5"
    monthly_budget_usd: float = 5.0
    # Hard limits (fractions of account value)
    max_position_pct: float = 0.20
    max_order_pct: float = 0.10
    min_cash_pct: float = 0.05
    max_trades_per_run: int = 3
    max_trades_per_day: int = 6
    min_order_usd: float = 1.0
    # Exits enforced in code before the strategy runs (0 = off)
    stop_loss_pct: float = 0.0
    max_hold_days: int = 0
    # Block buys this many trading days before a scheduled earnings report (0 = off)
    earnings_blackout_days: int = 0
    # Strategy-specific knobs
    options: dict = field(default_factory=dict)

    @property
    def alpaca_key(self) -> str:
        return os.environ.get(self.alpaca_key_env, "") if self.alpaca_key_env else ""

    @property
    def alpaca_secret(self) -> str:
        return os.environ.get(self.alpaca_secret_env, "") if self.alpaca_secret_env else ""

    @property
    def has_keys(self) -> bool:
        return bool(self.alpaca_key and self.alpaca_secret)

    @property
    def active(self) -> bool:
        return self.enabled and self.has_keys


def _default_profiles(s: Settings) -> list[Profile]:
    """Used when there is no profiles.toml: one Claude profile on the main Alpaca keys."""
    return [
        Profile(
            id="claude", name="Claude analyst", strategy="claude", enabled=s.agent_enabled,
            alpaca_key_env="ALPACA_API_KEY", alpaca_secret_env="ALPACA_SECRET_KEY",
            trade_times=s.agent_trade_times, model=s.agent_model,
            monthly_budget_usd=s.agent_monthly_budget_usd,
            stop_loss_pct=0.08, max_hold_days=20, earnings_blackout_days=2,
        )
    ]


def load_profiles(s: Settings, path: str | None = None) -> list[Profile]:
    p = Path(path or s.profiles_file)
    if not p.exists():
        return _default_profiles(s)
    data = tomllib.loads(p.read_text())
    out = []
    known = set(Profile.__dataclass_fields__)
    for pid, raw in (data.get("profiles") or {}).items():
        raw = dict(raw)
        unknown = set(raw) - known
        if unknown:
            log.warning("profile %s: ignoring unknown settings %s", pid, ", ".join(sorted(unknown)))
        prof = Profile(id=pid, **{k: v for k, v in raw.items() if k in known and k != "id"})
        if prof.strategy not in STRATEGIES:
            raise ValueError(f"profile {pid}: strategy must be one of {', '.join(STRATEGIES)}")
        out.append(prof)
    if not out:
        raise ValueError(f"{p} defines no profiles")
    return out


def get_profile(profiles: list[Profile], pid: str | None) -> Profile:
    if pid:
        for p in profiles:
            if p.id == pid:
                return p
    for p in profiles:
        if p.enabled:
            return p
    return profiles[0]
