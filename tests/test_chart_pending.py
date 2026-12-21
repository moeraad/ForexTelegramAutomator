"""Chart pending pass: "Gold sell limit" + a chart becomes a SELL LIMIT order."""
import json

from src import chart_attach, chart_pending
from src.telegram_format import render_action_notification
from src.validators import AlertAction
from tests.test_chart_attach import (  # noqa: F401  (fixture re-export)
    _actions, _ai, _market, _message, _naked_position, _open_instant,
    _process, conn,
)

# 2026-12-15 15:08 chart: "Gold sell limit", price 3690.30, entry 3703.26,
# SL 3716.47, unlabeled TP line ~3675, profit-box edge 3620.75.
CHART = {"readable": True, "side": "SELL", "entry_low": 3703.26,
         "entry_high": 3703.26, "sl": 3716.47, "tps": [3675.0, 3620.75],
         "estimated_tps": [3675.0], "note": "short position tool"}
MISSING = AlertAction(level="warning", text="[partial] missing entry, SL and TPs")


def _live(conn):
    _market(conn, bid=3690.1, ask=3690.4)


# ---- intent ---------------------------------------------------------------

def test_intent_reads_side_and_limit():
    assert chart_pending.parse_pending_intent("Gold sell limit") == "SELL"
    assert chart_pending.parse_pending_intent("GOLD BUY LIMIT 🔥") == "BUY"
    assert chart_pending.parse_pending_intent("ذهب بيع ليمت") == "SELL"


def test_intent_needs_limit_one_side_and_not_now():
    assert chart_pending.parse_pending_intent("Gold sell") is None
    assert chart_pending.parse_pending_intent("Gold sell now") is None
    assert chart_pending.parse_pending_intent("Gold sell limit now") is None
    assert chart_pending.parse_pending_intent("buy or sell limit") is None
    assert chart_pending.parse_pending_intent("Limit delete") is None
    assert chart_pending.parse_pending_intent("") is None


# ---- same message ---------------------------------------------------------

def test_limit_caption_with_chart_places_sell_limit(conn, tmp_path):
    _live(conn)
    ai = _ai(text_actions=[MISSING], chart=CHART)
    _process(conn, ai, tmp_path, 1, "Gold sell limit")
    rows = _actions(conn, "OPEN")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["side"], p["entry_low"], p["entry_high"], p["sl"], p["tps"]) == (
        "SELL", 3703.26, 3703.26, 3716.47, [3675.5, 3620.75])
    assert (p["pending"], p["pending_type"], p["comment"]) == (
        True, "limit", "from chart image")
    assert p["estimated_tps"] == [3675.5]
    assert p["tp_safety_margin"] == 0.5
    # The EA looks the key up as "tps": — the extra key must not shadow it.
    assert '"tps": [3675.5, 3620.75]' in rows[0]["payload_json"]
    # The reader was told this is a pending order, not an open trade.
    kw = ai._provider.interpret.call_args.kwargs
    assert "announced a pending order" in kw["system_prompt"]
    assert "SELL LIMIT" in kw["cached_prefix"]


def test_limit_caption_chart_side_mismatch_alerts(conn, tmp_path):
    _live(conn)
    ai = _ai(text_actions=[MISSING], chart={**CHART, "side": "BUY"})
    _process(conn, ai, tmp_path, 1, "Gold sell limit")
    assert _actions(conn, "OPEN") == []
    texts = [json.loads(r["payload_json"])["text"] for r in _actions(conn, "ALERT")]
    assert any("SELL LIMIT not placed" in t and "chart shows BUY" in t for t in texts)


def test_limit_caption_unreadable_chart_alerts(conn, tmp_path):
    _live(conn)
    ai = _ai(text_actions=[MISSING], chart={"readable": False, "note": "no levels"})
    _process(conn, ai, tmp_path, 1, "Gold sell limit")
    assert _actions(conn, "OPEN") == []
    texts = [json.loads(r["payload_json"])["text"] for r in _actions(conn, "ALERT")]
    assert any("not placed" in t and "unreadable" in t for t in texts)


def test_text_that_already_placed_order_skips_chart(conn, tmp_path):
    from src.validators import OpenAction
    _live(conn)
    ai = _ai(text_actions=[OpenAction(
        symbol="XAUUSD", side="SELL", entry_low=3703, entry_high=3703,
        sl=3716, tps=[3675], pending=True)], chart=CHART)
    _process(conn, ai, tmp_path, 1, "Gold sell limit 3703 sl 3716 tp 3675")
    ai._provider.interpret.assert_not_called()
    assert len(_actions(conn, "OPEN")) == 1


def test_sell_now_with_chart_still_goes_to_instant_path(conn, tmp_path):
    """No instant trade waiting (e.g. it failed): "now" is never a limit."""
    _live(conn)
    ai = _ai(text_actions=[], chart=CHART)
    _process(conn, ai, tmp_path, 1, "Gold sell now")
    ai._provider.interpret.assert_not_called()
    assert _actions(conn, "OPEN") == []


# ---- chart after the text -------------------------------------------------

def test_chart_after_limit_text_places_order(conn, tmp_path):
    _live(conn)
    _process(conn, _ai(text_actions=[MISSING]), tmp_path, 1, "Gold sell limit",
             image=None)
    assert _actions(conn, "OPEN") == []
    ai = _ai(text_actions=[], chart=CHART)
    _process(conn, ai, tmp_path, 2, "")
    rows = _actions(conn, "OPEN")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["side"], p["sl"], p["pending"]) == ("SELL", 3716.47, True)


def test_second_chart_after_limit_does_not_place_twice(conn, tmp_path):
    _live(conn)
    _process(conn, _ai(text_actions=[MISSING]), tmp_path, 1, "Gold sell limit",
             image=None)
    _process(conn, _ai(chart=CHART), tmp_path, 2, "")
    ai = _ai(chart=CHART)
    _process(conn, ai, tmp_path, 3, "")
    ai._provider.interpret.assert_not_called()
    assert len(_actions(conn, "OPEN")) == 1


def test_chart_without_any_limit_text_does_nothing(conn, tmp_path):
    _live(conn)
    _process(conn, _ai(), tmp_path, 1, "Gold looks weak today", image=None)
    ai = _ai(chart=CHART)
    _process(conn, ai, tmp_path, 2, "")
    ai._provider.interpret.assert_not_called()
    assert _actions(conn, "OPEN") == []


def test_chart_long_after_limit_text_does_nothing(conn, tmp_path):
    _live(conn)
    mid = _message(conn, tg_id=1, text="Gold sell limit")
    conn.execute(
        "UPDATE messages SET received_at=datetime('now','-2 hours') WHERE id=?", (mid,),
    )
    ai = _ai(chart=CHART)
    _process(conn, ai, tmp_path, 2, "")
    ai._provider.interpret.assert_not_called()


def test_instant_trade_waiting_takes_priority(conn, tmp_path):
    """A waiting "sell now" trade gets the chart as ATTACH_SIGNAL, not a limit."""
    _live(conn)
    _message(conn, tg_id=1, text="Gold sell limit")
    aid = _open_instant(conn, _message(conn, tg_id=2, text="Gold sell now"))
    _naked_position(conn, aid, entry=3703.0, sl=0.0)
    _process(conn, _ai(chart=CHART), tmp_path, 3, "")
    assert len(_actions(conn, "ATTACH_SIGNAL")) == 1
    assert _actions(conn, "OPEN") == []


# ---- safety checks ----------------------------------------------------------

def _check(chart=CHART, quote=(3690.1, 3690.4)):
    return chart_pending.check_pending(
        chart_attach.parse_reading(json.dumps(chart)), side="SELL", quote=quote,
    )


def test_check_accepts_chart():
    assert _check() == (True, "")


def test_check_rejects_sl_already_crossed():
    ok, reason = _check(quote=(3717.0, 3717.3))
    assert not ok and "at or below the live ask" in reason


def test_check_rejects_misread_entry_far_from_price():
    ok, reason = _check({**CHART, "entry_low": 3783.26, "entry_high": 3783.26,
                         "sl": 3796.47})
    assert not ok and "likely misread" in reason


def test_check_stale_price_keeps_geometry_only():
    assert _check(quote=None) == (True, "")
    ok, _ = _check({**CHART, "sl": 3700.0}, quote=None)
    assert not ok


def test_no_order_while_a_position_is_open(conn, tmp_path):
    _live(conn)
    aid = _open_instant(conn, _message(conn, tg_id=9, text="x"))
    _naked_position(conn, aid, naked=0, ticket=77)
    ai = _ai(text_actions=[MISSING], chart=CHART)
    _process(conn, ai, tmp_path, 1, "Gold sell limit")
    assert _actions(conn, "OPEN") == []
    texts = [json.loads(r["payload_json"])["text"] for r in _actions(conn, "ALERT")]
    assert any("a position is already open" in t for t in texts)


def test_disabled_setting_skips_limit_chart(conn, tmp_path):
    from src.db import set_setting
    set_setting(conn, "chart_attach_enabled", "0")
    ai = _ai(text_actions=[MISSING], chart=CHART)
    _process(conn, ai, tmp_path, 1, "Gold sell limit")
    ai._provider.interpret.assert_not_called()


# ---- bot message ------------------------------------------------------------

def test_notification_says_limit_read_from_chart():
    payload = {"side": "SELL", "symbol": "XAUUSD", "entry_low": 3703.26,
               "entry_high": 3703.26, "sl": 3716.47, "tps": [3675.0, 3620.75],
               "estimated_tps": [3675.0], "comment": "from chart image",
               "pending": True, "pending_type": "limit"}
    text = render_action_notification(5, "OPEN", payload, "Gold sell limit", 0)
    assert "LIMIT order levels read from the chart image" in text
    assert "TPs:   ~3675.0 / 3620.75" in text
