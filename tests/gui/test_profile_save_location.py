"""Profiles are always written inside the data folder, so a backup has them."""
from __future__ import annotations

import json
from pathlib import Path

from src import app_config
from src.app_config import AppConfig
from src.gui.services import profile_io


def test_profile_outside_data_folder_is_saved_inside_it(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    outside = tmp_path / "install" / "channels" / "gold.json"
    outside.parent.mkdir(parents=True)
    outside.write_text('{"symbol": "OLD"}', encoding="utf-8")
    app_config.save_app_config(app_config.with_profile_added(
        AppConfig(), profile_id="prof_gold", name="Gold", path=str(outside),
    ))

    written = profile_io.save_profile("Gold", {"symbol": "XAUUSD"})

    data = app_config.config_path().parent
    assert written == data / "channels" / "gold.json"
    assert json.loads(written.read_text(encoding="utf-8"))["symbol"] == "XAUUSD"
    assert "OLD" in outside.read_text(encoding="utf-8")  # original left alone
    cfg = app_config.load_app_config(app_config.config_path())
    assert Path(cfg.profile("prof_gold").path) == written
    assert profile_io.profile_path("Gold") == written


def test_profile_inside_data_folder_stays_put(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    inside = app_config.config_path().parent / "Gold" / "profile.json"
    app_config.save_app_config(app_config.with_profile_added(
        AppConfig(), profile_id="prof_gold", name="Gold", path=str(inside),
    ))

    assert profile_io.save_profile("Gold", {"symbol": "XAUUSD"}) == inside
