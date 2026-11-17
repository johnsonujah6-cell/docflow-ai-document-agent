"""LLM client tests with a scripted fake Gemini: no network, no waiting, no cost."""

import httpx2 as httpx
import pytest
from fakes import api_error, make_client
from fakes import reply as _reply
from pydantic import BaseModel

from docflow.config import Settings
from docflow.llm import GeminiClient, LLMConfigError, LLMResponseError, LLMUnavailable


class Answer(BaseModel):
    word: str
    score: float


GOOD_JSON = '{"word": "OK", "score": 0.9}'

def reply(text=GOOD_JSON, **kw):
    return _reply(text, **kw)


def ask(client):
    return client.generate_structured(["Say OK"], Answer)


# --- happy path -------------------------------------------------------------

def test_success_first_try_returns_validated_data():
    client, fake, sleeps = make_client([reply()])
    result = ask(client)

    assert result.data == Answer(word="OK", score=0.9)
    assert result.model == "main"
    assert result.attempts == 1
    assert (result.input_tokens, result.output_tokens) == (100, 20)
    assert sleeps == []


# --- temporary failures: retry, then fall back ------------------------------

def test_503_is_retried_with_growing_backoff():
    client, fake, sleeps = make_client([api_error(503), api_error(503), reply()])
    result = ask(client)

    assert result.model == "main" and result.attempts == 3
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]  # ~2s then ~4s


def test_falls_back_to_next_model_when_main_keeps_failing():
    client, fake, _ = make_client([api_error(503)] * 3 + [reply()])
    result = ask(client)

    assert result.model == "backup1"
    assert fake.calls == ["main", "main", "main", "backup1"]


def test_retired_model_404_skips_straight_to_next_model():
    client, fake, sleeps = make_client([api_error(404, "no longer available"), reply()])
    result = ask(client)

    assert result.model == "backup1"
    assert fake.calls == ["main", "backup1"]  # no pointless retries on a retired model
    assert sleeps == []


def test_timeouts_are_retried():
    client, _, _ = make_client([httpx.ReadTimeout("slow"), reply()])

    assert ask(client).attempts == 2


def test_everything_down_raises_unavailable():
    client, fake, _ = make_client([api_error(429)] * 9)

    with pytest.raises(LLMUnavailable, match="9 attempts"):
        ask(client)
    assert fake.calls == ["main"] * 3 + ["backup1"] * 3 + ["backup2"] * 3


# --- permanent failures: stop immediately -----------------------------------

@pytest.mark.parametrize("code", [401, 403])
def test_bad_api_key_fails_fast(code):
    client, fake, _ = make_client([api_error(code), reply()])

    with pytest.raises(LLMConfigError):
        ask(client)
    assert len(fake.calls) == 1


def test_bad_request_fails_fast():
    client, fake, _ = make_client([api_error(400, "Invalid schema"), reply()])

    with pytest.raises(LLMConfigError, match="400"):
        ask(client)
    assert len(fake.calls) == 1


def test_missing_key_is_a_config_error():
    with pytest.raises(LLMConfigError, match="GEMINI_API_KEY"):
        GeminiClient(Settings(_env_file=None, gemini_api_key=None))


# --- bad replies -------------------------------------------------------------

def test_malformed_json_is_retried_then_accepted():
    client, _, _ = make_client([reply(text='{"word": "OK", "sco'), reply()])

    assert ask(client).attempts == 2


def test_json_with_wrong_shape_is_never_passed_on():
    wrong = reply(text='{"word": "OK", "score": "very high"}')
    client, _, _ = make_client([wrong] * 9)

    with pytest.raises(LLMResponseError, match="did not match schema"):
        ask(client)


def test_truncated_reply_is_not_retried():
    client, fake, _ = make_client([reply(finish="MAX_TOKENS"), reply()])

    with pytest.raises(LLMResponseError, match="token limit"):
        ask(client)
    assert len(fake.calls) == 1


def test_safety_block_is_reported():
    client, _, _ = make_client([reply(text=None, block_reason="SAFETY")])

    with pytest.raises(LLMResponseError, match="safety"):
        ask(client)


def test_empty_reply_is_retried():
    client, _, _ = make_client([reply(text=""), reply()])

    assert ask(client).attempts == 2


def test_model_chain_has_no_duplicates_or_blanks():
    s = Settings(_env_file=None, gemini_model="a", gemini_fallback_models=" b, a ,,c ")

    assert s.model_chain == ["a", "b", "c"]
