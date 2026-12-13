"""The Settings header names every missing item and where to fix it."""
from __future__ import annotations

from pathlib import Path

import pytest

from src import db, db_settings
from src.gui.services import setup_check


@pytest.fixture
def dbp(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    p = tmp_path / "dest" / "copytrades.db"
    p.parent.mkdir(parents=True)
    with db.connect(str(p)) as conn:
        db.init_schema(conn)
    return p


def _keys(p: Path) -> list[str]:
    return [x.key for x in setup_check.setup_problems(p)]


def test_fresh_database_lists_everything_missing(dbp: Path):
    assert _keys(dbp) == [
        "tg_phone", "tg_watched_chat_id", "openai_api_key",
        "openai_model", "openai_triage_model",
        "tg_bot_token", "tg_bot_owner_user_id",
    ]
    for prob in setup_check.setup_problems(dbp):
        assert prob.title and prob.fix and prob.blocks in ("bot", "listener")


def test_zero_owner_id_counts_as_missing(dbp: Path):
    db_settings.set_str(dbp, "tg_bot_owner_user_id", "0")
    assert "tg_bot_owner_user_id" in _keys(dbp)
    db_settings.set_str(dbp, "tg_bot_owner_user_id", "777000111")
    assert "tg_bot_owner_user_id" not in _keys(dbp)


def test_ai_key_follows_the_chosen_provider(dbp: Path):
    db_settings.set_str(dbp, "openai_api_key", "test-key-not-real")
    assert "openai_api_key" not in _keys(dbp)
    db_settings.set_str(dbp, "ai_provider", "anthropic")
    assert "anthropic_api_key" in _keys(dbp) and "openai_api_key" not in _keys(dbp)


def test_complete_setup_reports_nothing(dbp: Path):
    for k, v in (("tg_phone", "+14155551234"), ("tg_watched_chat_id", "-1001234567"),
                 ("openai_api_key", "test-key-not-real"), ("tg_bot_token", "test-token-not-real"),
                 ("openai_model", "test-model"), ("openai_triage_model", "test-model"),
                 ("tg_bot_owner_user_id", "777000111")):
        db_settings.set_str(dbp, k, v)
    assert setup_check.setup_problems(dbp) == []


def test_text_names_each_item_and_its_fix(dbp: Path):
    probs = setup_check.setup_problems(dbp)
    summary = setup_check.summary_html(probs)
    assert "7 items missing" in summary and "Bot token" in summary
    detail = setup_check.detail_html(probs)
    assert "Bot owner Telegram user id" in detail and "@userinfobot" in detail
    assert "Tuning tab" in detail and "Config → Channels" in detail


def test_missing_database_does_not_raise(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    assert setup_check.setup_problems(tmp_path / "nope" / "copytrades.db")
