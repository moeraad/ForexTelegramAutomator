# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**CopyTrades**: Telegram → AI → MT5 signal bridge for **XAUUSD** (gold) signals from an Arabic-language channel. Four long-running processes share one SQLite DB (`copytrades.db`) as the sole coordination medium. There is no message queue, no IPC, no RPC — every state transition is a row update.

**Hard invariants** (the prompt and the EA both rely on these):
- **Single symbol**: XAUUSD only.
- **Single open position at a time**: at most one open trade. Management actions (move SL, close partial, etc.) implicitly target the singleton — they do NOT carry an `mt5_ticket`.
- **Fully automated, no human approval gate**: bot's promoter auto-promotes every action after the configured delay. AI accuracy is the only safety net between misclassification and money lost.

## Common commands

All Python commands assume the venv. On Windows use `.venv\Scripts\python.exe` (the `python` alias may resolve to the system interpreter).

```bash
# Full dev install (first time)
python -m venv .venv && .venv\Scripts\activate && pip install -e ".[dev]"

# One-shot setup (Windows)
setup.bat

# Run the full stack (opens 3 console windows; guards port 8765)
launch.bat

# Run a single process
python -m src.api         # FastAPI bridge for the EA (port 8765)
python -m src.bot         # Telegram control bot + promoter + sweepers
python -m src.listener    # Telethon channel watcher + AI pipeline

# Tests
.venv\Scripts\python.exe -m pytest -q                 # hermetic suite
.venv\Scripts\python.exe -m pytest tests/test_api.py::test_post_result_executed -v
.venv\Scripts\python.exe -m pytest --cov=src --cov-report=term-missing

# Live AI replay (costs money, requires ANTHROPIC_API_KEY or OPENAI_API_KEY)
.venv\Scripts\python.exe -m pytest tests/test_replay.py -v             # OPEN-only fixtures
.venv\Scripts\python.exe -m pytest tests/test_management_replay.py -v  # 7 management types

# Ad-hoc helpers
python scripts/find_channel_id.py        # list Telethon dialogs to set TG_WATCHED_CHAT_ID
python scripts/switch_account.py         # interactive listener/bot credential swap
python scripts/test_ai_messages.py       # one-off interpreter call
python scripts/test_ea_signal.py         # inject a synthetic OPEN action straight to the EA
```

EA build: open `ea/CopyTrades.mq5` in MetaEditor (F4 from MT5), F7 to compile. WebRequest URL `http://127.0.0.1:8765` must be whitelisted in Tools → Options → Expert Advisors.

## Architecture

### Pipeline
```
Telegram channel
   → listener.py (Telethon)
   → orchestrator.process_message()
   → AI triage (Haiku / gpt-5-nano) — binary keep|ignore
   → AI interpreter (Sonnet w/ extended thinking, or gpt-5/gpt-5-mini)
   → validators.Action (12 action types) → INSERT actions (status='pending')
   → bot.py notification_dispatcher → DM owner with inline keyboard
   → bot.py promotion_loop → promote_due_actions() flips pending→sent
   → MT5 EA polls GET /actions?status=sent
   → POST /actions/{id}/claim → sent→claimed
   → EA dispatcher routes by action_type → DoOpen / DoMoveSlBe / DoClosePartial / DoReopenLast / DoReinforce / etc.
   → POST /actions/{id}/result → claimed→executed|failed|rejected|watching
   → EA HeartbeatMarketPrice → POST /market/price every 15s (unconditional)
   → EA ReconcileClosedPositions mirrors broker-side closes to DB
```

The action lifecycle (`pending → sent → claimed → {executed|failed|rejected|watching}`) is enforced in `src/schema.sql` as a CHECK constraint and is the central contract across all four processes. **One AI message can emit multiple actions** (compound responses, e.g. `MOVE_SL_BE + CLOSE_PARTIAL`), each becoming its own `actions` row.

### Why these boundaries exist
- **listener ↔ bot split**: the listener runs Telethon (user account credentials, session file, long-lived chat sub). The bot runs python-telegram-bot (bot token, polling getUpdates). Keeping them in separate processes keeps user-account rate limits away from the bot and lets either crash/restart independently.
- **bot owns the promoter**: `promote_due_actions`, `release_stale_claims`, `expire_stale_management` all run inside `bot.py` as asyncio tasks (see `post_init`), not as separate cron jobs. The bot process is always running when the user expects signals, so co-location avoids a 4th service.
- **api.py is dumb**: it only translates HTTP↔SQL. No business logic. The EA decides whether to open, watch, chase, or skip — the API just records the result. The two state-tracking columns it does maintain (`partial_close_count`, `sl_moved_at`) are derived bookkeeping driven entirely by what the EA POSTs.

### Action types (12 total)

Defined in `src/validators.py` and enforced by the `actions.action_type` CHECK constraint in `schema.sql` (Phase-2 migration `_migrate_actions_add_phase2_types` widens the CHECK on existing DBs).

| Type | Payload | When AI emits |
|---|---|---|
| `OPEN` | `symbol, side, entry_low, entry_high, sl, tps[], comment` | Full new trade signal |
| `MOVE_SL_BE` | `{}` | "أمن دخولك" — move SL to entry (BE). No ticket. |
| `MOVE_SL` | `{price}` | "ستوبك 26" / "ستوبك ثابت 4806" — move SL to specific price. Shorthand decoded against MARKET block. |
| `CLOSE_PARTIAL` | `{fraction=0.5}` | "احجز نصف أرباحك" — close % of original_volume. |
| `CLOSE_FULL` | `{}` | "خرجنا" — close the singleton. |
| `REOPEN_LAST` | `{within_hours=24}` | "متاحة للدخول لو مش داخل" — re-enter last-closed if no current position. |
| `REINFORCE` | `{side}` | "عزز شراء" — close current (any PnL) + reopen with prior params. |
| `TIGHTEN_SL` | `{by_fraction=0.5}` | "ستوبك صغير" — reduce SL distance. |
| `ALERT` | `{level, text}` | Anything ambiguous; bot DMs operator. |
| `MODIFY` | `{mt5_ticket, new_sl?, new_tp?}` | **Legacy** — kept for compat; prefer the new types. |
| `CLOSE` | `{mt5_ticket, reason}` | **Legacy** — prefer `CLOSE_FULL`. |
| `CLOSE_ALL` | `{symbol, reason}` | **Legacy** — single-position mode makes this rare. |

The new management types (MOVE_SL_BE…TIGHTEN_SL) **never carry `mt5_ticket`** — the EA infers the singleton via `FindSingletonOpenTicket(Symbol_Override)`. The legacy types still require a ticket.

### Position-state context (Phase 1 plumbing)

The AI prompt's idempotency rules require knowing what's already been done to the open position. Three fields drive this, surfaced in the SYSTEM STATE block by `state_summary.render_open_positions(conn)`:

- `positions.original_volume` — snapshot at insert time, never updated. Lets the prompt see "0.04 of 0.08 orig" so a reminder message can tell that a partial already fired.
- `positions.partial_close_count` — incremented inside `POST /positions/{ticket}/update` when new `volume < current volume`. Drives the "skip CLOSE_PARTIAL on reminder" rule.
- `positions.sl_moved_at` — set the FIRST time `sl` changes via `POST /positions/{ticket}/update`. Drives the "moved" flag in the rendered block.

Plus two read-side blocks the prompt also consumes:

- **`LAST CLOSED POSITION (XAUUSD, within 24h)`** — `state_summary` queries `positions LEFT JOIN actions` and renders the most recent closed row + the originating signal payload (`entry_low/high, sl, tps[]`). This is the source of params for `REOPEN_LAST` and `REINFORCE`. Backed by `GET /positions/last_closed?symbol=XAUUSD&within_hours=24`.
- **`MARKET (XAUUSD)`** — bid/ask/mid from the `settings` table (`market_XAUUSD_bid|ask|at`), updated every 15s by the EA's `HeartbeatMarketPrice()` POST. Required for two-digit SL shorthand decoding (e.g. `ستوبك 56` → 4856 only when the model knows gold is around 4850). Renders `STALE` when `>60s` old; the prompt is told not to guess in that case.

### Channel Learning Loop (CLL)

A per-channel self-distillation loop that lowers interpreter cost over time WITHOUT losing accuracy. The expensive interpreter's verdict is ground-truth: every interpreted message is captured to `learning_samples` with its `category`/`action_types` and the triage decision (`orchestrator.process_message`, additive hook — never affects the trade path). A rolling sweeper in the bot process (`learning_loop`) waits until a channel accumulates `learning_batch_n` new samples, then embeds them (OpenAI `text-embedding-3-small`, reusing `trigger_matcher._embed_batch`), greedily clusters by category + cosine, synthesizes one human-readable rule per dense cluster (cheap triage model), and **replays each candidate rule over the whole corpus** to attach evidence — crucially `false_suppression_count`, the number of real signals a suppression rule would have hidden.

The loop is **propose-only**: it writes ranked suggestions to `learning_suggestions`; nothing activates automatically. The operator reviews them in the Suggestions GUI tab. A suggestion is one-tap-acceptable only when provably safe (suppression rules: `false_suppression_count == 0` and enough support; action triggers: purity ≥ threshold and no conflicts); unsafe ones require an explicit confirm. Accept is the ONLY mutation of `profile.json` (`profile_writer`, atomic), routing each rule into the SAME fields the live layers already read (`noise_patterns`, `triage_keep_triggers`, `triggers[]`), so it takes effect via their mtime caches with no restart. This complements `cost_guard` (the hard daily-budget brake): the CLL lowers the baseline so the brake is rarely hit.

Tuning lives in settings (`learning_enabled`, `learning_batch_n`, `learning_corpus_max`, `learning_min_cluster_size`, `learning_embed_threshold`, `learning_min_support`, `learning_min_purity`, `learning_suggestion_ttl_days`). Scope note: v1 ships noise-suppression, action-trigger, and triage keep/context-drop suggestions; continuous profile-vocabulary refinement and shadow re-evaluation (drift detection) are planned v2 fast-follows. See `docs/superpowers/specs/2026-05-29-channel-learning-loop-design.md`.

### Settings registry + control store

- **`src/settings_registry.py` is the one place a setting is declared** (type, default, secret, critical, scope). `db_settings.DEFAULT_SETTINGS / SECRET_KEYS / CRITICAL_KEYS` and `config._LAZY` are derived from it; `tests/test_settings_registry.py` fails on any `db_settings.get_*("key")` or Tuning field that isn't declared. `scope` is declared but not yet enforced — values still live in each destination DB's `settings` table.
- **`control.db` (`src/control_store.py`)** sits beside `stacks_config.json` and is the home for the config (the topology document: accounts, channels, routes, destinations, bots — the only config there is; the UI calls it just "Config", never "v2") plus per-account Telegram secrets (`session`, `api_hash`, `api_id`). Only `app_config` and `src/account_secrets.py` open it.
- **`app_config.has_app_config / load_app_config / save_app_config` keep their path-based API** (the path only identifies the folder). The control store is the ONLY backend: `stacks_config.json` is a secret-free, read-only export rewritten on every save and never read back (**hand edits to it are ignored**). Callers always get `Account.api_hash` populated. First run seeds an empty config via `app_config.init_control_store`.
- **Telegram logins live ONLY in the control store.** The listeners (`listener.main` via `account_credentials.load_credentials_for_destination_db`, `shared_listener` via `load_account_credentials`) read `api_id` / `api_hash` / `session` from it at startup and poll until present; Add Account writes there. Destination DBs hold no Telegram API id, hash or session (`tg_api_id` / `tg_api_hash` / `tg_session_blob` are no longer settings), and `config_db_sync` does not copy them.
- **Secrets are stored as PLAIN TEXT (operator decision, 2026-12-12), not encrypted**, so a backup restores on any PC. This covers the `secrets` table in `control.db` and the `SECRET_KEYS` settings in each destination DB (bot token, AI keys, EA token). `src/secret_box.py` (DPAPI) is gone; `secret=True` in the registry now only means "mask in the UI, blank in a diagnostics export". Consequence: `control.db`, every destination DB and every backup zip contain live credentials — do not re-add at-rest encryption without a portable-backup story, and never add `control.db` to the diagnostics export. `stacks_config.json` stays secret-free.
- **No loose secret files and no legacy fallbacks**: Add Account writes through `account_secrets`; nothing reads `accounts/*.session.txt`, `accounts/*.creds.json` or `telegram.json`. There is no v1 config upgrade, no `.env` import and no startup move of old session/profile/DB files. Tests must create configs with `save_app_config`, not by writing the JSON file.
- **Paths inside the data folder are stored portable**: `Destination.db_path` and `Profile.path` are saved as `%DATA%/<rest>` and resolved against the current user's `%APPDATA%/CopyTrades` on load (`app_config._path_to_portable` / `_path_from_portable`); a full path into another user's data folder is rebased the same way. Callers always see absolute paths. Without this a backup restored under another Windows user pointed every service at a database that wasn't there.
- Saving never deletes a stored secret (a stale or incomplete in-memory config must not destroy a login or API hash); `rev` in `config_doc` is recorded but lost-update detection is not enforced yet.

### EA staged-close policy

`ManagePlans()` in `ea/CopyTrades.mq5` handles automated partial closes when an MT5-side TP is hit. Per signal-TP-count:

| TPs | TP1 hit | TP2 hit | Final exit |
|---|---|---|---|
| **1** | — (no `TradePlan` registered; broker SL+TP ride to closure) | — | TP1 closes the position |
| **2** | Close **50 %** • **SL → `TrueBreakEvenSl`** • broker TP **removed** • trail starts on remaining 50 % | — (broker TP gone) | Trail SL hit on reversal |
| **3** | Close **25 %** • **SL → `TrueBreakEvenSl`** • broker TP unchanged | Close **25 % of original** • **SL → TP1 price** • broker TP **removed** • trail starts on remaining 50 % | Trail SL hit on reversal |

`SignalAnchorSl(p, exitPrice)` returns `entry_low` for BUY / `entry_high` for SELL — the edge of the signal zone behind the chase fill. Falls back to `entry` (chased fill) when the anchor would be looser than `slOrig`, would trigger an immediate stop-out, or the plan has no zone persisted (legacy in-flight plans pre-2026-05-09). Used as a hard fallback when `TrueBreakEvenSl` returns 0.

Trailing: `TrailStage2Sls()` activates for `(tpCount==2, stage>=1)` and `(tpCount==3, stage>=2)`. Gap = `1.5 × ATR(M15, 14)` — adapts to live volatility. Falls back to the legacy `|finalTp − entry| / N` formula when the ATR handle isn't ready yet (just-after-attach race). Step threshold 5 × point; ratchet-only.

Channel-driven AI instructions can override this at any point (`MOVE_SL_BE` / `MOVE_SL` / `CLOSE_PARTIAL` / `CLOSE_FULL`). SL-only modifications (`MOVE_SL_BE`, `MOVE_SL`, `TIGHTEN_SL`) call `UpdatePlanSl(ticket, newSl)` — the plan stays alive with `slOrig` updated to the new SL so `SignalAnchorSl`'s "don't loosen past original" guard reflects the new baseline. The staged partial closes and trailing SL continue as normal. Position-closing instructions (`CLOSE_FULL`, `CLOSE_PARTIAL` via full exit path) call `RemovePlanByTicket` since there is nothing left to stage.

`RegisterPlan` **dedupes by ticket** — without that guard, two plans for one ticket fired each stage twice (`5.6 of 8.43 lots closed at TP1 instead of 1/3` was the original symptom).

### Synthetic pending ("watching")
When the EA can't fill a zone immediately (price hasn't reached the entry band) and `SyntheticLimitEnabled=true`, it POSTs `status="watching"` with a `watch` payload and `expires_at`. The action sits in `status='watching'` — neither executed nor failed. If price enters the zone, the EA triggers and POSTs a terminal result. If `expires_at` passes first, the bot's `watch_sweeper_loop` flips it to `rejected` (authoritative even when the EA is offline).

### Chase-price
`DoOpen` checks: if price is past the entry zone (`>entry_high` for BUY, `<entry_low` for SELL), `ChasePriceEnabled=true`, SL still on the protective side, AND `remaining/orig_reward >= ChaseMinRewardRatio` (default 0.5) — open at current market instead of waiting. `g_stats_chased++` increments and a `CT chase:` line goes into the EA log.

### Reconciliation
`ReconcileClosedPositions` in the EA runs on OnTimer. Two passes:
1. Recent-history scan (48h) via `HistorySelect`/`HistoryDealsTotal`/`DEAL_ENTRY_OUT`.
2. DB-authoritative: `GET /positions?status=open`, and for any ticket MT5 doesn't recognize, `POST /positions/{t}/close` with reason `mt5_not_found`.

No throttle — the DB-side pass is cheap and must converge within one timer tick to avoid stale "open" rows confusing the dashboard and the AI prompt's state context.

### Key modules
- `src/orchestrator.py` — AI pipeline entrypoint. Dedup (fingerprint band), signal memory accumulation, triage gate, validates + persists actions. `is_backfill` flag threads through so replayed old messages are processed with context but flagged. `_should_attempt_image_fallback` detects when all actions are geometric-inconsistency ALERTs and the message had a chart image; `_image_fallback_pass` runs a second `interpret()` call with the image attached. On a corrected OPEN, `image_corrected=True` and `image_fallback_reason` are written into the action payload; the operator DM prefixes a ⚠️ note via `render_action_notification`. Toggle with `image_fallback_enabled` setting (default on).
- `src/validators.py` — 12 Pydantic models + `Action` Union + `_ACTION_BY_TYPE` registry + `validate_action`. Phase-2 management actions are pass-through at validate time; range checks (`fraction > 0`, `price > 0`, `within_hours <= 168`) are enforced by `pydantic.Field` constraints at parse time. State guards (is a position open? has the partial fired?) are deferred to the EA so the validator doesn't race execution.
- `src/ai.py` — `AIClient` + `SYSTEM_PROMPT`. The prompt teaches the Arabic vocabulary → action_type map, idempotency rules using the SYSTEM STATE block, two-digit shorthand decoding (anchored on MARKET mid), past-tense-as-imperative rule, single-position invariant. ~11K chars, cache-eligible. 15 worked examples drawn from `messages.csv`.
- `src/ai_triage.py` — cheap binary `keep|ignore` pre-filter (Haiku/gpt-5-nano). Has explicit Arabic management triggers list so short messages like *عزز شراء* always reach the interpreter.
- `src/state_summary.py` — `render_open_positions(conn)` returns a 4-block string: OPEN POSITIONS (enriched: `vol/orig`, `partials_taken`, `at_BE`, `moved`, `age`), PENDING OPEN SIGNALS, LAST CLOSED POSITION (within 24h, with originating signal), MARKET (bid/ask/mid + age, with `STALE` marker).
- `src/signal_memory.py` — per-chat summary buffer that replaces the raw 20-message chat window. Cleared on OPEN. Toggle with `SIGNAL_MEMORY_ENABLED`.
- `src/fingerprint.py` — `signal_fingerprint(action)` buckets resent/quoted signals within `FINGERPRINT_BAND_PRICE` and `FINGERPRINT_WINDOW_HOURS` so the same trade isn't queued twice.
- `src/promoter.py` — lifecycle sweepers: `promote_due_actions` (pending→sent when `execute_after` elapses), `release_stale_claims` (recovers claims a crashed EA never confirmed), and `expire_stale_management` (fails ticketless singleton-management actions that lingered past `MANAGEMENT_MAX_AGE_SEC`). **Safety contract for ticketless management types** (`SINGLETON_MANAGEMENT_TYPES`: MOVE_SL_BE/MOVE_SL/CLOSE_PARTIAL/CLOSE_FULL/REOPEN_LAST/REINFORCE/TIGHTEN_SL/MODIFY_TPS): because they resolve their target via the EA's `FindSingletonOpenTicket` at execution time, a stale one must never fire — `release_stale_claims` marks them `failed`/`stale_claim_not_retried` instead of recycling to `sent`, and `expire_stale_management` fails any that sat in `sent` too long. This prevents the diagnostics-SMC-2026-05-29 failure where a resurrected CLOSE_FULL (meant for an already-SL'd position) closed a freshly opened trade. OPEN/legacy-ticketed types keep recycling (duplicate fire blocked by the `api.py` `claim_expired` guard).
- `src/db.py` — `connect()` sets row_factory + WAL. `init_schema()` runs `schema.sql` + 6 idempotent migrations: `_migrate_actions_for_claim`, `_migrate_actions_add_fingerprint`, `_migrate_signal_memory_add_chat_id`, `_migrate_actions_for_watching`, `_migrate_positions_state` (Phase 1: `original_volume` + `partial_close_count` + `sl_moved_at`), `_migrate_actions_add_phase2_types` (Phase 2: widen `actions.action_type` CHECK).
- `src/logging_setup.py` — every entrypoint calls `configure_logging(name)` once. Tees to stderr AND rotating `logs/<name>.log` (10MB × 5). `http_logger()` is a separate non-propagating logger for `logs/api_http.log`.
- `src/api.py` — FastAPI app. `GET /positions?status=open` is the EA's reconciliation oracle. `GET /positions/last_closed` and `POST/GET /market/price` are the Phase-1 endpoints driving the SYSTEM STATE prompt block. `POST /actions/{id}/resize_pending` sets an explicit `pending_lot_override` + monotonic `resize_seq` on a `watching` pending OPEN (operator override that bypasses the EA's risk cap); the EA applies it on its next `/actions/{id}` poll by delete+replace. The `/market/price` heartbeat now also persists `account_balance`/`account_equity`/`account_at` (settings keys) so the GUI's resize warning can express risk as a % of balance (STALE after 60s → falls back to absolute dollars). A `watching`→`watching` re-POST (the EA re-confirming the new broker ticket after a resize) updates `ea_response` without re-stamping `executed_at` or re-firing the terminal notification.
- `src/llm_provider.py` — provider abstraction. `LLMProvider` Protocol + `AnthropicProvider` and `OpenAIProvider` concretes. `AI_PROVIDER` env switch picks one. Usage dict normalized to `{input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens}` so `logs/ai_calls.jsonl` is provider-agnostic. `LLMProvider.interpret()` accepts an optional `image_bytes: bytes | None` parameter; both `AnthropicProvider` and `OpenAIProvider` prepend an image content block when provided (vision pass for the image fallback).
- `src/learning_store.py` — labeled corpus for the Channel Learning Loop. Captures every interpreted message + category/action_types + triage decision, keyed by `source_channel_id`. Dedups per channel on stripped raw text. Capture swallows all errors (live-path safety). Supersedes `unmatched_store`.
- `src/channel_learner.py` — pure batch learner: greedy cosine clustering by category + per-cluster LLM synthesis + replay evidence (incl. `false_suppression_count`, `purity`). No DB/network; deps injected.
- `src/suggestion_store.py` — proposed cheap-layer rules (`proposed|accepted|dismissed|expired`), dedup via a partial UNIQUE index on (channel, dedupe_key) WHERE status='proposed', plus TTL expiry.
- `src/profile_writer.py` — the sole writer of accepted rules into `profile.json` (atomic temp+os.replace). Maps rule_kind → existing profile field (noise_patterns / triage_keep_triggers / triggers[]).
- `src/bot_loops/learning_loop.py` — rolling per-channel scheduler; after `learning_batch_n` new samples it embeds, learns, and writes suggestions. Fully wrapped so a learner failure can't touch the trade path.
- `src/gui/views/suggestions_view.py` + `suggestions_logic.py` — operator review tab; Accept routes a suggestion into `profile.json` via `profile_writer` (the only activation step).
- `src/trade_agent.py` — operator-initiated trading assistant (Telegram bot: any plain text/photo the owner sends privately; app: Assistant tab `src/gui/views/assistant_view.py`). One AI call returns a reply + actions (OPEN market/limit, MOVE_SL(_BE), CLOSE_PARTIAL/FULL, MODIFY_TPS, CANCEL_PENDING, TIGHTEN_SL, REOPEN_LAST, REINFORCE), stored as one `agent_proposals` row (TTL 120s). **Nothing is queued until the operator taps Confirm**; `confirm()` re-checks the kill switch, single position, same ticket, SL / limit entry vs the live price, re-prices market OPENs, then inserts through `orchestrator._persist_actions` tagged `manual`/`source=agent`. No auto-confirm, by design. Channel charts are kept for it by `src/image_store.py` (`<db folder>/chart_images/<messages.id>.jpg`, newest 50).
- `src/chart_pending.py` — "Gold sell limit" + a chart (same message, or the chart within `chart_attach_window_min`) becomes an `OPEN pending=true` read from the chart; shares the chart reader and `CHART_GUIDE` with `src/chart_attach.py`.
- `ea/CopyTrades.mq5` + `ea/Dashboard.mqh` — MQL5 EA. Magic number `919191`. Canvas dashboard (left-anchored, 380×900px, hash-gated repaint). `g_plans[]` persisted to MT5 `GlobalVariables` so restart doesn't lose in-flight zone watches. `ExecuteOne` dispatcher routes 11 action types (12 types minus `ALERT` which only the bot consumes). `HeartbeatMarketPrice()` POSTs bid/ask every `MarketPriceHeartbeatSec` (default 15s). `ManagePendingOrders` also honors `pending_lot_override`/`resize_seq` from the action payload: it feasibility-checks margin (deferring if `OrderCalcMargin` isn't ready yet), deletes the broker pending order, and re-places at the new lot via the shared `PlacePendingLimit` helper — keeping the same action row (only the broker ticket swaps).

## AI prompt design (Phase 3)

The interpreter prompt is the central piece of IP. Key sections inside `SYSTEM_PROMPT` in `src/ai.py`:

1. **HARD INVARIANTS** — single symbol, single position, no `mt5_ticket` on management types.
2. **TRIAGE FLOW** — 4 tiers: `ignore`, `context`, `signal`, `partial_signal`. Compound messages emit multiple actions in one response.
3. **ARABIC VOCABULARY → ACTION MAP** — verbatim phrases from the channel mapped to action types, including conditional/reminder forms.
4. **PRICE DECODING** — two-digit shorthand expansion. For OPEN signals anchored on the explicit 4-digit SL/TP in the same message; for `MOVE_SL` shorthand anchored on the `MARKET` mid. STALE/missing market price → emit `ALERT` warning, never guess.
5. **IDEMPOTENCY RULES** — explicit table mapping `{state, message}` → emit-or-skip. The most important ones:
   - `partials_taken >= 1 + reminder language` → skip (unless message says "النصف الثاني")
   - `at_BE + "أمن دخولك"` → skip
   - `MOVE_SL price within 0.05 of current sl` → skip
   - `REOPEN_LAST + position already open` → skip
6. **PAST-TENSE AS IMPERATIVE** — "طلعنا تأمين دخول" treated as MOVE_SL_BE imperative when state shows it isn't yet applied.
7. **COMMENTARY FILTER** — religious phrases, time references, encouragement, self-justification stripped.
8. **REOPEN_LAST / REINFORCE DETAILS** — uses `LAST CLOSED POSITION (within 24h)` block; emits ALERT if none.
9. **15 WORKED EXAMPLES** — drawn from `messages.csv`, each pairs an input message + state with the expected action list. These are the few-shot anchors.

## Conventions specific to this codebase

- **All timestamps are ISO-8601 UTC with explicit `+00:00`**. The `execute_after`, `expires_at`, `closed_at`, `sl_moved_at`, `market_XAUUSD_at` columns are string-compared against `datetime.now(timezone.utc).isoformat()` in SQL. **Never use `datetime.utcnow()`** — it produces a naive string that sorts before tz-aware ones.
- **`OR IGNORE` vs `OR REPLACE` in positions insert is deliberate**: a re-POST for an already-inserted ticket must NOT resurrect a closed row (see `api.py post_result`). First insert wins.
- **`original_volume = volume` on insert** in `post_result` — this snapshot must never be updated; it's the basis for the AI's "already partial-closed" reasoning.
- **`partial_close_count` increment is conditional**: only when `body.volume < row["volume"]`. Repeated POSTs of the same volume are safe no-ops.
- **`sl_moved_at` is set ONCE** — first SL change. Subsequent moves don't update it. The "moved" flag in the prompt is binary.
- **EA-side: management actions never carry `mt5_ticket`** — `FindSingletonOpenTicket(Symbol_Override)` resolves it. If no open position, the handler POSTs `rejected` with reason `no_open_position`.
- **EA-side: `RegisterPlan` dedupes by ticket** — replace-in-place if a plan already exists for that ticket. Without this guard, `ManagePlans` fired each stage twice and over-closed.
- **EA-side: `HeartbeatMarketPrice` runs unconditionally** in OnTimer (even when kill switch is on) so the AI's price context stays fresh while halted.
- **EA-side: the kill switch gates ONLY `PollAndExecute`** (the channel-action pull). Management of an already-open position (`ManagePlans`, `TrailStage2Sls`, `ManageNakedPlans`, `ManagePendingOrders`), `ReconcileClosedPositions`, and `DrainRetryQueue` run **unconditionally** in `OnTimer` — `/halt` pauses acting on the channel but never freezes protection of a live position (trailing SL keeps ratcheting, staged TP closes keep firing, broker closes keep mirroring). They also run **before** `PollAndExecute` so a slow/hung API can't starve stop management; the broker-local SL move / close happens before its own bookkeeping POST.
- **EA-side: `KillSwitchOn()` is cached** for `KillSwitchCacheSec` (default 3s) via a `GetTickCount` TTL so OnTimer doesn't issue a blocking GET every tick. Fail-closed is preserved: a cold start and any read failure default to halted / last-known, and `fetched_at` is not stamped on failure (so a recovered API is picked up on the next tick).
- **`configure_logging(name)` is idempotent** — tests re-import entrypoints and must not duplicate handlers.
- **No `logging.basicConfig(...)` in entrypoints**. Always `from src.logging_setup import configure_logging`.
- **422 handler in `api.py`** persists the raw body and parsed errors, because EA-side JSON bugs at 3 AM are otherwise un-debuggable.
- **`bootstrap_retries=-1` on `app.run_polling`** and `connection_retries=-1` on Telethon — a single startup network blip must not crash either long-running process.

## Testing notes

- `tests/test_replay.py` — live AI on OPEN-only fixtures (`fixtures/messages.jsonl`, pre-rendered blocks). Excluded by default; requires `ANTHROPIC_API_KEY`.
- `tests/test_management_replay.py` — live AI on the 7 new management types using **state-driven** fixtures (`fixtures/management_messages.jsonl`). Each row has a structured `state` (open_position, last_closed, market) which the test seeds into the DB; `state_summary.render_open_positions(conn)` renders the SYSTEM STATE block dynamically. Skipped unless a provider key is set. Soft-fails on `category` mismatch (informational only); hard-asserts on action types. **This is the prompt-drift safety net** — re-run after any prompt edit.
- All other tests are hermetic. 166 total in the hermetic suite.
- Integration test (`tests/test_integration.py`) spins up a real FastAPI app against an in-memory-like SQLite and a mock EA loop. **Don't mock the DB** — schema bugs have historically only surfaced end-to-end.
- `freezegun` is used for deterministic time in backfill/promoter tests.
- Adding a new fixture row: pick an Arabic phrase → action mapping that's not yet covered, fill in `state` to make the desired answer correct, run the replay, iterate prompt or fixture if it fails.

## Operational gotchas

- Console windows closing does not lose logs — everything rotates into `logs/`. Grep `logs/listener.log`, `logs/bot.log`, `logs/api.log`, `logs/api_http.log` when something is wrong.
- Kill switch (`/halt`) stops the bot's promoter (`pending`→`sent`) and the EA's channel-action pull (`PollAndExecute`), so no new or channel-driven management actions fire while halted (a `sent` action waits until resume — it does NOT execute mid-halt). It does **not** freeze management of an already-open position: the EA keeps trailing SL, firing staged TP closes, reconciling broker closes, and draining the retry queue. Use `/cancel <id>` for an in-flight pending action. (Note: the bot's `/halt` reply text "Already-sent actions will still run" predates this and is now misleading — a doc/string nit, not behavior.)
- `MaxLotsPerSignal=0.01` in EA inputs for first 2 weeks live. Demo account ≥2 weeks first.
- `ChaseMinRewardRatio=0.5` is the default. Raise to 0.6+ if you want stricter "must have most of the move ahead" behavior.
- `MarketPriceHeartbeatSec=15` is the default heartbeat. The prompt treats anything older than 60s as STALE and refuses to decode shorthand SL.
- If the AI prompt rewrite causes drift on a fixture: it's faster to edit the example IN the prompt than to fight the model with new rules. The 15 worked examples in `SYSTEM_PROMPT` are the strongest signal.
- `REINFORCE` closes the current position regardless of PnL (per channel semantics — the channel says reinforce as a directional conviction signal, not a profit-take). The EA-side handler unconditionally closes then re-opens.
- `REOPEN_LAST` only fires if no current position. If the prompt mistakenly emits one while a position exists, the EA POSTs `rejected` with reason `already_open` — visible in `logs/api_http.log`.
