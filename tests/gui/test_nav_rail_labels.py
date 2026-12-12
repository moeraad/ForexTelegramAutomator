"""Navigation rail: text labels by default, collapsible, remembered."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from src.gui.services.stack_state import AppState, load_state, save_state


@pytest.fixture(autouse=True)
def _appdata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


def test_labels_are_shown_by_default(qapp):
    from src.gui.panels.nav_rail import _EXPANDED_WIDTH, NavRail
    rail = NavRail()
    assert rail.labels_visible()
    assert rail._nav.panel.width() == _EXPANDED_WIDTH
    # Restoring the default must not write a preference file.
    assert load_state() == AppState()


def test_saved_preference_starts_icon_only(qapp):
    from src.gui.panels.nav_rail import _EXPANDED_WIDTH, NavRail
    save_state(replace(load_state(), nav_labels=False))
    rail = NavRail()
    assert not rail.labels_visible()
    assert rail._nav.panel.width() < _EXPANDED_WIDTH


def test_toggle_is_remembered_and_keeps_other_state(qapp):
    from qfluentwidgets import NavigationDisplayMode
    from src.gui.panels.nav_rail import NavRail
    save_state(replace(load_state(), last_active_view="journal"))
    rail = NavRail()
    rail._on_display_mode_changed(NavigationDisplayMode.COMPACT)
    assert load_state().nav_labels is False
    rail._on_display_mode_changed(NavigationDisplayMode.EXPAND)
    assert load_state().nav_labels is True
    assert load_state().last_active_view == "journal"


def test_old_state_file_without_the_key_shows_labels(qapp, tmp_path):
    p = tmp_path / "appdata" / "CopyTrades" / "state.json"
    p.parent.mkdir(parents=True)
    p.write_text('{"last_active_view": "cost"}', encoding="utf-8")
    assert load_state().nav_labels is True


def test_selecting_and_badging_still_work(qapp):
    from src.gui.panels.nav_rail import NavRail
    rail = NavRail()
    picked: list[str] = []
    rail.item_selected.connect(picked.append)
    rail._items["journal"].click()
    assert picked == ["journal"]
    rail.set_badge("live", 3)
    assert "live" in rail._badges
    rail.set_badge("live", None)
    assert "live" not in rail._badges
