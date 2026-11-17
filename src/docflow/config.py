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
    data_dir: Path = Path("data")
    log_level: str = "INFO"

    # Ingestion limits. Gemini accepts inline files up to about 20 MB per request,
    # and very long documents are slow and expensive, so we refuse them early.
    max_file_mb: float = 20.0
    max_pages: int = 20


@lru_cache
def get_settings() -> Settings:
    """Return the settings, read once and cached for the life of the process."""
    return Settings()
