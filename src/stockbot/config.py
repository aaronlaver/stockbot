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
    # Real-money account (LIVE_ALPACA_API_KEY / LIVE_ALPACA_SECRET_KEY). Hard caps live here, not in
    # the Settings tab, so nothing in the browser can raise them.
    live_trading: bool = False  # master lock: no real-money order is placed until this is true
    live_max_order_usd: float = 25.0
    live_max_daily_buy_usd: float = 50.0
    live_max_loss_usd: float = 20.0  # pause itself after losing this much since the last resume...
    live_max_loss_pct: float = 0.10  # ...or this share of the account, whichever comes first (0 = off)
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

    # Strategy profiles (see profiles.toml). Without the file, one Claude profile runs on the
    # main Alpaca keys using the AGENT_* settings below.
    profiles_file: str = "profiles.toml"
    # Alpha Vantage key for the earnings calendar (free tier is plenty)
    alphavantage_api_key: str = ""

    # Agent (Claude). Paper trading only: live accounts are refused in code.
    agent_enabled: bool = True
    # Used for the daily briefing, and for the default profile when there's no profiles.toml
    agent_provider: str = "anthropic"
    agent_model: str = "claude-sonnet-5-5"
    # Hard cap on all agent + briefing spend per month, across every profile
    agent_monthly_budget_usd: float = Field(default=5.0, ge=0)
    agent_trade_times: str = "09:45,12:30,15:30"  # New York time, trading days only
    agent_briefing_time: str = "16:20"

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
