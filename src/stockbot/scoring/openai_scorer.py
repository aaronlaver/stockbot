from __future__ import annotations

from stockbot.scoring.prompt import (  # noqa: F401  (re-exported for older imports)
    DEFAULT_MAX_CONTENT_CHARS,
    SYSTEM_PROMPT,
    Scorer,
    ScoringError,
    build_user_message,
    reconcile,
)
from stockbot.scoring.schema import ArticleAssessment, ArticleInput, SymbolAssessment
from stockbot.usage import TokenUsage


class OpenAIScorer:
    provider = "openai"

    def __init__(self, api_key: str, model: str, max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
                 timeout: float = 60.0) -> None:
        from openai import OpenAI

        self.model_name = model
        self.max_content_chars = max_content_chars
        self._client = OpenAI(api_key=api_key, timeout=timeout, max_retries=3)
        self.last_usage: TokenUsage | None = None

    def assess(self, article: ArticleInput) -> list[SymbolAssessment]:
        self.last_usage = None
        try:
            response = self._client.responses.parse(
                model=self.model_name,
                instructions=SYSTEM_PROMPT,
                input=build_user_message(article, self.max_content_chars),
                text_format=ArticleAssessment,
                temperature=0,
                max_output_tokens=2000,
            )
        except Exception as e:
            raise ScoringError(f"OpenAI request failed: {e}") from e
        if response.usage:
            self.last_usage = TokenUsage(response.usage.input_tokens, response.usage.output_tokens)
        parsed = response.output_parsed
        if parsed is None:
            raise ScoringError("model returned no parseable output (refusal or truncation)")
        return parsed.assessments
