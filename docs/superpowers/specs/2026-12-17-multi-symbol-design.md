# Multi-symbol trading — design (parked)

**Status:** parked by the operator on 2026-12-17. Nothing here is built. This
document records the design so the work can start later without redoing the
analysis.

**Goal:** let the app follow channel signals for any symbol the broker offers —
forex pairs, metals, oil and other energy, indices, crypto — and manage several
trades at the same time, instead of today's **XAUUSD only, one open trade**.

## 1. Where we are today

The whole app is built around two invariants (see `CLAUDE.md`, "Hard invariants"):

- **Single symbol:** XAUUSD. "XAUUSD" is written into ~98 places in `src/`.
- **Single open position:** management actions (`MOVE_SL_BE`, `CLOSE_PARTIAL`,
  `CLOSE_FULL`, …) carry no ticket; the EA resolves "the" trade with
  `FindSingletonOpenTicket(Symbol_Override)`.

What the channel actually posts (7,018 messages in the local DB, Dec 2026):

| Symbol | Mentions |
|---|---|
| Gold (gold / XAUUSD / XAU / الذهب) | ~1,450 |
| Bitcoin (BTCUSD / BTC) | ~140 |
| Silver | ~40 |
| EURUSD, USDJPY, GBPUSD, GBPJPY, oil | 1–7 each |

## 2. Core rule: one trade per symbol

A gold trade, a BTC trade and a silver trade can be open together, but never two
trades on the same symbol. This keeps every existing per-trade behaviour
(staged closes, breakeven, trailing, chart attach, idempotency rules) unchanged
inside one symbol, and makes routing (section 5) tractable.

## 3. Symbols table (new, the core of the change)

A **Symbols** table in the config (control store), one row per tradable symbol:

| Field | Example | Notes |
|---|---|---|
| Channel aliases | `gold`, `XAU`, `الذهب`, `ذهب` | What the channel writes |
| Broker symbol | `XAUUSD+`, `BTCUSD`, `USOIL.cash` | Brokers add suffixes |
| Asset class | forex / metal / energy / index / crypto | Drives defaults and market hours |
| Pip size | gold 0.10, EURUSD 0.0001, USDJPY 0.01, BTC 1.0 | For "Sl 200pip", "150pip profit", P/L pips |
| Enabled | on/off | Off = signals are logged and alerted, not traded |
| Per-symbol limits | max lots, risk %, lots per $100 | Optional overrides of the global values |

Contract size, tick size, tick value, min/max lot and volume step are **not**
typed in: the EA reads them from the broker (`SymbolInfo*`) and reports them to
the API, which stores them beside the row.

## 4. Reading channel messages (AI pipeline)

- **Interpreter prompt (`src/ai.py`):** every `OPEN` must carry its symbol; the
  vocabulary of symbol names comes from the Symbols table. The prompt's worked
  examples, price decoding and idempotency rules are gold-specific today and
  need symbol-aware versions.
- **System state (`src/state_summary.py`):** render OPEN POSITIONS, PENDING
  SIGNALS, LAST CLOSED and MARKET **per symbol**, not just XAUUSD. Bigger prompt
  per call → slightly higher AI cost.
- **Shorthand decoding:** per symbol. "56" means 4856 on gold but 1.0856 on
  EURUSD; anchored on that symbol's MARKET mid. Stale price for that symbol →
  ALERT, never guess (same rule as today).
- **Triage (`src/ai_triage.py`) and fast phrase matcher (`src/trigger_matcher.py`):**
  must detect the symbol too; if a trigger matches but the symbol is ambiguous,
  hand the message to the interpreter instead of acting.
- **Fingerprint / dedup (`src/fingerprint.py`):** include the symbol in the
  bucket; price bands per symbol (a $5 band on gold is meaningless on EURUSD).
- **Signal memory (`src/signal_memory.py`):** keyed by symbol as well as chat.

## 5. Routing follow-up messages (the riskiest part)

"Close half", "set breakeven", "SL hit", "أمن دخولك" usually name no symbol.
Resolution order:

1. Message is a **Telegram reply** to a signal → that signal's trade.
2. Message **names a symbol** → that symbol's trade.
3. **Exactly one trade is open** (or one pending order, for cancel/limit wording)
   → that one.
4. Otherwise → **ALERT the operator and do nothing.**

Each management action then carries its `symbol` (and, once resolved, the
`mt5_ticket`). The validators gain a `symbol` field on all ticketless management
types; `SINGLETON_MANAGEMENT_TYPES` safety in `src/promoter.py` stays, applied
per symbol.

A wrong pick here manages the wrong trade with real money, so this stage needs
the most replay testing against the channel's past messages.

## 6. EA

- **One EA per chart, one chart per symbol.** Each copy only claims actions for
  its own symbol (existing `Symbol_Override` / `Api_Symbol` inputs; `GET
  /actions?status=sent&symbol=…`). Simpler and safer than one EA trading many
  symbols; a crash on one chart doesn't stop the others.
- **Magic number:** keep `919191` but filter by symbol everywhere, or use one
  magic per symbol; reconciliation (`ReconcileClosedPositions`) and
  `GET /positions?status=open` must be filtered by symbol so one chart never
  closes another chart's DB rows as `mt5_not_found`.
- **Prices:** each copy posts its own symbol's bid/ask (and contract specs) in
  `HeartbeatMarketPrice`.
- **Dollar-based inputs become symbol-relative:**
  `InstantEmergencySlDollars`, trail points, fallback TP, breakeven cost
  cushion, chase thresholds. They already use tick size, but defaults were tuned
  for gold; move them to per-symbol settings.
- **Lot sizing:** `LotsFromRisk` / `LotsFromBalance` already use tick value, so
  the math generalizes. "0.01 lots per $100" means very different risk on BTC vs
  EURUSD → per-symbol `LotsPer100Balance`.
- **Market hours:** forex/metals/indices close at weekends and have daily
  breaks; crypto trades 24/7. Orders while closed must be rejected with a clear
  reason (`market_closed`), not retried in a loop.
- **GlobalVariables plan persistence:** key plans by symbol + ticket.
- **Dashboard:** show the chart's own symbol.

## 7. Account-level safety (new, needed once trades overlap)

- Max open trades across the account.
- Max total risk across open trades (sum of SL losses vs balance).
- Correlation groups (e.g. XAUUSD+XAGUSD, EURUSD+GBPUSD): optional limit of one
  trade per group, or a combined risk cap.
- Margin: a new order must fit in the free margin left after existing trades.

Note the operator rule: channel/chart SL and TP are always followed and never
shrunk on risk grounds. These limits decide **whether** an extra trade is taken,
not where its SL/TP go; refusals are alerted.

## 8. Chart reader, limit orders, assistant

- **Chart reader (`src/chart_attach.py`, `CHART_GUIDE`):** read the symbol from
  the chart title (e.g. "Gold Spot / U.S. Dollar", "Bitcoin / USD") and require
  it to match the text's symbol; "entry near the live price" checks use that
  symbol's price and a per-symbol tolerance (today $10/$50 on gold).
- **Instant trades and chart attach:** "awaiting levels" lookup keyed by symbol.
- **Chart limit orders (`src/chart_pending.py`):** keyed by symbol; "one pending
  order" becomes "one per symbol".
- **Trading assistant (`src/trade_agent.py`):** sees all symbols; proposals name
  the symbol; "close the BTC trade" resolves by symbol; confirm-time checks run
  per symbol.

## 9. App and bot messages

- Live page, journal, dashboards, Tuning: show and filter by symbol.
- Bot messages name the symbol (most already do); pips and P/L use the symbol's
  pip size (today pips assume gold, 1 pip = $0.10).
- Symbols tab in the GUI to edit the table in section 3.

## 10. Database

- `positions`, `actions`, `agent_proposals`, `chart_images`: symbol column where
  missing, and indexes `(symbol, status)`.
- Market price settings `market_XAUUSD_bid|ask|at` become per symbol
  (`market_<SYMBOL>_*` or a `market_prices` table).
- `GET /positions/last_closed?symbol=…` already takes a symbol; others need it.
- Migrations must keep existing gold rows working (default symbol XAUUSD).

## 11. Testing

- Hermetic tests for routing (section 5) with two and three trades open.
- Replay fixtures (`fixtures/management_messages.jsonl`) with BTC/silver/EURUSD
  signals and ambiguous management messages.
- Re-run the 185-message channel simulation used in Dec 2026 with multi-symbol
  state.
- Demo account run with 2–3 symbols open at once before live; small lots first.

## 12. Plan and effort

Roughly **2–3 weeks**, in stages so gold keeps working after each one:

1. Symbols table, per-symbol prices and state (no behaviour change for gold).
2. EA per chart with symbol filtering; reconciliation per symbol.
3. AI prompt, triage, trigger matcher and follow-up routing — replay-tested.
4. Account-level limits, chart reader, limit orders, assistant, GUI.
5. Demo run, then live with small lots.

Suggested first scope when resumed: **gold + BTC (+ silver)**, since the
currency pairs barely appear in the channel.

## Open decisions for the operator

- Which symbols to enable first.
- Per-symbol lot sizing and risk limits.
- Account-level limits (max trades, total risk, correlation rule).
- Behaviour when routing is ambiguous: alert only (proposed), or ask via the bot
  with buttons for each open trade.
