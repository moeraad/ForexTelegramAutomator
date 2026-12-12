"""Profile-generator-wizard credential resolution.

The wizard's _fetch_history resolves Telethon creds from the control
store, via the account whose channel routes to the destination.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from src import app_config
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
from src.gui.services.profile_wizard import _resolve_telethon_credentials


def _seed_config_with_sidecar(
    monkeypatch, tmp_path: Path,
    *, api_id: int = 12345, api_hash: str = "HASHHASHHASH",
    session: str = "SIDECARSESSIONBLOB",
) -> Path:
    """Write a v2 cfg + sidecar files; return the destination db_path."""
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    # Add Account stores these in the control store (encrypted), keyed by
    # account id — there are no sidecar files.
    from src import account_secrets
    account_secrets.set_api_creds("acc_a", api_id, api_hash)
    account_secrets.set_session("acc_a", session)
    sess_file = appdata / "CopyTrades" / "accounts" / "acc_a.session.txt"

    db_path = appdata / "CopyTrades" / "dest_x" / "copytrades.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(str(db_path))
    init_schema(conn)
    cfg = AppConfig(
        accounts=(Account(
            id="acc_a", name="A", phone="+1",
            session_path=str(sess_file),
            service_name="CT-Listener-acc_a",
        ),),
        profiles=(Profile(id="p", name="P", path="/p.json",
                          language="en", symbol="XAUUSD"),),
        channels=(Channel(id="ch_a", name="A", account_id="acc_a",
                          chat_id=-1, profile_id="p"),),
        destinations=(Destination(
            id="dest_x", name="X", db_path=str(db_path),
            api_host="127.0.0.1", api_port=8765,
            service_name="CT-X-Api",
        ),),
        bots=(Bot(id="b", name="B", token_setting_key="t",
                  service_name="CT-B-Bot"),),
        routes=(Route(id="r", channel_id="ch_a",
                      destination_id="dest_x"),),
        bot_bindings=(BotBinding(id="bind", bot_id="b",
                                 scope="destination",
                                 destination_id="dest_x"),),
    )
    app_config.save_app_config(cfg)
    return db_path


def test_resolves_from_the_control_store(monkeypatch, tmp_path: Path):
    db_path = _seed_config_with_sidecar(monkeypatch, tmp_path)
    api_id, api_hash, blob = _resolve_telethon_credentials(db_path)
    assert api_id == 12345
    assert api_hash == "HASHHASHHASH"
    assert blob == "SIDECARSESSIONBLOB"


def test_raises_with_helpful_message_when_no_creds_anywhere(
    monkeypatch, tmp_path: Path,
):
    db_path = tmp_path / "x.db"
    conn = connect(str(db_path))
    init_schema(conn)
    monkeypatch.setenv("APPDATA", str(tmp_path / "no_appdata"))
    with pytest.raises(RuntimeError, match="credentials missing"):
        _resolve_telethon_credentials(db_path)


def test_destination_db_settings_are_ignored(monkeypatch, tmp_path: Path):
    """Stray Telegram keys in a destination DB are not a credential source."""
    db_path = _seed_config_with_sidecar(monkeypatch, tmp_path)
    from src import db_settings
    db_settings.set_str(db_path, "tg_api_id", "111")
    db_settings.set_str(db_path, "tg_api_hash", "DBHASHDBHASHDBHASH")
    db_settings.set_str(db_path, "tg_session_blob", "DBBLOB")
    api_id, api_hash, blob = _resolve_telethon_credentials(db_path)
    assert (api_id, api_hash, blob) == (12345, "HASHHASHHASH", "SIDECARSESSIONBLOB")
