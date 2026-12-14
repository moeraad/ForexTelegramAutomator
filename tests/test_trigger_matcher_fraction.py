"""CLOSE_PARTIAL built by the trigger matcher takes its fraction from the text.

Live case 2026-12-14: "150pip profit running set bearkeven half lots close
and hold" closed 0.24 of 0.98 lots — the validator's 25% default — because
the deterministic layer ignored the word "half".
"""
from types import SimpleNamespace

import pytest

from src.trigger_matcher import MatchContext, _build_actions, partial_fraction_from_text

CTX = MatchContext(
    has_open_position=True, open_position_side="BUY",
    has_closed_within_24h=False, has_pending_open=False,
)


@pytest.mark.parametrize("text,expected", [
    ("150pip profit running set bearkeven half lots close and hold😘", 0.5),
    ("close 30% now", 0.3),
    ("احجز نصف أرباحك", 0.5),
    ("احجز ربع العقود", 0.25),
    ("close a third", 1 / 3),
    ("close two thirds", 2 / 3),
    ("100% profit running", None),
    ("set breakeven", None),
    ("", None),
])
def test_partial_fraction_from_text(text, expected):
    got = partial_fraction_from_text(text)
    assert got == pytest.approx(expected) if expected else got is None


def test_live_case_closes_half():
    rules = [SimpleNamespace(action_type="CLOSE_PARTIAL"),
             SimpleNamespace(action_type="MOVE_SL_BE")]
    actions = _build_actions(
        rules, CTX, "XAUUSD",
        text="150pip profit running set bearkeven half lots close and hold😘",
    )
    partial = [a for a in actions if a.type == "CLOSE_PARTIAL"]
    assert len(partial) == 1 and partial[0].fraction == 0.5
    assert any(a.type == "MOVE_SL_BE" for a in actions)


def test_no_amount_keeps_default():
    actions = _build_actions(
        [SimpleNamespace(action_type="CLOSE_PARTIAL")], CTX, "XAUUSD",
        text="secure profits",
    )
    assert actions[0].fraction == 0.25
