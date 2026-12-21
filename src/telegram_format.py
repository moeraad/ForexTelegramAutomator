import re


def _attach_tps(payload: dict, sep: str, fmt) -> str:
    """Join an ATTACH_SIGNAL's TPs, prefixing axis-estimated ones with ~."""
    est = [e for e in (payload.get("estimated_tps") or [])
           if isinstance(e, (int, float))]
    parts = []
    for t in payload.get("tps", []) or []:
        mark = "~" if isinstance(t, (int, float)) and any(
            abs(t - e) < 0.01 for e in est) else ""
        parts.append(mark + fmt(t))
    return sep.join(parts)


def _estimate_note(payload: dict) -> str:
    """What "~" means on this action's TPs, or "" when none is estimated."""
    if not payload.get("estimated_tps"):
        return ""
    from src.chart_attach import estimate_note
    return estimate_note(payload.get("tp_safety_margin"))


def render_manual_prefix(payload: dict) -> str:
    """Prefix manual (GUI-placed) trades so DMs are unambiguous."""
    return "🛠 MANUAL " if isinstance(payload, dict) and payload.get("manual") else ""


def _reply_context_block(reply_parent_text: str | None) -> str:
    """Return a short '↳ in reply to' block for DM notifications, or
    an empty string when the action's source message wasn't a reply or
    the parent isn't available. Helps the operator see the same
    antecedent the AI used (e.g. "cancel that order" was a reply to
    a specific limit-order signal)."""
    if not reply_parent_text:
        return ""
    snippet = reply_parent_text.strip()
    if len(snippet) > 160:
        snippet = snippet[:160] + "..."
    return f"\n↳ in reply to: \"{snippet}\""


def render_action_notification(
    action_id: int, action_type: str, payload: dict,
    source_text: str, auto_execute_delay_sec: int,
    reply_parent_text: str | None = None,
) -> str:
    when = "now" if auto_execute_delay_sec <= 0 else f"in {auto_execute_delay_sec}s"
    reply = _reply_context_block(reply_parent_text)
    if action_type == "OPEN":
        tps = _attach_tps(payload, " / ", str)
        image_note = ""
        if payload.get("comment") == "from chart image":
            kind = "LIMIT order" if payload.get("pending") else "signal"
            image_note = f"🖼 {kind} levels read from the chart image\n"
            if payload.get("estimated_tps"):
                image_note += _estimate_note(payload) + "\n"
            image_note += "\n"
        if payload.get("image_corrected"):
            reason = payload.get("image_fallback_reason", "")
            reason_snippet = (reason[:100] + "…") if len(reason) > 100 else reason
            image_note = (
                f"⚠️ Values corrected from chart image\n"
                f"   (text had: {reason_snippet})\n\n"
            )
        return (
            f"{render_manual_prefix(payload)}🟢 NEW SIGNAL #{action_id}  (auto-execute {when})\n\n"
            f"{image_note}"
            f"OPEN {payload['side']} {payload['symbol']}\n"
            f"Entry: {payload['entry_low']}–{payload['entry_high']}\n"
            f"SL:    {payload['sl']}\n"
            f"TPs:   {tps}\n\n"
            f"Source: \"{source_text[:120]}\"{reply}"
        )
    if action_type == "ATTACH_SIGNAL":
        tps = _attach_tps(payload, " / ", str)
        chart_note = (
            "🖼 Levels read from the chart image\n\n"
            if payload.get("comment") == "from chart image" else ""
        )
        if payload.get("estimated_tps"):
            chart_note += _estimate_note(payload) + "\n\n"
        return (
            f"📎 ATTACH SIGNAL #{action_id}  (auto {when})\n\n"
            f"{chart_note}"
            f"{payload.get('side', '')} {payload.get('symbol', '')}\n"
            f"Entry: {payload.get('entry_low')}–{payload.get('entry_high')}\n"
            f"SL:    {payload.get('sl')}\n"
            f"TPs:   {tps}\n\n"
            f"Source: \"{source_text[:120]}\"{reply}"
        )
    if action_type == "MODIFY":
        return (
            f"🔧 MODIFY #{action_id}  (auto {when})\n"
            f"Ticket: {payload['mt5_ticket']}\n"
            f"new_sl: {payload.get('new_sl')}  new_tp: {payload.get('new_tp')}\n\n"
            f"Source: \"{source_text[:120]}\"{reply}"
        )
    if action_type == "CLOSE":
        return (
            f"🔴 CLOSE #{action_id}  (auto {when})\n"
            f"Ticket: {payload['mt5_ticket']}\n"
            f"Reason: {payload.get('reason','')}\n\n"
            f"Source: \"{source_text[:120]}\"{reply}"
        )
    if action_type == "CLOSE_ALL":
        return (
            f"🔴 CLOSE_ALL #{action_id}  (auto {when})\n"
            f"Symbol: {payload['symbol']}\n"
            f"Reason: {payload.get('reason','')}\n\n"
            f"Source: \"{source_text[:120]}\"{reply}"
        )
    if action_type == "ALERT":
        level = payload.get("level", "info").upper()
        return f"⚠️ ALERT [{level}] #{action_id}\n{payload.get('text','')}{reply}"
    return f"#{action_id} {action_type}: {payload}{reply}"


# ---- Phase 5: terminal-state + MT5-event notifications ------------------
#
# Per project policy (fully automated, no approval gate): the bot only
# notifies the operator about ACTIONS THAT HAPPENED and MT5 EVENTS.
# These two renderers produce the bodies for those DMs.

_STATUS_GLYPH = {
    "executed": "✅",
    "failed":   "❌",
    "rejected": "🚫",
}


def _payload_summary(
    action_type: str, payload: dict, *,
    actual_entry: float | None = None,
    actual_volume: float | None = None,
    actual_sl: float | None = None,
) -> str:
    """One-line summary of an action's payload for terminal notifications.

    `actual_entry` (optional, OPEN only): the broker-reported fill price
    for the position created by this action. When supplied, the OPEN
    summary shows BOTH the channel signal's entry zone (intent) and the
    actual fill price (reality), so the operator can see at a glance how
    far the chase landed from the analyst's plan.

    `actual_volume` (optional, OPEN only): broker-reported filled lot
    size. EA computes it at fill time via LotsPer100Balance / risk cap,
    so it's only known after execution. Surfaced in the OPEN summary as
    "lots 0.61". Combined format:
        "BUY XAUUSD lots 0.61 signal-entry 4555-4553 actual 4554.20 sl ..."
    """
    if action_type == "OPEN":
        tps = _attach_tps(payload, ",", str)
        actual_part = (
            f" actual {actual_entry:.2f}" if actual_entry is not None else ""
        )
        lots_part = (
            f" lots {actual_volume:.2f}" if actual_volume is not None else ""
        )
        return (
            f"{payload.get('side','?')} {payload.get('symbol','XAUUSD')}"
            f"{lots_part} "
            f"signal-entry {payload.get('entry_low')}-{payload.get('entry_high')}"
            f"{actual_part} "
            f"sl {payload.get('sl')} tps [{tps}]"
            + (" · LIMIT" if payload.get("pending") else "")
            + (" · from the chart image"
               if payload.get("comment") == "from chart image" else "")
        )
    if action_type == "OPEN_INSTANT":
        # "SELL XAUUSD lots 0.92 at 3703.37 · no SL yet (waiting for levels)"
        parts = [f"{payload.get('side','?')} {payload.get('symbol','XAUUSD')}"]
        if actual_volume is not None:
            parts.append(f"lots {actual_volume:.2f}")
        if actual_entry is not None:
            parts.append(f"at {actual_entry:.2f}")
        head = " ".join(parts)
        if actual_sl:
            stop = f"emergency SL {actual_sl:.2f}"
        elif actual_entry is not None:
            stop = "no SL yet"
        else:
            stop = ""
        if stop:
            head += f" · {stop} (waiting for the signal's levels)"
        return head
    if action_type == "ATTACH_SIGNAL":
        # "SELL SL 3720.27 · TP 3629.57 · from the chart image"
        tps = _attach_tps(payload, " / ", lambda t: f"{t:g}")
        sl = payload.get("sl")
        out = f"{payload.get('side','?')} SL {sl:g}" if isinstance(sl, (int, float)) \
            else f"{payload.get('side','?')} SL {sl}"
        if tps:
            out += f" · TP {tps}"
        if payload.get("comment") == "from chart image":
            out += " · from the chart image"
        if payload.get("estimated_tps"):
            out += f" ({_estimate_note(payload)})"
        return out
    if action_type == "MOVE_SL":
        return f"price={payload.get('price')}"
    if action_type == "CLOSE_PARTIAL":
        return f"fraction={payload.get('fraction', 0.5)}"
    if action_type == "REINFORCE":
        return f"side={payload.get('side','?')}"
    if action_type == "REOPEN_LAST":
        return f"within_hours={payload.get('within_hours', 24)}"
    if action_type == "TIGHTEN_SL":
        return f"by_fraction={payload.get('by_fraction', 0.5)}"
    if action_type == "MODIFY":
        return (
            f"ticket={payload.get('mt5_ticket')} "
            f"new_sl={payload.get('new_sl')} new_tp={payload.get('new_tp')}"
        )
    if action_type == "CLOSE":
        return f"ticket={payload.get('mt5_ticket')} reason={payload.get('reason','')}"
    if action_type == "CLOSE_ALL":
        return f"symbol={payload.get('symbol','?')} reason={payload.get('reason','')}"
    if action_type == "ALERT":
        return f"[{payload.get('level','info').upper()}] {payload.get('text','')}"
    # MOVE_SL_BE, CLOSE_FULL, anything new/empty:
    return ""


def render_action_terminal(
    action_id: int, action_type: str, status: str,
    payload: dict, ea_response: str,
    *,
    actual_entry: float | None = None,
    actual_volume: float | None = None,
    actual_sl: float | None = None,
    source_channel_name: str = "",
    reply_parent_text: str | None = None,
) -> str:
    """One-line DM for an action that just reached a terminal state.

    Status glyph + action type + concise payload summary + EA reason if any.
    Examples:
      "✅ #42 MOVE_SL_BE executed"
      "🚫 #43 CLOSE_PARTIAL rejected — fraction=0.5 (no_open_position)"
      "✅ #137 OPEN executed — BUY XAUUSD lots 0.61 signal-entry 4575-4577 actual 4576.42 sl 4566 tps [4588,4600,4610]"
      "✅ #137 OPEN executed [from: SMC Daily] — BUY XAUUSD ..."

    Args:
        actual_entry: optional broker fill price (OPEN only).
        actual_volume: optional broker-filled lot size (OPEN only).
        source_channel_name: Step 12 — when the destination receives
            messages from multiple channels (aggregate routing), prefix
            the DM with the originating channel so the operator can tell
            them apart. Pass "" (default) for single-channel destinations.
    """
    glyph = _STATUS_GLYPH.get(status, "•")
    body = _payload_summary(
        action_type, payload,
        actual_entry=actual_entry,
        actual_volume=actual_volume,
        actual_sl=actual_sl,
    )
    if action_type == "CLOSE_PARTIAL" and status == "executed":
        partial = _partial_close_summary(ea_response)
        if partial is not None:
            body, ea_response = partial, ""
    head = f"{render_manual_prefix(payload)}{glyph} #{action_id} {action_type} {status}"
    if source_channel_name:
        head += f" [from: {source_channel_name}]"
    parts = [head]
    if body:
        parts.append(f"— {body}")
    if ea_response:
        parts.append(f"({ea_response})")
    line = " ".join(parts)
    # When the source message was a Telegram reply, append a short
    # "↳ in reply to" tail so the operator sees the same antecedent the
    # AI used (e.g. CANCEL_PENDING fired because the operator's
    # "cancel that order" was a reply to a specific limit-order signal).
    reply_tail = _reply_context_block(reply_parent_text)
    if reply_tail:
        line += reply_tail
    return line


_PARTIAL_RESULT_RE = re.compile(
    r"closed=(?P<closed>[\d.]+)\s+vol=(?P<before>[\d.]+)->(?P<after>[\d.]+)"
    r"\s+pnl=(?P<pnl>-?[\d.]+)"
)


def _money(pnl: float) -> str:
    sign = "+" if pnl >= 0 else "−"
    return f"{'💰' if pnl >= 0 else '🔻'} P/L {sign}${abs(pnl):,.2f}"


def _partial_close_summary(ea_response: str) -> str | None:
    """'closed 0.49 of 0.98 lots · 💰 P/L +$182.16 · 0.49 left' from the EA's
    CLOSE_PARTIAL reply 'closed=0.49 vol=0.98->0.49 pnl=182.16'. The P/L is
    that partial deal's net result (profit + swap + commission)."""
    m = _PARTIAL_RESULT_RE.search(ea_response or "")
    if not m:
        return None
    closed, before, after = (float(m[k]) for k in ("closed", "before", "after"))
    return (f"closed {closed:.2f} of {before:.2f} lots · {_money(float(m['pnl']))}"
            f" · {after:.2f} left")


def render_staged_partial(
    *, ticket: int, side: str, symbol: str, closed: float,
    original_volume: float, remaining: float, pnl: float,
    new_sl: float | None, partial_no: int | None,
) -> str:
    """'TP hit — partial close #1 · SELL XAUUSD · closed 0.23 of 0.92 lots ·
    💰 P/L +$45.10 · 0.69 left · SL → 3703.37' (EA staged TP1/TP2 close)."""
    which = f" #{partial_no}" if partial_no else ""
    text = (f"TP hit — partial close{which} · {side} {symbol} #{ticket}\n"
            f"  closed {closed:.2f} of {original_volume:.2f} lots · "
            f"{_money(pnl)} · {remaining:.2f} left")
    if new_sl:
        text += f"\n  SL → {new_sl:.2f}"
    return text


# Gold: this channel counts 1 pip = $0.10 of price.
_PIP_SIZE = {"XAUUSD": 0.1}


def _pnl_line(
    *, side: str, symbol: str, entry: float | None, exit_price: float | None,
    realized_pnl: float | None, had_partials: bool,
) -> str:
    """'💰 P/L +$182.16 · exit 3701.36 (+20.1 pips)' for the close DM.

    ``realized_pnl`` is the EA's net total for the whole position: every
    exit deal (staged partials included) with swap and commission. The pips
    are the final exit against the fill price only.
    """
    if realized_pnl is None:
        money = "💰 P/L unknown (MT5 history not available)"
    else:
        money = _money(realized_pnl)
        if had_partials:
            money += " (incl. partial closes)"
    if exit_price is None:
        return money
    part = f" · exit {exit_price:.2f}"
    pip = _PIP_SIZE.get((symbol or "").upper())
    if entry is not None and pip:
        direction = 1 if (side or "").upper() == "BUY" else -1
        pips = (exit_price - entry) * direction / pip
        part += f" ({pips:+.1f} pips)"
    return money + part


def render_position_closed(
    *, ticket: int, side: str, symbol: str,
    volume: float | None, original_volume: float | None,
    entry: float | None, sl: float | None, tp: float | None,
    closed_at: str, reason: str,
    exit_price: float | None = None,
    realized_pnl: float | None = None,
) -> str:
    """Multi-line DM for a position that MT5 just closed."""
    def _fmt(v):
        return f"{v:.2f}" if v is not None else "-"
    had_partials = (original_volume is not None and volume is not None
                    and original_volume != volume)
    orig_str = f" of {_fmt(original_volume)} orig" if had_partials else ""
    pnl = _pnl_line(side=side, symbol=symbol, entry=entry,
                    exit_price=exit_price, realized_pnl=realized_pnl,
                    had_partials=had_partials)
    return (
        f"🏁 #{ticket} {side} {symbol} closed @ {reason or 'unknown'}\n"
        f"  {pnl}\n"
        f"  vol {_fmt(volume)}{orig_str}\n"
        f"  entry {_fmt(entry)} sl {_fmt(sl)} tp {_fmt(tp)}\n"
        f"  closed_at {closed_at}"
    )
