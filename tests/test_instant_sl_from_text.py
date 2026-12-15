""""Gold buy now / Sl 200pip" gives the instant trade the channel's SL."""
import pytest

from src.orchestrator import _with_instant_sl_from_text, instant_sl_distance_from_text
from src.validators import CloseFullAction, OpenInstantAction


@pytest.mark.parametrize("text,expected", [
    ("Gold buy now\n\nSl 200pip\n\nSo plz use money management", 20.0),
    ("Gold sell now SL: 150 pips", 15.0),
    ("Gold sell now sl-70pip", 7.0),
    ("Gold buy now\n\nUse small lots", None),
    ("Gold buy now\n\nSame sl tp", None),
    ("Sl hit 🎯 70pip loss", None),
])
def test_instant_sl_distance_from_text(text, expected):
    assert instant_sl_distance_from_text(text) == expected


def test_only_open_instant_gets_the_distance():
    acts = [OpenInstantAction(symbol="XAUUSD", side="BUY"), CloseFullAction()]
    out = _with_instant_sl_from_text(acts, "Gold buy now\nSl 200pip")
    assert out[0].sl_distance == 20.0
    assert out[1] == acts[1]


def test_payload_carries_sl_distance():
    a = OpenInstantAction(symbol="XAUUSD", side="SELL", sl_distance=20.0)
    assert a.model_dump(exclude={"type"})["sl_distance"] == 20.0
