"""Config must come from the environment, and the secret must never leak when printed."""

from docflow.config import Settings


def test_settings_read_from_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-123")
    monkeypatch.setenv("GEMINI_MODEL", "some-model")
    settings = Settings(_env_file=None)  # ignore any real .env during tests

    assert settings.gemini_api_key.get_secret_value() == "fake-key-123"
    assert settings.gemini_model == "some-model"


def test_api_key_is_hidden_when_printed(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-123")
    settings = Settings(_env_file=None)

    assert "fake-key-123" not in repr(settings)
    assert "fake-key-123" not in str(settings.gemini_api_key)


def test_missing_key_is_none_not_crash(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = Settings(_env_file=None)

    assert settings.gemini_api_key is None
