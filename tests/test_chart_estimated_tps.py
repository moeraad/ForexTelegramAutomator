"""Chart reader: TP lines with no printed price are estimated from the axis."""
import json

from src import chart_attach
from src.telegram_format import render_action_notification, render_action_terminal
from tests.test_chart_attach import (  # noqa: F401  (fixture re-export)
    _actions, _ai, _market, _message, _naked_position, _open_instant, _run, conn,
)

# 2026-12-15 chart: SELL entry 3709.94, SL 3724.17, an unlabeled "TP" line
# at ~3676.5, and the profit box's labeled far edge at 3616.03.
CHART = {"readable": True, "side": "SELL", "entry_low": 3709.94,
         "entry_high": 3709.94, "sl": 3724.17, "tps": [3676.5, 3616.03],
         "estimated_tps": [3676.5], "note": "TP line unlabeled"}


def test_prompt_allows_estimating_tps_but_not_entry_or_sl():
    p = chart_attach.CHART_READER_PROMPT
    assert "ENTRY and STOP LOSS must come from a printed price" in p
    assert "MAY be estimated from the right price axis" in p
    assert '"estimated_tps"' in p


def test_parse_keeps_estimates_that_are_reported_tps():
    r = chart_attach.parse_reading(json.dumps(CHART))
    assert r.tps == [3676.5, 3616.03]
    assert r.estimated_tps == [3676.5]


def test_parse_drops_estimates_not_among_tps():
    r = chart_attach.parse_reading(json.dumps({**CHART, "estimated_tps": [3650]}))
    assert r.estimated_tps == []


def test_parse_without_estimates_field():
    d = {k: v for k, v in CHART.items() if k != "estimated_tps"}
    assert chart_attach.parse_reading(json.dumps(d)).estimated_tps == []


def test_describe_marks_estimated_tp():
    text = chart_attach._describe(chart_attach.parse_reading(json.dumps(CHART)))
    assert "TP ~3676.5/3616.03" in text and "estimated" in text


def test_run_attaches_estimated_tp_line(conn):
    _market(conn, bid=3708.5, ask=3708.8)
    mid = _message(conn)
    aid = _open_instant(conn, mid, side="SELL")
    _naked_position(conn, aid, side="SELL", entry=3708.61, sl=0.0)
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart=CHART), awaiting, mid)
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["sl"], p["tps"], p["estimated_tps"]) == (
        3724.17, [3676.5, 3616.03], [3676.5])
    # The EA looks the key up as "tps": — the extra key must not shadow it.
    assert '"tps": [3676.5, 3616.03]' in rows[0]["payload_json"]
    assert _actions(conn, "ALERT") == []


def test_estimated_tp_still_must_be_beyond_entry():
    ok, reason = chart_attach.check_reading(
        chart_attach.parse_reading(json.dumps(
            {**CHART, "tps": [3712.0, 3616.03], "estimated_tps": [3712.0]})),
        side="SELL", fill=3708.61, quote=(3708.5, 3708.8), max_entry_gap=10.0,
    )
    assert not ok and "TPs" in reason


PAYLOAD = {"side": "SELL", "symbol": "XAUUSD", "entry_low": 3709.94,
           "entry_high": 3709.94, "sl": 3724.17, "tps": [3676.5, 3616.03],
           "estimated_tps": [3676.5], "comment": "from chart image"}


def test_notification_marks_estimated_tp():
    text = render_action_notification(9, "ATTACH_SIGNAL", PAYLOAD, "", 0)
    assert "TPs:   ~3676.5 / 3616.03" in text
    assert "estimated from the chart's price axis" in text


def test_terminal_message_marks_estimated_tp():
    text = render_action_terminal(9, "ATTACH_SIGNAL", "executed", PAYLOAD, "")
    assert "TP ~3676.5 / 3616.03" in text and "estimated" in text


def test_terminal_message_unchanged_without_estimates():
    p = {k: v for k, v in PAYLOAD.items() if k != "estimated_tps"}
    text = render_action_terminal(9, "ATTACH_SIGNAL", "executed", p, "")
    assert "~" not in text and "estimated" not in text


def test_prompt_makes_a_drawn_tp_line_the_only_tp():
    p = chart_attach.CHART_READER_PROMPT
    assert "those marked lines are the ONLY take-profit levels" in p
    assert "far" in p and "edge is then NOT a take profit" in p


def test_run_attaches_a_single_estimated_tp(conn):
    # 2026-12-16 chart: SELL 3667.54, SL 3681.52, unlabeled TP line ~3641.5;
    # the box edge 3583.24 is not a TP.
    chart = {"readable": True, "side": "SELL", "entry_low": 3667.54,
             "entry_high": 3667.54, "sl": 3681.52, "tps": [3641.5],
             "estimated_tps": [3641.5], "note": "TP line only"}
    _market(conn, bid=3667.0, ask=3667.3)
    mid = _message(conn)
    aid = _open_instant(conn, mid, side="SELL")
    _naked_position(conn, aid, side="SELL", entry=3667.29, sl=0.0)
    awaiting = chart_attach.find_awaiting_trade(conn, symbol="XAUUSD", window_min=30)
    _run(conn, _ai(chart=chart), awaiting, mid)
    rows = _actions(conn, "ATTACH_SIGNAL")
    assert len(rows) == 1
    p = json.loads(rows[0]["payload_json"])
    assert (p["sl"], p["tps"], p["estimated_tps"]) == (3681.52, [3641.5], [3641.5])
