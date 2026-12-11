from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All runtime configuration. Values come from environment variables or .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "sqlite:///stockbot.sqlite"

    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    alpaca_paper: bool = True
    alpaca_data_feed: str = "iex"

    # LLM used to score articles: anthropic, openai, or mistral.
    # Leave SCORER_MODEL blank to use the provider's default (see scoring/factory.py).
    scorer_provider: str = "anthropic"
    scorer_model: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    mistral_api_key: str = ""
    # Article text sent to the model is cut to this many characters (input is most of the cost)
    max_content_chars: int = Field(default=4000, ge=500)

    max_symbols_per_article: int = Field(default=6, ge=1)
    max_score_attempts: int = Field(default=3, ge=1)

    benchmark_symbol: str = "SPY"

    # Dashboard. If set, the browser asks for this password (any username).
    web_password: str = ""
    log_level: str = "INFO"
    # What gets copied into the database for the dashboard's Logs tab
    db_log_level: str = "INFO"
    log_retention_days: int = Field(default=14, ge=1)

    def require_alpaca(self) -> None:
        if not (self.alpaca_api_key and self.alpaca_secret_key):
            raise RuntimeError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be set (see .env.example)")



@lru_cache
def get_settings() -> Settings:
    return Settings()
