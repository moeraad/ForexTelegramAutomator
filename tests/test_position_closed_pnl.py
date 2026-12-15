"""The close DM shows the trade's profit/loss (2026-12-15: it never did)."""
import asyncio
from unittest.mock import AsyncMock

from src.bot_outbox_tailer import OutboxTailer
from src.db import connect, init_schema
from src.telegram_format import render_position_closed

BASE = dict(ticket=2557132020, side="SELL", symbol="XAUUSD", volume=0.92,
            original_volume=0.92, entry=3703.37, sl=3712.56, tp=3701.36,
            closed_at="2026-12-15T05:30:06+00:00", reason="mt5_tp")


def test_profit_with_pips():
    t = render_position_closed(**BASE, exit_price=3701.36, realized_pnl=182.16)
    assert "💰 P/L +$182.16 · exit 3701.36 (+20.1 pips)" in t


def test_loss_after_partials():
    t = render_position_closed(**{**BASE, "side": "BUY", "volume": 0.49,
                                  "original_volume": 0.98, "entry": 3677.2},
                               exit_price=3667.83, realized_pnl=-933.24)
    assert "🔻 P/L −$933.24 (incl. partial closes) · exit 3667.83 (-93.7 pips)" in t


def test_unknown_when_ea_sent_no_history():
    t = render_position_closed(**BASE)
    assert "P/L unknown" in t


def test_tailer_close_dm_carries_pnl():
    conn = connect(":memory:")
    init_schema(conn)
    pid = conn.execute(
        "INSERT INTO positions(mt5_ticket, symbol, side, volume, original_volume, "
        "entry_price, sl, tp, status, closed_at, close_reason, exit_price, realized_pnl) "
        "VALUES(2557132020,'XAUUSD','SELL',0.92,0.92,3703.37,3712.56,3701.36,'closed',"
        "'2026-12-15T05:30:06+00:00','mt5_tp',3701.36,182.16)").lastrowid
    conn.execute(
        "INSERT INTO bot_outbox(bot_id, event_type, event_payload) VALUES('b','position_closed',?)",
        (f'{{"position_id": {pid}}}',))
    send = AsyncMock()
    asyncio.run(OutboxTailer(bot_id="b", conn=conn, owner_chat_id=1,
                             send_message_fn=send)._tick())
    assert "P/L +$182.16" in send.await_args.args[1]


# ---- instant-trade messages (2026-12-15: they showed no details) ---------

from src.telegram_format import render_action_terminal  # noqa: E402


def test_open_instant_shows_side_lots_fill_and_no_sl():
    t = render_action_terminal(22, "OPEN_INSTANT", "executed",
                               {"side": "SELL", "symbol": "XAUUSD"}, "",
                               actual_entry=3703.37, actual_volume=0.92, actual_sl=0.0)
    assert t == ("✅ #22 OPEN_INSTANT executed — SELL XAUUSD lots 0.92 at 3703.37 "
                 "· no SL yet (waiting for the signal's levels)")


def test_open_instant_shows_emergency_sl():
    t = render_action_terminal(22, "OPEN_INSTANT", "executed",
                               {"side": "BUY", "symbol": "XAUUSD"}, "",
                               actual_entry=3690.1, actual_volume=0.98, actual_sl=3689.1)
    assert "emergency SL 3689.10" in t


def test_attach_signal_shows_levels_and_source():
    t = render_action_terminal(
        23, "ATTACH_SIGNAL", "executed",
        {"side": "SELL", "sl": 3720.27, "tps": [3629.57], "comment": "from chart image"}, "")
    assert t == ("✅ #23 ATTACH_SIGNAL executed — SELL SL 3720.27 · TP 3629.57 "
                 "· from the chart image")


def test_tailer_fills_instant_details_from_the_position():
    conn = connect(":memory:")
    init_schema(conn)
    aid = conn.execute(
        "INSERT INTO actions(action_type, payload_json, status) "
        "VALUES('OPEN_INSTANT', '{\"side\":\"SELL\",\"symbol\":\"XAUUSD\"}', 'executed')").lastrowid
    conn.execute(
        "INSERT INTO positions(action_id, mt5_ticket, symbol, side, volume, original_volume, "
        "entry_price, sl, status) VALUES(?, 2557132020,'XAUUSD','SELL',0.92,0.92,3703.37,0,'open')",
        (aid,))
    conn.execute("INSERT INTO bot_outbox(bot_id, event_type, event_payload, action_id) "
                 "VALUES('b','action_terminal','{}',?)", (aid,))
    send = AsyncMock()
    asyncio.run(OutboxTailer(bot_id="b", conn=conn, owner_chat_id=1,
                             send_message_fn=send)._tick())
    assert "SELL XAUUSD lots 0.92 at 3703.37 · no SL yet" in send.await_args.args[1]
