"""Smoke test: is the Gemini key valid, and is the configured model available?

Run:  uv run python scripts/smoke_gemini.py

It (1) lists the Flash models your key can use and (2) sends one tiny prompt.
It never prints the API key.
"""

import sys

from google import genai
from google.genai import errors

from docflow.config import get_settings


def main() -> int:
    settings = get_settings()
    if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value():
        print("FAIL: GEMINI_API_KEY is not set. Copy .env.example to .env and add your key.")
        return 1

    client = genai.Client(api_key=settings.gemini_api_key.get_secret_value())

    try:
        flash_models = sorted(
            m.name.removeprefix("models/") for m in client.models.list() if "flash" in (m.name or "")
        )
        print("Flash models available to this key:")
        for name in flash_models:
            print("  -", name)

        if settings.gemini_model not in flash_models:
            print(f"WARNING: configured GEMINI_MODEL '{settings.gemini_model}' is not in the list above.")

        response = client.models.generate_content(
            model=settings.gemini_model,
            contents="Reply with exactly the word: OK",
        )
    except errors.APIError as exc:
        # Covers bad keys (400/403), rate limits (429) and server errors (5xx).
        print(f"FAIL: Gemini API error {exc.code}: {exc.message}")
        return 1

    print(f"Model '{settings.gemini_model}' replied: {response.text!r}")
    usage = response.usage_metadata
    if usage:
        print(f"Tokens used: prompt={usage.prompt_token_count}, output={usage.candidates_token_count}")
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
