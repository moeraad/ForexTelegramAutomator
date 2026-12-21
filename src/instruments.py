"""Which instrument does a channel message talk about?

The channel posts Silver / BTC / ... signals between its gold ones. Their
charts must not be taken for the chart of a waiting gold trade or limit order
(2026-12-21: a "Silver buy now" chart was read for "Gold buy limit").
"""
from __future__ import annotations

import re

_CCY = "USD|EUR|GBP|JPY|CHF|CAD|AUD|NZD"

# Latin names match whole words only; Arabic ones match with any prefix.
_INSTRUMENTS: dict[str, re.Pattern] = {k: re.compile(v, re.IGNORECASE) for k, v in {
    "XAUUSD": r"\bgold\b|\bxau(?:\s*/?\s*usd)?\b|ذهب|دهب",
    "XAGUSD": r"\bsilver\b|\bxag(?:\s*/?\s*usd)?\b|فضة|فضه",
    "BTCUSD": r"\bbitcoin\b|\bbtc(?:\s*/?\s*usdt?)?\b|بيتكوين|بتكوين",
    "ETHUSD": r"\bethereum\b|\beth(?:\s*/?\s*usdt?)?\b|ايثيريوم|إيثيريوم",
    "OIL": r"\b(?:crude|oil|us\s?oil|uk\s?oil|wti|brent)\b|نفط",
    "INDEX": r"\b(?:nasdaq|nas\s?100|us\s?100|us\s?30|us\s?500|spx\s?500|ger\s?40|dax)\b|ناسداك",
    "FOREX": rf"\b(?:{_CCY})\s*/?\s*(?:{_CCY})\b",
}.items()}


def _names_any(text: str, names) -> bool:
    low = text.lower()
    return any(str(n).strip() and str(n).strip().lower() in low for n in names or ())


def names_symbol(text: str, symbol: str, aliases=()) -> bool:
    """True when ``text`` mentions the traded symbol."""
    text = text or ""
    known = next((p for k, p in _INSTRUMENTS.items() if symbol.upper().startswith(k)), None)
    return bool(known and known.search(text)) or _names_any(text, [symbol, *(aliases or ())])


def names_other(text: str, symbol: str, aliases=(), others=()) -> bool:
    """True when ``text`` mentions another instrument and not the traded one."""
    text = text or ""
    if names_symbol(text, symbol, aliases):
        return False
    if _names_any(text, others):
        return True
    return any(p.search(text) for k, p in _INSTRUMENTS.items()
               if not symbol.upper().startswith(k))
