"""Application settings, loaded from environment variables (and a local .env file).

Why: secrets like the Gemini API key must never live in source code. Every
module that needs configuration imports `get_settings()` instead of reading
os.environ directly, so there is one place to see what the app depends on.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # SecretStr hides the value if the settings object is ever printed or logged.
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.8-flash"
    # Tried in order when the main model is overloaded or retired. Comma-separated in .env.
    gemini_fallback_models: str = "gemini-3.5-flash,gemini-3.5-flash-lite"

    # LLM call behaviour
    llm_timeout_s: float = 90.0          # give up on a single request after this long
    llm_max_attempts: int = 3            # attempts per model before moving to the next model
    llm_max_output_tokens: int = 16384   # hard cap on response size (controls cost and runaway output)

    data_dir: Path = Path("data")
    log_level: str = "INFO"

    # Ingestion limits. Gemini accepts inline files up to about 20 MB per request,
    # and very long documents are slow and expensive, so we refuse them early.
    max_file_mb: float = 20.0
    max_pages: int = 20

    @property
    def model_chain(self) -> list[str]:
        """Main model first, then fallbacks, without duplicates or blanks."""
        chain = [self.gemini_model, *self.gemini_fallback_models.split(",")]
        return list(dict.fromkeys(m.strip() for m in chain if m.strip()))


@lru_cache
def get_settings() -> Settings:
    """Return the settings, read once and cached for the life of the process."""
    return Settings()
