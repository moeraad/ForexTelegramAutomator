"""The single declaration of every setting the app stores.

Before this module a setting was declared in up to three hand-maintained
places — ``db_settings.DEFAULT_SETTINGS`` (seed value), ``config._LAZY``
(typed accessor) and the Tuning tab's field list — plus the
``SECRET_KEYS`` / ``CRITICAL_KEYS`` sets. They drifted. Now each setting
is declared ONCE here and those structures are derived from it:

  - ``db_settings.DEFAULT_SETTINGS / SECRET_KEYS / CRITICAL_KEYS``
  - ``config._LAZY``
  - the Tuning tab is checked against it (tests/test_settings_registry.py)

``scope`` records what a setting really belongs to. It is DECLARED but
not yet ENFORCED: every value still lives in the destination DB's
``settings`` table. The scope is what the planned control-plane store
will use to give each value one home (an API key entered once, a
trading style overridable per channel).

This module must stay import-light (no DB, no Qt, no other ``src``
imports) — ``db_settings`` and ``config`` both import it at load time.

Adding a setting: add one ``Setting`` below. Nothing else needs a list
edit; give it an ``attr`` if code should read it as ``config.<ATTR>``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Kind = Literal["str", "int", "float", "bool"]

# What a setting belongs to:
#   global       one value for the whole install (AI keys, models)
#   account      a Telegram user account (Telethon credentials)
#   channel      a watched chat (how its messages are interpreted)
#   destination  an MT5 terminal + its API process (risk, execution)
#   bot          an operator-facing Telegram bot
#   runtime      state the services write themselves — not configuration,
#                never shown in the Tuning tab
Scope = Literal["global", "account", "channel", "destination", "bot", "runtime"]


@dataclass(frozen=True)
class Setting:
    key: str
    kind: Kind
    scope: Scope
    # Raw string seeded into an empty DB (the table stores TEXT). None =
    # not seeded: the key has no value until the operator or a service
    # writes one.
    default: str | None = None
    # A credential: masked in the UI and blanked in diagnostics exports.
    # (Stored as plain text, like every other value.)
    secret: bool = False
    # Services refuse to start until this is set.
    critical: bool = False
    # Public name on ``src.config`` (``config.API_PORT``). None = read via
    # db_settings directly.
    attr: str | None = None


# The AI provider used when the operator has not selected one.
DEFAULT_AI_PROVIDER = "openai"

SETTINGS: tuple[Setting, ...] = (
    # ---- Global: AI provider, models, spend --------------------------------
    # OpenAI unless the operator picks otherwise. It has a default (so it
    # is seeded and no longer a "critical, must be set" key): nothing in
    # the app should have to guess a provider when the row is missing.
    Setting("ai_provider", "str", "global", DEFAULT_AI_PROVIDER, attr="AI_PROVIDER"),
    Setting("anthropic_api_key", "str", "global", secret=True, attr="ANTHROPIC_API_KEY"),
    Setting("openai_api_key", "str", "global", secret=True, attr="OPENAI_API_KEY"),
    Setting("anthropic_model", "str", "global", "", attr="ANTHROPIC_MODEL"),
    Setting("openai_model", "str", "global", "", attr="OPENAI_MODEL"),
    Setting("openai_triage_model", "str", "global", "", attr="OPENAI_TRIAGE_MODEL"),
    Setting("ai_triage_model", "str", "global", "", attr="AI_TRIAGE_MODEL"),
    Setting("ai_triage_enabled", "bool", "global", "1", attr="AI_TRIAGE_ENABLED"),
    Setting("ai_thinking_enabled", "bool", "global", "1", attr="AI_THINKING_ENABLED"),
    Setting("ai_thinking_budget_tokens", "int", "global", "4000", attr="AI_THINKING_BUDGET_TOKENS"),
    Setting("image_fallback_enabled", "bool", "global", "1"),
    # Which evaluator implementation to call. "v1" = the legacy
    # ai_evaluator (15-axis LLM-as-judge). "v2" = the layered
    # implementation (deterministic scorers + regime tag + LLM synthesizer
    # for forward estimates). Default v2 — flip back to v1 in production if
    # v2 produces obviously bad scores during the rollout window.
    Setting("evaluator_version", "str", "global", "v2"),
    # Master on/off switch for the post-OPEN AI evaluator background worker
    # (src/ai_evaluator.py + src/evaluator/). When "0", the orchestrator
    # skips spawning the evaluator thread entirely — no LLM call, no
    # payload_json["evaluation"] block, no score-tied sizing. The trade
    # still flows through the pipeline normally; the EA falls back to
    # baseline lot sizing. Use this to halt evaluator spend or while
    # iterating on the evaluator without affecting live trading.
    Setting("ai_evaluator_enabled", "bool", "global", "1"),
    Setting("cost_daily_budget_usd", "float", "global", "5.00"),
    Setting("cost_cap_multiplier", "float", "global", "1.2"),

    # ---- Account: Telethon credentials -------------------------------------
    Setting("tg_phone", "str", "account", critical=True, attr="TG_PHONE"),
    Setting("tg_session_name", "str", "account", attr="TG_SESSION_NAME"),

    # ---- Channel: how one chat's messages are interpreted ------------------
    Setting("tg_watched_chat_id", "int", "channel", critical=True, attr="TG_WATCHED_CHAT_ID"),
    Setting("channel_profile", "str", "channel", "", attr="CHANNEL_PROFILE"),
    Setting("target_symbol", "str", "channel"),
    # Trading style: drives evaluator rubric weights, scored horizons, and
    # which data feeds need to be fresh. The closed set lives in
    # src.trading_style.TradingStyle; this string is the .value of the enum
    # member. Default intraday — covers most Telegram channels' typical
    # hold window.
    Setting("trading_style", "str", "channel", "intraday"),
    # When "1", the AI interpreter may override the default for a single
    # signal if the message text declares a different style (e.g.
    # "اسكالب فقط" → scalp, "صفقة طويلة" → swing). When "0", every signal
    # uses the default regardless of what the message says.
    Setting("trading_style_ai_override", "bool", "channel", "1"),
    Setting("signal_memory_enabled", "bool", "channel", "1", attr="SIGNAL_MEMORY_ENABLED"),
    Setting("signal_memory_max_entries", "int", "channel", "10", attr="SIGNAL_MEMORY_MAX_ENTRIES"),
    Setting("signal_memory_max_age_hours", "int", "channel", "4", attr="SIGNAL_MEMORY_MAX_AGE_HOURS"),
    Setting("fingerprint_band_price", "float", "channel", "5.0", attr="FINGERPRINT_BAND_PRICE"),
    Setting("fingerprint_window_hours", "int", "channel", "6", attr="FINGERPRINT_WINDOW_HOURS"),
    Setting("backfill_max_age_min", "int", "channel", "30", attr="BACKFILL_MAX_AGE_MIN"),
    Setting("recent_chat_window", "int", "channel", "20", attr="RECENT_CHAT_WINDOW"),
    # Channel Learning Loop (CLL).
    Setting("learning_enabled", "bool", "channel", "1"),
    Setting("learning_batch_n", "int", "channel", "50"),
    Setting("learning_corpus_max", "int", "channel", "2000"),
    Setting("learning_min_cluster_size", "int", "channel", "4"),
    Setting("learning_embed_threshold", "float", "channel", "0.82"),
    Setting("learning_min_support", "int", "channel", "5"),
    Setting("learning_min_purity", "float", "channel", "0.9"),
    Setting("learning_suggestion_ttl_days", "int", "channel", "14"),

    # ---- Destination: one MT5 terminal + its API ---------------------------
    Setting("api_host", "str", "destination", "127.0.0.1", attr="API_HOST"),
    Setting("api_port", "int", "destination", "8765", attr="API_PORT"),
    Setting("ea_shared_token", "str", "destination", secret=True, attr="EA_SHARED_TOKEN"),
    # v2 multi-channel: the listener authenticates POST /incoming_message
    # with X-Listener-Token. Falls back to EA_SHARED_TOKEN at request-
    # validation time if unset, so single-stack setups work without an
    # extra configuration step. See docs/plans/2026-05-23-multi-channel-routing.md.
    Setting("listener_shared_token", "str", "destination", secret=True,
            attr="LISTENER_SHARED_TOKEN"),
    Setting("default_auto_execute_delay_sec", "int", "destination", "0",
            attr="DEFAULT_AUTO_EXECUTE_DELAY_SEC"),
    # Per-trade SL risk cap. The EA computes the dollar loss that would be
    # taken if the signal's stop-loss hits at the baseline lot size; if
    # that loss exceeds `max_sl_loss_percent` of the account balance, the
    # lot is shrunk to keep the worst-case loss at the cap. When even
    # minLot can't fit under the cap (very wide SL), the trade is rejected
    # with reason `sl_too_wide_for_max_risk_pct`. Default 1% is
    # conservative for retail accounts; raise carefully — losing 5% on a
    # single trade requires 20 winners to recover.
    Setting("max_sl_loss_percent", "float", "destination", "1.0"),
    # Break-even base price selection. `entry_fill` uses the position's
    # actual fill price. `signal_zone` reads the signal's
    # entry_low/entry_high off the registered plan and anchors BE to a
    # position within that zone, picked by `be_signal_zone_position`. The
    # cost offset (commission + swap) layers on top of whichever base is
    # chosen. When `signal_zone` is selected but the plan has no zone data
    # (e.g. naked OPEN_INSTANT before ATTACH_SIGNAL fires), the EA silently
    # falls back to entry_fill.
    # NOTE 2026-12-16: the EA no longer reads be_target or
    # be_signal_zone_position. Breakeven is always the actual fill + costs
    # (net P/L = 0); a zone anchor closed "breakeven" trades at a loss.
    Setting("be_target", "str", "destination", "entry_fill"),
    # Where in the signal's entry zone to anchor BE when
    # `be_target = "signal_zone"`. Price-range positional: `low` =
    # entry_low (more conservative SL for BUYs, more aggressive for SELLs),
    # `mid` = midpoint, `high` = entry_high (the reverse). `mid` is neutral.
    Setting("be_signal_zone_position", "str", "destination", "mid"),
    # OPEN_INSTANT "naked position" fallback. Governs the behavior between
    # an OPEN_INSTANT and its expected ATTACH_SIGNAL, and what happens if
    # the structured signal never arrives.
    #   instant_risk_percent     emergency SL is placed so its hit loses
    #                            this % of balance.
    #   instant_timeout_minutes  wait this long for ATTACH_SIGNAL; after
    #                            timeout, install fallback TP + start
    #                            trailing SL.
    #   instant_tp_multiplier    fallback TP distance from entry = this ×
    #                            emergency-SL distance. 2.0 = 2:1 R:R.
    #   instant_trail_points     once fallback is armed, trail SL this many
    #                            MT5 points behind price (ratchet-only).
    #                            1000 ≈ $10 on XAUUSD, roughly 1× H1 ATR in
    #                            calm regimes.
    Setting("instant_risk_percent", "float", "destination", "1.0"),
    Setting("instant_timeout_minutes", "int", "destination", "2"),
    Setting("instant_tp_multiplier", "float", "destination", "2.0"),
    Setting("instant_trail_points", "int", "destination", "1000"),
    # Chart attach (src/chart_attach.py): read SL/TPs from a chart image
    # and attach them to a naked OPEN_INSTANT trade.
    #   chart_attach_enabled          master switch.
    #   chart_attach_window_min       an image counts for the OPEN_INSTANT
    #                                 sent at most this many minutes before.
    #   chart_attach_wait_sec         how long to wait for the naked
    #                                 position to exist (same-message case).
    #   chart_attach_max_entry_gap    max price distance between the chart's
    #                                 entry zone and the actual fill; larger
    #                                 means a misread, so the read is rejected.
    # There is deliberately no risk cap: the chart's SL/TPs are always
    # followed (operator decision, 2026-12-14).
    Setting("chart_attach_enabled", "bool", "destination", "1"),
    Setting("chart_attach_window_min", "int", "destination", "30"),
    Setting("chart_attach_wait_sec", "int", "destination", "90"),
    Setting("chart_attach_max_entry_gap", "float", "destination", "10.0"),
    # Score-tied sizing — the evaluator writes a `sizing` block into every
    # evaluation. The EA reads `sizing.multiplier` and scales lots
    # accordingly when its `EnableScoreTiedSizing` input is on. This is the
    # p_profit below which the evaluator marks `skip=true` (EA posts
    # rejected without trading). 0.45: sub-coin-flip conviction is skipped.
    Setting("score_tied_skip_threshold", "float", "destination", "0.45"),

    # ---- Bot ---------------------------------------------------------------
    Setting("tg_bot_token", "str", "bot", secret=True, critical=True, attr="TG_BOT_TOKEN"),
    Setting("tg_bot_owner_user_id", "int", "bot", attr="TG_BOT_OWNER_USER_ID"),

    # ---- Runtime state (written by services, not by the operator) ----------
    Setting("bot_telegram_ok_at", "str", "runtime", ""),
    Setting("listener_telegram_ok_at", "str", "runtime", ""),
    Setting("last_seen_tg_msg_id", "str", "runtime"),
    Setting("cost_daily_budget_usd_last_enabled", "float", "runtime"),
)


BY_KEY: dict[str, Setting] = {s.key: s for s in SETTINGS}

if len(BY_KEY) != len(SETTINGS):  # pragma: no cover — import-time guard
    _seen: set[str] = set()
    _dupes = sorted({s.key for s in SETTINGS if s.key in _seen or _seen.add(s.key)})
    raise RuntimeError(f"duplicate setting keys in registry: {_dupes}")


def get(key: str) -> Setting | None:
    return BY_KEY.get(key)


def defaults() -> dict[str, str]:
    """``{key: raw default}`` for every setting that is seeded."""
    return {s.key: s.default for s in SETTINGS if s.default is not None}


def secret_keys() -> frozenset[str]:
    return frozenset(s.key for s in SETTINGS if s.secret)


# Order operators are asked for missing critical keys in (Telegram
# account first, AI provider last) — matches the pre-registry tuple.
_CRITICAL_SCOPE_ORDER: tuple[Scope, ...] = (
    "account", "channel", "bot", "destination", "global", "runtime",
)


def critical_keys() -> tuple[str, ...]:
    ordered = sorted(
        (s for s in SETTINGS if s.critical),
        key=lambda s: _CRITICAL_SCOPE_ORDER.index(s.scope),
    )
    return tuple(s.key for s in ordered)


def config_attrs() -> dict[str, tuple[str, str]]:
    """``{CONFIG_ATTR: (key, kind)}`` — the shape ``src.config`` reads."""
    return {s.attr: (s.key, s.kind) for s in SETTINGS if s.attr}


def by_scope(scope: Scope) -> tuple[Setting, ...]:
    return tuple(s for s in SETTINGS if s.scope == scope)
