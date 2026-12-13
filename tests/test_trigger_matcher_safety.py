"""A matched phrase must not act when the message means something else."""
from __future__ import annotations

import json

import pytest

from src import trigger_matcher as tm


def _entry(sample: str, *types: str) -> dict:
    return {"phrase": sample, "samples": [sample], "action_types": list(types)}


TRIGGERS = [
    _entry("close all trades", "CLOSE_FULL"),
    _entry("set breakeven half lots close", "MOVE_SL_BE", "CLOSE_PARTIAL"),
    _entry("set breakeven and hold", "MOVE_SL_BE"),
    _entry("tighten your stop", "TIGHTEN_SL"),
    _entry("gold buy now use double lots", "REINFORCE"),
]


@pytest.fixture
def profile(tmp_path, monkeypatch):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps({
        "symbol": "XAUUSD", "other_instruments": ["silver"],
        "triggers": TRIGGERS,
    }), encoding="utf-8")
    monkeypatch.setattr(tm, "_resolve_profile_path", lambda: path)
    tm.invalidate_cache()
    yield path
    tm.invalidate_cache()


def _ctx(side: str) -> tm.MatchContext:
    return tm.MatchContext(True, side, False, False)


def _match(monkeypatch, text: str, side: str = "BUY", similar_to: str = ""):
    """Run match() with a chosen state; `similar_to` fakes the embedding hit."""
    monkeypatch.setattr(tm, "build_context", lambda conn: _ctx(side))
    monkeypatch.setattr(
        tm, "_embed_batch",
        lambda inputs, db_path=None: [
            [1.0, 0.0] if i == similar_to else [0.0, 1.0] for i in inputs
        ],
    )
    monkeypatch.setattr(tm, "_embed_one", lambda text: [1.0, 0.0])
    result = tm.match(text, None)
    return None if result is None else [a.type for a in result]


@pytest.mark.parametrize("sample", [
    "close all trades",
    "gold buy now use double lots",
    "set breakeven half lots close",
    "set breakeven and hold",
])
def test_similarity_never_closes_or_reinforces(profile, monkeypatch, sample):
    assert _match(monkeypatch, "something alike", similar_to=sample) is None


def test_similarity_may_still_tighten_the_stop(profile, monkeypatch):
    got = _match(monkeypatch, "something alike",
                 similar_to="tighten your stop")
    assert got == ["TIGHTEN_SL"]


def test_exact_phrase_still_closes(profile, monkeypatch):
    assert _match(monkeypatch, "Close all trades") == ["CLOSE_FULL"]


def test_reinforce_in_the_same_direction_fires(profile, monkeypatch):
    assert _match(monkeypatch, "Gold buy now, use double lots") == ["REINFORCE"]


def test_reinforce_against_the_open_side_goes_to_interpreter(
    profile, monkeypatch,
):
    got = _match(monkeypatch, "Gold buy now, use double lots", side="SELL")
    assert got is None


@pytest.mark.parametrize("text", [
    "Silver set breakeven half lots close",
    "Silver close all trades",
])
def test_another_instrument_goes_to_interpreter(profile, monkeypatch, text):
    assert _match(monkeypatch, text) is None


def test_management_with_a_new_entry_goes_to_interpreter(profile, monkeypatch):
    got = _match(monkeypatch,
                 "First trade set breakeven and hold. Gold sell now")
    assert got is None


def test_pane_agrees_with_live_matching(profile, monkeypatch):
    monkeypatch.setattr(tm, "_resolve_openai_key", lambda db_path=None: "")
    result = tm.test_match(
        "Gold buy now, use double lots", TRIGGERS, _ctx("SELL"), "XAUUSD",
    )
    assert result.actions == []
