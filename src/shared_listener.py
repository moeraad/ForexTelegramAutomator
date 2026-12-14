"""v2-aware listener entry point.

Reads the v2 ``stacks_config.json``, validates routing constraints, and
spawns one Telethon session per Account. Each session subscribes to all
enabled Channels owned by that account; each message is dispatched to
the API of each Destination that the matching Route points at, via
``POST /incoming_message`` (Step 4 wire contract).

Architectural scope by step:

| Step | Scope this module supports                                              |
|------|-------------------------------------------------------------------------|
| 5    | 1 account, N channels — Telethon work delegated to legacy listener.main |
| 6    | 1 account, N channels — multi-channel-per-session handlers registered   |
|      |   here (replaces the legacy delegation)                                 |
| 11+  | N→M routes — listener's POST loop fans out to all enabled destinations  |
| 13   | M accounts — top-level loop spawns one Telethon session per account     |

Step 5 (current): we delegate to ``listener.main()`` for the actual
Telethon work, because that code is already the working single-account/
single-channel implementation. The v1→v2 migration guarantees that
``config.TG_WATCHED_CHAT_ID`` matches the (single) ``Channel.chat_id``
for migrated single-stack setups, so delegation is correctness-preserving.

Why this module exists today (before its full machinery is built): it is
the new public entry point. Step 8 will install the NSSM service to run
``python -m src.shared_listener`` instead of ``python -m src.listener``;
having the module ready now lets Step 8 land without a coordinated change.
The existing ``listener.py`` entry stays callable for backward compat
(legacy NSSM services, ``launch.bat``, ``gui_launcher.py``).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from src import config, app_config
from src.app_config import Account, Channel, AppConfig
from src.logging_setup import configure_logging

log = configure_logging("shared_listener")


# Largest chart image sent on to the API. Telegram photos are a few
# hundred KB; anything bigger is not a chart screenshot.
_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _has_photo(msg) -> bool:
    if getattr(msg, "photo", None):
        return True
    media = getattr(msg, "media", None)
    return media is not None and getattr(media, "photo", None) is not None


async def _download_photo_b64(msg) -> str | None:
    """Download the message's photo and return it base64-encoded, or None.

    Best effort: no photo, an oversized photo or a failed download all
    return None, so a download problem never stops the text from being
    processed.
    """
    if msg is None or not _has_photo(msg):
        return None
    try:
        raw = await msg.download_media(bytes)
    except Exception:
        log.warning(
            "tg_msg_id=%s photo download failed — continuing without image",
            getattr(msg, "id", "?"), exc_info=True,
        )
        return None
    if not raw:
        return None
    if len(raw) > _MAX_IMAGE_BYTES:
        log.warning(
            "tg_msg_id=%s photo too large (%d bytes) — skipping image",
            getattr(msg, "id", "?"), len(raw),
        )
        return None
    import base64
    return base64.b64encode(raw).decode()


def _album_parts(messages: list) -> tuple[object | None, str, object | None]:
    """Merge a Telegram album into (message to report, caption, photo).

    The reported message is the one carrying the caption (else the
    first part), so its id is the one the channel's replies point at.
    The photo is the first part that has one.
    """
    if not messages:
        return None, "", None
    captioned = [m for m in messages if (getattr(m, "message", "") or "").strip()]
    text = "\n".join((m.message or "").strip() for m in captioned)
    lead = captioned[0] if captioned else messages[0]
    photo = next((m for m in messages if _has_photo(m)), None)
    return lead, text, photo


def _resolve_config_or_none() -> AppConfig | None:
    """Load the config if present; return None if absent / unreadable.

    A None return is a signal to delegate to the legacy single-stack
    listener — the right behavior on fresh installs that haven't been
    through the GUI's auto-migration yet.
    """
    cfg_path = app_config.config_path()
    if not app_config.has_app_config(cfg_path):
        return None
    try:
        return app_config.load_app_config(cfg_path)
    except Exception:  # noqa: BLE001 — fall back to legacy on any read failure
        log.exception("Config read failed; delegating to legacy listener")
        return None


def _validate_current_scope(
    cfg: AppConfig, account_id: str | None = None,
) -> tuple[Account, tuple[Channel, ...]]:
    """Pick THE account this listener process binds to + its enabled channels.

    Step 13: this process serves ONE Telegram user account. When the
    config has multiple accounts, ``account_id`` selects which one
    (passed via ``--account-id`` on the command line). When ``account_id``
    is None AND the config has exactly one account, that's the one
    (single-account back-compat — preserves the Step 5 behavior so
    operators who never set --account-id still work).

    Raises SystemExit with a clear pointer when:
      - the config has no accounts at all
      - account_id is required (N>1 accounts) but missing
      - account_id is specified but doesn't match any configured account
      - the chosen account has no enabled channels
    """
    if not cfg.accounts:
        raise SystemExit(
            "shared_listener: config has no accounts. "
            "Add an Account on the Config screen."
        )

    if account_id:
        account = cfg.account(account_id)
        if account is None:
            known = ", ".join(a.id for a in cfg.accounts)
            raise SystemExit(
                f"shared_listener: --account-id {account_id!r} not found "
                f"in config. Known account ids: {known}"
            )
    elif len(cfg.accounts) == 1:
        # Single-account back-compat (Step 5 behavior): no --account-id
        # needed when there's only one account in the config.
        account = cfg.accounts[0]
    else:
        names = ", ".join(a.id for a in cfg.accounts)
        raise SystemExit(
            f"shared_listener: config has {len(cfg.accounts)} accounts "
            f"({names}). With multiple accounts you MUST pass "
            "--account-id <id> on the command line (Step 13 of multi-channel "
            "plan: one listener service per Account). The bootstrap install "
            "helper does this automatically when registering NSSM services."
        )

    channels = tuple(c for c in cfg.channels_for_account(account.id) if c.enabled)
    if not channels:
        raise SystemExit(
            f"shared_listener: account {account.id!r} has no enabled channels."
        )
    return account, channels


def _resolve_dispatch_for_channel(
    channel: Channel, cfg: AppConfig,
) -> "list[tuple[Path, object]]":
    """Resolve all (destination_db_path, _ApiDispatchTarget) tuples for a Channel.

    Step 11: returns a LIST — one entry per enabled Route — so the
    runner can fan out a single incoming Telegram message to N
    destinations (mirror routing).

    Returns an empty list when:
      - Channel has no Routes
      - All Routes are disabled
      - All Routes point at destinations with no db_path

    An empty list is non-fatal at the runner level; the runner logs and
    skips this channel rather than crashing.
    """
    from src.listener import _ApiDispatchTarget

    routes = [r for r in cfg.routes_for_channel(channel.id) if r.enabled]
    if not routes:
        return []

    out: list[tuple[Path, _ApiDispatchTarget]] = []
    for route in routes:
        primary = _build_target_for_destination(
            channel=channel, route=route,
            destination_id=route.destination_id, cfg=cfg,
        )
        if primary is None:
            continue
        primary_path, primary_target = primary
        # Step 21: attach the fallback target when configured. A missing
        # fallback (config typo, fallback dest deleted) doesn't prevent
        # primary scheduling — just disables failover for this leg.
        if route.fallback_destination_id:
            fb = _build_target_for_destination(
                channel=channel, route=route,
                destination_id=route.fallback_destination_id, cfg=cfg,
            )
            if fb is not None:
                from dataclasses import replace as _replace
                primary_target = _replace(primary_target, fallback=fb[1])
        out.append((primary_path, primary_target))
    return out


def _build_target_for_destination(
    *, channel: Channel, route, destination_id: str, cfg: AppConfig,
) -> "tuple[Path, object] | None":
    """Construct one (dest_db_path, _ApiDispatchTarget) tuple.

    Used twice per route at most: once for the primary destination, once
    for the fallback (Step 21). Returns None if the destination is
    missing or has no db_path — caller decides whether to skip the whole
    leg (primary missing) or just drop the fallback (fallback missing).
    """
    from src.listener import _ApiDispatchTarget
    dest = cfg.destination(destination_id)
    if dest is None or not dest.db_path:
        log.warning(
            "channel %s route %s points at unknown/empty destination %s; "
            "skipping this leg",
            channel.id, route.id, destination_id,
        )
        return None
    host = (dest.api_host or "127.0.0.1").strip()
    port = int(dest.api_port) if dest.api_port else None
    if not port:
        port = _read_destination_api_port(Path(dest.db_path)) or 8765
    url = f"http://{host}:{port}/incoming_message"
    token = _read_destination_listener_token(Path(dest.db_path))
    target = _ApiDispatchTarget(
        url=url,
        channel_id=channel.id,
        token=token,
        route_id=route.id,
        sizing_multiplier=route.sizing_multiplier,
        destination_id=dest.id,
    )
    return (Path(dest.db_path), target)


def _resolve_one_dispatch_for_channel(
    channel: Channel, cfg: AppConfig,
) -> "tuple[Path, object] | None":
    """Single-target convenience for back-compat callers (Step-6 tests).

    Returns the first resolved target or None. New code should use the
    multi-target form above.
    """
    targets = _resolve_dispatch_for_channel(channel, cfg)
    return targets[0] if targets else None


def _read_destination_api_port(db_path: Path) -> int | None:
    """Read api_port from a destination DB's settings table."""
    if not db_path.exists():
        return None
    import sqlite3
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='api_port'"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def _read_destination_listener_token(db_path: Path) -> str:
    """Read listener_shared_token (or fall back to ea_shared_token) from
    a destination's settings table. Returns "" when neither is set."""
    if not db_path.exists():
        return (config.LISTENER_SHARED_TOKEN or config.EA_SHARED_TOKEN or "").strip()
    import sqlite3
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            rows = dict(conn.execute(
                "SELECT key, value FROM settings "
                "WHERE key IN ('listener_shared_token', 'ea_shared_token')"
            ).fetchall())
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return (rows.get("listener_shared_token")
            or rows.get("ea_shared_token")
            or "").strip()





async def _telegram_heartbeat_loop_multi(client, dest_dbs: set[Path]) -> None:
    """Pings Telegram via Telethon's ``get_me()`` every 30s and writes
    ``listener_telegram_ok_at`` into every destination DB the shared
    listener serves.

    The GUI's services-bar reads this timestamp per-stack to colour the
    Listener pill (green when fresh, orange "starting…" when missing,
    red "no telegram" when stale). Mirrors ``_telegram_heartbeat_loop``
    in ``src/listener.py`` but fans out across N destinations because one
    shared listener can feed several stacks.

    Failures don't crash the listener — they just stop refreshing the
    heartbeat, which IS the signal.
    """
    from src import db_settings
    while True:
        try:
            await client.get_me()
            now_iso = datetime.now(timezone.utc).isoformat()
            for dest_db in dest_dbs:
                try:
                    db_settings.set_str(
                        dest_db, "listener_telegram_ok_at", now_iso,
                    )
                except Exception:  # noqa: BLE001
                    log.debug(
                        "listener_heartbeat: failed to write into %s",
                        dest_db, exc_info=True,
                    )
        except Exception as e:  # noqa: BLE001
            log.debug("listener_heartbeat: %s: %s", type(e).__name__, e)
        await asyncio.sleep(30.0)


async def _run_multi_channel(
    account: Account,
    channels: "tuple[Channel, ...]",
    cfg: AppConfig,
) -> None:
    """Real multi-channel Telethon runner (Step 6).

    One Telethon session, N event handlers. Each handler POSTs to the
    matching destination's API via ``_post_incoming_message``.

    Lifecycle today:
      1. Resolve per-channel dispatch targets (skip channels with no Route)
      2. Load session_blob from the FIRST channel's destination DB
      3. Connect Telethon
      4. Register one event handler per channel
      5. Per-channel backfill on startup
      6. ``run_until_disconnected`` with a basic reconnect loop

    What's NOT in Step 6 (deferred to later):
      - Second-pass-catchup (the legacy listener has it; multi-channel
        version will be added when an operator hits a dropped-envelope
        issue across multiple channels in practice)
      - Cross-channel halt coordination (Step 15)
    """
    # Late imports: keep this module importable without Telethon for tests.
    import sqlite3
    from telethon import TelegramClient, events
    from telethon.sessions import StringSession
    from src import db_settings
    from src.listener import (
        _ApiDispatchTarget,
        _collect_missed,
        _post_incoming_message,
        _resolve_sender,
    )

    # ---- 1. Resolve dispatch targets per channel ------------------------
    # Step 11 (mirror routing): each channel can have N enabled routes,
    # so the value is a LIST of (dest_db, target) tuples. The handler
    # fans out to all of them.
    targets: dict[int, tuple[Channel, list[tuple[Path, _ApiDispatchTarget]]]] = {}
    for ch in channels:
        resolved = _resolve_dispatch_for_channel(ch, cfg)
        if not resolved:
            log.warning(
                "channel %s has no enabled route; skipping (operator must "
                "add a Route in stacks_config.json)", ch.id,
            )
            continue
        targets[ch.chat_id] = (ch, resolved)
        if len(resolved) > 1:
            log.info(
                "channel %s: mirror routing to %d destination(s): %s",
                ch.id, len(resolved),
                ", ".join(t.url for _, t in resolved),
            )
    if not targets:
        raise SystemExit(
            "shared_listener: no channels have valid routes — "
            "every channel was skipped during target resolution."
        )

    # ---- 2. Load the account's Telegram login ---------------------------
    # One Telethon session per account, shared by all its channels. The
    # login (api_id, api_hash, StringSession) lives in the control store,
    # keyed by account id. Poll rather than crash when it isn't there yet
    # (services started before Add Account finished).
    from src.gui.services.account_credentials import load_account_credentials
    creds = load_account_credentials(cfg, account)
    if creds is None:
        log.warning(
            "no Telegram login stored for account %s — waiting for Add "
            "Account to complete. Polling every 10s.",
            account.id,
        )
        while creds is None:
            await asyncio.sleep(10)
            creds = load_account_credentials(cfg, account)
        log.info("Telegram login detected — continuing startup")

    # ---- 3. Connect Telethon --------------------------------------------
    client = TelegramClient(
        StringSession(creds.session_blob),
        creds.api_id,
        creds.api_hash,
        connection_retries=-1,
        retry_delay=5,
        auto_reconnect=True,
        request_retries=5,
    )
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(
            "The stored Telegram session is no longer authorized "
            "(probably revoked from another device or expired). Select the "
            "account in Config → Accounts and click Sign in again."
        )
    log.info("Telethon connected; subscribing to %d channel(s)", len(targets))

    # ---- 4. Register one handler per channel ----------------------------
    ready = asyncio.Event()

    def _make_handler(
        chat_id: int, ch: Channel,
        routes: list[tuple[Path, _ApiDispatchTarget]],
    ):
        async def _dispatch(
            *, msg, text: str, image_b64: str | None, sender_name: str,
        ) -> None:
            """Fan one channel message (text + optional chart image) out
            to every enabled route. Shared by the single-message and the
            album handlers so both take the same path."""
            received_at = datetime.now(timezone.utc).isoformat()
            # Telethon: reply_to_msg_id is set when this message is
            # a reply to a prior one in the same chat. Capture it so
            # state_summary can prepend the parent text — lets the
            # AI resolve pronouns like "cancel that order" against
            # the message they reference.
            reply_to_id = getattr(msg, "reply_to_msg_id", None)
            if reply_to_id is None:
                reply_to_obj = getattr(msg, "reply_to", None)
                if reply_to_obj is not None:
                    reply_to_id = getattr(
                        reply_to_obj, "reply_to_msg_id", None,
                    )
            log.info(
                "recv ch=%s (chat_id=%s) tg_msg_id=%s reply_to=%s "
                "routes=%d image=%s text=%r",
                ch.id, chat_id, msg.id, reply_to_id, len(routes),
                "yes" if image_b64 else "no", text[:80],
            )

            # Step 11: fan out to ALL enabled routes in parallel.
            # asyncio.gather with return_exceptions ensures one
            # slow/failing destination doesn't block the rest.
            # Each leg is its own _post_incoming_message call with
            # its own retry/backoff (route_id distinguishes legs).
            # Step 21: when the primary fails AND a fallback is
            # configured on the route, retry against the fallback
            # destination. Returns (route_id, ok, used_fallback).
            async def _post_one(
                target: _ApiDispatchTarget,
            ) -> tuple[str, bool, bool]:
                ok = await asyncio.to_thread(
                    lambda: _post_incoming_message(
                        target,
                        tg_chat_id=chat_id,
                        tg_message_id=msg.id,
                        text=text,
                        sender=sender_name,
                        received_at=received_at,
                        is_backfill=False,
                        reply_to_tg_message_id=reply_to_id,
                        image_b64=image_b64,
                    )
                )
                if ok or target.fallback is None:
                    return (
                        target.route_id or "(no route_id)",
                        ok, False,
                    )
                # Primary failed AND fallback is configured: retry.
                # The fallback POST carries failover_from_destination_id
                # so the receiving API can tag the action.
                log.warning(
                    "primary POST failed ch=%s route=%s; trying "
                    "fallback %s",
                    ch.id, target.route_id,
                    target.fallback.destination_id,
                )
                fb_ok = await asyncio.to_thread(
                    lambda: _post_incoming_message(
                        target.fallback,
                        tg_chat_id=chat_id,
                        tg_message_id=msg.id,
                        text=text,
                        sender=sender_name,
                        received_at=received_at,
                        is_backfill=False,
                        failover_from_destination_id=target.destination_id,
                        reply_to_tg_message_id=reply_to_id,
                        image_b64=image_b64,
                    )
                )
                return (
                    target.route_id or "(no route_id)",
                    fb_ok, fb_ok,  # used_fallback iff the retry succeeded
                )

            results = await asyncio.gather(
                *[_post_one(target) for _, target in routes],
                return_exceptions=True,
            )
            for r in results:
                if isinstance(r, BaseException):
                    log.exception(
                        "fan-out leg crashed for ch=%s tg_msg_id=%s: %r",
                        ch.id, msg.id, r,
                    )
                    continue
                route_id, ok, used_fb = r
                if ok and used_fb:
                    log.info(
                        "dispatched ch=%s tg_msg_id=%s route=%s "
                        "via FAILOVER",
                        ch.id, msg.id, route_id,
                    )
                elif ok:
                    log.info(
                        "dispatched ch=%s tg_msg_id=%s route=%s",
                        ch.id, msg.id, route_id,
                    )
                else:
                    log.warning(
                        "DROPPED ch=%s tg_msg_id=%s route=%s "
                        "(API unreachable, fallback %s)",
                        ch.id, msg.id, route_id,
                        "also failed" if used_fb else "absent",
                    )

        @client.on(events.NewMessage(chats=chat_id))
        async def _handler(event):
            await ready.wait()
            try:
                msg = event.message
                # Album parts (a photo and its caption posted together)
                # each fire NewMessage too. The Album handler below sends
                # the whole album as ONE message, so skip the parts here.
                if getattr(msg, "grouped_id", None):
                    return
                sender_name = await _resolve_sender(event)
                image_b64 = await _download_photo_b64(msg)
                await _dispatch(
                    msg=msg, text=msg.message or "",
                    image_b64=image_b64, sender_name=sender_name,
                )
            except Exception:
                log.exception("handler crashed for ch=%s", ch.id)

        @client.on(events.Album(chats=chat_id))
        async def _album_handler(event):
            await ready.wait()
            try:
                msg, text, photo_msg = _album_parts(list(event.messages))
                if msg is None:
                    return
                sender_name = await _resolve_sender(msg)
                image_b64 = (
                    await _download_photo_b64(photo_msg)
                    if photo_msg is not None else None
                )
                await _dispatch(
                    msg=msg, text=text,
                    image_b64=image_b64, sender_name=sender_name,
                )
            except Exception:
                log.exception("album handler crashed for ch=%s", ch.id)
        return _handler

    for chat_id, (ch, routes) in targets.items():
        _make_handler(chat_id, ch, routes)

    # ---- 5. Per-channel backfill on startup -----------------------------
    # last_seen lives per-destination-DB; with single-channel-per-destination
    # (current scope) the key 'last_seen_tg_msg_id' resolves to the right
    # channel implicitly. For Step 12 (multi-channel-per-destination,
    # deferred) the key will need a channel suffix.
    #
    # Step 11: backfill also fans out. We run one backfill per (channel,
    # destination) leg so each destination's local last_seen advances
    # independently — if dest A is up to date but dest B is behind
    # (was offline), the channel's backfill into B replays via POST.
    for chat_id, (ch, routes) in targets.items():
        for dest_db, target in routes:
            await _backfill_channel_on_startup(
                client, ch, dest_db, target,
                _collect_missed, _post_incoming_message,
            )

    ready.set()
    log.info("backfill complete; handlers live")

    # Heartbeat: write listener_telegram_ok_at to every unique destination
    # DB so each stack's GUI services-bar can colour the Listener pill
    # green. Without this the pill stays orange ("starting…") forever for
    # shared-listener-backed stacks.
    unique_dest_dbs: set[Path] = {
        dest_db for _, routes in targets.values() for dest_db, _ in routes
    }
    asyncio.create_task(
        _telegram_heartbeat_loop_multi(client, unique_dest_dbs)
    )

    # ---- 6. Run forever with basic reconnect ----------------------------
    while True:
        try:
            await client.run_until_disconnected()
            log.warning("Telethon disconnected without exception; reconnecting in 10s")
        except Exception:
            log.exception("Telethon loop crashed; reconnecting in 10s")
        await asyncio.sleep(10)
        try:
            if not client.is_connected():
                await client.connect()
        except Exception:
            log.exception("reconnect failed; will retry on next loop")


async def _backfill_channel_on_startup(
    client, channel: Channel, dest_db: Path, target,
    collect_missed_fn, post_message_fn,
) -> None:
    """First-pass backfill for one channel: collect missed messages and
    POST each to its destination, then advance last_seen.

    Mirrors the legacy listener's first-launch handling: when last_seen=0
    (never run before) we ARCHIVE without re-running the AI to avoid
    stale-history replay. Otherwise we replay through the API.
    """
    import sqlite3
    from src import db_settings
    from src.config import BACKFILL_MAX_AGE_MIN

    try:
        last_seen_str = db_settings.get_str(dest_db, "last_seen_tg_msg_id", "0")
        last_seen = int(last_seen_str) if last_seen_str else 0
    except (ValueError, TypeError):
        last_seen = 0

    try:
        missed = await collect_missed_fn(client, channel.chat_id, last_seen)
    except Exception:
        log.exception("collect_missed failed for ch=%s; skipping backfill", channel.id)
        return

    if not missed:
        log.info("no missed messages for ch=%s (last_seen=%s)", channel.id, last_seen)
        return

    if last_seen == 0:
        # First launch on this channel: archive without AI.
        log.info(
            "ch=%s first launch; archiving %d historical messages without AI",
            channel.id, len(missed),
        )
        # Write straight into destination DB's messages table. Idempotent
        # via UNIQUE(chat_id, tg_message_id).
        try:
            conn = sqlite3.connect(str(dest_db))
            try:
                for m in missed:
                    conn.execute(
                        "INSERT OR IGNORE INTO messages"
                        "(tg_message_id, chat_id, sender, text, is_backfill, "
                        " source_channel_id) "
                        "VALUES(?,?,?,?,1,?)",
                        (m.tg_message_id, channel.chat_id, m.sender, m.text,
                         channel.id),
                    )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            log.exception("archive failed for ch=%s", channel.id)
        db_settings.set_str(
            dest_db, "last_seen_tg_msg_id",
            str(max(m.tg_message_id for m in missed)),
        )
        return

    # Subsequent launch: replay missed through API, age-capped.
    from datetime import timedelta
    cap = timedelta(minutes=BACKFILL_MAX_AGE_MIN)
    now = datetime.now(timezone.utc)
    processed = 0
    skipped = 0
    for m in sorted(missed, key=lambda x: x.tg_message_id):
        age = now - m.date
        if age > cap:
            skipped += 1
            continue
        ok = await asyncio.to_thread(
            lambda mm=m: post_message_fn(
                target,
                tg_chat_id=channel.chat_id,
                tg_message_id=mm.tg_message_id,
                text=mm.text,
                sender=mm.sender,
                received_at=mm.date.isoformat(),
                is_backfill=True,
            )
        )
        if ok:
            processed += 1
        else:
            log.warning(
                "backfill DROPPED ch=%s tg_msg_id=%s",
                channel.id, m.tg_message_id,
            )
    db_settings.set_str(
        dest_db, "last_seen_tg_msg_id",
        str(max(m.tg_message_id for m in missed)),
    )
    log.info(
        "ch=%s backfill: processed=%d skipped=%d (age>%dm)",
        channel.id, processed, skipped, BACKFILL_MAX_AGE_MIN,
    )


async def _run_legacy_single_account() -> None:
    """Delegate to ``listener.main()`` for the actual Telethon work.

    Step 6 will replace this with a real multi-channel-per-session
    implementation that registers one event handler per Channel on the
    shared Telethon client. Until then, the v1 listener does the work —
    its single-channel subscription matches the current-scope constraint.
    """
    # Lazy import so this module imports cheaply (tests that just check
    # the v2 resolution logic don't need Telethon).
    from src.listener import main as legacy_main
    await legacy_main()


def _parse_account_id_arg(argv: list[str]) -> str | None:
    """Read ``--account-id <id>`` from argv. Returns None when absent.

    Step 13: each NSSM listener service is registered with a specific
    --account-id so its process binds to one Telegram user account.
    Single-account back-compat: when argv has no --account-id and the
    config has exactly one account, that one is picked automatically
    (Step 5 behavior).
    """
    try:
        idx = argv.index("--account-id")
    except ValueError:
        return None
    if idx + 1 >= len(argv):
        return None
    return argv[idx + 1].strip() or None


async def main() -> None:
    """v2-aware listener entry point.

    Behavior:
      - config absent / empty → run the legacy single-stack listener
        (preserves fresh-install / pre-migration UX).
      - config present and ``--account-id`` matches an account →
        run that account's channels (Step 13).
      - config present with exactly 1 account and no --account-id →
        run that account (Step 5 single-account back-compat).
      - config present with N>1 accounts and no --account-id →
        SystemExit with a clear pointer to Step 13.
    """
    import sys
    cfg = _resolve_config_or_none()
    if cfg is None:
        log.info("Config absent — running legacy single-stack listener")
        await _run_legacy_single_account()
        return

    account_id = _parse_account_id_arg(sys.argv)
    account, channels = _validate_current_scope(cfg, account_id=account_id)
    log.info(
        "shared_listener starting: account=%s phone=%s channels=%d",
        account.id, account.phone_display(), len(channels),
    )
    for ch in channels:
        log.info(
            "  channel: id=%s chat_id=%s profile=%s enabled=%s",
            ch.id, ch.chat_id, ch.profile_id, ch.enabled,
        )

    if len(channels) > 1:
        # Step 6: real multi-channel runner. One Telethon session, N
        # event handlers, each dispatching to the matching destination's
        # API via POST /incoming_message.
        log.info(
            "multi-channel runner: %d channels under account %s",
            len(channels), account.id,
        )
        await _run_multi_channel(account, channels, cfg)
        return

    # Step 5 path: single channel delegates to legacy listener.main()
    # for the hot-path lifecycle (heartbeat, second-pass catchup,
    # supervisor) that the multi-channel runner doesn't replicate yet.
    # When the multi-channel runner reaches feature parity, this branch
    # collapses into _run_multi_channel(account, channels, cfg).
    await _run_legacy_single_account()


if __name__ == "__main__":
    asyncio.run(main())
