"""Tuning tab model dropdowns are filled from the model catalog."""
from __future__ import annotations

from pathlib import Path

import pytest

from src import db_settings, model_catalog
from src.db import connect, init_schema


@pytest.fixture
def stack(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from src.gui import app as gapp
    gapp._ensure_empty_config()
    s = gapp._empty_stack_for_setup()
    init_schema(connect(str(s.db_path)))
    return s


def _items(combo) -> list[str]:
    return [combo.itemData(i) for i in range(combo.count())]


def _body(*ids):
    return lambda url, headers, timeout: {
        "data": [{"id": i, "created": n} for n, i in enumerate(ids)]}


def test_dropdowns_offer_fetched_models_after_the_builtin_ones(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6", "gpt-5"))
    tab = _TuningTab(stack)
    assert _items(tab._widgets["openai_model"]) == [
        "gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-6"]
    # Each dropdown keeps its own recommended order (cheapest first here).
    assert _items(tab._widgets["openai_triage_model"])[:3] == [
        "gpt-5-nano", "gpt-5-mini", "gpt-5"]
    # No key saved -> no background fetch was started.
    assert tab._model_worker is None


def test_saved_model_missing_from_the_list_stays_selected(qapp, stack, monkeypatch):
    """Otherwise the dropdown would fall back to its first entry and the
    next Save would silently switch models."""
    from src.gui.views import settings_view
    from src.gui.views.settings_view import _TuningTab
    # _save() confirms with a modal dialog, which would block a headless run.
    monkeypatch.setattr(settings_view.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(settings_view.QMessageBox, "critical",
                        lambda *a, **k: pytest.fail(f"save failed: {a[2:]}"))
    db_settings.set_str(stack.db_path, "openai_model", "gpt-retired-1")
    tab = _TuningTab(stack)
    combo = tab._widgets["openai_model"]
    assert combo.currentData() == "gpt-retired-1"
    tab._save()
    assert db_settings.get_str(stack.db_path, "openai_model", "") == "gpt-retired-1"


def test_list_update_keeps_the_current_selection(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    tab = _TuningTab(stack)
    combo = tab._widgets["openai_model"]
    combo.setCurrentIndex(combo.findData("gpt-5-mini"))
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6"))
    tab._on_models_refreshed(["openai"], {}, quiet=False)
    assert combo.currentData() == "gpt-5-mini"
    assert "gpt-6" in _items(combo)
    assert "updated" in tab._models_note.text()


def test_failed_fetch_is_reported_and_lists_stay_usable(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    tab = _TuningTab(stack)
    tab._on_models_refreshed([], {"openai": "the API key was rejected"}, quiet=True)
    assert "rejected" in tab._models_note.text()
    assert _items(tab._widgets["openai_model"])[0] == "gpt-5"


def test_manual_refresh_without_a_key_says_so(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    tab = _TuningTab(stack)
    tab._refresh_models()
    assert tab._model_worker is None
    assert "API key" in tab._models_note.text()


def test_replay_picker_lists_catalog_models(qapp, stack):
    from src.gui.views.replay_view import _ai_options
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6"))
    opts = _ai_options()
    assert opts[0][1:] == ("", "")
    assert ("OpenAI — gpt-6", "openai", "gpt-6") in opts
    assert ("Anthropic — claude-sonnet-4-6", "anthropic", "claude-sonnet-4-6") in opts
