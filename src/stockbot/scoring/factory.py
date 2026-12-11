"""Pick the LLM provider from settings."""

from __future__ import annotations

from stockbot.config import Settings
from stockbot.scoring.prompt import Scorer

DEFAULT_MODELS = {
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-5.4-nano",
    "mistral": "mistral-small-latest",
}
KEY_NAMES = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "mistral": "MISTRAL_API_KEY"}


def scorer_model(s: Settings) -> str:
    return s.scorer_model or DEFAULT_MODELS.get(s.scorer_provider, "")


def make_scorer(s: Settings) -> Scorer:
    provider = s.scorer_provider
    if provider not in DEFAULT_MODELS:
        raise RuntimeError(f"SCORER_PROVIDER must be one of {', '.join(DEFAULT_MODELS)} (got {provider!r})")
    key = {"anthropic": s.anthropic_api_key, "openai": s.openai_api_key, "mistral": s.mistral_api_key}[provider]
    if not key:
        raise RuntimeError(f"{KEY_NAMES[provider]} must be set for SCORER_PROVIDER={provider}")
    model, chars = scorer_model(s), s.max_content_chars
    if provider == "anthropic":
        from stockbot.scoring.anthropic_scorer import AnthropicScorer

        return AnthropicScorer(key, model, chars)
    if provider == "openai":
        from stockbot.scoring.openai_scorer import OpenAIScorer

        return OpenAIScorer(key, model, chars)
    from stockbot.scoring.mistral_scorer import MistralScorer

    return MistralScorer(key, model, chars)
