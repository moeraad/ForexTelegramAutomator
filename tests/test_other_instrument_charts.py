"""A Silver/BTC chart is never read for a waiting gold trade or limit."""
import json

import pytest

from src import instruments
from src.validators import AlertAction
from tests.test_chart_attach import (  # noqa: F401  (fixture re-export)
    IMG, _actions, _ai, _market, _message, _naked_position, _open_instant,
    _process, conn,
)
from src.orchestrator import process_message

BUY = {"readable": True, "side": "BUY", "entry_low": 3647.08, "entry_high": 3647.08,
       "sl": 3639.70, "tps": [3663.3], "note": ""}
MISSING = AlertAction(level="warning", text="[partial] missing entry, SL and TP")


@pytest.mark.parametrize("text", [
    "Silver buy now", "Again silver buy now\n\nUse double lots", "BTC sell limit",
    "XAGUSD buy", "شراء الفضة", "EUR/USD sell", "USOIL buy now"])
def test_other_instrument_named(text):
    assert instruments.names_other(text, "XAUUSD")


@pytest.mark.parametrize("text", [
    "", "Gold buy limit", "buy now", "Gold and silver buy now", "XAU/USD sell",
    "شراء ذهب", "Hold together", "XAUUSD+ buy"])
def test_gold_or_nothing_named(text):
    assert not instruments.names_other(text, "XAUUSD")


def test_profile_lists_are_used():
    assert instruments.names_other("Platinum buy", "XAUUSD", others=["platinum"])
    assert not instruments.names_other("Yellow vs silver", "XAUUSD", aliases=["yellow"])


def _limit_waiting(conn, tmp_path, text="Gold buy limit", tg_id=1):
    _market(conn, bid=3651.0, ask=3651.4)
    _process(conn, _ai(text_actions=[MISSING]), tmp_path, tg_id, text, image=None)


def test_silver_chart_is_not_read_for_gold_limit(conn, tmp_path):
    _limit_waiting(conn, tmp_path)
    ai = _ai(text_actions=[MISSING], chart=BUY)
    _process(conn, ai, tmp_path, 2, "Silver buy now")
    assert _actions(conn, "OPEN") == []
    ai._provider.interpret.assert_not_called()


def test_gold_chart_still_places_the_limit_after_a_silver_one(conn, tmp_path):
    _limit_waiting(conn, tmp_path)
    _process(conn, _ai(text_actions=[MISSING], chart=BUY), tmp_path, 2, "Silver buy now")
    _process(conn, _ai(chart=BUY), tmp_path, 3, "")
    assert json.loads(_actions(conn, "OPEN")[0]["payload_json"])["sl"] == 3639.70


def test_silver_limit_caption_places_nothing(conn, tmp_path):
    _market(conn, bid=3651.0, ask=3651.4)
    ai = _ai(text_actions=[MISSING], chart=BUY)
    _process(conn, ai, tmp_path, 1, "Silver buy limit")
    assert _actions(conn, "OPEN") == []
    ai._provider.interpret.assert_not_called()


def test_bare_chart_after_silver_limit_places_nothing(conn, tmp_path):
    _limit_waiting(conn, tmp_path, "Gold buy limit", 1)
    _limit_waiting(conn, tmp_path, "Silver buy limit", 2)
    ai = _ai(chart=BUY)
    _process(conn, ai, tmp_path, 3, "")
    assert _actions(conn, "OPEN") == []
    ai._provider.interpret.assert_not_called()


def _naked_gold(conn):
    _market(conn)
    _naked_position(conn, _open_instant(conn, _message(conn, tg_id=1, text="Gold sell now")))


def test_silver_chart_is_not_attached_to_open_gold_trade(conn, tmp_path):
    _naked_gold(conn)
    ai = _ai(text_actions=[MISSING])
    _process(conn, ai, tmp_path, 2, "Silver sell now")
    assert _actions(conn, "ATTACH_SIGNAL") == []
    ai._provider.interpret.assert_not_called()


@pytest.mark.parametrize("parent,attached", [("Silver sell now", 0), ("Gold sell now", 1)])
def test_bare_chart_follows_the_message_it_replies_to(conn, tmp_path, parent, attached):
    _naked_gold(conn)
    _message(conn, tg_id=5, text=parent)
    process_message(
        conn, _ai(), tg_message_id=6, chat_id=42, sender="ch", text="",
        ai_log_path=tmp_path / "ai.jsonl", auto_execute_delay_sec=0,
        image_bytes=IMG, has_image=True, chart_attach_background=False,
        reply_to_tg_message_id=5)
    assert len(_actions(conn, "ATTACH_SIGNAL")) == attached
