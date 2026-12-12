"""Look up Telethon credentials for a v2 Account.

The control store is the only home for them: Add Account and the setup
wizard write ``api_id`` / ``api_hash`` / ``session`` through
``src.account_secrets`` (keyed by account id). Nothing
is read from a destination DB.

Used by the GUI (Add Channel's "Pick channel", the profile wizard) and by
the listener processes at startup.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src.app_config import Account, AppConfig


@dataclass(frozen=True)
class AccountCreds:
    api_id: int
    api_hash: str
    session_blob: str


def load_account_credentials(
    cfg: AppConfig | None, account: Account,
) -> AccountCreds | None:
    """Return ``AccountCreds`` for the account, or None when incomplete.

    Never raises: an unreadable store reads as "no credentials" so a
    listener polls instead of crashing inside NSSM's throttle window.
    """
    try:
        from src import account_secrets
        api_id, api_hash = account_secrets.get_api_creds(account.id)
        session_blob = account_secrets.get_session(account)
    except Exception:
        return None
    if api_id and api_hash and session_blob:
        return AccountCreds(
            api_id=api_id, api_hash=api_hash, session_blob=session_blob,
        )
    return None


def account_for_destination_db(
    cfg: AppConfig, db_path: Path,
) -> Account | None:
    """The account whose channel routes (enabled) to the destination that
    owns ``db_path``, or None when nothing is wired to it yet."""
    try:
        target = Path(db_path).resolve()
    except OSError:
        return None
    for dest in cfg.destinations:
        if not dest.db_path or Path(dest.db_path).resolve() != target:
            continue
        for route in cfg.routes_for_destination(dest.id):
            if not route.enabled:
                continue
            ch = cfg.channel(route.channel_id)
            acct = cfg.account(ch.account_id) if ch is not None else None
            if acct is not None:
                return acct
    return None


def load_credentials_for_destination_db(db_path: Path) -> AccountCreds | None:
    """Credentials of the account feeding the destination at ``db_path``.

    None when the config has no account routed there or its credentials
    are incomplete. Never raises.
    """
    try:
        from src import app_config
        cfg = app_config.load_app_config(app_config.config_path())
        if cfg is None:
            return None
        acct = account_for_destination_db(cfg, db_path)
    except Exception:
        return None
    if acct is None:
        return None
    return load_account_credentials(cfg, acct)
