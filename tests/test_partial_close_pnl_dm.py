"""Partial closes tell the operator how much they made (2026-12-15)."""
import json

from fastapi.testclient import TestClient

from src.api import build_app
from src.db import connect, init_schema
from src.telegram_format import render_action_terminal, render_staged_partial
from tests.test_api import _open_position
from tests.test_notification_dispatcher import _basic_config, _write_cfg


def _setup(monkeypatch, tmp_path):
    appdata = tmp_path / "appdata"
    monkeypatch.setenv("APPDATA", str(appdata))
    db = tmp_path / "api.db"
    conn = connect(str(db))
    init_schema(conn)
    _write_cfg(appdata, _basic_config(db, bot_id="bot_x"))
    return conn


def _alerts(conn):
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT event_payload FROM bot_outbox WHERE event_type='alert'")]


def test_channel_close_half_message_shows_the_profit():
    t = render_action_terminal(143, "CLOSE_PARTIAL", "executed", {"fraction": 0.5},
                               "closed=0.49 vol=0.98->0.49 pnl=182.16")
    assert t == ("✅ #143 CLOSE_PARTIAL executed — closed 0.49 of 0.98 lots "
                 "· 💰 P/L +$182.16 · 0.49 left")


def test_staged_tp_partial_is_dmed_with_profit(monkeypatch, tmp_path):
    conn = _setup(monkeypatch, tmp_path)
    _open_position(conn, 5001, volume=0.92, side="SELL", entry=3703.37)
    r = TestClient(build_app(conn)).post(
        "/positions/5001/update",
        json={"volume": 0.69, "sl": 3703.37, "realized_pnl_delta": 45.10})
    assert r.status_code == 200
    [a] = _alerts(conn)
    assert a["level"] == "partial"
    assert "closed 0.23 of 0.92 lots · 💰 P/L +$45.10 · 0.69 left" in a["text"]
    assert "SL → 3703.37" in a["text"]


def test_channel_partial_in_flight_is_not_doubled(monkeypatch, tmp_path):
    conn = _setup(monkeypatch, tmp_path)
    _open_position(conn, 5002, volume=0.98)
    conn.execute("INSERT INTO actions(action_type, payload_json, status) "
                 "VALUES('CLOSE_PARTIAL', '{\"fraction\":0.5}', 'claimed')")
    TestClient(build_app(conn)).post(
        "/positions/5002/update", json={"volume": 0.49, "realized_pnl_delta": 182.16})
    assert _alerts(conn) == []


def test_sl_only_update_sends_nothing(monkeypatch, tmp_path):
    conn = _setup(monkeypatch, tmp_path)
    _open_position(conn, 5003, volume=0.5)
    TestClient(build_app(conn)).post("/positions/5003/update", json={"sl": 4860.0})
    assert _alerts(conn) == []


def test_render_staged_partial_loss():
    t = render_staged_partial(ticket=1, side="BUY", symbol="XAUUSD", closed=0.25,
                              original_volume=1.0, remaining=0.75, pnl=-3.5,
                              new_sl=None, partial_no=1)
    assert "🔻 P/L −$3.50" in t and "SL →" not in t
