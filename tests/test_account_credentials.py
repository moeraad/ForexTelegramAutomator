"""Per-account credential resolution tests."""
from __future__ import annotations

from pathlib import Path

import pytest

from src.app_config import (
    Account,
    Bot,
    BotBinding,
    Channel,
    AppConfig,
    Destination,
    Profile,
    Route,
)
from src.db import connect, init_schema
from src import account_secrets, app_config
from src.gui.services.account_credentials import (
    AccountCreds,
    account_for_destination_db,
    load_account_credentials,
    load_credentials_for_destination_db,
)


def _cfg_with_dest(db_path: Path) -> AppConfig:
    return AppConfig(
        accounts=(Account(id="acc_a", name="A", phone="+1",
                          session_path="", service_name="CT-Listener-acc_a"),),
        profiles=(Profile(id="p", name="P", path="/p.json",
                          language="en", symbol="XAUUSD"),),
        channels=(Channel(id="ch_a", name="A", account_id="acc_a",
                          chat_id=-1, profile_id="p"),),
        destinations=(Destination(
            id="dest_x", name="X", db_path=str(db_path),
            api_host="127.0.0.1", api_port=8765,
            service_name="CT-Api-X",
        ),),
        bots=(Bot(id="b", name="B", token_setting_key="t",
                  service_name="CT-B"),),
        routes=(Route(id="r", channel_id="ch_a",
                      destination_id="dest_x"),),
        bot_bindings=(BotBinding(id="bind", bot_id="b",
                                 scope="destination",
                                 destination_id="dest_x"),),
    )


@pytest.fixture(autouse=True)
def _appdata(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))


def _dest_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "x.db"
    init_schema(connect(str(db_path)))
    return db_path


def _store(api_id: int = 111, api_hash: str = "HASHHASHHASH",
           session: str = "BLOB") -> None:
    account_secrets.set_api_creds("acc_a", api_id, api_hash)
    account_secrets.set_session("acc_a", session)


def test_resolves_from_the_control_store(tmp_path: Path):
    cfg = _cfg_with_dest(_dest_db(tmp_path))
    _store()
    assert load_account_credentials(cfg, cfg.accounts[0]) == AccountCreds(
        api_id=111, api_hash="HASHHASHHASH", session_blob="BLOB",
    )


def test_returns_none_when_nothing_stored(tmp_path: Path):
    cfg = _cfg_with_dest(_dest_db(tmp_path))
    assert load_account_credentials(cfg, cfg.accounts[0]) is None


@pytest.mark.parametrize("kwargs", [
    {"api_hash": ""}, {"session": ""}, {"api_id": 0},
])
def test_incomplete_credentials_read_as_none(tmp_path: Path, kwargs):
    cfg = _cfg_with_dest(_dest_db(tmp_path))
    _store(**kwargs)
    assert load_account_credentials(cfg, cfg.accounts[0]) is None


def test_destination_db_settings_are_not_a_credential_source(tmp_path: Path):
    """Telegram logins live only in the control store."""
    from src import db_settings
    db_path = _dest_db(tmp_path)
    db_settings.set_str(db_path, "tg_api_id", "222")
    db_settings.set_str(db_path, "tg_api_hash", "DBHASHDBHASHDBHASH")
    db_settings.set_str(db_path, "tg_session_blob", "DBBLOB")
    db_settings.set_str(db_path, "tg_phone", "+1")
    cfg = _cfg_with_dest(db_path)
    assert load_account_credentials(cfg, cfg.accounts[0]) is None


def test_account_for_destination_db_follows_enabled_routes(tmp_path: Path):
    from dataclasses import replace
    db_path = _dest_db(tmp_path)
    cfg = _cfg_with_dest(db_path)
    assert account_for_destination_db(cfg, db_path).id == "acc_a"
    assert account_for_destination_db(cfg, tmp_path / "other.db") is None
    off = replace(cfg, routes=(replace(cfg.routes[0], enabled=False),))
    assert account_for_destination_db(off, db_path) is None


def test_listener_lookup_by_destination_db(tmp_path: Path):
    """What listener.main() calls at startup: destination DB path ->
    routed account -> stored login."""
    db_path = _dest_db(tmp_path)
    assert load_credentials_for_destination_db(db_path) is None  # no config
    app_config.save_app_config(_cfg_with_dest(db_path))
    assert load_credentials_for_destination_db(db_path) is None  # no login yet
    _store()
    assert load_credentials_for_destination_db(db_path) == AccountCreds(
        api_id=111, api_hash="HASHHASHHASH", session_blob="BLOB",
    )
    assert load_credentials_for_destination_db(tmp_path / "other.db") is None


def test_unreadable_store_reads_as_none_not_an_exception(tmp_path: Path):
    db_path = _dest_db(tmp_path)
    root = tmp_path / "appdata" / "CopyTrades"
    root.mkdir(parents=True)
    (root / "control.db").write_bytes(b"this is not a sqlite database")
    cfg = _cfg_with_dest(db_path)
    assert load_account_credentials(cfg, cfg.accounts[0]) is None
    assert load_credentials_for_destination_db(db_path) is None
