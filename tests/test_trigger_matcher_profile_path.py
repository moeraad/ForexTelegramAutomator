"""The phrase matcher finds the profile wherever the config puts it."""
from __future__ import annotations

from pathlib import Path

from src import app_config, config, trigger_matcher
from src.app_config import AppConfig


def _setup(monkeypatch, tmp_path: Path) -> tuple[Path, Path]:
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    data = app_config.config_path().parent
    db = data / "Gold" / "copytrades.db"
    profile = data / "channels" / "gold.json"
    for p in (db, profile):
        p.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("{}", encoding="utf-8")
    app_config.save_app_config(AppConfig(
        profiles=(app_config.Profile(id="prof_gold", name="Gold",
                                     path=str(profile)),),
        channels=(app_config.Channel(
            id="ch_gold", name="Gold", account_id="acc", chat_id=-100,
            profile_id="prof_gold"),),
        destinations=(app_config.Destination(
            id="dest_gold", name="Gold", db_path=str(db),
            api_host="127.0.0.1", api_port=8765, service_name=""),),
        routes=(app_config.Route(
            id="route_gold", channel_id="ch_gold",
            destination_id="dest_gold"),),
    ))
    monkeypatch.setattr(config, "DB_PATH", str(db), raising=False)
    return db, profile


def test_uses_configured_profile_when_none_beside_db(monkeypatch, tmp_path):
    _, profile = _setup(monkeypatch, tmp_path)
    assert trigger_matcher._resolve_profile_path() == profile


def test_profile_beside_db_still_wins(monkeypatch, tmp_path):
    db, _ = _setup(monkeypatch, tmp_path)
    adjacent = db.parent / "profile.json"
    adjacent.write_text("{}", encoding="utf-8")
    assert trigger_matcher._resolve_profile_path() == adjacent
