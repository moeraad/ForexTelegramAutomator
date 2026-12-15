"""Chart attach: read SL/TPs from a chart image for a naked OPEN_INSTANT."""
import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import chart_attach
from src.ai import AICallResult
from src.db import connect, init_schema, set_setting
from src.llm_provider import LLMCallResult
from src.orchestrator import process_message
from src.validators import AIResponse, AttachSignalAction, OpenInstantAction

IMG = b"\xff\xd8fake-jpeg"
USAGE = {"input_tokens": 1, "output_tokens": 1,
         "cache_read_tokens": 0, "cache_creation_tokens": 0}

# A SELL opened at 4850 with an emergency SL at 4862.
GOOD_SELL = {"readable": True, "side": "SELL", "entry_low": 4849,
             "entry_high": 4852, "sl": 4860, "tps": [4840, 4830],
             "note": "short position tool"}


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "c.db"))
    init_schema(c)
    yield c
    c.close()


def _ai(text_actions=(), chart=GOOD_SELL):
    ai = MagicMock()
    ai._thinking_enabled = False
    ai._thinking_budget = 0
    ai.call.return_value = AICallResult(
        response=AIResponse(actions=list(text_actions), reasoning=""),
        raw_text="{}", usage=USAGE, latency_ms=5,
    )
    ai._provider.interpret.return_value = LLMCallResult(
        raw_text=json.dumps(chart), usage=USAGE, latency_ms=7,
    )
    return ai


def _market(conn, bid=4849.8, ask=4850.2, age_sec=0):
    at = (datetime.now(timezone.utc) - timedelta(seconds=age_sec)).isoformat()
    set_setting(conn, "market_XAUUSD_bid", str(bid))
    set_setting(conn, "market_XAUUSD_ask", str(ask))
    set_setting(conn, "market_XAUUSD_at", at)


def _message(conn, tg_id=1, text="sell now"):
    cur = conn.execute(
        "INSERT INTO messages(tg_message_id, chat_id, sender, text) VALUES(?,?,?,?)",
        (tg_id, 42, "ch", text),
    )
    return cur.lastrowid


def _open_instant(conn, msg_id, side="SELL", status="executed", created_at=None):
    payload = json.dumps({"symbol": "XAUUSD", "side": side, "comment": ""})
    if created_at is None:
        cur = conn.execute(
            "INSERT INTO actions(source_msg_id, action_type, payload_json, status) "
            "VALUES(?, 'OPEN_INSTANT', ?, ?)", (msg_id, payload, status),
        )
    else:
        cur = conn.execute(
            "INSERT INTO actions(source_msg_id, action_type, payload_json, status, "
            "created_at) VALUES(?, 'OPEN_INSTANT', ?, ?, ?)",
            (msg_id, payload, status, created_at),
        )
    return cur.lastrowid


def _naked_position(conn, action_id, side="SELL", entry=4850.0, sl=4862.0,
                    naked=1, ticket=1001):
    conn.execute(
        "INSERT INTO positions(action_id, mt5_ticket, symbol, side, volume, "
        "original_volume, entry_price, sl, status, is_naked) "
        "VALUES(?,?,?,?,?,?,?,?, 'open', ?)",
        (action_id, ticket, "XAUUSD", side, 0.05, 0.05, entry, sl, naked),
    )


def _actions(conn, action_type):
    return conn.execute(
        "SELECT * FROM actions WHERE action_type=? ORDER BY id", (action_type,),
    ).fetchall()


# ---- check_reading -------------------------------------------------------

def _check(reading_dict=GOOD_SELL, **kw):
    args = dict(side="SELL", fill=4850.0,
                quote=(4849.8, 4850.2), max_entry_gap=10.0)
    args.update(kw)
    return chart_attach.check_reading(
        chart_attach.parse_reading(json.dumps(reading_dict)), **args,
    )


def test_check_accepts_good_sell():
    assert _check() == (True, "")


def test_check_rejects_side_mismatch():
    ok, reason = _check(side="BUY")
    assert not ok and "chart shows SELL" in reason


def test_check_rejects_unreadable():
    ok, reason = _check({"readable": False, "note": "not a chart"})
    assert not ok and "unreadable" in reason


def test_check_rejects_sl_on_wrong_side_of_entry():
    ok, reason = _check({**GOOD_SELL, "sl": 4845})
    assert not ok and "not above the entry" in reason


def test_check_rejects_tp_above_entry_for_sell():
    ok, reason = _check({**GOOD_SELL, "tps": [4840, 4855]})
    assert not ok and "TPs" in reason


def test_check_stale_market_skips_only_the_live_price_check():
    # Operator decision 2026-12-15: a stale heartbeat must not drop a good
    # chart; the EA refuses an SL past the price itself.
    assert _check(quote=None) == (True, "")


def test_check_stale_market_still_checks_geometry_and_gap():
    ok, reason = _check({**GOOD_SELL, "sl": 4845}, quote=None)
    assert not ok and "not above the entry" in reason
    ok, reason = _check({**GOOD_SELL, "entry_low": 4900, "entry_high": 4902, "sl": 4920},
                        quote=None)
    assert not ok and "likely misread" in reason


def test_check_rejects_sl_through_live_price():
    # Price has spiked to 4861: the chart SL 4860 would stop out at once.
    ok, reason = _check(quote=(4860.8, 4861.2))
    assert not ok and "live ask" in reason


def test_check_rejects_misread_entry_far_from_fill():
    # 4580 read instead of 4850.
    misread = {**GOOD_SELL, "entry_low": 4580, "entry_high": 4582,
               "sl": 4590, "tps": [4570]}
    ok, reason = _check(misread, quote=(4500.0, 4500.4))
    assert not ok and "likely misread" in reason


def test_check_accepts_sl_far_wider_than_emergency_sl():
    # Operator decision: follow the chart's SL whatever it risks. The
    # live case: emergency SL $1 from the fill, channel SL ~$10.
    assert _check({**GOOD_SELL, "sl": 4875}) == (True, "")


def test_check_buy_mirror():
    buy = {"readable": True, "side": "BUY", "entry_low": 4848,
           "entry_high": 4851, "sl": 4840, "tps": [4860, 4870]}
    assert _check(buy, side="BUY") == (True, "")


def test_parse_reading_orders_zone_and_caps_tps():
    r = chart_attach.parse_reading(
        'here: {"readable": true, "side": "sell", "entry_low": 4852, '
        '"entry_high": 4849, "sl": 4860, "tps": [1, 2, 3, 4]}'
    )
    assert (r.side, r.entry_low, r.entry_high, r.tps) == ("SELL", 4849, 4852, [1, 2, 3])


# ---- find_awaiting_trade --------------------------------------------------

def test_awaiting_none_without_open_instant(conn):
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30) is None


def test_awaiting_found_while_in_flight(conn):
    aid = _open_instant(conn, _message(conn), status="pending")
    got = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    assert got is not None and got.action_id == aid and got.side == "SELL"


def test_awaiting_found_while_naked(conn):
    aid = _open_instant(conn, _message(conn))
    _naked_position(conn, aid)
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)


def test_awaiting_none_once_levels_attached(conn):
    aid = _open_instant(conn, _message(conn))
    _naked_position(conn, aid, naked=0)
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30) is None


def test_awaiting_none_when_attach_already_queued(conn):
    mid = _message(conn)
    _open_instant(conn, mid)
    conn.execute(
        "INSERT INTO actions(source_msg_id, action_type, payload_json, status) "
        "VALUES(?, 'ATTACH_SIGNAL', '{}', 'pending')", (mid,),
    )
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30) is None


def test_awaiting_none_when_open_instant_failed(conn):
    _open_instant(conn, _message(conn), status="failed")
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30) is None


def test_awaiting_none_outside_window(conn):
    old = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M:%S")
    _open_instant(conn, _message(conn), created_at=old)
    assert chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30) is None


# ---- run ------------------------------------------------------------------

def _run(conn, ai, awaiting, msg_id, sleep=lambda s: None):
    return chart_attach.run(
        conn=conn, ai=ai, awaiting=awaiting, msg_id=msg_id, text="",
        image_bytes=IMG, auto_execute_delay_sec=0,
        ai_log_path=conn.execute("PRAGMA database_list").fetchone()["file"] + ".jsonl",
        log_tags={}, sleep=sleep,
    )


def test_run_waits_for_position_then_attaches(conn):
    _market(conn)
    mid = _message(conn)
    aid = _open_instant(conn, mid, status="sent")
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    calls = []

    def fake_sleep(_s):
        calls.append(1)
        _naked_position(conn, aid)  # the EA opened the trade meanwhile

    ids = _run(conn, _ai(), awaiting, mid, sleep=fake_sleep)
    assert calls == [1]
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert [r["id"] for r in rows] == ids
    p = json.loads(rows[0]["payload_json"])
    assert (p["side"], p["sl"], p["tps"], p["comment"]) == (
        "SELL", 4860, [4840, 4830], "from chart image")
    assert rows[0]["status"] == "sent"


def test_run_attaches_live_case_wide_chart_sl(conn):
    """2026-12-14 ch_hadi_vip: BUY opened ~3681 with a $1 emergency SL; the
    chart's SL 3671.23 was rejected by the old risk cap. It must attach."""
    _market(conn, bid=3681.0, ask=3681.3)
    mid = _message(conn)
    aid = _open_instant(conn, mid, side="BUY")
    _naked_position(conn, aid, side="BUY", entry=3681.14, sl=3680.14)
    chart = {"readable": True, "side": "BUY", "entry_low": 3680.69,
             "entry_high": 3680.99, "sl": 3671.23, "tps": [3747.68]}
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart=chart), awaiting, mid)
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["sl"], p["tps"]) == (3671.23, [3747.68])
    assert _actions(conn, "ALERT") == []


def test_run_attaches_live_case_with_stale_price(conn):
    """2026-12-15 ch_hadi_vip: SELL opened 3703.37 with no SL; the chart
    (SL 3720.27, TP 3629.57) was dropped because the price was stale."""
    _market(conn, bid=3703.2, ask=3703.5, age_sec=300)
    mid = _message(conn)
    aid = _open_instant(conn, mid, side="SELL")
    _naked_position(conn, aid, side="SELL", entry=3703.37, sl=0.0)
    chart = {"readable": True, "side": "SELL", "entry_low": 3707.19,
             "entry_high": 3707.19, "sl": 3720.27, "tps": [3629.57]}
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart=chart), awaiting, mid)
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["sl"], p["tps"]) == (3720.27, [3629.57])
    assert _actions(conn, "ALERT") == []


def test_run_rejected_reading_alerts_and_keeps_emergency_sl(conn):
    _market(conn)
    mid = _message(conn)
    aid = _open_instant(conn, mid)
    _naked_position(conn, aid)
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart={**GOOD_SELL, "side": "BUY"}), awaiting, mid)
    assert _actions(conn, "ATTACH_SIGNAL") == []
    alert = json.loads(_actions(conn, "ALERT")[0]["payload_json"])
    assert "not attached" in alert["text"]
    assert "Emergency SL 4862 stays in place" in alert["text"]


def test_run_rejected_reading_warns_when_trade_has_no_sl(conn):
    # EA default InstantEmergencySlDollars=-1 opens the trade with sl=0.
    _market(conn)
    mid = _message(conn)
    aid = _open_instant(conn, mid)
    _naked_position(conn, aid, sl=0.0)
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart={**GOOD_SELL, "side": "BUY"}), awaiting, mid)
    alert = json.loads(_actions(conn, "ALERT")[0]["payload_json"])
    assert "NO SL" in alert["text"]


def test_run_attaches_when_trade_has_no_sl(conn):
    _market(conn)
    mid = _message(conn)
    aid = _open_instant(conn, mid)
    _naked_position(conn, aid, sl=0.0)
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(), awaiting, mid)
    assert len(_actions(conn, "ATTACH_SIGNAL")) == 1


def test_run_stops_when_open_instant_fails(conn):
    _market(conn)
    mid = _message(conn)
    aid = _open_instant(conn, mid, status="sent")
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)

    def fake_sleep(_s):
        conn.execute("UPDATE actions SET status='failed' WHERE id=?", (aid,))

    assert _run(conn, _ai(), awaiting, mid, sleep=fake_sleep) == []
    assert _actions(conn, "ATTACH_SIGNAL") == []


def test_run_alerts_when_trade_never_opens(conn):
    _market(conn)
    set_setting(conn, "chart_attach_wait_sec", "0")
    mid = _message(conn)
    _open_instant(conn, mid, status="sent")
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(), awaiting, mid)
    alert = json.loads(_actions(conn, "ALERT")[0]["payload_json"])
    assert "did not open" in alert["text"]


def test_run_provider_error_alerts(conn):
    mid = _message(conn)
    aid = _open_instant(conn, mid)
    _naked_position(conn, aid)
    ai = _ai()
    ai._provider.interpret.side_effect = RuntimeError("boom")
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, ai, awaiting, mid)
    alert = json.loads(_actions(conn, "ALERT")[0]["payload_json"])
    assert "could not read the chart" in alert["text"]


# ---- through process_message ---------------------------------------------

def _process(conn, ai, tmp_path, tg_id, text, image=IMG):
    return process_message(
        conn, ai, tg_message_id=tg_id, chat_id=42, sender="ch", text=text,
        ai_log_path=tmp_path / "ai.jsonl", auto_execute_delay_sec=0,
        image_bytes=image, has_image=image is not None,
        chart_attach_background=False,
    )


def test_image_after_sell_now_attaches(conn, tmp_path):
    _market(conn)
    aid = _open_instant(conn, _message(conn, tg_id=1))
    _naked_position(conn, aid)
    _process(conn, _ai(), tmp_path, 2, "")
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    assert json.loads(rows[0]["payload_json"])["sl"] == 4860


def test_sell_now_with_image_in_same_message(conn, tmp_path, monkeypatch):
    _market(conn)
    ai = _ai(text_actions=[OpenInstantAction(symbol="XAUUSD", side="SELL")])
    real = chart_attach.naked_position_for
    state = {"calls": 0}

    def naked_after_first_poll(c, action_id):
        state["calls"] += 1
        if state["calls"] == 2:  # the EA fills while we wait
            _naked_position(c, action_id)
        return real(c, action_id)

    monkeypatch.setattr(chart_attach, "naked_position_for", naked_after_first_poll)
    monkeypatch.setattr(chart_attach.time, "sleep", lambda s: None)
    ids = _process(conn, ai, tmp_path, 1, "sell now")
    open_instant = _actions(conn, "OPEN_INSTANT")
    assert [r["id"] for r in open_instant] == ids  # trade queued first
    attach = _actions(conn, "ATTACH_SIGNAL")
    assert len(attach) == 1 and attach[0]["id"] > open_instant[0]["id"]


def test_text_with_full_levels_skips_chart(conn, tmp_path):
    _market(conn)
    aid = _open_instant(conn, _message(conn, tg_id=1))
    _naked_position(conn, aid)
    ai = _ai(text_actions=[AttachSignalAction(
        symbol="XAUUSD", side="SELL", entry_low=4849, entry_high=4852,
        sl=4860, tps=[4840])])
    _process(conn, ai, tmp_path, 2, "sell 4849-4852 sl 4860 tp 4840")
    ai._provider.interpret.assert_not_called()
    assert len(_actions(conn, "ATTACH_SIGNAL")) == 1


def test_image_without_waiting_trade_does_nothing(conn, tmp_path):
    ai = _ai()
    _process(conn, ai, tmp_path, 1, "")
    ai._provider.interpret.assert_not_called()
    assert _actions(conn, "ATTACH_SIGNAL") == []


def test_disabled_setting_skips_chart(conn, tmp_path):
    set_setting(conn, "chart_attach_enabled", "0")
    aid = _open_instant(conn, _message(conn, tg_id=1))
    _naked_position(conn, aid)
    ai = _ai()
    _process(conn, ai, tmp_path, 2, "")
    ai._provider.interpret.assert_not_called()


def test_redelivered_message_does_not_rerun_chart(conn, tmp_path):
    _market(conn)
    aid = _open_instant(conn, _message(conn, tg_id=1))
    _naked_position(conn, aid)
    _message(conn, tg_id=2, text="")  # already processed once
    ai = _ai()
    _process(conn, ai, tmp_path, 2, "")
    ai._provider.interpret.assert_not_called()


# ---- listener helpers ------------------------------------------------------

def _tg_msg(id_, text="", photo=False, data=b"img"):
    async def download_media(_kind):
        return data
    return SimpleNamespace(
        id=id_, message=text, photo=object() if photo else None, media=None,
        download_media=download_media,
    )


def test_album_parts_merges_caption_and_photo():
    from src.shared_listener import _album_parts
    photo = _tg_msg(10, photo=True)
    caption = _tg_msg(11, text="sell now")
    lead, text, ph = _album_parts([photo, caption])
    assert (lead.id, text, ph.id) == (11, "sell now", 10)


def test_album_parts_photo_only():
    from src.shared_listener import _album_parts
    lead, text, ph = _album_parts([_tg_msg(10, photo=True), _tg_msg(11, photo=True)])
    assert (lead.id, text, ph.id) == (10, "", 10)


def test_download_photo_b64():
    from src.shared_listener import _download_photo_b64
    got = asyncio.run(_download_photo_b64(_tg_msg(1, photo=True, data=b"abc")))
    assert base64.b64decode(got) == b"abc"
    assert asyncio.run(_download_photo_b64(_tg_msg(2))) is None


def test_download_photo_b64_swallows_errors():
    from src.shared_listener import _download_photo_b64

    async def broken(_kind):
        raise OSError("network")
    msg = SimpleNamespace(id=3, message="", photo=object(), media=None,
                          download_media=broken)
    assert asyncio.run(_download_photo_b64(msg)) is None


def test_attach_notification_marks_chart_source():
    from src.telegram_format import render_action_notification
    text = render_action_notification(
        7, "ATTACH_SIGNAL",
        {"side": "SELL", "symbol": "XAUUSD", "entry_low": 4849, "entry_high": 4852,
         "sl": 4860, "tps": [4840], "comment": "from chart image"},
        "sell now", 0,
    )
    assert "read from the chart image" in text and "SL:    4860" in text


def test_skip_logs_why_when_instant_trade_already_closed(conn, tmp_path, caplog):
    # Live case 2026-12-14: the emergency SL closed the SELL before the
    # chart arrived; the skip used to be silent.
    aid = _open_instant(conn, _message(conn, tg_id=1))
    _naked_position(conn, aid)
    conn.execute(
        "UPDATE positions SET status='closed', close_reason='sl' WHERE action_id=?",
        (aid,),
    )
    ai = _ai()
    with caplog.at_level("INFO", logger="src.chart_attach"):
        _process(conn, ai, tmp_path, 2, "")
    ai._provider.interpret.assert_not_called()
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "chart_attach skip" in msg
    assert "status=closed" in msg and "close_reason=sl" in msg
