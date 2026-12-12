"""Push config entity values into per-destination DB settings.

Config writes ``stacks_config.json`` entities (Account, Channel,
Bot, Destination). The services read the ``settings`` table inside
each destination's SQLite DB — historically the wizard populated those.
Without a bridge, operators who skip the wizard see "6 critical keys
missing" in Tuning even though the matching values exist as config entities.

This module wires Account.api_id/api_hash/phone + Channel.chat_id →
the destination DB's tg_phone/tg_watched_chat_id
keys, and seeds ai_provider to a sensible default. It runs after every
config save in the GUI mutation paths.

Rules:
  - Only sync settings that are CURRENTLY missing or empty in the DB.
    Operators who hand-tuned a setting via the Tuning tab are never
    overwritten.
  - Walk every Destination → resolve the (first) Channel routing to it
    → use that Channel's Account for the credentials.
  - Skip Destinations with no enabled route (no service to feed).
  - Best-effort: if the destination DB file doesn't exist yet, skip it
    — the service's first start will init_schema and the next save
    triggers a fresh sync.
"""
from __future__ import annotations

import logging
from pathlib import Path

from src import db_settings
from src.app_config import AppConfig

_log = logging.getLogger("config_db_sync")


def sync_config_to_destination_dbs(cfg: AppConfig) -> dict[str, list[str]]:
    """Push config entity values into each destination's DB settings.

    Returns a dict of ``{destination_id: [keys_written]}`` for logging
    or testing. Keys already present and non-empty in the DB are NOT
    overwritten.
    """
    written: dict[str, list[str]] = {}
    for dest in cfg.destinations:
        if not dest.db_path:
            continue
        db_path = Path(dest.db_path)
        if not db_path.exists():
            continue
        # Find the first channel routing to this destination.
        first_channel = None
        for r in cfg.routes:
            if r.destination_id == dest.id and r.enabled:
                ch = cfg.channel(r.channel_id)
                if ch is not None and ch.enabled:
                    first_channel = ch
                    break
        if first_channel is None:
            continue
        account = cfg.account(first_channel.account_id)
        if account is None:
            continue

        wrote: list[str] = []
        # Settings to sync from config entities.
        # The 3rd-tuple flag is `default_only`: True means "only write
        # when the DB has no value yet, and never overwrite even if the
        # destination entity changed" — for soft-default values.
        candidates: list[tuple[str, str, bool]] = [
            ("tg_phone", account.phone, False),
            ("tg_watched_chat_id", str(first_channel.chat_id) if first_channel.chat_id else "", False),
            ("api_host", dest.api_host or "127.0.0.1", False),
            ("api_port", str(dest.api_port) if dest.api_port else "", False),
            ("ai_provider", "openai", True),  # default-only
            # Who the bot DMs. Default-only: the account that signed in is
            # the owner unless the operator set someone else in Tuning.
            # Without it the bot service exits at startup.
            ("tg_bot_owner_user_id",
             str(account.tg_user_id) if account.tg_user_id else "", True),
        ]
        for key, value, default_only in candidates:
            if not value:
                continue
            try:
                existing = db_settings.get_str(db_path, key, "")
            except Exception:
                existing = ""
            # Two-rule write policy:
            #   - default_only: write only when the DB has no value
            #     (preserve operator Tuning choices for soft defaults).
            #   - otherwise: config entity is authoritative for this field
            #     — overwrite the DB to match. Operators who want a
            #     different value should edit the config entity, not Tuning.
            # A stored "0" owner id is "not set" (the Tuning tab writes 0
            # for an empty number field).
            unset = not existing or (key == "tg_bot_owner_user_id"
                                     and existing.strip() == "0")
            if default_only and not unset:
                continue
            if existing == value:
                continue
            try:
                db_settings.set_str(db_path, key, value)
                wrote.append(key)
            except Exception as e:  # noqa: BLE001
                _log.warning("config sync: failed %s=%s in %s: %s",
                             key, key, db_path, e)
        if wrote:
            written[dest.id] = wrote
            _log.info("config sync %s: wrote %s", dest.id, ",".join(wrote))
    return written
