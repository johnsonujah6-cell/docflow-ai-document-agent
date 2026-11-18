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
    # env_ignore_empty: "AUTO_APPROVE_MAX_TOTAL=" (blank) means "use the default", not "invalid number".
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)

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

    # Web API (step 10). Callers (n8n) send this in the X-API-Key header. No key configured =
    # the API refuses every request: an unprotected document endpoint is worse than none.
    docflow_api_key: SecretStr | None = None
    api_retry_after_s: int = 60  # what a caller is told to wait after a temporary failure
    log_level: str = "INFO"
    log_format: str = "text"  # "text" for humans, "json" for log tools

    # Ingestion limits. Gemini accepts inline files up to about 20 MB per request,
    # and very long documents are slow and expensive, so we refuse them early.
    max_file_mb: float = 20.0
    max_pages: int = 20

    # Routing (step 6). These are business decisions, not technical ones: a stricter
    # company raises the thresholds and sends more documents to human review.
    field_confidence_threshold: float = 0.85    # required fields below this -> human review
    classify_confidence_threshold: float = 0.80 # unsure what the document is -> human review
    scan_confidence_factor: float = 0.95        # scans/photos can't be grounded, so trust them a bit less
    auto_approve_max_total: float | None = None # e.g. 1000000: bigger documents always get a human
    # How this company writes numeric dates: "DMY" (Nigeria, UK, EU), "MDY" (US), or "" to
    # flag every ambiguous date like 03/11/2026 for review.
    date_order: str = ""

    @property
    def model_chain(self) -> list[str]:
        """Main model first, then fallbacks, without duplicates or blanks."""
        chain = [self.gemini_model, *self.gemini_fallback_models.split(",")]
        return list(dict.fromkeys(m.strip() for m in chain if m.strip()))


@lru_cache
def get_settings() -> Settings:
    """Return the settings, read once and cached for the life of the process."""
    return Settings()
