"""Wires profiles to their brokers, strategies, and LLMs. Used by the CLI, scheduler, and dashboard."""

from __future__ import annotations

import logging

from stockbot.agent.llm import AgentLLM, make_agent_llm
from stockbot.agent.market import AlpacaMarketData, MarketData
from stockbot.agent.profiles import Profile, load_profiles
from stockbot.agent.strategies.base import Strategy
from stockbot.broker import AlpacaBroker, Broker
from stockbot.config import Settings

log = logging.getLogger(__name__)


def profile_broker(p: Profile) -> Broker | None:
    """Each profile's own Alpaca account. Paper profiles always use the paper endpoint; only the
    live profile (built by stockbot.live, with the LIVE_ keys) reaches the real-money endpoint."""
    if not p.has_keys:
        return None
    from stockbot import live

    real = p.live and p.id == live.LIVE_ID and p.alpaca_key_env == live.KEY_ENV
    return AlpacaBroker(p.alpaca_key, p.alpaca_secret, paper=not real)


def market_data(s: Settings) -> MarketData | None:
    if not (s.alpaca_api_key and s.alpaca_secret_key):
        return None
    return AlpacaMarketData(s.alpaca_api_key, s.alpaca_secret_key, feed=s.alpaca_data_feed)


def profile_llm(p: Profile, s: Settings) -> AgentLLM:
    return make_agent_llm(p.provider, p.model, s.anthropic_api_key, s.openai_api_key)


def briefing_llm(s: Settings) -> AgentLLM:
    return make_agent_llm(s.agent_provider, s.agent_model, s.anthropic_api_key, s.openai_api_key)


def strategy_for(p: Profile, s: Settings) -> Strategy:
    if p.strategy == "rules":
        from stockbot.agent.strategies.rules import RulesStrategy

        return RulesStrategy()
    if p.strategy == "claude":
        from stockbot.agent.strategies.claude import ClaudeStrategy

        return ClaudeStrategy(profile_llm(p, s))
    from stockbot.agent.strategies.custom import CustomStrategy

    return CustomStrategy()


def file_profiles(s: Settings) -> list[Profile]:
    """Profiles exactly as profiles.toml defines them (the defaults)."""
    return load_profiles(s)


def all_profiles(s: Settings) -> list[Profile]:
    """Profiles with any dashboard Settings changes applied on top of profiles.toml."""
    profiles = load_profiles(s)
    try:
        from stockbot.agent.overrides import apply
        from stockbot.db import session_scope

        with session_scope(s.database_url) as session:
            from stockbot import live
            from stockbot.agent.profiles import one_per_account

            out = one_per_account(apply(profiles, session))
            if live.has_keys():
                lp = live.build(live.state(session), out, s)
                if lp is not None:
                    out.append(lp)
            return out
    except Exception as e:  # e.g. the table doesn't exist yet during the first migration
        log.warning("couldn't apply dashboard settings, using profiles.toml as-is: %s", e)
        return profiles
