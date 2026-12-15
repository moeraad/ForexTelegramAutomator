"""Per-bot outbox tailer (Step 7 of multi-channel plan).

Each Bot process instantiates one ``OutboxTailer`` for its v2 ``bot_id``.
The tailer polls ``bot_outbox`` for undelivered rows targeting this bot,
renders each as a Telegram DM, sends it via the injected ``send_message``
async function, and marks ``delivered_at``.

Architecture:

  - Polling interval: 1 second (matches the legacy notification_dispatcher
    loop cadence; trades a small amount of latency for a tiny DB load).
  - Atomicity: ``delivered_at`` is set AFTER ``send_message`` succeeds.
    If send fails, the row stays undelivered and is retried on the next
    poll. The bot's Telegram API rate-limit handling lives in the send
    function (python-telegram-bot's defaults are fine for normal volume).
  - Crash recovery: undelivered rows queued before a bot crash are picked
    up on restart automatically — same mechanism as v1's
    ``notified_at IS NULL`` poll. No first-run flood guard needed because
    Step 7's outbox table is created empty by the migration in Step 2.

The renderer is dispatched on ``event_type``:

  - ``action_terminal`` → fetch action + maybe-related position, call
    ``telegram_format.render_action_terminal``
  - ``action_parked`` → render backfill-review prompt with relaunch
    keyboard (same as legacy "parked" path)
  - ``alert`` → render free-form alert text from event_payload

Unknown event_types are logged and skipped (the row stays undelivered so
a future build of the tailer can pick them up).
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from typing import Any, Awaitable, Callable


log = logging.getLogger("bot_outbox_tailer")

_MAX_BACKOFF_SEC = 300.0
_STILL_FAILING_LOG_SEC = 600.0
_KNOWN_EVENT_TYPES = frozenset(
    {"action_terminal", "action_parked", "alert", "position_closed"})


# send_message_fn signature: async (chat_id: int, text: str, *, reply_markup=None) -> None
SendMessageFn = Callable[..., Awaitable[Any]]


def _resolve_channel_name(source_channel_id: str | None) -> str:
    """Map a v2 Channel.id to a human-friendly display name.

    Step 12: used by DM renderers to label which channel triggered each
    notification (aggregate routing surfaces this). Returns "" when:
      - source_channel_id is None / empty (legacy row, single-channel
        destination — caller renders plain DM without channel label)
      - config can't be loaded (fresh install pre-migration)
      - Channel id isn't in the config (orphan tag)

    Caller treats "" as "don't label this DM" — matches the legacy DM
    shape so single-channel deployments don't gain noise.
    """
    if not source_channel_id:
        return ""
    try:
        from src import app_config
        cfg_path = app_config.config_path()
        if not app_config.has_app_config(cfg_path):
            return ""
        cfg = app_config.load_app_config(cfg_path)
        if cfg is None:
            return ""
        c = cfg.channel(source_channel_id)
        return c.name if c is not None else ""
    except Exception:
        log.exception("channel-name lookup failed for %s", source_channel_id)
        return ""


def _lookup_reply_parent_text(
    conn: sqlite3.Connection, source_msg_id: int | None,
) -> str | None:
    """Return the parent message text when the action's source message
    was a Telegram reply. None when source_msg_id is missing, the
    message isn't a reply, or the parent isn't in the local archive.

    Used by render_action_terminal so the operator DM can echo the
    antecedent the AI used (e.g. CANCEL_PENDING fired because the
    operator's "cancel that order" replied to a specific signal).
    """
    if not source_msg_id:
        return None
    try:
        src = conn.execute(
            "SELECT chat_id, reply_to_tg_message_id FROM messages "
            "WHERE id=?",
            (source_msg_id,),
        ).fetchone()
        if src is None:
            return None
        parent_tg_id = src["reply_to_tg_message_id"]
        if not parent_tg_id:
            return None
        parent = conn.execute(
            "SELECT text FROM messages "
            "WHERE chat_id=? AND tg_message_id=?",
            (src["chat_id"], parent_tg_id),
        ).fetchone()
        if parent is None:
            return None
        return (parent["text"] or "").strip()
    except sqlite3.Error:
        log.exception(
            "reply-parent lookup failed for source_msg_id=%s",
            source_msg_id,
        )
        return None


class OutboxTailer:
    """Polls bot_outbox for one bot_id and DMs each undelivered row.

    Designed to run as an asyncio background task in the Bot process.
    """

    def __init__(
        self,
        *,
        bot_id: str,
        conn: sqlite3.Connection | None = None,
        conns: list[sqlite3.Connection] | None = None,
        owner_chat_id: int,
        send_message_fn: SendMessageFn,
        poll_interval_sec: float = 1.0,
        batch_size: int = 20,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Tail bot_outbox across one OR many destination DBs.

        ``conn`` (singular) is the back-compat single-destination form —
        Steps 7-13 deployments use this exclusively.

        ``conns`` (plural) is the Step 14 multi-destination form for
        bots whose bindings span destinations (``scope=global``, or
        ``scope=channel`` for a channel that mirrors). Each conn is
        polled independently; rows in conn A's DB are delivered using
        conn A (so ``delivered_at`` updates land in the same DB the row
        came from).

        Exactly one of ``conn`` / ``conns`` must be provided.
        """
        if conn is not None and conns is not None:
            raise ValueError("OutboxTailer: pass either conn= or conns=, not both")
        if conn is None and not conns:
            raise ValueError("OutboxTailer: must pass conn= or conns=")
        self._bot_id = bot_id
        self._conns: list[sqlite3.Connection] = list(conns) if conns else [conn]  # type: ignore[list-item]
        self._owner_chat_id = owner_chat_id
        self._send = send_message_fn
        self._poll = poll_interval_sec
        self._batch = batch_size
        # Send-failure backoff. A failure that repeats on every row ("Chat
        # not found", bad token, Telegram down) used to retry and log once a
        # second: ~25k warnings a day in system.log on 2026-12-14. Now each
        # failed row waits (doubling up to _MAX_BACKOFF_SEC) before its next
        # try, and the log gets only the first failure, a change of error,
        # and a reminder every _STILL_FAILING_LOG_SEC. Rows stay undelivered,
        # so nothing is lost; a row failing in one DB never holds up another.
        self._clock = clock
        self._fail_streak = 0                      # consecutive failed sends
        self._row_backoff: dict[tuple[int, int], tuple[int, float]] = {}
        self._last_err = ""
        self._last_warn_at = 0.0

    @property
    def bot_id(self) -> str:
        return self._bot_id

    @property
    def _conn(self) -> sqlite3.Connection:
        """Back-compat shim for tests that introspect the single conn.

        Returns the first conn in multi-mode (caller knows it's a
        legitimate destination DB)."""
        return self._conns[0]

    def mark_existing_delivered(self) -> int:
        """First-run guard: mark all currently-undelivered rows for this
        bot_id as delivered, across EVERY connected DB, so a restart
        doesn't flood the operator with backlog DMs queued before the
        tailer was running.

        Mirrors the legacy ``notification_dispatcher``'s startup behavior
        (it sets ``actions.notified_at = CURRENT_TIMESTAMP`` on terminal
        rows at startup for the same reason).

        Returns the total number of rows updated across all conns.
        """
        total = 0
        for conn in self._conns:
            cur = conn.execute(
                "UPDATE bot_outbox SET delivered_at = CURRENT_TIMESTAMP "
                "WHERE bot_id = ? AND delivered_at IS NULL",
                (self._bot_id,),
            )
            total += cur.rowcount or 0
            conn.commit()
        return total

    async def run_forever(self) -> None:
        """Main loop: poll → render → send → mark delivered."""
        log.info(
            "OutboxTailer started: bot_id=%s dbs=%d",
            self._bot_id, len(self._conns),
        )
        while True:
            try:
                await self._tick()
            except Exception:
                log.exception("OutboxTailer tick failed; will retry")
            await asyncio.sleep(self._poll)

    async def _tick(self) -> None:
        # Poll each connected DB in turn. Each conn is independent; one
        # slow/locked DB shouldn't starve the others (the legacy single-DB
        # case is still a one-iteration loop).
        now = self._clock()
        for idx, conn in enumerate(self._conns):
            rows = conn.execute(
                "SELECT id, event_type, event_payload, source_channel_id, "
                "       route_id, action_id, created_at "
                "FROM bot_outbox "
                "WHERE bot_id = ? AND delivered_at IS NULL "
                "ORDER BY id ASC LIMIT ?",
                (self._bot_id, self._batch),
            ).fetchall()
            for row in rows:
                key = (idx, row["id"])
                backoff = self._row_backoff.get(key)
                if backoff is not None and now < backoff[1]:
                    continue
                ok = await self._deliver_one(conn, row)
                if ok is False:
                    streak = (backoff[0] if backoff else 0) + 1
                    delay = min(self._poll * (2 ** streak), _MAX_BACKOFF_SEC)
                    self._row_backoff[key] = (streak, self._clock() + delay)
                else:
                    self._row_backoff.pop(key, None)

    async def _deliver_one(
        self, conn: sqlite3.Connection, row: sqlite3.Row,
    ) -> bool | None:
        """Send one row. False when the send failed (caller backs off)."""
        try:
            payload = json.loads(row["event_payload"]) if row["event_payload"] else {}
        except (TypeError, ValueError):
            payload = {}

        text, reply_markup = self._render(conn, row, payload)
        if text is None:
            if row["event_type"] in _KNOWN_EVENT_TYPES:
                # Deliberately silent (an EA "noop_*" reply, or a closed-
                # position row without a position id): nothing to send, so
                # mark it done. Leaving it undelivered re-rendered it and
                # logged "unknown event_type" every second (5.6k lines on
                # 2026-12-15 for one row).
                self._mark_delivered(conn, row)
                return None
            # Genuinely unknown event_type: leave the row for a future build,
            # and back off like a failed send so it isn't logged every tick.
            log.warning(
                "OutboxTailer: unknown event_type=%s row=%s; skipping",
                row["event_type"], row["id"],
            )
            return False

        try:
            kwargs: dict[str, Any] = {}
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            await self._send(self._owner_chat_id, text, **kwargs)
        except Exception as e:
            self._on_send_failure(row["id"], e)
            # Don't mark delivered — retried after the backoff.
            return False

        if self._fail_streak:
            log.info(
                "OutboxTailer: DMs delivering again bot=%s after %d failed "
                "attempt(s)", self._bot_id, self._fail_streak,
            )
            self._fail_streak = 0
            self._last_err = ""

        self._mark_delivered(conn, row)
        return True

    def _mark_delivered(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        # Mark delivered IN THE SAME DB the row came from. Step 14: this
        # matters when a multi-dest tailer is serving N DBs — the row's
        # outbox lives in conn X's DB, so the UPDATE has to land there.
        conn.execute(
            "UPDATE bot_outbox SET delivered_at = CURRENT_TIMESTAMP "
            "WHERE id = ?",
            (row["id"],),
        )
        # Mirror to actions.notified_at when an action is involved so the
        # legacy notification_dispatcher (if accidentally also running)
        # doesn't re-DM the same event. Belt-and-suspenders against the
        # mutex enforcement in bot.py.
        if row["action_id"] is not None:
            conn.execute(
                "UPDATE actions SET notified_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND notified_at IS NULL",
                (row["action_id"],),
            )
        conn.commit()

    def _on_send_failure(self, row_id: int, err: Exception) -> None:
        now = self._clock()
        self._fail_streak += 1
        err_text = str(err)
        if err_text != self._last_err:
            log.warning(
                "OutboxTailer: DM failed for row=%s bot=%s err=%s "
                "(retrying with backoff, up to %ds apart)",
                row_id, self._bot_id, err_text, int(_MAX_BACKOFF_SEC),
            )
            self._last_err = err_text
            self._last_warn_at = now
        elif now - self._last_warn_at >= _STILL_FAILING_LOG_SEC:
            log.warning(
                "OutboxTailer: DMs still failing bot=%s attempts=%d err=%s",
                self._bot_id, self._fail_streak, err_text,
            )
            self._last_warn_at = now

    # ---- renderers -------------------------------------------------------

    def _render(
        self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict,
    ) -> tuple[str | None, Any]:
        """Return (text, reply_markup) or (None, None) for unknown event_type."""
        event_type = row["event_type"]
        if event_type == "action_terminal":
            return self._render_action_terminal(conn, row, payload), None
        if event_type == "action_parked":
            return self._render_action_parked(conn, row, payload)
        if event_type == "alert":
            return self._render_alert(row, payload), None
        if event_type == "position_closed":
            return self._render_position_closed(conn, row, payload), None
        return None, None

    def _render_action_terminal(
        self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict,
    ) -> str | None:
        from src.telegram_format import render_action_terminal
        action_row = conn.execute(
            "SELECT id, action_type, status, payload_json, ea_response, "
            "source_msg_id "
            "FROM actions WHERE id = ?",
            (row["action_id"],),
        ).fetchone()
        if action_row is None:
            return f"(action #{row['action_id']} disappeared before DM)"
        try:
            action_payload = json.loads(action_row["payload_json"])
        except (TypeError, ValueError):
            action_payload = {}
        # EA-side "noop_*" responses are silent ack per operator pref.
        if (action_row["ea_response"] or "").startswith("noop_"):
            return None  # treat as "nothing to send" — caller will not deliver
        actual_entry: float | None = None
        actual_volume: float | None = None
        actual_sl: float | None = None
        if (action_row["action_type"] in ("OPEN", "OPEN_INSTANT")
                and action_row["status"] == "executed"):
            pos = conn.execute(
                "SELECT entry_price, sl, "
                "       COALESCE(original_volume, volume) AS vol "
                "FROM positions WHERE action_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (action_row["id"],),
            ).fetchone()
            if pos is not None:
                if pos["entry_price"] is not None:
                    actual_entry = float(pos["entry_price"])
                if pos["vol"] is not None:
                    actual_volume = float(pos["vol"])
                if pos["sl"] is not None:
                    actual_sl = float(pos["sl"])
        # Step 12 (aggregate routing): annotate which channel triggered
        # this action. Only labels when the source_channel_id resolves
        # to a name in config — single-channel destinations get the
        # clean legacy DM (no '[from: ...]' clutter).
        source_channel_name = _resolve_channel_name(row["source_channel_id"])
        # Pull the source message's reply parent (if any) so the DM can
        # echo the antecedent the AI used. Tail when no parent / not a
        # reply.
        reply_parent_text = _lookup_reply_parent_text(
            conn, action_row["source_msg_id"],
        )
        return render_action_terminal(
            action_row["id"], action_row["action_type"], action_row["status"],
            action_payload, action_row["ea_response"] or "",
            actual_entry=actual_entry,
            actual_volume=actual_volume,
            actual_sl=actual_sl,
            source_channel_name=source_channel_name,
            reply_parent_text=reply_parent_text,
        )

    def _render_action_parked(
        self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict,
    ) -> tuple[str | None, Any]:
        """Backfill-review parked action: identical text + keyboard to the
        legacy notification_dispatcher's parked branch."""
        from src.telegram_format import _payload_summary
        action_row = conn.execute(
            "SELECT id, action_type, payload_json, source_msg_id, created_at "
            "FROM actions WHERE id = ?",
            (row["action_id"],),
        ).fetchone()
        if action_row is None:
            return f"(action #{row['action_id']} disappeared before DM)", None
        try:
            action_payload = json.loads(action_row["payload_json"]) if action_row["payload_json"] else {}
        except (TypeError, ValueError):
            action_payload = {}
        summary = _payload_summary(action_row["action_type"], action_payload) or "(no payload)"
        src_text = ""
        if action_row["source_msg_id"]:
            mrow = conn.execute(
                "SELECT text, received_at FROM messages WHERE id = ?",
                (action_row["source_msg_id"],),
            ).fetchone()
            if mrow is not None:
                snippet = (mrow["text"] or "").strip().replace("\n", " ")
                if len(snippet) > 240:
                    snippet = snippet[:240] + "..."
                src_text = f"\nSignal at {mrow['received_at']}:\n  \"{snippet}\""
        text = (
            f"♻️ Backfill review - action #{action_row['id']}\n"
            f"Type: {action_row['action_type']}\n"
            f"Created: {action_row['created_at']}\n"
            f"Payload: {summary}"
            f"{src_text}\n\n"
            f"This management action arrived via backfill replay "
            f"(listener was offline when the original signal posted). "
            f"Auto-execution was suppressed to avoid re-firing a "
            f"stale instruction. Execute now or ignore?"
        )
        from src.bot_keyboards import _kb_for_relaunch
        return text, _kb_for_relaunch(action_row["id"])

    def _render_alert(self, row: sqlite3.Row, payload: dict) -> str:
        level = payload.get("level", "info")
        prefix = {"warning": "⚠️", "critical": "🚨", "partial": "🎯"}.get(level, "ℹ️")
        text = payload.get("text", "(no alert text)")
        return f"{prefix} {text}"

    def _render_position_closed(
        self, conn: sqlite3.Connection, row: sqlite3.Row, payload: dict,
    ) -> str | None:
        """Day-3 cleanup: position-close DM now flows through the dispatcher.

        Replaces the legacy ``position_close_notifier`` polling loop.
        The dispatcher writes one outbox row per close with
        ``event_payload={'position_id': N}``; the tailer fetches the
        latest position row at render time so a fast follow-up edit
        (e.g. realized_pnl arriving via a separate POST) is reflected.
        """
        from src.telegram_format import render_position_closed
        pos_id = payload.get("position_id")
        if pos_id is None:
            log.warning(
                "position_closed event without position_id in payload: %s", payload,
            )
            return None
        pos = conn.execute(
            "SELECT mt5_ticket, side, symbol, volume, original_volume, "
            "       entry_price, sl, tp, closed_at, close_reason, "
            "       exit_price, realized_pnl "
            "FROM positions WHERE id = ?",
            (pos_id,),
        ).fetchone()
        if pos is None:
            return f"(position #{pos_id} disappeared before DM)"
        return render_position_closed(
            ticket=pos["mt5_ticket"], side=pos["side"], symbol=pos["symbol"],
            volume=pos["volume"], original_volume=pos["original_volume"],
            entry=pos["entry_price"], sl=pos["sl"], tp=pos["tp"],
            closed_at=pos["closed_at"], reason=pos["close_reason"] or "",
            exit_price=pos["exit_price"], realized_pnl=pos["realized_pnl"],
        )
