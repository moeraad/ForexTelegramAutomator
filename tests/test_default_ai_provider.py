"""OpenAI is the provider when the operator has not selected one."""
from __future__ import annotations

from pathlib import Path

import pytest

from src import config, db_settings, llm_provider
from src.db import connect, init_schema


@pytest.fixture
def db(tmp_path: Path, monkeypatch):
    path = tmp_path / "copytrades.db"
    init_schema(connect(str(path)))
    monkeypatch.setattr(config, "DB_PATH", str(path))
    config.invalidate_cache()
    yield path
    config.invalidate_cache()


def _set(db: Path, value: str) -> None:
    db_settings.set_str(db, "ai_provider", value)
    # The OpenAI client refuses to construct without a key; a placeholder
    # is enough, no request is made.
    db_settings.set_str(db, "openai_api_key", "test-key-not-real")
    config.invalidate_cache()


def test_new_database_is_seeded_with_openai(db):
    assert db_settings.get_str(db, "ai_provider", "") == "openai"
    assert "ai_provider" not in db_settings.missing_critical_keys(db)


@pytest.mark.parametrize("stored", ["", "   "])
def test_blank_provider_resolves_to_openai(db, stored):
    _set(db, stored)
    assert llm_provider.current_provider() == "openai"
    assert llm_provider.default_interpreter_model() == config.OPENAI_MODEL
    assert llm_provider.default_triage_model() == config.OPENAI_TRIAGE_MODEL
    assert isinstance(llm_provider.build_interpreter_provider(), llm_provider.OpenAIProvider)
    assert isinstance(llm_provider.build_triage_provider(), llm_provider.OpenAIProvider)


def test_missing_row_resolves_to_openai(db):
    with connect(str(db)) as conn:
        conn.execute("DELETE FROM settings WHERE key='ai_provider'")
        conn.commit()
    config.invalidate_cache()
    assert llm_provider.current_provider() == "openai"


def test_explicit_anthropic_is_respected(db):
    _set(db, "Anthropic")
    assert llm_provider.current_provider() == "anthropic"
    assert llm_provider.default_interpreter_model() == config.ANTHROPIC_MODEL
    assert isinstance(llm_provider.build_interpreter_provider(), llm_provider.AnthropicProvider)


def test_unknown_provider_is_not_silently_replaced(db):
    """The listener rejects it at startup; it must not become OpenAI."""
    _set(db, "mistral")
    assert llm_provider.current_provider() == "mistral"


def test_discovery_follows_the_default(db):
    from src import ai_discovery
    _set(db, "")
    provider = ai_discovery.build_discovery_provider()
    assert isinstance(provider, llm_provider.OpenAIProvider)
    # Follows the setting, so a retired model is never stuck in the code.
    assert provider._model == config.OPENAI_MODEL
