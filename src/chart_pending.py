"""Chart pending pass: place a buy/sell LIMIT whose levels are only on a chart.

The channel sometimes posts "Gold sell limit" with the levels drawn on a
TradingView chart instead of written in the text. The text AI then has no
entry/SL/TP and raises ``[partial] missing entry, SL and TPs``. This pass
reads the chart (same reader as ``chart_attach``, so TP lines with no
printed price may be estimated from the axis) and queues an
``OPEN pending=true pending_type=limit`` from it.

Two shapes are handled:
  * same message  - the chart carries the "sell limit" caption;
  * chart after   - "Gold sell limit" arrives as text, the chart follows
                    within ``chart_attach_window_min`` minutes.

Safety, in order:
  * the text must name ONE direction and the word limit, and not "now"
    (instant trades go through ``chart_attach``);
  * the chart's side must match the text, entry and SL come from printed
    prices, SL/TPs on the right sides of the entry;
  * with a fresh live price: the SL is not already crossed and the entry is
    within ``MAX_ENTRY_DISTANCE`` of the market (catches a misread digit);
  * nothing is placed while a position is open or another OPEN is in flight
    (single-position invariant), and once per announcement.

Everything is wrapped: a failure can never break the text pipeline.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import chart_attach, instruments

log = logging.getLogger(__name__)

# A limit entry further than this from the live mid is treated as a misread
# (e.g. 3,703 read as 3,783). Gold limits in this channel sit a few dollars
# to a few tens of dollars from price.
MAX_ENTRY_DISTANCE = 50.0

_BUY_RE = re.compile(r"\bbuy\b|شراء|شرا\b", re.IGNORECASE)
_SELL_RE = re.compile(r"\bsell\b|بيع", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit\b|ليمت|ليميت|لمت", re.IGNORECASE)
_NOW_RE = re.compile(r"\bnow\b|الان|الآن", re.IGNORECASE)

_IN_FLIGHT_OPEN = ("pending", "sent", "claimed", "watching")


def parse_pending_intent(text: str) -> str | None:
    """'BUY' / 'SELL' when the text announces a limit order, else None."""
    t = text or ""
    if not _LIMIT_RE.search(t) or _NOW_RE.search(t):
        return None
    buy, sell = bool(_BUY_RE.search(t)), bool(_SELL_RE.search(t))
    if buy == sell:
        return None
    return "BUY" if buy else "SELL"


def _only_alerts(conn: sqlite3.Connection, ids: list[int]) -> bool:
    if not ids:
        return True
    q = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT action_type FROM actions WHERE id IN ({q})", ids,
    ).fetchall()
    return all(r["action_type"] == "ALERT" for r in rows)


def _opens_since(conn: sqlite3.Connection, since_sqlite_ts: str) -> bool:
    """Any OPEN / OPEN_INSTANT queued at or after ``since`` (handled already)."""
    return conn.execute(
        "SELECT 1 FROM actions WHERE action_type IN ('OPEN','OPEN_INSTANT') "
        "AND created_at >= ? LIMIT 1",
        (since_sqlite_ts,),
    ).fetchone() is not None


def busy_reason(conn: sqlite3.Connection) -> str | None:
    """Why a new order must not be placed now, or None."""
    if conn.execute(
        "SELECT 1 FROM positions WHERE status='open' LIMIT 1",
    ).fetchone() is not None:
        return "a position is already open"
    q = ",".join("?" * len(_IN_FLIGHT_OPEN))
    if conn.execute(
        f"SELECT 1 FROM actions WHERE action_type IN ('OPEN','OPEN_INSTANT') "
        f"AND status IN ({q}) LIMIT 1",
        _IN_FLIGHT_OPEN,
    ).fetchone() is not None:
        return "another order is already pending"
    return None


def find_announcement(
    conn: sqlite3.Connection, *, chat_id: int, tg_message_id: int,
    window_min: float, topic: str = "", symbol: str = "XAUUSD",
    symbol_aliases=(), other_instruments=(),
) -> tuple[int, str, str] | None:
    """The recent "<side> limit" text this chart belongs to.

    Returns (messages.id, side, text) for the newest message in the same
    chat, within ``window_min`` minutes, that announced a limit with no
    levels (its own actions were only ALERTs) and that no OPEN has followed.
    A limit on another instrument never counts; when it is the newest one the
    chart is taken as its chart, unless ``topic`` names the traded symbol.
    """
    since = (datetime.now(timezone.utc) - timedelta(minutes=window_min))
    rows = conn.execute(
        "SELECT id, text, received_at FROM messages "
        "WHERE chat_id=? AND tg_message_id<>? AND received_at >= ? "
        "ORDER BY id DESC LIMIT 10",
        (chat_id, tg_message_id, since.strftime("%Y-%m-%d %H:%M:%S")),
    ).fetchall()
    for r in rows:
        side = parse_pending_intent(r["text"])
        if side is None:
            continue
        if instruments.names_other(
            r["text"], symbol, symbol_aliases, other_instruments,
        ):
            if instruments.names_symbol(topic, symbol, symbol_aliases):
                continue
            return None
        ids = [a["id"] for a in conn.execute(
            "SELECT id FROM actions WHERE source_msg_id=?", (r["id"],),
        ).fetchall()]
        if not _only_alerts(conn, ids):
            return None  # the text itself produced an order: nothing to add
        if _opens_since(conn, r["received_at"]):
            return None
        return r["id"], side, r["text"]
    return None


def maybe_start(
    conn: sqlite3.Connection,
    ai,
    *,
    chat_id: int,
    tg_message_id: int,
    text: str,
    image_bytes: bytes,
    inserted_ids: list[int],
    symbol: str,
    auto_execute_delay_sec: int,
    ai_log_path: Path | str,
    log_tags: dict,
    background: bool = True,
    topic: str = "",
    symbol_aliases=(),
    other_instruments=(),
) -> bool:
    """Start the pending pass when this chart belongs to a limit announcement.

    Called by ``chart_attach.maybe_start`` when no instant trade is waiting.
    Returns True if started. Never raises.
    """
    try:
        row = conn.execute(
            "SELECT id, received_at FROM messages WHERE chat_id=? AND tg_message_id=?",
            (chat_id, tg_message_id),
        ).fetchone()
        if row is None:
            return False
        msg_id = row["id"]
        side = parse_pending_intent(text)
        announce_text = text
        if side is not None:
            # Same message: only when the text pipeline produced no order.
            if not _only_alerts(conn, inserted_ids):
                return False
        else:
            found = find_announcement(
                conn, chat_id=chat_id, tg_message_id=tg_message_id,
                window_min=chart_attach._float_setting(conn, "chart_attach_window_min"),
                topic=topic, symbol=symbol, symbol_aliases=symbol_aliases,
                other_instruments=other_instruments,
            )
            if found is None:
                return False
            _, side, announce_text = found
        kwargs = dict(
            conn=conn, ai=ai, msg_id=msg_id, chat_id=chat_id, side=side,
            text=announce_text, image_bytes=image_bytes, symbol=symbol,
            auto_execute_delay_sec=auto_execute_delay_sec,
            ai_log_path=ai_log_path, log_tags=log_tags,
        )
        log.info("chart_pending start msg_id=%s side=%s LIMIT", msg_id, side)
        if background:
            threading.Thread(
                target=_run_safely, kwargs=kwargs,
                name=f"chart-pending-{msg_id}", daemon=True,
            ).start()
        else:
            _run_safely(**kwargs)
        return True
    except Exception:  # noqa: BLE001 — never break the live path
        log.exception("chart_pending maybe_start failed tg_msg_id=%s", tg_message_id)
        return False


def _run_safely(**kwargs) -> list[int]:
    try:
        return run(**kwargs)
    except Exception:  # noqa: BLE001
        log.exception("chart_pending run failed for msg_id=%s", kwargs.get("msg_id"))
        return []


def check_pending(
    reading: chart_attach.ChartReading,
    *,
    side: str,
    quote: tuple[float, float] | None,
) -> tuple[bool, str]:
    ok, reason = chart_attach.check_geometry(
        reading, side=side, what="the announced order",
    )
    if not ok:
        return ok, reason
    if quote is None:
        return True, ""  # stale price: the EA still refuses invalid stops
    bid, ask = quote
    if side == "BUY" and not reading.sl < bid:
        return False, f"BUY SL {reading.sl} is at or above the live bid {bid}"
    if side == "SELL" and not reading.sl > ask:
        return False, f"SELL SL {reading.sl} is at or below the live ask {ask}"
    mid = (bid + ask) / 2.0
    entry = (reading.entry_low + reading.entry_high) / 2.0
    if abs(entry - mid) > MAX_ENTRY_DISTANCE:
        return False, (
            f"chart entry {entry:g} is {abs(entry - mid):.2f} from the live "
            f"price {mid:.2f} (limit {MAX_ENTRY_DISTANCE:g}) — likely misread"
        )
    return True, ""


def run(
    *,
    conn: sqlite3.Connection,
    ai,
    msg_id: int,
    chat_id: int,
    side: str,
    text: str,
    image_bytes: bytes,
    symbol: str,
    auto_execute_delay_sec: int,
    ai_log_path: Path | str,
    log_tags: dict,
) -> list[int]:
    """Read the chart, check it, queue the pending OPEN (or an alert)."""
    label = f"{side} LIMIT"
    try:
        reading = chart_attach.read_chart(
            ai, image_bytes, text=text, expected_side=side, symbol=symbol,
            ai_log_path=ai_log_path, log_tags=log_tags,
            situation=chart_attach.PENDING_SITUATION,
            trade_line=f"The announced order is a {label} on {symbol}.",
            stage="chart_pending_read",
        )
    except Exception as e:  # noqa: BLE001
        log.exception("chart_pending read failed for msg_id=%s", msg_id)
        return chart_attach._insert_alert(
            conn, msg_id, log_tags,
            f"[chart] could not read the chart for the {label} "
            f"({chart_attach.describe_read_error(e)}); no order placed",
        )

    ok, reason = check_pending(
        reading, side=side, quote=chart_attach.market_quote(conn, symbol),
    )
    if ok:
        busy = busy_reason(conn)
        if busy:
            ok, reason = False, busy
    record = {
        "stage": "chart_pending_check", "msg_id": msg_id, "ok": ok,
        "reason": reason, "reading": chart_attach._describe(reading),
    }
    record.update(log_tags)
    chart_attach.log_call(ai_log_path, record)
    if not ok:
        log.warning("chart_pending rejected msg_id=%s: %s", msg_id, reason)
        return chart_attach._insert_alert(
            conn, msg_id, log_tags,
            f"[chart] {label} not placed: {reason}. "
            f"Read: {chart_attach._describe(reading)}",
        )

    from src.orchestrator import (
        SIGNAL_MEMORY_ENABLED, _persist_actions, _tag_inserted_actions,
    )
    from src.validators import OpenAction
    action = OpenAction(
        symbol=symbol, side=side,
        entry_low=reading.entry_low, entry_high=reading.entry_high,
        sl=reading.sl, tps=reading.tps, comment="from chart image",
        pending=True, pending_type="limit",
    )
    extras = {
        "estimated_tps": reading.estimated_tps,
        "tp_safety_margin": reading.tp_safety_margin,
    } if reading.estimated_tps else None
    ids = _persist_actions(
        conn, msg_id, [action], ai_log_path, auto_execute_delay_sec,
        is_backfill=False, payload_extras=extras,
    )
    _tag_inserted_actions(
        conn, ids,
        source_channel_id=log_tags.get("source_channel_id", ""),
        route_id=log_tags.get("route_id", ""),
    )
    if SIGNAL_MEMORY_ENABLED:
        try:
            from src import signal_memory
            signal_memory.clear_on_open(conn, chat_id)
        except Exception:  # noqa: BLE001
            log.exception("chart_pending: signal memory clear failed")
    log.info(
        "chart_pending queued %s ids=%s msg_id=%s %s",
        label, ids, msg_id, chart_attach._describe(reading),
    )
    return ids
