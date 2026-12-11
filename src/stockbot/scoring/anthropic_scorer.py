from __future__ import annotations

from stockbot.scoring.prompt import DEFAULT_MAX_CONTENT_CHARS, SYSTEM_PROMPT, ScoringError, build_user_message
from stockbot.scoring.schema import ArticleAssessment, ArticleInput, SymbolAssessment
from stockbot.usage import TokenUsage


class AnthropicScorer:
    provider = "anthropic"

    def __init__(self, api_key: str, model: str, max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
                 timeout: float = 60.0) -> None:
        from anthropic import Anthropic

        self.model_name = model
        self.max_content_chars = max_content_chars
        self._client = Anthropic(api_key=api_key, timeout=timeout, max_retries=3)
        self.last_usage: TokenUsage | None = None

    def assess(self, article: ArticleInput) -> list[SymbolAssessment]:
        self.last_usage = None
        try:
            msg = self._client.messages.parse(
                model=self.model_name,
                max_tokens=2000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": build_user_message(article, self.max_content_chars)}],
                output_format=ArticleAssessment,
            )
        except Exception as e:
            raise ScoringError(f"Anthropic request failed: {e}") from e
        if msg.usage:
            self.last_usage = TokenUsage(msg.usage.input_tokens, msg.usage.output_tokens)
        if msg.stop_reason == "max_tokens":
            raise ScoringError("response was cut off (max_tokens)")
        if msg.parsed_output is None:
            raise ScoringError(f"model returned no parseable output (stop_reason={msg.stop_reason})")
        return msg.parsed_output.assessments
