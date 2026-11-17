"""Test-wide setup (pytest loads this file automatically).

Every test runs with default settings: no .env file, no cached settings from a
previous test. Without this, a test could pass on one laptop and fail on another
just because their .env files differ.
"""

import pytest

from docflow.config import get_settings


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    for var in ("DATE_ORDER", "GEMINI_MODEL", "GEMINI_FALLBACK_MODELS", "AUTO_APPROVE_MAX_TOTAL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)  # .env is looked up in the current folder; tmp_path has none
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def settings_env(monkeypatch):
    """Use inside a test to change a setting: settings_env(DATE_ORDER="DMY")."""

    def apply(**values):
        for key, value in values.items():
            monkeypatch.setenv(key, str(value))
        get_settings.cache_clear()

    return apply
