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


def _quiet_boxes(monkeypatch):
    """_save() confirms with a modal dialog, which would block a headless run."""
    from src.gui.views import settings_view
    monkeypatch.setattr(settings_view.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(settings_view.QMessageBox, "critical",
                        lambda *a, **k: pytest.fail(f"save failed: {a[2:]}"))


def test_nothing_is_preselected(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6", "gpt-5"))
    tab = _TuningTab(stack)
    for key in ("openai_model", "openai_triage_model"):
        combo = tab._widgets[key]
        assert _items(combo) == ["", "gpt-5", "gpt-6"]
        assert combo.currentText() == "Select model"
    assert tab._model_worker is None  # no key saved -> no fetch


def test_saved_model_still_listed_is_selected(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    db_settings.set_str(stack.db_path, "openai_model", "gpt-6")
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6", "gpt-5"))
    tab = _TuningTab(stack)
    assert tab._widgets["openai_model"].currentData() == "gpt-6"


def test_saved_model_no_longer_listed_selects_none(qapp, stack, monkeypatch):
    from src.gui.views.settings_view import _TuningTab
    _quiet_boxes(monkeypatch)
    db_settings.set_str(stack.db_path, "openai_model", "gpt-retired-1")
    model_catalog.refresh("openai", "KEY", http_get=_body("gpt-6"))
    tab = _TuningTab(stack)
    combo = tab._widgets["openai_model"]
    assert combo.currentText() == "Select model"
    assert "gpt-retired-1" in tab._models_note.text()
    tab._save()  # an unmade choice writes nothing
    assert db_settings.get_str(stack.db_path, "openai_model", "") == "gpt-retired-1"
    combo.setCurrentIndex(combo.findData("gpt-6"))
    tab._save()
    assert db_settings.get_str(stack.db_path, "openai_model", "") == "gpt-6"


def test_saved_model_shows_until_a_list_has_been_fetched(qapp, stack):
    """Offline is not the same as retired."""
    from src.gui.views.settings_view import _TuningTab
    db_settings.set_str(stack.db_path, "openai_model", "gpt-6")
    tab = _TuningTab(stack)
    assert tab._widgets["openai_model"].currentData() == "gpt-6"


def test_failed_fetch_is_reported(qapp, stack):
    from src.gui.views.settings_view import _TuningTab
    tab = _TuningTab(stack)
    tab._on_models_refreshed([], {"openai": "the API key was rejected"}, quiet=True)
    assert "rejected" in tab._models_note.text()


def test_typing_an_api_key_fetches_with_that_key(qapp, qtbot, stack, monkeypatch):
    from PySide6.QtWidgets import QLineEdit
    from src.gui.views.settings_view import _TuningTab
    seen: list = []
    monkeypatch.setattr(model_catalog, "refresh",
                        lambda provider, key, **kw: seen.append((provider, key)))
    tab = _TuningTab(stack)
    edit = tab._widgets["openai_api_key"].findChild(QLineEdit, "secret_input")
    key = "sk-test-0123456789abcdef"
    edit.setText(key)
    edit.textEdited.emit(key)
    qtbot.waitUntil(lambda: seen == [("openai", key)], timeout=5000)
    qtbot.waitUntil(lambda: not tab._model_worker.isRunning(), timeout=5000)


def test_each_model_field_has_a_refresh_button(qapp, stack, monkeypatch):
    from PySide6.QtWidgets import QPushButton
    from src.gui.views.settings_view import _TuningTab
    tab = _TuningTab(stack)
    asked: list = []
    monkeypatch.setattr(tab, "_refresh_models",
                        lambda **kw: asked.append(kw.get("provider")))
    for key in ("openai_model", "openai_triage_model",
                "anthropic_model", "ai_triage_model"):
        box = tab._widgets[key].parentWidget()
        next(b for b in box.findChildren(QPushButton) if b.text() == "Refresh").click()
    assert asked == ["openai", "openai", "anthropic", "anthropic"]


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
    assert not any(provider == "anthropic" for _l, provider, _m in opts)
