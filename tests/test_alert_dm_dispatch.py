"""ALERTs written straight into `actions` (AI pipeline, chart reader,
listener) must also be queued for the bot. Before 2026-12-15 only api.py
queued DMs, so with a v2 bot binding these alerts were saved but never
sent: "[chart] could not read the chart", "AI error", replay notes.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

from src.bot_outbox_tailer import OutboxTailer
from src.db import connect, init_schema
from src.notification_dispatcher import dispatch_alert_actions
from tests.test_notification_dispatcher import _basic_config, _write_cfg


def _setup(monkeypatch, tmp_path: Path):
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    db = tmp_path / "main.db"
    conn = connect(str(db))
    init_schema(conn)
    _write_cfg(appdata, _basic_config(db, bot_id="bot_x"))
    return conn


def _outbox(conn):
    return conn.execute(
        "SELECT bot_id, event_type, event_payload, action_id FROM bot_outbox"
    ).fetchall()


def _alert(conn, text="hello", level="warning") -> int:
    return conn.execute(
        "INSERT INTO actions(action_type, payload_json, status, executed_at) "
        "VALUES('ALERT', ?, 'executed', '2026-12-15T05:09:30+00:00')",
        (json.dumps({"level": level, "text": text}),),
    ).lastrowid


def test_alert_is_queued_and_non_alerts_are_not(monkeypatch, tmp_path):
    conn = _setup(monkeypatch, tmp_path)
    aid = _alert(conn, "[chart] not attached: x")
    oid = conn.execute(
        "INSERT INTO actions(action_type, payload_json, status) "
        "VALUES('OPEN', '{}', 'pending')").lastrowid
    assert dispatch_alert_actions(conn, [aid, oid]) == 1
    rows = _outbox(conn)
    assert [(r["bot_id"], r["event_type"], r["action_id"]) for r in rows] == [
        ("bot_x", "alert", aid)]
    assert json.loads(rows[0]["event_payload"])["text"] == "[chart] not attached: x"


def test_orchestrator_tagging_queues_alerts(monkeypatch, tmp_path):
    from src.orchestrator import _tag_inserted_actions
    conn = _setup(monkeypatch, tmp_path)
    aid = _alert(conn, "AI error: boom")
    _tag_inserted_actions(conn, [aid])  # no channel/route tags: still queued
    assert len(_outbox(conn)) == 1


def test_chart_alert_is_queued_and_the_bot_sends_it(monkeypatch, tmp_path):
    from src import chart_attach
    conn = _setup(monkeypatch, tmp_path)
    ids = chart_attach._insert_alert(conn, None, {}, "[chart] could not read the chart")
    assert len(_outbox(conn)) == 1
    send = AsyncMock()
    tailer = OutboxTailer(bot_id="bot_x", conn=conn, owner_chat_id=42,
                          send_message_fn=send)
    asyncio.run(tailer._tick())
    send.assert_awaited_once()
    assert send.await_args.args == (42, "⚠️ [chart] could not read the chart")
    assert ids


def test_no_binding_queues_nothing_and_never_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty"))
    conn = connect(str(tmp_path / "x.db"))
    init_schema(conn)
    assert dispatch_alert_actions(conn, [_alert(conn), 999]) == 0
