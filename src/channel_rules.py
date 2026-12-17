"""Deterministic channel rules that run before the trigger matcher and the AI.

Two patterns from the channel that the rest of the pipeline got wrong
(2026-12-16, tg 6792-6794):

* **Same-side repeat entry.** "gold buy now / Use double lots" while a BUY
  is already open (or on its way). With one trade at a time there is
  nothing to open; the phrase matcher used to read "double lots" as
  REINFORCE, which the EA no-ops — and a queued REINFORCE also stopped the
  chart pass, so the chart's SL/TP never reached the naked trade. Now the
  message produces no action and the chart pass is free to attach levels.

* **Target update on a reply.** "120pip profit running / Target 3650" sent
  as a reply to the open trade's signal. The AI filed it as commentary.
  Now it becomes MODIFY_TPS [3650] on that trade.

Both are pure reads of the DB; the caller persists the result. Anything
outside the tight patterns returns None and the normal pipeline runs.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field

from src.validators import ModifyTpsAction

log = logging.getLogger(__name__)

_ENTRY_NOW_RE = re.compile(r"\b(buy|sell)\s+now\b", re.IGNORECASE)
_PRICE_RE = re.compile(r"\b\d{3,6}(?:\.\d+)?\b")
_TARGET_RE = re.compile(
    r"\b(?:target|tp|take\s*profit)\s*[:@=\-]?\s*(\d{3,6}(?:\.\d+)?)\b",
    re.IGNORECASE,
)
# A target that is being reported, not set ("target hit", "Next Target …"
# analysis), or a message that also moves the SL / opens a trade: leave
# those to the AI.
_TARGET_VETO_RE = re.compile(
    r"\b(hit|done|miss|missed|almost|next|analysis|sl|stop|limit|buy|sell)\b",
    re.IGNORECASE,
)

_IN_FLIGHT_STATUSES = ("pending", "sent", "claimed")


@dataclass
class RuleResult:
    """What a rule decided. ``actions`` empty means "do nothing"."""

    rule: str
    reason: str
    actions: list = field(default_factory=list)


def _open_side(conn: sqlite3.Connection, symbol: str) -> str | None:
    """Side of the open (or about-to-open) market trade, or None."""
    row = conn.execute(
        "SELECT side FROM positions WHERE status='open' AND symbol=? "
        "ORDER BY id DESC LIMIT 1",
        (symbol,),
    ).fetchone()
    if row is not None:
        return row["side"]
    # An instant open still on its way to the EA counts too: a second
    # "buy now" a few seconds after the first must not open twice.
    rows = conn.execute(
        "SELECT payload_json FROM actions WHERE action_type='OPEN_INSTANT' "
        f"AND status IN ({','.join('?' * len(_IN_FLIGHT_STATUSES))}) "
        "ORDER BY id DESC LIMIT 1",
        _IN_FLIGHT_STATUSES,
    ).fetchall()
    for r in rows:
        try:
            p = json.loads(r["payload_json"] or "{}")
        except ValueError:
            continue
        if (p.get("symbol") or "").upper() == symbol.upper() and p.get("side") in ("BUY", "SELL"):
            return p["side"]
    return None


def same_side_repeat_entry(
    conn: sqlite3.Connection, text: str, *, symbol: str,
) -> RuleResult | None:
    """A bare "<side> now" while a trade on that side is already open."""
    m = _ENTRY_NOW_RE.search(text or "")
    if m is None:
        return None
    # A message with prices is a structured signal (RULE C in the prompt
    # updates the open trade from it): not ours.
    if _PRICE_RE.search(text):
        return None
    sides = {s.lower() for s in re.findall(r"\b(buy|sell)\b", text, re.IGNORECASE)}
    if len(sides) != 1:
        return None
    side = m.group(1).upper()
    open_side = _open_side(conn, symbol)
    if open_side != side:
        return None
    return RuleResult(
        rule="repeat_entry_same_side",
        reason=f"{side} already open; one trade at a time (lot notes ignored)",
    )


def _reply_parent_position(
    conn: sqlite3.Connection, chat_id: int, reply_to_tg_message_id: int | None,
    symbol: str,
):
    """The open position opened by the message this one replies to."""
    if not reply_to_tg_message_id:
        return None
    return conn.execute(
        "SELECT p.side, p.entry_price, p.tp FROM messages m "
        "JOIN actions a ON a.source_msg_id = m.id "
        "JOIN positions p ON p.action_id = a.id "
        "WHERE m.chat_id=? AND m.tg_message_id=? "
        "  AND a.action_type IN ('OPEN','OPEN_INSTANT') "
        "  AND p.status='open' AND p.symbol=? "
        "ORDER BY p.id DESC LIMIT 1",
        (chat_id, reply_to_tg_message_id, symbol),
    ).fetchone()


def _mid(conn: sqlite3.Connection, symbol: str) -> float | None:
    try:
        from src import chart_attach
        q = chart_attach.market_quote(conn, symbol)
    except Exception:  # noqa: BLE001
        return None
    if q is None:
        return None
    return (q[0] + q[1]) / 2.0


def target_update_on_reply(
    conn: sqlite3.Connection, text: str, *, chat_id: int,
    reply_to_tg_message_id: int | None, symbol: str,
) -> RuleResult | None:
    """ "Target 3650" as a reply to the open trade's signal → MODIFY_TPS."""
    if not text or _TARGET_VETO_RE.search(text):
        return None
    prices = {float(p) for p in _TARGET_RE.findall(text)}
    # Exactly one price in the whole message ("120pip" is not a price).
    if len(prices) != 1 or len(_PRICE_RE.findall(text)) != 1:
        return None
    pos = _reply_parent_position(conn, chat_id, reply_to_tg_message_id, symbol)
    if pos is None:
        return None
    target = prices.pop()
    # The TP must still be ahead of the price (or of the entry when there is
    # no live price): a target behind it is a misread, not a new TP.
    ref = _mid(conn, symbol) or pos["entry_price"]
    if ref is None:
        return None
    ahead = target > ref if pos["side"] == "BUY" else target < ref
    if not ahead:
        return None
    if pos["tp"] and abs(float(pos["tp"]) - target) < 0.05:
        return RuleResult(
            rule="target_update", reason=f"TP is already {target:g}",
        )
    return RuleResult(
        rule="target_update",
        reason=f"reply sets the open {pos['side']}'s TP to {target:g}",
        actions=[ModifyTpsAction(tps=[target], reason="channel target")],
    )


def apply(
    conn: sqlite3.Connection, text: str, *, chat_id: int,
    reply_to_tg_message_id: int | None, symbol: str,
) -> RuleResult | None:
    """First rule that applies, or None. Never raises."""
    try:
        return (
            same_side_repeat_entry(conn, text, symbol=symbol)
            or target_update_on_reply(
                conn, text, chat_id=chat_id,
                reply_to_tg_message_id=reply_to_tg_message_id, symbol=symbol,
            )
        )
    except Exception:  # noqa: BLE001 — must not break the live path
        log.exception("channel_rules failed; falling through")
        return None
