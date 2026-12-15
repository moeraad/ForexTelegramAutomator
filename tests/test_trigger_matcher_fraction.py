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


def test_holf_typo_closes_half():
    assert partial_fraction_from_text("set bearkeven holf lots close") == 0.5


# ---- repeated partial-close lines ---------------------------------------

def _rules(tmp_path, monkeypatch):
    import json
    from src import trigger_matcher as tm
    prof = tmp_path / "profile.json"
    prof.write_text(json.dumps({"symbol": "XAUUSD", "triggers": [{
        "action_types": ["MOVE_SL_BE", "CLOSE_PARTIAL"],
        "phrase": "set bearkeven half lots close",
        "samples": ["set bearkeven half lots close"],
    }]}), encoding="utf-8")
    monkeypatch.setattr(tm, "_resolve_profile_path", lambda: prof)
    monkeypatch.setattr(tm, "_layer2_embedding", lambda *a, **k: None)
    tm.invalidate_cache()
    return tm


def _open_position(conn, partials):
    import json
    cur = conn.execute(
        "INSERT INTO actions(action_type,payload_json,status) VALUES('OPEN',?,'executed')",
        (json.dumps({"symbol": "XAUUSD", "side": "BUY"}),),
    )
    conn.execute(
        "INSERT INTO positions(action_id,mt5_ticket,symbol,side,volume,original_volume,"
        "entry_price,sl,status,partial_close_count) "
        "VALUES(?,1,'XAUUSD','BUY',0.5,1.0,3700,3690,'open',?)",
        (cur.lastrowid, partials),
    )


@pytest.fixture
def conn(tmp_path):
    from src.db import connect, init_schema
    c = connect(str(tmp_path / "c.db"))
    init_schema(c)
    yield c
    c.close()


def test_first_partial_line_closes_half(tmp_path, monkeypatch, conn):
    tm = _rules(tmp_path, monkeypatch)
    _open_position(conn, partials=0)
    types = [a.type for a in tm.match(
        "130pip profit running set bearkeven half lots close and hold", conn)]
    assert sorted(types) == ["CLOSE_PARTIAL", "MOVE_SL_BE"]


def test_repeat_partial_line_does_not_halve_again(tmp_path, monkeypatch, conn):
    tm = _rules(tmp_path, monkeypatch)
    _open_position(conn, partials=1)
    types = [a.type for a in tm.match(
        "190pip profit running set bearkeven half lots close and hold", conn)]
    assert types == ["MOVE_SL_BE"]


def test_second_half_still_closes_after_a_partial(tmp_path, monkeypatch, conn):
    tm = _rules(tmp_path, monkeypatch)
    _open_position(conn, partials=1)
    types = [a.type for a in tm.match(
        "set bearkeven half lots close, second half now", conn)]
    assert "CLOSE_PARTIAL" in types
