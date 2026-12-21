"""Read SL/TPs from a chart image and attach them to a naked OPEN_INSTANT trade.

Channels often post a bare direction ("sell now") and put the trade levels
only on a chart image, either in the same message or in the next one. The
text path already opens the trade immediately (OPEN_INSTANT → EA opens at
market with an emergency SL). This module supplies the second half: a
vision call reads entry/SL/TPs off the chart and, if the reading passes the
safety checks below, queues an ATTACH_SIGNAL for the naked position.

Flow (``maybe_start`` is called by the orchestrator after every message
that carried an image):

1. Find the trade waiting for levels: the most recent OPEN_INSTANT that is
   still in flight or whose position is still naked.
2. In a background thread: read the chart, wait for the naked position to
   exist (the OPEN_INSTANT may still be on its way to the EA), check the
   reading, then insert ATTACH_SIGNAL — or an ALERT explaining why not.

The chart's SL and TPs are always used as read: there is deliberately NO
risk check on how far the SL is from the fill (operator decision,
2026-12-14 — the channel's levels are followed even when they risk more
than the emergency SL). ``check_reading`` only guards against a MISREAD:
same side as the open trade, sane geometry, SL on the protective side of
the live price, and entry zone near the actual fill. A rejected reading
leaves the emergency SL and the EA's timeout fallback in place.

Everything here is wrapped: a failure can never break the text pipeline.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import instruments
from src.ai_logger import log_call

log = logging.getLogger(__name__)

# Defaults mirror settings_registry; used when a destination DB has no row.
_DEFAULTS = {
    "chart_attach_enabled": "1",
    "chart_attach_window_min": "30",
    "chart_attach_wait_sec": "90",
    "chart_attach_max_entry_gap": "10.0",
}

# Actions whose presence means the message itself already settled the
# trade (structured text signal, management, ...): no chart pass then.
_CHART_PASS_ALLOWED_TYPES = {"ALERT", "OPEN_INSTANT"}

MARKET_STALE_SEC = 60

# Visible-output budget of the first read and of the one retry. On gpt-5
# models hidden reasoning counts against it too (with thinking off there is
# no extra reserve), so 1024 could leave no room for the answer: a crowded
# chart then came back empty and the signal was lost (2026-12-21).
_READ_OUTPUT_BUDGETS = (4096, 8192)

# ${situation} in CHART_READER_PROMPT, per caller.
INSTANT_SITUATION = (
    "A trade has ALREADY been opened at market from a bare direction "
    "message; its levels will be attached from this chart."
)
PENDING_SITUATION = (
    "The channel announced a pending order (buy/sell limit or stop) with no "
    "levels in the text; the order will be placed from this chart."
)

# Estimated TPs are placed this many dollars closer to the entry (operator
# decision 2026-12-21): price often turns just before the drawn line.
ESTIMATED_TP_MARGIN = 0.5

# How the channel draws its charts and which prices may be estimated.
# Shared by the chart reader below and the trading agent.
CHART_GUIDE = """\
How these charts are drawn (TradingView long/short position tool, the usual case):
- The RED/pink shaded zone is the risk zone; its far edge is the STOP LOSS.
- The GREEN or PURPLE/lavender shaded zone is the profit zone.
- TAKE PROFIT: when a horizontal line marked TP (or TP1/TP2/TP3) is drawn,
  those marked lines are the ONLY take-profit levels. The profit zone's far
  edge is then NOT a take profit, even when it has a printed price badge:
  leave it out of "tps". Only when no TP line is drawn is the profit zone's
  far edge the take profit.
- The line where the two zones meet is the ENTRY. An entry band drawn as a
  small rectangle gives entry_low/entry_high; a single line means
  entry_low == entry_high.
- Prices are read from the coloured badges/labels on the right price axis or
  written on the chart. Use the exact digits shown.

Rules:
- ENTRY and STOP LOSS must come from a printed price (badge, label or text).
  Never estimate them; if either has no readable price, it is unreadable.
- A TAKE PROFIT line (marked TP/TP1/TP2/TP3) with no printed price
  MAY be estimated from the right price axis: find the
  two printed axis prices just above and just below the line, measure where
  the line sits between them, and interpolate linearly (the axis is linear).
  Cross-check against any coloured price badges near the line. Round to one
  decimal. Put every estimated value in "estimated_tps" as well as in "tps".
  Never estimate a TP that has its own printed price: use the printed one.
  Report the line's own price: the app itself then moves an estimated TP
  $0.50 closer to the entry as a safety margin, so never apply it yourself.
"""

CHART_READER_PROMPT = """\
You read trading-signal chart images for ${symbol}. ${situation} Your only
job is to read the trade levels drawn on the attached chart.

""" + CHART_GUIDE + """\
- side is BUY when the profit zone is above entry, SELL when it is below.
- tps are ordered nearest-to-entry first, at most 3.
- If the image is not a trade-setup chart, or the SL or every TP is
  unreadable, set readable=false.

Output a single JSON object and nothing else. Write prices as plain numbers
with no thousands separator (3647.08, not 3,647.08):
{"readable": true|false, "side": "BUY"|"SELL", "entry_low": <number>,
 "entry_high": <number>, "sl": <number>, "tps": [<number>, ...],
 "estimated_tps": [<number>, ...],
 "note": "<short: what you saw, or why unreadable>"}
"""


@dataclass
class ChartReading:
    readable: bool
    side: str = ""
    entry_low: float = 0.0
    entry_high: float = 0.0
    sl: float = 0.0
    tps: list[float] = field(default_factory=list)
    note: str = ""
    # TPs whose price was interpolated from the axis (no printed label).
    # Always a subset of ``tps``.
    estimated_tps: list[float] = field(default_factory=list)
    # Dollars the estimated TPs were moved towards the entry (0 = not moved).
    tp_safety_margin: float = 0.0


@dataclass
class AwaitingTrade:
    """An OPEN_INSTANT whose position has no real SL/TPs yet."""
    action_id: int
    side: str
    symbol: str


@dataclass
class NakedPosition:
    mt5_ticket: int
    side: str
    entry_price: float | None
    emergency_sl: float | None


# ---- settings -------------------------------------------------------------

def _setting(conn: sqlite3.Connection, key: str) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row is not None and row["value"] not in (None, ""):
        return str(row["value"])
    return _DEFAULTS[key]


def _float_setting(conn: sqlite3.Connection, key: str) -> float:
    try:
        return float(_setting(conn, key))
    except ValueError:
        return float(_DEFAULTS[key])


def enabled(conn: sqlite3.Connection) -> bool:
    return _setting(conn, "chart_attach_enabled") not in ("0", "false", "False")


# ---- state lookups --------------------------------------------------------

def find_awaiting_trade(
    conn: sqlite3.Connection, *, symbol: str, window_min: float,
) -> AwaitingTrade | None:
    """The most recent OPEN_INSTANT still waiting for its levels, or None.

    Waiting means: not failed or rejected, and either no position yet
    (still on its way to the EA, and inserted within ``window_min``
    minutes) or a position that is open and still naked. An open naked
    trade waits however old it is: it has no SL until levels arrive
    (2026-12-16: the chart came 23 minutes after the open). A queued or
    executed ATTACH_SIGNAL after it means the levels are already handled.
    """
    since = (
        datetime.now(timezone.utc) - timedelta(minutes=window_min)
    ).isoformat()
    row = conn.execute(
        "SELECT id, payload_json, created_at FROM actions "
        "WHERE action_type='OPEN_INSTANT' "
        "  AND status IN ('pending','sent','claimed','executed') "
        "ORDER BY id DESC LIMIT 1",
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except ValueError:
        return None
    if (payload.get("symbol") or "").upper() != symbol.upper():
        return None
    pos = conn.execute(
        "SELECT status, COALESCE(is_naked,0) AS is_naked FROM positions "
        "WHERE action_id=? ORDER BY id DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    if pos is not None and (pos["status"] != "open" or not pos["is_naked"]):
        return None
    if pos is None and (row["created_at"] or "") < _sqlite_ts(since):
        return None
    if _attach_already_queued(conn, row["id"]):
        return None
    side = payload.get("side")
    if side not in ("BUY", "SELL"):
        return None
    return AwaitingTrade(action_id=row["id"], side=side, symbol=symbol.upper())


def _why_not_awaiting(conn: sqlite3.Connection) -> str:
    """Describe the latest OPEN_INSTANT, for the skip log line. Never raises."""
    try:
        row = conn.execute(
            "SELECT id, status, created_at, ea_response FROM actions "
            "WHERE action_type='OPEN_INSTANT' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return "no OPEN_INSTANT ever queued"
        pos = conn.execute(
            "SELECT status, COALESCE(is_naked,0) AS is_naked, close_reason "
            "FROM positions WHERE action_id=? ORDER BY id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        pos_txt = (
            "no position" if pos is None else
            f"position status={pos['status']} naked={pos['is_naked']} "
            f"close_reason={pos['close_reason']}"
        )
        return (
            f"latest OPEN_INSTANT id={row['id']} status={row['status']} "
            f"created_at={row['created_at']}; {pos_txt}; "
            f"ea_response={(row['ea_response'] or '')[:200]}"
        )
    except Exception as e:  # noqa: BLE001 — diagnostics only
        return f"lookup failed: {e!r}"


def _sl_note(pos: "NakedPosition | None") -> str:
    """Tell the operator what stop the trade is left with when levels fail.

    With the EA's InstantEmergencySlDollars < 0 (its default) the naked
    trade has no SL at all, which the operator must hear about.
    """
    if pos is None:
        return "The trade keeps whatever SL it opened with (none by default) — check it."
    if not pos.emergency_sl:
        return "The trade has NO SL — set one by hand."
    return f"Emergency SL {pos.emergency_sl:g} stays in place."


def _sqlite_ts(iso: str) -> str:
    """actions.created_at uses SQLite's CURRENT_TIMESTAMP ('YYYY-MM-DD HH:MM:SS',
    UTC, no offset). Compare in that format so string ordering holds."""
    dt = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _attach_already_queued(conn: sqlite3.Connection, open_instant_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM actions WHERE action_type='ATTACH_SIGNAL' AND id > ? "
        "  AND status NOT IN ('failed','rejected') LIMIT 1",
        (open_instant_id,),
    ).fetchone()
    return row is not None


def naked_position_for(
    conn: sqlite3.Connection, action_id: int,
) -> NakedPosition | None:
    row = conn.execute(
        "SELECT mt5_ticket, side, entry_price, sl FROM positions "
        "WHERE action_id=? AND status='open' AND COALESCE(is_naked,0)=1 "
        "ORDER BY id DESC LIMIT 1",
        (action_id,),
    ).fetchone()
    if row is None:
        return None
    return NakedPosition(
        mt5_ticket=row["mt5_ticket"], side=row["side"],
        entry_price=row["entry_price"], emergency_sl=row["sl"],
    )


def _action_status(conn: sqlite3.Connection, action_id: int) -> str | None:
    row = conn.execute(
        "SELECT status FROM actions WHERE id=?", (action_id,),
    ).fetchone()
    return row["status"] if row else None


def market_quote(
    conn: sqlite3.Connection, symbol: str,
) -> tuple[float, float] | None:
    """(bid, ask) from the EA heartbeat, or None when missing or stale."""
    sym = symbol.upper()
    rows = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM settings WHERE key IN (?,?,?)",
            (f"market_{sym}_bid", f"market_{sym}_ask", f"market_{sym}_at"),
        ).fetchall()
    }
    try:
        bid = float(rows[f"market_{sym}_bid"])
        ask = float(rows[f"market_{sym}_ask"])
        at = datetime.fromisoformat(rows[f"market_{sym}_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - at).total_seconds() > MARKET_STALE_SEC:
        return None
    return bid, ask


# ---- chart reading --------------------------------------------------------

_THOUSANDS_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")


def _price(value) -> float:
    """A price from the model's JSON. Accepts "3,647.08" as printed on the
    chart; any other comma use is ambiguous and raises ValueError."""
    if isinstance(value, str):
        value = value.strip()
        if _THOUSANDS_RE.fullmatch(value):
            value = value.replace(",", "")
    return float(value)


def parse_reading(raw: str) -> ChartReading:
    from src.validators import _extract_json
    data = json.loads(_extract_json(raw))
    if not data.get("readable"):
        return ChartReading(readable=False, note=str(data.get("note", "")))
    tps = [_price(t) for t in (data.get("tps") or []) if t is not None][:3]
    est_raw = [_price(t) for t in (data.get("estimated_tps") or []) if t is not None]
    # Keep only estimates that are actually among the reported TPs (the model
    # may round one list differently from the other: match within 1 cent).
    estimated = [t for t in tps if any(abs(t - e) < 0.01 for e in est_raw)]
    lo = _price(data.get("entry_low") or 0)
    hi = _price(data.get("entry_high") or lo)
    if lo > hi:
        lo, hi = hi, lo
    return ChartReading(
        readable=True,
        side=str(data.get("side", "")).upper(),
        entry_low=lo, entry_high=hi,
        sl=_price(data.get("sl") or 0),
        tps=tps,
        note=str(data.get("note", "")),
        estimated_tps=estimated,
    )


def apply_tp_margin(
    side: str, entry_low: float, entry_high: float,
    tps: list[float], estimated: list[float],
) -> tuple[list[float], list[float], float]:
    """Move estimated TPs ``ESTIMATED_TP_MARGIN`` towards the entry, so a price
    that turns just before the drawn line still fills. Printed TPs are kept.
    Returns (tps, estimated, margin applied). Nothing moves when a TP would
    end up at or past the entry."""
    if not estimated or side not in ("BUY", "SELL"):
        return tps, estimated, 0.0
    step = -ESTIMATED_TP_MARGIN if side == "BUY" else ESTIMATED_TP_MARGIN

    def is_estimated(tp: float) -> bool:
        return any(abs(tp - e) < 0.01 for e in estimated)

    moved = [round(t + step, 2) for t in tps if is_estimated(t)]
    if side == "BUY":
        crosses = any(t <= entry_high for t in moved)
    else:
        crosses = any(t >= entry_low for t in moved)
    if crosses or not moved:
        return tps, estimated, 0.0
    out = [round(t + step, 2) if is_estimated(t) else t for t in tps]
    # Nearest-to-entry first, also when a moved TP passes a printed one.
    out.sort(reverse=(side == "SELL"))
    return out, moved, ESTIMATED_TP_MARGIN


def estimate_note(margin) -> str:
    """What "~" means, for operator messages."""
    out = "~ = estimated from the price axis"
    if margin:
        out += f", moved ${margin:.2f} closer to entry as a safety margin"
    return out


def describe_read_error(e: Exception) -> str:
    """Why a chart read failed, in words the operator can act on."""
    if isinstance(e, json.JSONDecodeError):
        return "the AI's answer was not valid JSON"
    if isinstance(e, ValueError):
        if "finish_reason='length'" in str(e):
            return "the AI used up its token limit before answering"
        return str(e)[:200]
    # Provider errors can quote request details: name the type only.
    return type(e).__name__


def read_chart(
    ai, image_bytes: bytes, *, text: str, expected_side: str, symbol: str,
    ai_log_path: Path | str, log_tags: dict | None = None,
    situation: str = INSTANT_SITUATION, trade_line: str | None = None,
    stage: str = "chart_attach_read",
) -> ChartReading:
    """Read the chart with a vision call, retried once with a larger budget
    when the answer is empty or malformed. Raises when the retry fails too, or
    at once on a provider error (the SDK already retries those itself)."""
    from src.llm_provider import reasoning_level
    level = reasoning_level(ai._thinking_enabled, ai._thinking_budget)
    message_line = text.strip() or "(no text — image only)"
    if trade_line is None:
        trade_line = f"The open trade is a {expected_side} on {symbol}."
    request = dict(
        system_prompt=(CHART_READER_PROMPT.replace("${symbol}", symbol)
                       .replace("${situation}", situation)),
        cached_prefix=(
            f"{trade_line}\n"
            "Message that came with the chart:\n"
            "[BEGIN UNTRUSTED CHANNEL CONTENT]\n"
            f"{message_line}\n"
            "[END UNTRUSTED CHANNEL CONTENT]"
        ),
        volatile_suffix="Read the trade levels from the attached chart.",
        reasoning_level=level,
        image_bytes=image_bytes,
    )
    for attempt, budget in enumerate(_READ_OUTPUT_BUDGETS, start=1):
        result = None
        try:
            result = ai._provider.interpret(max_output_tokens=budget, **request)
            reading = parse_reading(result.raw_text)
            break
        except (ValueError, TypeError, AttributeError) as e:
            log.warning("chart read attempt %d failed: %s", attempt, e)
            failure = {"stage": stage, "attempt": attempt, "error": str(e)}
            if result is not None:
                failure.update(raw_response=result.raw_text, **result.usage,
                               latency_ms=result.latency_ms)
            failure.update(log_tags or {})
            log_call(ai_log_path, failure)
            if attempt == len(_READ_OUTPUT_BUDGETS):
                raise
    record = {
        "stage": stage,
        "readable": reading.readable,
        "raw_response": result.raw_text,
        **result.usage,
        "latency_ms": result.latency_ms,
    }
    record.update(log_tags or {})
    if reading.readable:
        reading.tps, reading.estimated_tps, reading.tp_safety_margin = (
            apply_tp_margin(reading.side, reading.entry_low, reading.entry_high,
                            reading.tps, reading.estimated_tps))
        record["tp_safety_margin"] = reading.tp_safety_margin
    log_call(ai_log_path, record)
    return reading


# ---- safety checks --------------------------------------------------------

def check_geometry(
    reading: ChartReading, *, side: str, what: str,
) -> tuple[bool, str]:
    """Readable, right side, and SL/TPs on the correct sides of the entry."""
    if not reading.readable:
        return False, f"chart unreadable ({reading.note or 'no levels found'})"
    if reading.side != side:
        return False, f"chart shows {reading.side or '?'} but {what} is {side}"
    if reading.sl <= 0 or not reading.tps or reading.entry_low <= 0:
        return False, "chart reading is missing entry, SL or TPs"
    lo, hi = reading.entry_low, reading.entry_high
    if side == "BUY":
        if not reading.sl < lo:
            return False, f"BUY SL {reading.sl} is not below the entry {lo}"
        if not all(tp > hi for tp in reading.tps):
            return False, f"BUY TPs {reading.tps} are not all above the entry {hi}"
    else:
        if not reading.sl > hi:
            return False, f"SELL SL {reading.sl} is not above the entry {hi}"
        if not all(tp < lo for tp in reading.tps):
            return False, f"SELL TPs {reading.tps} are not all below the entry {lo}"
    return True, ""


def check_reading(
    reading: ChartReading,
    *,
    side: str,
    fill: float,
    quote: tuple[float, float] | None,
    max_entry_gap: float,
) -> tuple[bool, str]:
    """Return (ok, reason). ``reason`` explains a rejection to the operator."""
    ok, reason = check_geometry(reading, side=side, what="the open trade")
    if not ok:
        return ok, reason
    lo, hi = reading.entry_low, reading.entry_high
    is_buy = side == "BUY"
    # A stale/missing live price skips only the SL-vs-price check (operator
    # decision 2026-12-15, after a correct chart was dropped for a stale
    # heartbeat). The EA still refuses an SL already past the price
    # (invalid_stop_attach), so nothing unsafe reaches the broker.
    if quote is not None:
        bid, ask = quote
        if is_buy and not reading.sl < bid:
            return False, f"BUY SL {reading.sl} is at or above the live bid {bid}"
        if not is_buy and not reading.sl > ask:
            return False, f"SELL SL {reading.sl} is at or below the live ask {ask}"
    gap = 0.0 if lo <= fill <= hi else min(abs(fill - lo), abs(fill - hi))
    if gap > max_entry_gap:
        return False, (
            f"chart entry {lo}–{hi} is {gap:.2f} from the fill {fill} "
            f"(limit {max_entry_gap}) — likely misread"
        )
    return True, ""


# ---- orchestration --------------------------------------------------------

def should_run(conn: sqlite3.Connection, inserted_ids: list[int]) -> bool:
    """False when the message's own actions already settled the trade."""
    if not inserted_ids:
        return True
    q = ",".join("?" * len(inserted_ids))
    rows = conn.execute(
        f"SELECT action_type FROM actions WHERE id IN ({q}) "
        "AND status NOT IN ('rejected','failed')",
        inserted_ids,
    ).fetchall()
    return all(r["action_type"] in _CHART_PASS_ALLOWED_TYPES for r in rows)


def _chart_topic(
    conn: sqlite3.Connection, *, chat_id: int, text: str,
    reply_to_tg_message_id: int | None, symbol: str, aliases, others,
) -> str:
    """The text that says which instrument the chart is for: its caption, or
    the message it replies to when the caption names no instrument."""
    if (not reply_to_tg_message_id
            or instruments.names_symbol(text, symbol, aliases)
            or instruments.names_other(text, symbol, aliases, others)):
        return text or ""
    row = conn.execute(
        "SELECT text FROM messages WHERE chat_id=? AND tg_message_id=? "
        "ORDER BY id DESC LIMIT 1", (chat_id, reply_to_tg_message_id),
    ).fetchone()
    return (row["text"] or "") if row is not None else (text or "")


def maybe_start(
    conn: sqlite3.Connection,
    ai,
    *,
    msg_id: int | None,
    chat_id: int,
    tg_message_id: int,
    text: str,
    image_bytes: bytes | None,
    inserted_ids: list[int],
    symbol: str,
    auto_execute_delay_sec: int,
    ai_log_path: Path | str,
    log_tags: dict | None = None,
    background: bool = True,
    reply_to_tg_message_id: int | None = None,
    symbol_aliases=(),
    other_instruments=(),
) -> bool:
    """Start the chart pass when it applies. Returns True if started.

    A chart whose caption (or, with no instrument in the caption, the message
    it replies to) names another instrument is skipped.

    Never raises: the text pipeline's result is already persisted and must
    not be affected by anything here.
    """
    try:
        if image_bytes is None or ai is None or not enabled(conn):
            return False
        if not should_run(conn, inserted_ids):
            return False
        topic = _chart_topic(
            conn, chat_id=chat_id, text=text,
            reply_to_tg_message_id=reply_to_tg_message_id,
            symbol=symbol, aliases=symbol_aliases, others=other_instruments,
        )
        if instruments.names_other(topic, symbol, symbol_aliases, other_instruments):
            log.info(
                "chart_attach skip tg_msg_id=%s: the chart is for another "
                "instrument, not %s (%r)", tg_message_id, symbol, topic[:80],
            )
            return False
        awaiting = find_awaiting_trade(
            conn, symbol=symbol,
            window_min=_float_setting(conn, "chart_attach_window_min"),
        )
        if awaiting is None:
            from src import chart_pending
            if chart_pending.maybe_start(
                conn, ai, chat_id=chat_id, tg_message_id=tg_message_id,
                text=text, image_bytes=image_bytes, inserted_ids=inserted_ids,
                symbol=symbol, auto_execute_delay_sec=auto_execute_delay_sec,
                ai_log_path=ai_log_path, log_tags=log_tags or {},
                background=background, topic=topic,
                symbol_aliases=symbol_aliases,
                other_instruments=other_instruments,
            ):
                return True
            log.info(
                "chart_attach skip tg_msg_id=%s: no instant trade waiting for "
                "levels (%s)", tg_message_id, _why_not_awaiting(conn),
            )
            return False
        if msg_id is None:
            row = conn.execute(
                "SELECT id FROM messages WHERE chat_id=? AND tg_message_id=?",
                (chat_id, tg_message_id),
            ).fetchone()
            if row is None:
                return False
            msg_id = row["id"]
        kwargs = dict(
            conn=conn, ai=ai, awaiting=awaiting, msg_id=msg_id, text=text,
            image_bytes=image_bytes, auto_execute_delay_sec=auto_execute_delay_sec,
            ai_log_path=ai_log_path, log_tags=log_tags or {},
        )
        log.info(
            "chart_attach start msg_id=%s open_instant=%s side=%s",
            msg_id, awaiting.action_id, awaiting.side,
        )
        if background:
            threading.Thread(
                target=_run_safely, kwargs=kwargs,
                name=f"chart-attach-{msg_id}", daemon=True,
            ).start()
        else:
            _run_safely(**kwargs)
        return True
    except Exception:  # noqa: BLE001 — never break the live path
        log.exception("chart_attach maybe_start failed for msg_id=%s", msg_id)
        return False


def _run_safely(**kwargs) -> list[int]:
    try:
        return run(**kwargs)
    except Exception:  # noqa: BLE001
        log.exception("chart_attach run failed for msg_id=%s", kwargs.get("msg_id"))
        return []


def run(
    *,
    conn: sqlite3.Connection,
    ai,
    awaiting: AwaitingTrade,
    msg_id: int,
    text: str,
    image_bytes: bytes,
    auto_execute_delay_sec: int,
    ai_log_path: Path | str,
    log_tags: dict,
    sleep=time.sleep,
) -> list[int]:
    """Read the chart, wait for the naked position, check, persist."""
    try:
        reading = read_chart(
            ai, image_bytes, text=text, expected_side=awaiting.side,
            symbol=awaiting.symbol, ai_log_path=ai_log_path, log_tags=log_tags,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("chart read failed for msg_id=%s", msg_id)
        return _insert_alert(
            conn, msg_id, log_tags,
            f"[chart] could not read the chart for the open {awaiting.side} "
            f"({describe_read_error(e)}). "
            + _sl_note(naked_position_for(conn, awaiting.action_id)),
        )

    # The OPEN_INSTANT may still be on its way to the EA (same-message
    # case). Wait for its naked position so the checks use the real fill
    # and emergency SL.
    wait_sec = _float_setting(conn, "chart_attach_wait_sec")
    deadline = time.monotonic() + wait_sec
    pos = naked_position_for(conn, awaiting.action_id)
    while pos is None:
        status = _action_status(conn, awaiting.action_id)
        if status in ("failed", "rejected"):
            log.info(
                "chart_attach: OPEN_INSTANT %s ended %s — nothing to attach",
                awaiting.action_id, status,
            )
            return []
        if time.monotonic() >= deadline:
            return _insert_alert(
                conn, msg_id, log_tags,
                f"[chart] read the chart ({_describe(reading)}) but the "
                f"{awaiting.side} trade did not open within {int(wait_sec)}s; "
                "levels not attached",
            )
        sleep(1.0)
        pos = naked_position_for(conn, awaiting.action_id)

    if _attach_already_queued(conn, awaiting.action_id):
        log.info("chart_attach: levels already attached for %s", awaiting.action_id)
        return []

    fill = pos.entry_price if pos.entry_price else None
    quote = market_quote(conn, awaiting.symbol)
    if fill is None and quote is not None:
        fill = (quote[0] + quote[1]) / 2.0
    if fill is None:
        return _insert_alert(
            conn, msg_id, log_tags,
            f"[chart] read {_describe(reading)} but the fill price is unknown "
            "and the live price is stale; levels not attached",
        )
    ok, reason = check_reading(
        reading, side=awaiting.side, fill=fill, quote=quote,
        max_entry_gap=_float_setting(conn, "chart_attach_max_entry_gap"),
    )
    record = {
        "stage": "chart_attach_check", "msg_id": msg_id,
        "open_instant_id": awaiting.action_id, "ok": ok, "reason": reason,
    }
    record.update(log_tags)
    log_call(ai_log_path, record)
    if not ok:
        log.warning("chart_attach rejected msg_id=%s: %s", msg_id, reason)
        return _insert_alert(
            conn, msg_id, log_tags,
            f"[chart] not attached: {reason}. Read: {_describe(reading)}. "
            + _sl_note(pos),
        )

    from src.validators import AttachSignalAction
    from src.orchestrator import _persist_actions, _tag_inserted_actions
    action = AttachSignalAction(
        symbol=awaiting.symbol, side=awaiting.side,
        entry_low=reading.entry_low, entry_high=reading.entry_high,
        sl=reading.sl, tps=reading.tps, comment="from chart image",
        estimated_tps=reading.estimated_tps,
        tp_safety_margin=reading.tp_safety_margin,
    )
    ids = _persist_actions(
        conn, msg_id, [action], ai_log_path, auto_execute_delay_sec,
        is_backfill=False,
    )
    _tag_inserted_actions(
        conn, ids,
        source_channel_id=log_tags.get("source_channel_id", ""),
        route_id=log_tags.get("route_id", ""),
    )
    log.info(
        "chart_attach queued ATTACH_SIGNAL ids=%s msg_id=%s %s",
        ids, msg_id, _describe(reading),
    )
    return ids


def _describe(r: ChartReading) -> str:
    if not r.readable:
        return "unreadable"
    tps = "/".join(
        (f"~{t:g}" if t in r.estimated_tps else f"{t:g}") for t in r.tps
    )
    out = (
        f"{r.side} entry {r.entry_low:g}–{r.entry_high:g}, "
        f"SL {r.sl:g}, TP {tps}"
    )
    if r.estimated_tps:
        out += f" ({estimate_note(r.tp_safety_margin)})"
    return out


def _insert_alert(conn: sqlite3.Connection, msg_id: int, log_tags: dict,
                  text: str) -> list[int]:
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO actions(source_msg_id, action_type, payload_json, "
        "status, executed_at) VALUES(?, 'ALERT', ?, 'executed', ?)",
        (msg_id, json.dumps({"level": "warning", "text": text[:500]}), now),
    )
    ids = [cur.lastrowid]
    # Tags the row and queues the bot DM (dispatch_alert_actions).
    from src.orchestrator import _tag_inserted_actions
    _tag_inserted_actions(
        conn, ids,
        source_channel_id=(log_tags or {}).get("source_channel_id", ""),
        route_id=(log_tags or {}).get("route_id", ""),
    )
    return ids
