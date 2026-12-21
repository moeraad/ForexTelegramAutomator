"""Chart reads survive one bad AI answer (2026-12-21: BUY LIMIT chart lost)."""
import json

import pytest

from src import chart_attach
from src.llm_provider import LLMCallResult
from src.validators import AlertAction
from tests.test_chart_attach import (  # noqa: F401  (fixture re-export)
    IMG, USAGE, _actions, _ai, _market, _process, conn,
)

CHART = {"readable": True, "side": "BUY", "entry_low": 3647.08,
         "entry_high": 3647.08, "sl": 3639.70, "tps": [3663.3],
         "estimated_tps": [3663.3], "note": "long position tool"}
MISSING = AlertAction(level="warning", text="[partial] missing entry, SL and TP")
EMPTY = ValueError("empty OpenAI message content (finish_reason='length' "
                   "completion_tokens=1024 reasoning_tokens=1024)")


def _answer(raw):
    return LLMCallResult(raw_text=raw, usage=USAGE, latency_ms=1)


def _limit(conn, tmp_path, answers):
    _market(conn, bid=3651.0, ask=3651.4)
    ai = _ai(text_actions=[MISSING])
    ai._provider.interpret.side_effect = answers
    _process(conn, ai, tmp_path, 1, "Gold buy limit")
    alerts = [json.loads(r["payload_json"])["text"] for r in _actions(conn, "ALERT")]
    return ai, _actions(conn, "OPEN"), alerts


@pytest.mark.parametrize("bad", [EMPTY, _answer("not json"), _answer('{"readable": tr')])
def test_bad_answer_is_retried_with_more_room(conn, tmp_path, bad):
    ai, opens, alerts = _limit(conn, tmp_path, [bad, _answer(json.dumps(CHART))])
    p = json.loads(opens[0]["payload_json"])
    assert (p["side"], p["entry_low"], p["sl"], p["tps"]) == (
        "BUY", 3647.08, 3639.70, [3663.3])
    budgets = [c.kwargs["max_output_tokens"]
               for c in ai._provider.interpret.call_args_list]
    assert len(budgets) == 2 and 1024 < budgets[0] < budgets[1]
    assert not any("could not read" in a for a in alerts)


def test_two_bad_answers_alert_with_the_reason(conn, tmp_path):
    ai, opens, alerts = _limit(conn, tmp_path, [EMPTY, EMPTY])
    assert opens == [] and ai._provider.interpret.call_count == 2
    assert any("used up its token limit" in a and "no order placed" in a
               for a in alerts)


def test_provider_error_is_not_retried_and_shows_only_its_type(conn, tmp_path):
    ai, opens, alerts = _limit(conn, tmp_path, [RuntimeError("key sk-abc")])
    assert opens == [] and ai._provider.interpret.call_count == 1
    assert any("RuntimeError" in a for a in alerts)
    assert not any("sk-abc" in a for a in alerts)


def test_unreadable_verdict_is_not_retried(conn, tmp_path):
    ai, opens, _ = _limit(conn, tmp_path, [_answer('{"readable": false}')])
    assert opens == [] and ai._provider.interpret.call_count == 1


def test_failed_attempt_is_logged_with_its_raw_answer(tmp_path):
    ai = _ai()
    ai._provider.interpret.side_effect = [_answer("oops"), _answer(json.dumps(CHART))]
    path = tmp_path / "ai.jsonl"
    chart_attach.read_chart(ai, IMG, text="", expected_side="BUY", symbol="XAUUSD",
                            ai_log_path=path, log_tags={"msg_id": 7})
    first, second = [json.loads(x) for x in path.read_text("utf-8").splitlines()]
    assert first["raw_response"] == "oops" and first["error"] and first["msg_id"] == 7
    assert second["readable"] is True


def test_prices_with_thousands_commas():
    r = chart_attach.parse_reading(json.dumps({
        **CHART, "entry_low": "3,647.08", "entry_high": "3,647.08",
        "sl": "3,639.70", "tps": ["3,663.3"], "estimated_tps": ["3,663.3"]}))
    assert (r.entry_low, r.sl, r.tps, r.estimated_tps) == (
        3647.08, 3639.70, [3663.3], [3663.3])


def test_ambiguous_comma_is_refused():
    with pytest.raises(ValueError):
        chart_attach.parse_reading(json.dumps({**CHART, "sl": "3639,70"}))
