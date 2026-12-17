"""Deterministic channel rules: same-side repeat entry, target replies.

Replays the 2026-12-16 sequence (tg 6792-6794): an instant BUY, a
"Target 3650" reply, then a chart with "gold buy now / Use double lots".
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import channel_rules, chart_attach
from src.orchestrator import process_message
from tests.test_chart_attach import (
    IMG, _actions, _ai, _market, _message, _naked_position, _open_instant,
)

BUY_CHART = {"readable": True, "side": "BUY", "entry_low": 4848,
             "entry_high": 4848, "sl": 4840, "tps": [4884],
             "note": "long position tool"}


@pytest.fixture
def conn(tmp_path):
    from src.db import connect, init_schema
    c = connect(str(tmp_path / "c.db"))
    init_schema(c)
    yield c
    c.close()


def _process(conn, ai, tmp_path, tg_id, text, image=None, reply_to=None):
    return process_message(
        conn, ai, tg_message_id=tg_id, chat_id=42, sender="ch", text=text,
        ai_log_path=tmp_path / "ai.jsonl", auto_execute_delay_sec=0,
        image_bytes=image, has_image=image is not None,
        chart_attach_background=False, reply_to_tg_message_id=reply_to,
    )


def _naked_buy(conn, tg_id=1, created_at=None):
    aid = _open_instant(conn, _message(conn, tg_id=tg_id, text="gold buy now"),
                        side="BUY", created_at=created_at)
    _naked_position(conn, aid, side="BUY", entry=4850.0, sl=0.0)
    return aid


# ---- same-side repeat entry ----------------------------------------------

def test_repeat_buy_now_with_chart_attaches_instead_of_reinforce(conn, tmp_path):
    _market(conn)
    _naked_buy(conn)
    ai = _ai(chart=BUY_CHART)
    ids = _process(conn, ai, tmp_path, 3, "gold buy now\n\nUse double lots",
                   image=IMG)
    assert ids == []
    assert _actions(conn, "REINFORCE") == []
    ai.call.assert_not_called()  # no interpreter call for the text
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert p["sl"] == 4840 and p["tps"] == [4884]


def test_repeat_buy_now_text_only_does_nothing(conn, tmp_path):
    _market(conn)
    _naked_buy(conn)
    ai = _ai()
    assert _process(conn, ai, tmp_path, 3, "Again gold buy now\n\nUse double lots") == []
    ai.call.assert_not_called()
    assert conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 1


def test_buy_now_with_no_position_is_left_to_the_pipeline(conn):
    assert channel_rules.same_side_repeat_entry(
        conn, "Again gold buy now\n\nUse double lots", symbol="XAUUSD") is None


def test_opposite_side_is_left_to_the_pipeline(conn):
    _naked_buy(conn)
    assert channel_rules.same_side_repeat_entry(
        conn, "Gold sell now\n\nUse double lots", symbol="XAUUSD") is None


def test_structured_signal_is_left_to_the_pipeline(conn):
    _naked_buy(conn)
    assert channel_rules.same_side_repeat_entry(
        conn, "Gold buy now 4850 4845\nSl 4840\nTp 4870", symbol="XAUUSD") is None


def test_in_flight_instant_counts_as_open(conn):
    _open_instant(conn, _message(conn, tg_id=1), side="BUY", status="pending")
    r = channel_rules.same_side_repeat_entry(conn, "gold buy now", symbol="XAUUSD")
    assert r is not None and r.actions == []


# ---- target update on a reply ----------------------------------------------

def test_target_reply_sets_tp(conn, tmp_path):
    _market(conn)
    _naked_buy(conn, tg_id=1)
    ai = _ai()
    ids = _process(conn, ai, tmp_path, 2, "120pip profit running 😇\n\nTarget 4884",
                   reply_to=1)
    assert len(ids) == 1
    ai.call.assert_not_called()
    row = _actions(conn, "MODIFY_TPS")[0]
    assert json.loads(row["payload_json"])["tps"] == [4884.0]


@pytest.mark.parametrize("text", [
    "Allahamdulila target hit 🎯 350pip profit",
    "Gold Next Target 4900",
    "Target 4820",              # behind the price for a BUY
    "Target 4870 and 4890",     # two prices: let the AI decide
    "New sl 4845\nTarget 4884",
])
def test_target_reply_vetoes(conn, text):
    _market(conn)
    _naked_buy(conn, tg_id=1)
    assert channel_rules.target_update_on_reply(
        conn, text, chat_id=42, reply_to_tg_message_id=1, symbol="XAUUSD",
    ) is None


def test_target_without_reply_is_left_to_the_ai(conn):
    _market(conn)
    _naked_buy(conn, tg_id=1)
    assert channel_rules.target_update_on_reply(
        conn, "Target 4884", chat_id=42, reply_to_tg_message_id=None,
        symbol="XAUUSD") is None


def test_target_reply_to_a_closed_trade_is_ignored(conn):
    _market(conn)
    _naked_buy(conn, tg_id=1)
    conn.execute("UPDATE positions SET status='closed'")
    assert channel_rules.target_update_on_reply(
        conn, "Target 4884", chat_id=42, reply_to_tg_message_id=1,
        symbol="XAUUSD") is None


# ---- chart window ----------------------------------------------------------

def test_old_naked_trade_still_waits_for_levels(conn):
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    _naked_buy(conn, created_at=old)
    assert chart_attach.find_awaiting_trade(
        conn, symbol="XAUUSD", window_min=30) is not None


def test_old_instant_with_no_position_does_not_wait(conn):
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    _open_instant(conn, _message(conn), side="BUY", status="sent", created_at=old)
    assert chart_attach.find_awaiting_trade(
        conn, symbol="XAUUSD", window_min=30) is None
