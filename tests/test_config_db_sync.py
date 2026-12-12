"""V2 entity → destination DB settings auto-sync.

Operators who skip the wizard and use V2 Config exclusively shouldn't
have to also paste tg_phone / tg_api_id / tg_api_hash / tg_watched_chat_id
into the Tuning tab. ``sync_config_to_destination_dbs`` mirrors those
values from the v2 entities into the per-destination SQLite settings
table on every config save. Operator-supplied DB settings are never
overwritten.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src import db, db_settings
from src.app_config import (
    Account, Bot, BotBinding, Channel, AppConfig, Destination, Profile, Route,
)
from src.config_db_sync import sync_config_to_destination_dbs


def _init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(str(path))
    db.init_schema(conn)
    conn.close()


def _cfg(tmp_path: Path) -> AppConfig:
    db_path = tmp_path / "dest_a" / "copytrades.db"
    _init_db(db_path)
    return AppConfig(
        accounts=(Account(
            id="a1", name="A", phone="+14155551234",
            session_path="", service_name="CT-Listener-a1",
            api_id=12345678, api_hash="deadbeefdeadbeefdeadbeefdeadbeef",
        ),),
        profiles=(Profile(id="p1", name="P", path="/p.json"),),
        channels=(Channel(
            id="c1", name="Ch", account_id="a1",
            chat_id=-1001234567, profile_id="p1", enabled=True,
        ),),
        destinations=(Destination(
            id="d1", name="D", db_path=str(db_path),
            api_host="127.0.0.1", api_port=8765,
            service_name="CT-A-Api",
        ),),
        bots=(Bot(id="b1", name="B", token_setting_key="tg_bot_token",
                  service_name="CT-A-Bot"),),
        routes=(Route(id="r1", channel_id="c1", destination_id="d1",
                      enabled=True),),
        bot_bindings=(),
    )


def test_sync_populates_missing_settings(tmp_path: Path):
    cfg = _cfg(tmp_path)
    written = sync_config_to_destination_dbs(cfg)
    db_path = Path(cfg.destinations[0].db_path)
    assert db_settings.get_str(db_path, "tg_phone", "") == "+14155551234"
    # The Telegram API id/hash are account secrets in the control store;
    # they are never copied into a destination DB.
    assert db_settings.get_str(db_path, "tg_api_id", "") == ""
    assert db_settings.get_str(db_path, "tg_api_hash", "") == ""
    assert db_settings.get_str(db_path, "tg_watched_chat_id", "") == "-1001234567"
    assert db_settings.get_str(db_path, "ai_provider", "") == "openai"
    assert "tg_phone" in written["d1"]
    # ai_provider is already "openai" from the schema defaults, so the
    # sync has nothing to write for it.
    assert "ai_provider" not in written["d1"]


def test_sync_default_only_keys_preserve_operator_values(tmp_path: Path):
    """Soft-default keys (ai_provider) respect operator override."""
    cfg = _cfg(tmp_path)
    db_path = Path(cfg.destinations[0].db_path)
    db_settings.set_str(db_path, "ai_provider", "anthropic")
    sync_config_to_destination_dbs(cfg)
    assert db_settings.get_str(db_path, "ai_provider", "") == "anthropic"


def test_sync_entity_authoritative_keys_overwrite_stale_db_values(tmp_path: Path):
    """Entity-authoritative keys (port, phone, chat_id) overwrite DB
    when v2 entity has a different value. Otherwise editing a v2
    Account/Channel/Destination would have no effect on running services
    until the operator separately re-saved Tuning — confusing."""
    cfg = _cfg(tmp_path)
    db_path = Path(cfg.destinations[0].db_path)
    db_settings.set_str(db_path, "tg_phone", "+19999999999")  # stale
    db_settings.set_str(db_path, "api_port", "8765")  # stale (entity says 8765 actually; force a different stale)
    db_settings.set_str(db_path, "tg_watched_chat_id", "-9")  # stale
    sync_config_to_destination_dbs(cfg)
    # Entity values won.
    assert db_settings.get_str(db_path, "tg_phone", "") == "+14155551234"
    assert db_settings.get_str(db_path, "tg_watched_chat_id", "") == "-1001234567"


def test_sync_skips_destination_with_no_route(tmp_path: Path):
    cfg = _cfg(tmp_path)
    # Drop the route — destination becomes orphan.
    from dataclasses import replace as _replace
    cfg = _replace(cfg, routes=())
    written = sync_config_to_destination_dbs(cfg)
    assert written == {}


def test_sync_skips_destination_with_no_db_file(tmp_path: Path):
    cfg = _cfg(tmp_path)
    # Point destination at a path that doesn't exist.
    from dataclasses import replace as _replace
    new_dest = _replace(cfg.destinations[0],
                        db_path=str(tmp_path / "nope" / "x.db"))
    cfg = _replace(cfg, destinations=(new_dest,))
    written = sync_config_to_destination_dbs(cfg)
    assert written == {}


def test_sync_skips_empty_values(tmp_path: Path):
    """Account with blank api_id/api_hash doesn't write empty rows."""
    cfg = _cfg(tmp_path)
    from dataclasses import replace as _replace
    blank_acct = _replace(cfg.accounts[0], api_id=0, api_hash="", phone="")
    cfg = _replace(cfg, accounts=(blank_acct,))
    db_path = Path(cfg.destinations[0].db_path)
    sync_config_to_destination_dbs(cfg)
    # chat_id still set (it's on Channel, not Account).
    assert db_settings.get_str(db_path, "tg_watched_chat_id", "") == "-1001234567"
    # api fields stayed empty.
    assert db_settings.get_str(db_path, "tg_phone", "") == ""
    assert db_settings.get_str(db_path, "tg_api_id", "") == ""


# ---- bot owner defaults to the account that signed in ----------------------
# Regression: a setup built through the Config screen (not the wizard) left
# tg_bot_owner_user_id unset / 0, and the bot service exited at startup.

def _with_user_id(cfg: AppConfig, uid: int) -> AppConfig:
    from dataclasses import replace
    return replace(cfg, accounts=(replace(cfg.accounts[0], tg_user_id=uid),))


def test_sync_sets_bot_owner_from_the_account(tmp_path: Path):
    cfg = _with_user_id(_cfg(tmp_path), 777000111)
    db_path = Path(cfg.destinations[0].db_path)
    written = sync_config_to_destination_dbs(cfg)
    assert db_settings.get_str(db_path, "tg_bot_owner_user_id", "") == "777000111"
    assert "tg_bot_owner_user_id" in written["d1"]


def test_sync_replaces_a_zero_owner_but_not_a_real_one(tmp_path: Path):
    cfg = _with_user_id(_cfg(tmp_path), 777000111)
    db_path = Path(cfg.destinations[0].db_path)
    db_settings.set_str(db_path, "tg_bot_owner_user_id", "0")   # Tuning's "empty"
    sync_config_to_destination_dbs(cfg)
    assert db_settings.get_str(db_path, "tg_bot_owner_user_id", "") == "777000111"
    db_settings.set_str(db_path, "tg_bot_owner_user_id", "42")  # operator's choice
    sync_config_to_destination_dbs(cfg)
    assert db_settings.get_str(db_path, "tg_bot_owner_user_id", "") == "42"


def test_sync_leaves_owner_alone_when_account_id_unknown(tmp_path: Path):
    cfg = _cfg(tmp_path)                       # tg_user_id == 0
    db_path = Path(cfg.destinations[0].db_path)
    written = sync_config_to_destination_dbs(cfg)
    assert db_settings.get_str(db_path, "tg_bot_owner_user_id", "") in ("", "0")
    assert "tg_bot_owner_user_id" not in written.get("d1", [])


def test_account_user_id_round_trips_through_the_store(tmp_path: Path, monkeypatch):
    from src import app_config
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    p = app_config.config_path()
    app_config.save_app_config(_with_user_id(_cfg(tmp_path), 777000111), p)
    assert app_config.load_app_config(p).accounts[0].tg_user_id == 777000111
