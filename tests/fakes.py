"""Shared test doubles: a scripted fake of the Gemini SDK, so tests never touch the network."""

from types import SimpleNamespace

from google.genai import errors

from docflow.config import Settings
from docflow.llm import GeminiClient


def reply(text, finish="STOP", block_reason=None):
    """Build an object shaped like a Gemini response."""
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name=finish))],
        prompt_feedback=SimpleNamespace(block_reason=block_reason),
        usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=20),
    )


def api_error(code, message="error"):
    cls = errors.ServerError if code >= 500 else errors.ClientError
    return cls(code, {"error": {"code": code, "message": message, "status": "X"}})


class FakeSDK:
    """Plays back a script of outcomes, one per call: a response object, or an exception to raise.
    Records every call so tests can check which model was used and what was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[str] = []      # model name per call
        self.requests: list[dict] = []  # full request per call (contents + config)
        self.models = self

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        self.requests.append({"model": model, "contents": contents, "config": config})
        outcome = self.script.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_client(script, attempts=3):
    """A real GeminiClient wired to a FakeSDK. Returns (client, fake, recorded_sleeps)."""
    settings = Settings(
        _env_file=None, gemini_model="main", gemini_fallback_models="backup1,backup2", llm_max_attempts=attempts
    )
    sleeps: list[float] = []
    fake = FakeSDK(script)
    return GeminiClient(settings, sdk_client=fake, sleep=sleeps.append), fake, sleeps
