"""Telethon secrets for a v2 Account, held in the control store.

Per account the store holds (plain text — see control_store):

  - ``session``   the Telethon StringSession — full access to the account
  - ``api_hash``  the my.telegram.org API hash (also re-attached to
                  ``Account.api_hash`` by ``app_config.load_app_config``)
  - ``api_id``    kept beside the hash so the pair can be read with only
                  an account id

The control store is the ONLY place these live — there are no plaintext
sidecar files. Lives outside ``src/gui`` because the listener service
reads sessions too.
"""
from __future__ import annotations

import json
from pathlib import Path

from src import app_config, control_store
from src.app_config import Account

_KIND = "account"


def root() -> Path:
    """The CopyTrades APPDATA directory (where control.db lives)."""
    return app_config.config_path().parent


# ---- Session ---------------------------------------------------------------

def set_session(account_id: str, blob: str) -> None:
    control_store.set_secret(root(), _KIND, account_id, "session", blob)


def get_session(account: Account) -> str:
    """The account's StringSession, or "" when it has never signed in."""
    return get_session_by_id(account.id)


def get_session_by_id(account_id: str) -> str:
    return control_store.get_secret(root(), _KIND, account_id, "session")


# ---- API id / hash ---------------------------------------------------------

def set_api_creds(account_id: str, api_id: int, api_hash: str) -> None:
    r = root()
    control_store.set_secret(r, _KIND, account_id, "api_id", str(api_id) if api_id else "")
    control_store.set_secret(r, _KIND, account_id, "api_hash", api_hash)


def get_api_creds(account_id: str) -> tuple[int | None, str]:
    """``(api_id, api_hash)`` or ``(None, "")`` when not both known."""
    r = root()
    api_hash = control_store.get_secret(r, _KIND, account_id, "api_hash")
    raw_id = control_store.get_secret(r, _KIND, account_id, "api_id")
    try:
        api_id = int(raw_id) if raw_id else 0
    except ValueError:
        api_id = 0
    if api_id and api_hash:
        return api_id, api_hash
    return None, ""


# ---- "Remember my API id / hash / phone" for the setup wizard ---------------

_INSTALL = ("install", "telegram", "remembered")


def set_remembered(api_id: int, api_hash: str, phone: str) -> None:
    control_store.set_secret(
        root(), *_INSTALL,
        json.dumps({"api_id": api_id, "api_hash": api_hash, "last_phone": phone}),
    )


def get_remembered() -> dict | None:
    raw = control_store.get_secret(root(), *_INSTALL)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
