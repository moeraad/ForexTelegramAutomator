"""Trading agent: proposals need Confirm; confirm re-checks the live state."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from src import image_store, trade_agent
from src.db import connect, init_schema, set_setting
from src.llm_provider import LLMCallResult

USAGE = {"input_tokens": 1, "output_tokens": 1,
         "cache_read_tokens": 0, "cache_creation_tokens": 0}

LIMIT = {"type": "OPEN", "order": "limit", "side": "SELL",
         "entry_low": 3703.26, "entry_high": 3703.26, "sl": 3716.47,
         "tps": [3675.0, 3620.75], "estimated_tps": [3675.0], "lot": None}


@pytest.fixture
def conn(tmp_path):
    c = connect(str(tmp_path / "d.db"))
    init_schema(c)
    yield c
    c.close()


def _ai(reply="ok", actions=()):
    ai = MagicMock()
    ai._thinking_enabled = False
    ai._thinking_budget = 0
    ai._provider.interpret.return_value = LLMCallResult(
        raw_text=json.dumps({"reply": reply, "actions": list(actions)}),
        usage=USAGE, latency_ms=3,
    )
    return ai


def _market(conn, bid=3690.1, ask=3690.4, age_sec=0):
    at = (datetime.now(timezone.utc) - timedelta(seconds=age_sec)).isoformat()
    set_setting(conn, "market_XAUUSD_bid", str(bid))
    set_setting(conn, "market_XAUUSD_ask", str(ask))
    set_setting(conn, "market_XAUUSD_at", at)


def _position(conn, side="SELL", ticket=555, entry=3703.0, sl=3716.0):
    cur = conn.execute(
        "INSERT INTO actions(action_type, payload_json, status) "
        "VALUES('OPEN', '{}', 'executed')")
    conn.execute(
        "INSERT INTO positions(action_id, mt5_ticket, symbol, side, volume, "
        "original_volume, entry_price, sl, status) "
        "VALUES(?,?,?,?,?,?,?,?, 'open')",
        (cur.lastrowid, ticket, "XAUUSD", side, 0.1, 0.1, entry, sl),
    )


def _channel_image(conn, tmp_path, text="Gold sell limit", tg_id=1, data=b"IMG"):
    cur = conn.execute(
        "INSERT INTO messages(tg_message_id, chat_id, sender, text, has_image) "
        "VALUES(?, 42, 'ch', ?, 1)", (tg_id, text))
    image_store.save(conn, cur.lastrowid, data)
    return cur.lastrowid


def _propose(conn, actions, text="do it"):
    acts, problems = trade_agent.build_actions(conn, actions, symbol="XAUUSD")
    assert problems == []
    pid, _ = trade_agent.create_proposal(conn, acts, request_text=text, source="test")
    return pid


def _rows(conn, action_type=None):
    q = "SELECT * FROM actions"
    if action_type:
        return conn.execute(q + " WHERE action_type=? ORDER BY id", (action_type,)).fetchall()
    return conn.execute(q + " ORDER BY id").fetchall()


# ---- image store -------------------------------------------------------------

def test_image_store_keeps_newest(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(image_store, "KEEP", 2)
    ids = [_channel_image(conn, tmp_path, tg_id=i, data=bytes([i])) for i in range(1, 4)]
    files = sorted(p.stem for p in (tmp_path / "chart_images").glob("*.jpg"))
    assert files == sorted(str(i) for i in ids[1:])
    latest = image_store.latest(conn)
    assert latest.msg_id == ids[-1] and latest.path.read_bytes() == bytes([3])


def test_pipeline_saves_channel_images(conn, tmp_path):
    from src.orchestrator import process_message
    from src.ai import AICallResult
    from src.validators import AIResponse
    ai = _ai()
    ai.call.return_value = AICallResult(
        response=AIResponse(actions=[], reasoning=""), raw_text="{}",
        usage=USAGE, latency_ms=1)
    process_message(
        conn, ai, tg_message_id=7, chat_id=42, sender="ch", text="",
        ai_log_path=tmp_path / "ai.jsonl", auto_execute_delay_sec=0,
        image_bytes=b"CHART", has_image=True, chart_attach_background=False,
    )
    assert image_store.latest(conn).path.read_bytes() == b"CHART"


def test_choose_image_prefers_operator_photo_then_latest_channel_chart(conn, tmp_path):
    _channel_image(conn, tmp_path, data=b"CHANNEL")
    assert trade_agent.choose_image(conn, "hi", b"MINE")[0] == b"MINE"
    data, desc = trade_agent.choose_image(conn, "read the last image", None)
    assert data == b"CHANNEL" and "Gold sell limit" in desc
    assert trade_agent.choose_image(conn, "close half", None) == (None, "")


# ---- handle --------------------------------------------------------------------

def test_handle_reads_last_image_and_proposes_limit(conn, tmp_path):
    _market(conn)
    _channel_image(conn, tmp_path, data=b"CHANNEL")
    ai = _ai("SELL LIMIT from the 15:08 chart", [LIMIT])
    r = trade_agent.handle(conn, ai, "read the last image and set a limit order",
                           ai_log_path=tmp_path / "ai.jsonl")
    assert r.proposal_id is not None
    assert "SELL LIMIT 3703.26 · SL 3716.47 · TP ~3675.5 / 3620.75" in r.summary
    assert "$0.50 closer to entry as a safety margin" in r.summary
    kw = ai._provider.interpret.call_args.kwargs
    assert kw["image_bytes"] == b"CHANNEL"
    assert "UNTRUSTED CHANNEL CONTENT" in kw["cached_prefix"]
    assert "read the last image" in kw["volatile_suffix"]
    assert _rows(conn) == []  # nothing queued before Confirm
    log = [json.loads(x) for x in (tmp_path / "ai.jsonl").read_text().splitlines()]
    assert log[-1]["stage"] == "agent"


def test_handle_question_gets_no_proposal(conn):
    r = trade_agent.handle(conn, _ai("No position is open."), "what's open?")
    assert r.proposal_id is None and r.text == "No position is open."


def test_handle_reports_actions_it_cannot_take(conn):
    r = trade_agent.handle(conn, _ai("ok", [{"type": "OPEN_INSTANT", "side": "BUY"},
                                            {"type": "MOVE_SL", "price": -1}]), "x")
    assert r.proposal_id is None
    assert "Not proposed" in r.text and "OPEN_INSTANT" in r.text and "MOVE_SL" in r.text


def test_build_rejects_wrong_side_sl_and_second_open(conn):
    acts, problems = trade_agent.build_actions(
        conn, [{**LIMIT, "sl": 3690.0}, LIMIT, LIMIT], symbol="XAUUSD")
    assert len(acts) == 1
    assert any("wrong side" in p for p in problems)
    assert any("only one OPEN" in p for p in problems)


def test_build_checks_lot_against_cap(conn):
    set_setting(conn, "risk_budget", json.dumps({"max_open_lots": 1.0}))
    acts, problems = trade_agent.build_actions(
        conn, [{**LIMIT, "lot": 5}], symbol="XAUUSD")
    assert acts == [] and "outside" in problems[0]


# ---- confirm --------------------------------------------------------------------

def test_confirm_queues_limit_tagged_agent(conn):
    _market(conn)
    pid = _propose(conn, [{**LIMIT, "lot": 0.2}])
    msg = trade_agent.confirm(conn, pid)
    assert msg.startswith("✅ Sent to MT5")
    (row,) = _rows(conn, "OPEN")
    p = json.loads(row["payload_json"])
    assert (p["side"], p["entry_low"], p["sl"], p["tps"]) == (
        "SELL", 3703.26, 3716.47, [3675.5, 3620.75])
    assert (p["pending"], p["pending_type"], p["lot"]) == (True, "limit", 0.2)
    assert (p["manual"], p["source"], p["estimated_tps"]) == (True, "agent", [3675.5])
    assert p["tp_safety_margin"] == 0.5
    assert "order" not in p
    assert row["status"] == "sent" and row["source_msg_id"] is None
    st = conn.execute("SELECT status FROM agent_proposals WHERE id=?", (pid,)).fetchone()
    assert st["status"] == "confirmed"


def test_estimated_modify_tps_gets_the_margin(conn):
    _market(conn)
    _position(conn)  # SELL
    pid = _propose(conn, [{"type": "MODIFY_TPS", "tps": [3675.0, 3650.0],
                           "estimated_tps": [3675.0]}])
    assert trade_agent.confirm(conn, pid).startswith("✅")
    (row,) = _rows(conn, "MODIFY_TPS")
    p = json.loads(row["payload_json"])
    assert p["tps"] == [3675.5, 3650.0]
    card = conn.execute("SELECT summary FROM agent_proposals WHERE id=?", (pid,)).fetchone()
    assert "Set TPs to ~3675.5 / 3650" in card["summary"]
    assert "$0.50 closer to entry as a safety margin" in card["summary"]


def test_typed_modify_tps_is_used_as_is(conn):
    _position(conn)
    acts, _ = trade_agent.build_actions(
        conn, [{"type": "MODIFY_TPS", "tps": [3675.0]}], symbol="XAUUSD")
    assert acts[0].payload["tps"] == [3675.0]


def test_confirm_twice_does_not_queue_twice(conn):
    _market(conn)
    pid = _propose(conn, [LIMIT])
    trade_agent.confirm(conn, pid)
    assert "already confirmed" in trade_agent.confirm(conn, pid)
    assert len(_rows(conn, "OPEN")) == 1


def test_confirm_after_expiry_sends_nothing(conn):
    _market(conn)
    pid = _propose(conn, [LIMIT])
    later = datetime.now(timezone.utc) + timedelta(seconds=trade_agent.PROPOSAL_TTL_SEC + 1)
    assert "expired" in trade_agent.confirm(conn, pid, now=later)
    assert _rows(conn) == []


def test_cancel_sends_nothing(conn):
    pid = _propose(conn, [LIMIT])
    assert "Cancelled" in trade_agent.cancel(conn, pid)
    assert "already cancelled" in trade_agent.confirm(conn, pid)
    assert _rows(conn) == []


def test_confirm_refused_while_halted(conn):
    _market(conn)
    set_setting(conn, "kill_switch", "on")
    pid = _propose(conn, [LIMIT])
    assert "halted" in trade_agent.confirm(conn, pid)
    assert _rows(conn) == []


def test_confirm_refuses_open_while_position_open(conn):
    _market(conn)
    _position(conn)
    pid = _propose(conn, [LIMIT])
    assert "already open" in trade_agent.confirm(conn, pid)
    assert _rows(conn, "OPEN")[1:] == []  # only the seeded position's OPEN


def test_confirm_close_then_open_is_allowed(conn):
    _market(conn)
    _position(conn)
    pid = _propose(conn, [{"type": "CLOSE_FULL"}, LIMIT])
    assert trade_agent.confirm(conn, pid).startswith("✅")
    assert [r["action_type"] for r in _rows(conn)][-2:] == ["CLOSE_FULL", "OPEN"]


def test_confirm_refuses_limit_price_already_passed(conn):
    _market(conn, bid=3705.0, ask=3705.3)
    pid = _propose(conn, [LIMIT])
    assert "market order instead" in trade_agent.confirm(conn, pid)


def test_confirm_reprices_market_open(conn):
    _market(conn, bid=3700.0, ask=3700.4)
    pid = _propose(conn, [{**LIMIT, "order": "market", "entry_low": 3690.2,
                           "entry_high": 3690.2}])
    _market(conn, bid=3698.0, ask=3698.4)  # price moved before the tap
    assert trade_agent.confirm(conn, pid).startswith("✅")
    p = json.loads(_rows(conn, "OPEN")[0]["payload_json"])
    assert (p["entry_low"], p["entry_high"], p["pending"]) == (3698.2, 3698.2, False)


def test_confirm_refuses_market_open_on_stale_price(conn):
    _market(conn, age_sec=600)
    pid = _propose(conn, [{**LIMIT, "order": "market", "entry_low": 3690.2,
                           "entry_high": 3690.2}])
    assert "stale" in trade_agent.confirm(conn, pid)


def test_confirm_refuses_when_the_trade_changed(conn):
    _market(conn)
    _position(conn, ticket=555)
    pid = _propose(conn, [{"type": "MOVE_SL_BE"}])
    conn.execute("UPDATE positions SET status='closed' WHERE mt5_ticket=555")
    _position(conn, ticket=777)
    assert "#555" in trade_agent.confirm(conn, pid)


def test_confirm_refuses_position_action_without_position(conn):
    pid = _propose(conn, [{"type": "CLOSE_PARTIAL", "fraction": 0.5}])
    assert "no open position" in trade_agent.confirm(conn, pid)


def test_confirm_refuses_sl_through_price(conn):
    _market(conn, bid=3690.1, ask=3690.4)
    _position(conn, side="SELL")
    pid = _propose(conn, [{"type": "MOVE_SL", "price": 3689.0}])
    assert "at or below the live ask" in trade_agent.confirm(conn, pid)


def test_confirm_management_queues_tagged(conn):
    _market(conn)
    _position(conn, side="SELL", ticket=555)
    pid = _propose(conn, [{"type": "MOVE_SL", "price": 3700.0},
                          {"type": "CLOSE_PARTIAL", "fraction": 0.5}])
    assert trade_agent.confirm(conn, pid).startswith("✅")
    rows = _rows(conn)[-2:]
    assert [r["action_type"] for r in rows] == ["MOVE_SL", "CLOSE_PARTIAL"]
    for r in rows:
        p = json.loads(r["payload_json"])
        assert p["source"] == "agent" and p["manual"] is True


def test_confirm_cancel_pending(conn):
    conn.execute(
        "INSERT INTO actions(action_type, payload_json, status) VALUES('OPEN', ?, 'watching')",
        (json.dumps({"symbol": "XAUUSD", "side": "SELL"}),))
    pid = _propose(conn, [{"type": "CANCEL_PENDING"}])
    assert trade_agent.confirm(conn, pid).startswith("✅")
    st = conn.execute("SELECT status FROM actions WHERE action_type='OPEN'").fetchone()
    assert st["status"] == "rejected"


def test_confirm_cancel_pending_without_order(conn):
    pid = _propose(conn, [{"type": "CANCEL_PENDING"}])
    assert "no pending order" in trade_agent.confirm(conn, pid)


# ---- bot card --------------------------------------------------------------------

def test_bot_card_has_confirm_and_cancel():
    from src.bot import agent_card
    body, kb = agent_card(trade_agent.AgentReply(text="ok", proposal_id=9, summary="• x"))
    assert "request #9" in body and "Confirm" in body
    datas = [b.callback_data for b in kb.inline_keyboard[0]]
    assert datas == ["agok:9", "agno:9"]
    assert agent_card(trade_agent.AgentReply(text="just an answer"))[1] is None


def test_new_proposal_replaces_older_live_card(conn):
    _market(conn)
    first = _propose(conn, [LIMIT])
    second = _propose(conn, [{**LIMIT, "entry_low": 3704.0, "entry_high": 3704.0}])
    assert "replaced by request" in trade_agent.confirm(conn, first)
    assert _rows(conn) == []
    assert trade_agent.confirm(conn, second).startswith("✅")
    assert len(_rows(conn, "OPEN")) == 1


def test_bot_merges_comment_and_forwarded_photo_into_one_turn(monkeypatch):
    """Telegram sends "forward with comment" as two messages a moment apart."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src import bot

    turns = []

    def fake_turn(text, image, history):
        turns.append((text, image))
        return trade_agent.AgentReply(text="ok")

    monkeypatch.setattr(bot, "_agent_turn", fake_turn)
    monkeypatch.setattr(bot, "_owner_only", lambda uid: True)
    monkeypatch.setattr(bot, "AGENT_MERGE_SEC", 0.05)

    class _File:
        async def download_as_bytearray(self):
            return bytearray(b"CHART")

    def _update(text=None, caption=None, photo=False):
        m = SimpleNamespace(
            text=text, caption=caption, chat_id=1, reply_text=AsyncMock(),
            photo=[SimpleNamespace(get_file=AsyncMock(return_value=_File()))] if photo else [],
        )
        return SimpleNamespace(effective_user=SimpleNamespace(id=1), message=m)

    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}),
                          bot=SimpleNamespace(send_chat_action=AsyncMock()))

    async def scenario():
        await bot.on_agent_message(_update(text="launch this trade"), ctx)
        await bot.on_agent_message(_update(caption="Gold sell limit", photo=True), ctx)
        await asyncio.sleep(0.3)

    asyncio.run(scenario())
    assert turns == [("launch this trade\nGold sell limit", b"CHART")]
