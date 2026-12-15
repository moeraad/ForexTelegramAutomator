"""Tests for src.bot_outbox_tailer (Step 7 of multi-channel plan).

Verifies that OutboxTailer:
  - Reads undelivered rows for the configured bot_id only
  - Calls send_message with rendered text + owner chat_id
  - Marks delivered_at on success
  - Leaves delivered_at NULL on send failure (so next tick retries)
  - Mirrors delivered_at into actions.notified_at (mutex with legacy path)
  - mark_existing_delivered suppresses backlog at startup
  - Renders action_terminal / action_parked / alert event_types
  - Skips noop_* ea_responses silently
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.bot_outbox_tailer import OutboxTailer
from src.db import connect, init_schema


def _insert_action(conn, *, action_type: str = "OPEN", status: str = "executed",
                   payload: dict | None = None, ea_response: str = "") -> int:
    cur = conn.execute(
        "INSERT INTO actions(action_type, payload_json, status, ea_response) "
        "VALUES (?, ?, ?, ?)",
        (action_type, json.dumps(payload or {}), status, ea_response),
    )
    return cur.lastrowid


def _insert_outbox(conn, *, bot_id: str, event_type: str, action_id: int | None = None,
                   payload: dict | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO bot_outbox(bot_id, event_type, event_payload, action_id) "
        "VALUES (?, ?, ?, ?)",
        (bot_id, event_type, json.dumps(payload or {}), action_id),
    )
    return cur.lastrowid


@pytest.fixture
def conn():
    c = connect(":memory:")
    init_schema(c)
    yield c
    c.close()


def _make_tailer(conn, **overrides):
    send = AsyncMock()
    tailer = OutboxTailer(
        bot_id=overrides.get("bot_id", "bot_x"),
        conn=conn,
        owner_chat_id=overrides.get("owner_chat_id", 9999),
        send_message_fn=send,
    )
    return tailer, send


# ---- bot_id filtering ------------------------------------------------------


def test_tick_only_reads_rows_for_own_bot_id(conn):
    aid = _insert_action(conn, action_type="OPEN", status="executed",
                         payload={"symbol": "XAUUSD", "side": "BUY"})
    _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal", action_id=aid)
    _insert_outbox(conn, bot_id="bot_y", event_type="action_terminal", action_id=aid)

    tailer, send = _make_tailer(conn, bot_id="bot_x")
    asyncio.run(tailer._tick())
    assert send.await_count == 1
    # bot_y row left undelivered.
    others = conn.execute(
        "SELECT bot_id, delivered_at FROM bot_outbox WHERE bot_id='bot_y'"
    ).fetchone()
    assert others["delivered_at"] is None


# ---- delivery + state transitions -----------------------------------------


def test_tick_marks_delivered_on_success(conn):
    aid = _insert_action(conn, action_type="OPEN", status="executed",
                         payload={"symbol": "XAUUSD", "side": "BUY"})
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                         action_id=aid)
    tailer, _ = _make_tailer(conn)
    asyncio.run(tailer._tick())
    row = conn.execute(
        "SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)
    ).fetchone()
    assert row["delivered_at"] is not None


def test_tick_mirrors_into_actions_notified_at(conn):
    """Belt-and-suspenders: tailer sets actions.notified_at so that an
    accidentally-running legacy notification_dispatcher won't re-DM."""
    aid = _insert_action(conn, action_type="ALERT", status="executed",
                         payload={"level": "warning", "text": "boom"})
    _insert_outbox(conn, bot_id="bot_x", event_type="alert", action_id=aid,
                   payload={"level": "warning", "text": "boom"})
    tailer, _ = _make_tailer(conn)
    asyncio.run(tailer._tick())
    notified = conn.execute(
        "SELECT notified_at FROM actions WHERE id=?", (aid,)
    ).fetchone()
    assert notified["notified_at"] is not None


def test_tick_leaves_undelivered_on_send_failure(conn):
    aid = _insert_action(conn, action_type="OPEN", status="executed",
                         payload={"symbol": "XAUUSD", "side": "BUY"})
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                         action_id=aid)
    send_fail = AsyncMock(side_effect=RuntimeError("telegram unreachable"))
    tailer = OutboxTailer(
        bot_id="bot_x", conn=conn, owner_chat_id=9999,
        send_message_fn=send_fail,
    )
    asyncio.run(tailer._tick())
    row = conn.execute(
        "SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)
    ).fetchone()
    assert row["delivered_at"] is None  # available for retry


# ---- mark_existing_delivered ----------------------------------------------


def test_mark_existing_delivered_suppresses_backlog(conn):
    aid = _insert_action(conn)
    for _ in range(3):
        _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                       action_id=aid)
    _insert_outbox(conn, bot_id="bot_y", event_type="action_terminal",
                   action_id=aid)
    tailer, send = _make_tailer(conn)
    suppressed = tailer.mark_existing_delivered()
    assert suppressed == 3
    # bot_y untouched.
    bot_y_undelivered = conn.execute(
        "SELECT COUNT(*) FROM bot_outbox WHERE bot_id='bot_y' AND delivered_at IS NULL"
    ).fetchone()[0]
    assert bot_y_undelivered == 1
    # And a subsequent tick sends nothing for bot_x.
    asyncio.run(tailer._tick())
    assert send.await_count == 0


# ---- event_type rendering --------------------------------------------------


def test_render_alert_uses_payload_text(conn):
    _insert_outbox(conn, bot_id="bot_x", event_type="alert", action_id=None,
                   payload={"level": "warning", "text": "EA gave up"})
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    args, kwargs = send.call_args
    # send_message_fn(chat_id, text, **kwargs)
    chat_id, text = args[0], args[1]
    assert chat_id == 9999
    assert "EA gave up" in text
    assert "⚠️" in text


def test_render_unknown_event_type_skips(conn):
    """Unknown event_type leaves the row undelivered for future builds."""
    rid = _insert_outbox(conn, bot_id="bot_x",
                         event_type="bogus_future_event_type",
                         action_id=None)
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    assert send.await_count == 0
    row = conn.execute(
        "SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)
    ).fetchone()
    assert row["delivered_at"] is None


def test_render_action_terminal_uses_render_helper(conn):
    """The renderer fetches the action and includes action info in the DM."""
    aid = _insert_action(
        conn, action_type="OPEN", status="executed",
        payload={"symbol": "XAUUSD", "side": "BUY",
                 "entry_low": 4000, "entry_high": 4002,
                 "sl": 3990, "tps": [4010]},
    )
    _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                   action_id=aid)
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    assert send.await_count == 1
    text = send.call_args[0][1]
    # Just check that it produced SOMETHING reasonable — the precise
    # rendering is owned by telegram_format and has its own tests.
    assert text  # non-empty
    assert "OPEN" in text or "BUY" in text or "XAUUSD" in text


def test_render_position_closed_fetches_position_row(conn):
    """Day-3 cleanup: position_closed event renders via positions row lookup."""
    # Insert an OPEN action + the resulting closed position.
    aid = _insert_action(conn, action_type="OPEN", status="executed",
                         payload={"symbol": "XAUUSD"})
    cur = conn.execute(
        "INSERT INTO positions(action_id, mt5_ticket, symbol, side, "
        "  volume, original_volume, entry_price, sl, tp, status, "
        "  closed_at, close_reason) "
        "VALUES(?, 12345, 'XAUUSD', 'BUY', 0.10, 0.10, 4000.0, 3990.0, "
        "  4010.0, 'closed', '2026-05-23T12:00:00+00:00', 'ai_close_full')",
        (aid,),
    )
    pos_id = cur.lastrowid
    _insert_outbox(conn, bot_id="bot_x", event_type="position_closed",
                   action_id=aid, payload={"position_id": pos_id})

    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    assert send.await_count == 1
    text = send.call_args[0][1]
    assert text
    # render_position_closed includes ticket + side + symbol; sanity check.
    assert "12345" in text or "XAUUSD" in text or "BUY" in text


def test_render_position_closed_handles_missing_position_id(conn):
    """A position_closed event without position_id in payload should not crash."""
    _insert_outbox(conn, bot_id="bot_x", event_type="position_closed",
                   action_id=None, payload={})
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    # Renderer returns None on bad payload → no DM, row stays undelivered.
    assert send.await_count == 0


def test_render_position_closed_handles_disappeared_row(conn):
    """If the positions row was deleted between dispatch and delivery,
    the tailer emits a fallback message instead of crashing."""
    _insert_outbox(conn, bot_id="bot_x", event_type="position_closed",
                   action_id=None, payload={"position_id": 9999})
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    assert send.await_count == 1
    text = send.call_args[0][1]
    assert "disappeared" in text.lower() or "9999" in text


def test_render_noop_response_skips_silently(conn):
    """ea_response='noop_*' means EA explicitly suppressed the action;
    operator asked for these to be invisible."""
    aid = _insert_action(
        conn, action_type="MOVE_SL_BE", status="executed",
        payload={}, ea_response="noop_partial_and_be_disabled",
    )
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                         action_id=aid)
    tailer, send = _make_tailer(conn)
    asyncio.run(tailer._tick())
    assert send.await_count == 0
    # Row should still be marked delivered (don't keep retrying).
    # ... or left undelivered. The current implementation leaves it
    # because _render returned None. Either is acceptable; we just
    # assert no DM went out.


# ---- send-failure backoff (2026-12-15: ~25k "Chat not found" warnings/day) --


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _failing_tailer(conn, clock, err="Chat not found"):
    send = AsyncMock(side_effect=RuntimeError(err))
    t = OutboxTailer(bot_id="bot_x", conn=conn, owner_chat_id=9999,
                     send_message_fn=send, clock=clock)
    return t, send


def _retry_at(tailer):
    return min(at for _, at in tailer._row_backoff.values())


def test_failed_row_backs_off_instead_of_retrying_every_second(conn):
    for _ in range(3):
        _insert_outbox(conn, bot_id="bot_x", event_type="alert",
                       payload={"text": "hi"})
    clock = _Clock()
    tailer, send = _failing_tailer(conn, clock)
    asyncio.run(tailer._tick())
    assert send.await_count == 3
    for _ in range(5):
        asyncio.run(tailer._tick())       # inside the backoff: no sends
    assert send.await_count == 3
    clock.t += 2.0
    asyncio.run(tailer._tick())
    assert send.await_count == 6


def test_backoff_doubles_and_caps(conn):
    _insert_outbox(conn, bot_id="bot_x", event_type="alert", payload={"text": "hi"})
    clock = _Clock()
    tailer, send = _failing_tailer(conn, clock)
    waits = []
    for _ in range(12):
        asyncio.run(tailer._tick())
        waits.append(_retry_at(tailer) - clock.t)
        clock.t = _retry_at(tailer)
    assert waits[:4] == [2.0, 4.0, 8.0, 16.0]
    assert max(waits) == 300.0


def test_repeated_failure_logs_once_then_every_ten_minutes(conn, caplog):
    _insert_outbox(conn, bot_id="bot_x", event_type="alert", payload={"text": "hi"})
    clock = _Clock()
    tailer, _ = _failing_tailer(conn, clock)
    with caplog.at_level("WARNING", logger="bot_outbox_tailer"):
        for _ in range(30):
            asyncio.run(tailer._tick())
            clock.t = _retry_at(tailer)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    elapsed = clock.t - 1000.0
    assert len(warnings) <= 2 + int(elapsed // 600)
    assert "Chat not found" in warnings[0].getMessage()


def test_recovers_and_delivers_after_failure(conn, caplog):
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="alert",
                         payload={"text": "hi"})
    clock = _Clock()
    send = AsyncMock(side_effect=[RuntimeError("Chat not found"), None])
    tailer = OutboxTailer(bot_id="bot_x", conn=conn, owner_chat_id=9999,
                          send_message_fn=send, clock=clock)
    asyncio.run(tailer._tick())
    clock.t = _retry_at(tailer)
    with caplog.at_level("INFO", logger="bot_outbox_tailer"):
        asyncio.run(tailer._tick())
    row = conn.execute("SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)).fetchone()
    assert row["delivered_at"] is not None
    assert tailer._fail_streak == 0 and not tailer._row_backoff
    assert any("delivering again" in r.getMessage() for r in caplog.records)


def test_noop_row_is_marked_done_and_not_rechecked(conn, caplog):
    """A silent noop row used to stay undelivered and log 'unknown
    event_type' every second (5.6k lines on 2026-12-15)."""
    aid = _insert_action(conn, action_type="REINFORCE", status="executed",
                         payload={"side": "BUY"}, ea_response="noop_reinforce_disabled")
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="action_terminal",
                         action_id=aid)
    tailer, send = _make_tailer(conn)
    with caplog.at_level("WARNING", logger="bot_outbox_tailer"):
        for _ in range(3):
            asyncio.run(tailer._tick())
    assert send.await_count == 0
    row = conn.execute("SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)).fetchone()
    assert row["delivered_at"] is not None
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_unknown_event_type_is_left_and_not_logged_every_tick(conn, caplog):
    rid = _insert_outbox(conn, bot_id="bot_x", event_type="future_thing")
    clock = _Clock()
    tailer = OutboxTailer(bot_id="bot_x", conn=conn, owner_chat_id=9999,
                          send_message_fn=AsyncMock(), clock=clock)
    with caplog.at_level("WARNING", logger="bot_outbox_tailer"):
        for _ in range(10):
            asyncio.run(tailer._tick())
    row = conn.execute("SELECT delivered_at FROM bot_outbox WHERE id=?", (rid,)).fetchone()
    assert row["delivered_at"] is None
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
