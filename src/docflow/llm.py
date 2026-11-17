"""The only module that talks to Gemini. Everything else asks this one for structured data.

What it adds on top of the raw SDK call:
- Strict output: sends a JSON Schema, then validates the reply with Pydantic.
  A reply that does not fit the schema is never passed on.
- Retries with exponential backoff: 2s, 4s, 8s... (plus random "jitter" so many
  workers don't all retry at the same instant) on errors that are temporary:
  429 rate limit, 5xx server errors, timeouts, dropped connections, malformed JSON.
- Model fallback: if the main model keeps failing or has been retired (404),
  move on to the next model in GEMINI_FALLBACK_MODELS.
- Fail fast on permanent errors: a bad API key (401/403) or a bad request (400)
  will not fix itself, so we stop immediately instead of wasting retries.
- Typed errors, so the pipeline can decide: LLMUnavailable -> status "error,
  retry later"; LLMConfigError -> alert the operator; LLMResponseError -> review.
- Logs model, attempt, latency and token counts. Never prompts or document content.
"""

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, ValidationError

from docflow.config import Settings, get_settings
from docflow.ingest import IngestedDocument
from docflow.schemas import llm_json_schema

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def _network_errors() -> tuple[type[Exception], ...]:
    """Timeouts and dropped connections. The SDK uses httpx2 (or httpx in older versions);
    TransportError is the parent class of all their network-level failures."""
    found: list[type[Exception]] = []
    for name in ("httpx2", "httpx"):
        try:
            found.append(__import__(name).TransportError)
        except (ImportError, AttributeError):
            pass
    return tuple(found)


NETWORK_ERRORS = _network_errors()

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
BACKOFF_BASE_S = 2.0
BACKOFF_MAX_S = 30.0


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class LLMError(Exception):
    """Base class for every failure this module raises."""


class LLMConfigError(LLMError):
    """Permanent: missing/invalid API key, or a request Gemini refuses. A human must fix config."""


class LLMUnavailable(LLMError):
    """Temporary: every model was overloaded, rate-limited or timing out. Safe to retry later."""


class LLMResponseError(LLMError):
    """The model answered, but not with usable data (blocked, truncated, or invalid JSON)."""


class _RetryableResponse(Exception):
    """Internal: a bad reply worth one more try (e.g. malformed JSON)."""


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class LLMResult(Generic[T]):
    data: T                  # the validated Pydantic object
    model: str               # which model actually answered (may be a fallback)
    attempts: int            # total attempts across all models
    latency_ms: int
    input_tokens: int
    output_tokens: int


def document_part(doc: IngestedDocument) -> types.Part:
    """Wrap an ingested file so it can be sent to Gemini alongside text instructions."""
    return types.Part.from_bytes(data=doc.data, mime_type=doc.mime_type)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class GeminiClient:
    def __init__(
        self,
        settings: Settings | None = None,
        sdk_client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        """`sdk_client` and `sleep` can be swapped out in tests, so tests never call the
        real API and never actually wait."""
        self.settings = settings or get_settings()
        self._sleep = sleep
        if sdk_client is not None:
            self._client = sdk_client
        else:
            key = self.settings.gemini_api_key
            if key is None or not key.get_secret_value():
                raise LLMConfigError("GEMINI_API_KEY is not set.")
            self._client = genai.Client(
                api_key=key.get_secret_value(),
                http_options=types.HttpOptions(timeout=int(self.settings.llm_timeout_s * 1000)),
            )

    def generate_structured(
        self,
        contents: list[Any],
        schema: type[T],
        system_instruction: str | None = None,
    ) -> LLMResult[T]:
        """Ask Gemini for data matching `schema`. Returns validated data or raises an LLMError."""
        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_json_schema=llm_json_schema(schema),
            temperature=0,  # extraction should be repeatable, not creative
            max_output_tokens=self.settings.llm_max_output_tokens,
        )
        started = time.monotonic()
        attempts = 0
        last_problem = "no attempt made"
        last_was_bad_reply = False  # True if the last failure was the model's answer, not the service

        for model in self.settings.model_chain:
            for attempt in range(1, self.settings.llm_max_attempts + 1):
                attempts += 1
                try:
                    response = self._client.models.generate_content(model=model, contents=contents, config=config)
                    data = self._parse(response, schema)
                except errors.APIError as exc:
                    code = exc.code or 0
                    if code in (401, 403) or (code == 400 and "API key" in str(exc.message)):
                        raise LLMConfigError(f"Gemini rejected the API key ({code}).") from exc
                    if code == 404:
                        logger.warning("model unavailable model=%s code=404, trying next model", model)
                        last_problem, last_was_bad_reply = f"{model}: not available (404)", False
                        break  # retrying a retired model is pointless; go to the next one
                    if code not in RETRYABLE_STATUS:
                        raise LLMConfigError(f"Gemini refused the request ({code}): {exc.message}") from exc
                    # Keep Google's explanation: for 429 it says whether the per-minute or the daily
                    # quota ran out, which decides "retry in a minute" vs "retry tomorrow".
                    detail = " ".join(str(exc.message or "").split())[:160]
                    last_problem, last_was_bad_reply = f"{model}: HTTP {code} {detail}".strip(), False
                except NETWORK_ERRORS as exc:  # timeouts and dropped connections
                    last_problem, last_was_bad_reply = f"{model}: {type(exc).__name__}", False
                except _RetryableResponse as exc:
                    last_problem, last_was_bad_reply = f"{model}: {exc}", True
                else:
                    usage = response.usage_metadata
                    result = LLMResult(
                        data=data,
                        model=model,
                        attempts=attempts,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        input_tokens=(usage.prompt_token_count or 0) if usage else 0,
                        output_tokens=(usage.candidates_token_count or 0) if usage else 0,
                    )
                    logger.info(
                        "llm ok model=%s attempts=%d latency_ms=%d tokens_in=%d tokens_out=%d",
                        model, attempts, result.latency_ms, result.input_tokens, result.output_tokens,
                    )
                    return result

                logger.warning("llm attempt failed model=%s attempt=%d problem=%s", model, attempt, last_problem)
                if attempt < self.settings.llm_max_attempts:
                    self._sleep(_backoff_seconds(attempt))

        if last_was_bad_reply:
            raise LLMResponseError(f"No valid structured reply after {attempts} attempts. Last: {last_problem}")
        raise LLMUnavailable(f"All models failed after {attempts} attempts. Last: {last_problem}")

    @staticmethod
    def _parse(response: Any, schema: type[T]) -> T:
        """Turn a raw response into a validated object, or explain why it is unusable."""
        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and getattr(feedback, "block_reason", None):
            raise LLMResponseError(f"Request blocked by Gemini safety filters: {feedback.block_reason}")

        candidates = getattr(response, "candidates", None) or []
        finish = getattr(candidates[0], "finish_reason", None) if candidates else None
        finish_name = getattr(finish, "name", str(finish)) if finish is not None else None
        if finish_name == "MAX_TOKENS":
            # Retrying gives the same truncated answer; the output limit or the document size must change.
            raise LLMResponseError("Reply was cut off at the output token limit (LLM_MAX_OUTPUT_TOKENS).")
        if finish_name in {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"}:
            raise LLMResponseError(f"Reply blocked by Gemini ({finish_name}).")

        text = getattr(response, "text", None)
        if not text:
            raise _RetryableResponse("empty reply")
        try:
            return schema.model_validate_json(text)
        except ValidationError as exc:
            # Distinguish "not JSON at all" from "JSON with the wrong shape" in the logs.
            try:
                json.loads(text)
            except json.JSONDecodeError:
                raise _RetryableResponse("invalid JSON") from exc
            raise _RetryableResponse(f"reply did not match schema ({exc.error_count()} errors)") from exc


def _backoff_seconds(attempt: int) -> float:
    """Exponential backoff with jitter: ~2s, ~4s, ~8s ... capped at 30s."""
    delay = min(BACKOFF_BASE_S * (2 ** (attempt - 1)), BACKOFF_MAX_S)
    return delay * random.uniform(0.75, 1.25)
