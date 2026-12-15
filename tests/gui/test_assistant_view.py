"""Assistant tab: a proposal shows Confirm/Cancel; only Confirm queues it."""
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from src import trade_agent  # noqa: E402
from src.db import connect, init_schema  # noqa: E402

LIMIT = {"type": "OPEN", "order": "limit", "side": "SELL",
         "entry_low": 3703.26, "entry_high": 3703.26, "sl": 3716.47,
         "tps": [3675.0, 3620.75]}


@pytest.fixture
def view(qapp, tmp_path):
    db = tmp_path / "d.db"
    c = connect(str(db))
    init_schema(c)
    c.close()
    from src.gui.views.assistant_view import AssistantView
    v = AssistantView(SimpleNamespace(db_path=db, name="test"))
    yield v
    v.deleteLater()


def _proposal(view):
    conn = connect(str(view._stack.db_path))
    acts, _ = trade_agent.build_actions(conn, [LIMIT], symbol="XAUUSD")
    pid, summary = trade_agent.create_proposal(conn, acts, request_text="x", source="app")
    conn.close()
    return trade_agent.AgentReply(text="SELL LIMIT from the chart", proposal_id=pid,
                                  summary=summary)


def _opens(view):
    conn = connect(str(view._stack.db_path))
    try:
        return conn.execute("SELECT payload_json FROM actions WHERE action_type='OPEN'").fetchall()
    finally:
        conn.close()


def test_reply_without_proposal_shows_no_card(view):
    view._on_reply(trade_agent.AgentReply(text="No position is open."), "")
    assert view._card.isHidden()
    assert "No position is open." in view._chat.toPlainText()


def test_confirm_queues_the_proposal(view):
    view._on_reply(_proposal(view), "")
    assert not view._card.isHidden()
    assert "SELL LIMIT 3703.26" in view._card_text.text()
    assert _opens(view) == []
    view._confirm_btn.click()
    assert view._card.isHidden()
    (row,) = _opens(view)
    assert json.loads(row["payload_json"])["source"] == "agent"
    assert "Sent to MT5" in view._chat.toPlainText()


def test_cancel_sends_nothing(view):
    view._on_reply(_proposal(view), "")
    view._cancel_btn.click()
    assert view._card.isHidden() and _opens(view) == []


def test_error_is_shown(view):
    view._on_reply(None, "RuntimeError: no key")
    assert "Assistant error: RuntimeError: no key" in view._chat.toPlainText()
