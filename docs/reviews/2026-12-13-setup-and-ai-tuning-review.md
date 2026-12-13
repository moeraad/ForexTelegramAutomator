# Logic review: Setup and AI tuning screens

Date: 2026-12-13. Screens: Config, Routes, Bindings, Settings (Setup); Profile, Prompts, Replay, Suggestions (AI tuning).

Reviewed against the working tree while another session had uncommitted changes in it. Line numbers may drift. Code reading only: no real config, database or log was opened.

**Confidence.** ✔ = checked a second time against the code. Everything else comes from one reviewer reading the code path.

## Summary

The screens promise more than the runtime delivers. Several controls save correctly and are then never read, and the evidence that marks a learned rule "safe" does not test the rule that gets activated.

Sound foundations: a single settings registry with drift tests, a single control store with atomic writes, pure and testable config transforms, a propose-only learning loop, and state checks on matcher actions.

### Do these first

| # | Problem | Why it matters |
|---|---|---|
| 1 | Route sizing multiplier and route caps are never enforced ✔ | A 0.1x or 0.05-lot limit still trades full size |
| 2 | "Auto-execute delay" writes a key nothing reads ✔ | There is no `/cancel` window even when you set one |
| 3 | A channel on a single-channel account skips routing ✔ | Route halt, route rules and mirroring do nothing |
| 4 | Editing a profile turns lists into strings ✔ | The prefilter can drop every gold signal |
| 5 | Short trigger samples match as substrings ✔ | "close" also matches "don't close yet" |
| 6 | Suppression "safe" evidence is unrelated to the live rule ✔ | An accepted rule can drop real signals |

Until fixed: do not rely on route sizing, caps or the delay; do not accept suggestions; check that `symbol_aliases` and `other_instruments` in your profile are still JSON lists.

---

## Setup group

### How it works
Config, Routes and Bindings load one config document from `control.db`, change it and rewrite the whole document. Settings edits the `settings` table of one destination database. Listeners and bots read the topology only at startup.

### Strengths
- One document, atomic writes, saving never deletes a secret.
- Config changes are pure functions that can be tested.
- Removals mostly cascade; a profile in use cannot be removed.
- Channel and route halt apply on the next message in the API path.
- Raw bot tokens are rejected where a key name is expected.
- One settings registry with tests against undeclared keys; an empty secret field keeps the stored value.

### Weaknesses

**Critical**
1. ✔ **Sizing and caps are decorative.** `sizing_multiplier` is sent (`shared_listener.py:194`) and accepted (`api_models.py:93`) but never passed to processing (`api_helpers.py`). The three caps are added to payloads (`orchestrator.py:439-444`); nothing in `ea/` reads them.
2. ✔ **Auto-execute delay does nothing.** The screen writes `default_auto_execute_delay_sec` (`settings_view.py:925`); the API and listener read `auto_execute_delay_sec`, seeded to 0.
3. ✔ **One-channel accounts bypass routing** (`shared_listener.py:741-749` delegates to the legacy listener). A second ticked destination receives nothing.
4. **Route and channel edits need a listener restart, and nothing says so.** Unticking a live route leaves it trading, now with no rules, because a missing route passes everything.
5. **Stale screens overwrite each other.** Screens do not reload on re-open and `cfg_changed` is connected to nothing ✔. A halt set in Config can be undone by a later cell edit in Routes.
6. **Notification bindings control trade promotion.** Only the bot process promotes pending actions, and each bot is installed with one database. A second destination on the same bot stays `pending`. Trading should not depend on who gets DMs.
7. **Large Telegram IDs break screens** (the overflow itself is ✔). Owner ID in Settings, chat ID and user ID in Config use a 32-bit spin box. In Settings, switching destination can then leave one destination's keys and risk values in the form and save them into another.

**High**

8. A config that fails to load looks empty, so "Add" can overwrite the whole topology.
9. Route time windows and action filters also drop closes and stop moves, leaving a position open.
10. Unticking a matrix cell deletes its rules, halt flag and bindings without confirmation.
11. Changing API port or host in Settings can send signals to a port nothing listens on; the next Config save reverts it.
12. Setting an EA token makes Manual Trade, resize and chart calls fail with 401, and the field cannot be cleared.
13. `GET /settings/{key}` serves any key, including AI keys and the bot token, to anyone holding the EA token.

**Medium**

14. "Global" values (AI keys, model) are stored per destination; rotating a key on one leaves the others on the old one.
15. Risk values have no confirmation; 0 disables the loss cap; values above 20 are silently clamped. The tooltip says balance, the EA uses free margin.
16. "Recent chat window" is never read. The restart notice is wrong in both directions.
17. Add Channel appends a duplicate binding (double DMs). Duplicate database paths are accepted.

### How I would build it
One rule: **no control is shown unless something enforces it, and every save says when it takes effect.**

- **One Setup screen** with four tabs: Connections (accounts, bots), Routing (channels, destinations, matrix), Notifications (bindings), System (settings). Routes and Bindings stop being separate rail entries.
- **One writer:** `update_config(expected_rev, transform)` in one transaction. On conflict, reload and tell the operator.
- **One validator** run on every save: references, unique database path and port, one account per listener.
- **Fail closed:** the API rejects messages for a missing or disabled channel or route.
- **Entry filters only:** closes, stop moves and cancels always pass.
- **Promotion in the destination's API process**, so notifications cannot stall trading.
- **Settings generated from the registry,** which gains range, scope, confirm and apply mode (live, or restart of named services). Save only changed fields. Global values live once in `control.db`, with visible overrides.
- **All risk limits on the Risk screen.**

---

## AI tuning group

### How it works
The profile's triggers generate parts of the prompt. A matcher checks each message against trigger samples first; a hit skips triage and the interpreter. Otherwise triage and the interpreter run. The learning loop clusters interpreted messages and proposes rules; Accept writes them into `profile.json`. Replay re-runs stored messages through triage and interpreter.

### Strengths
- The learning loop only proposes, and its errors cannot reach the trade path.
- Profile writes are atomic, and editor saves keep a `.bak`.
- IGNORE triggers require the whole message to match.
- Matcher actions check position state.
- Listener and API keep the last good prompt if a reload fails.
- Preview and runtime share the system-prompt renderer.
- Replay creates no actions.

### Weaknesses

**Critical**
1. ✔ **A save can corrupt the prefilter.** The editor converts every value to text and saves it back (`profile_view.py:481`). `prefilter.py` then matches character by character. A reviewer reproduced a gold SELL dropped as `symbol-mismatch`.
2. ✔ **Matcher can trade on the wrong message.** `samples[0]` is substring-matched with no minimum length or negation check (`trigger_matcher.py:449`). CLOSE_PARTIAL only requires an open position, so a reminder closes again. The Phrase column does not affect matching.
3. ✔ **Suppression evidence tests something else.** It counts embedding similarity to the first cluster member (`channel_learner.py:63-85`); what goes live is an LLM-written phrase in a triage prompt, never replayed.
4. **Action triggers are not tested against non-matching messages.** Purity is measured only inside clusters of signals. A cluster of "close and open" messages can show safe for CLOSE_FULL, and live the new OPEN is then lost.
5. **Different parts read different profile files.** The interpreter uses the channel's configured path; the matcher reads only `profile.json` next to the database ✔; Profile and Prompts select by destination name. If those differ, a saved safety rule shows as live and is not used.

**High**

6. Generated examples include payload-less and reply-only action types; if the model copies one, the whole reply fails to parse. Disabled triggers are still taught, and long lists are cut silently.
7. Saves overwrite each other: a triggers save regenerates four fields and erases accepted keep rules; open editors write stale data.
8. An invalid JSON profile loads as empty and a save can wipe it; it can also stop the listener or API from starting.
9. Suggestions show neither channel nor sample messages, so you approve a trigger without seeing its match text.
10. The learner runs synchronously on the bot's event loop, delaying promotion and `/halt` (duration estimated, not measured).
11. Learning labels keep the first verdict for identical text, though the right verdict depends on position state.
12. **Replay is not the live pipeline:** current state instead of historical, no memory, matcher, prefilter, route rules or image; SL, TP and price changes are ignored.

**Medium**

13. Replay "Today" is always empty (timestamp formats differ).
14. Replay changes global config from a worker thread, and its spend is not logged, so the cost guard cannot see it.
15. No undo for accepted rules; batch progress resets on restart; dismissed suggestions return.

### How I would build it
One rule: **what you test is exactly what runs.**

- **One profile resolver** (`channel_id → profile`) used by every consumer.
- **One writer** with a lock and revision check that refuses to overwrite unreadable JSON.
- **Keep authored, learned and generated content separate;** compose at render time and never save derived fields. Keep lists as lists, with a validated schema.
- **Safer matcher:** whole-message match by default for trade actions, substring only by explicit choice, negation and partial-already-taken checks.
- **Deterministic learned rules only:** the stored string is the one evaluated, over the whole corpus, comparing the full action set. LLM text is a label.
- **Shadow mode before activation:** a new rule only logs what it would do until it agrees with the interpreter often enough.
- **One request builder** shared by production, preview and Replay. Replay runs on a copy of the database with historical state and logs its cost.
- **One Tuning screen:** Rules, Test (replay and playground), Review (suggestions and unmatched), Prompts as a read-only drawer.

---

## Suggested order of work

| Step | Change | Size |
|---|---|---|
| 1 | Stop the silent failures: delay key, list-preserving save, large-ID fields, hide sizing and caps until enforced | Small |
| 2 | Safety: whole-message triggers, fail-closed routing, exits bypass route filters, suggestions Accept disabled for unsafe evidence types | Small to medium |
| 3 | One profile resolver and one writer each for config and profile | Medium |
| 4 | Remove the legacy single-account path; move promotion out of the bot | Medium, needs care |
| 5 | Enforce route sizing and caps in the EA | Medium |
| 6 | Rebuild learning evidence with shadow mode; rebuild Replay on the real pipeline | Large |
| 7 | Merge the screens | Medium |

Add round-trip tests as you go: each field saved in the GUI must change what its real consumer does. That would have caught items 1 to 4 in the summary.
