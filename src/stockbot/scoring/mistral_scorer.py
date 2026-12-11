from __future__ import annotations

from stockbot.scoring.prompt import DEFAULT_MAX_CONTENT_CHARS, SYSTEM_PROMPT, ScoringError, build_user_message
from stockbot.scoring.schema import ArticleAssessment, ArticleInput, SymbolAssessment
from stockbot.usage import TokenUsage


class MistralScorer:
    provider = "mistral"

    def __init__(self, api_key: str, model: str, max_content_chars: int = DEFAULT_MAX_CONTENT_CHARS,
                 timeout: float = 60.0) -> None:
        from mistralai.client import Mistral

        self.model_name = model
        self.max_content_chars = max_content_chars
        self._client = Mistral(api_key=api_key, timeout_ms=int(timeout * 1000))
        self.last_usage: TokenUsage | None = None

    def assess(self, article: ArticleInput) -> list[SymbolAssessment]:
        self.last_usage = None
        try:
            resp = self._client.chat.parse(
                response_format=ArticleAssessment,
                model=self.model_name,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": build_user_message(article, self.max_content_chars)},
                ],
                temperature=0,
                max_tokens=2000,
            )
        except Exception as e:
            raise ScoringError(f"Mistral request failed: {e}") from e
        if resp.usage:
            self.last_usage = TokenUsage(resp.usage.prompt_tokens or 0, resp.usage.completion_tokens or 0)
        choice = (resp.choices or [None])[0]
        if choice is None or choice.message is None or choice.message.parsed is None:
            raise ScoringError("model returned no parseable output")
        if choice.finish_reason == "length":
            raise ScoringError("response was cut off (max_tokens)")
        return choice.message.parsed.assessments
