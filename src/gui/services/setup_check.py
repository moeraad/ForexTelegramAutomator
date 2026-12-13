"""What is still missing before a destination's services can run.

The Settings header used to say only "N critical key(s) missing". This
names each missing item and where to fix it, and also covers the things
that stop a service at startup without being "critical keys": the bot
owner id, the AI key for the chosen provider, and the Telegram login.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from src import db_settings


@dataclass(frozen=True)
class SetupProblem:
    key: str      # setting key, or a pseudo-key for non-setting checks
    title: str    # what is missing, in the operator's words
    fix: str      # where to go to fix it
    blocks: str   # which service won't run without it


def _unset(db_path: Path, key: str, *, zero_is_unset: bool = False) -> bool:
    try:
        raw = db_settings.get_str(db_path, key, "")
    except Exception:  # noqa: BLE001 — unreadable counts as missing
        return True
    raw = (raw or "").strip()
    return not raw or (zero_is_unset and raw == "0")


def setup_problems(db_path: Path) -> list[SetupProblem]:
    """Every missing item for the destination whose database is
    ``db_path``, in the order an operator would fix them. Never raises."""
    out: list[SetupProblem] = []
    db_path = Path(db_path)

    if _unset(db_path, "tg_phone"):
        out.append(SetupProblem(
            "tg_phone", "Telegram account (phone number)",
            "Config → Accounts → Add Account, then route a channel from "
            "that account to this destination", "listener"))
    if _unset(db_path, "tg_watched_chat_id", zero_is_unset=True):
        out.append(SetupProblem(
            "tg_watched_chat_id", "Channel to watch",
            "Config → Channels → Add Channel, with a Route to this "
            "destination", "listener"))

    # Telegram sign-in for the account feeding this destination.
    try:
        from src import app_config
        from src.gui.services.account_credentials import (
            account_for_destination_db, load_account_credentials,
        )
        cfg = app_config.load_app_config(app_config.config_path())
        acct = account_for_destination_db(cfg, db_path) if cfg else None
        if acct is not None and load_account_credentials(cfg, acct) is None:
            out.append(SetupProblem(
                "telegram_login", f"Telegram sign-in for “{acct.name}”",
                "Config → Accounts: select the account and click "
                "Sign in again", "listener"))
    except Exception:  # noqa: BLE001 — a failed check must not break Settings
        pass

    try:
        from src.settings_registry import DEFAULT_AI_PROVIDER
        provider = (db_settings.get_str(db_path, "ai_provider", "") or "").strip().lower() \
            or DEFAULT_AI_PROVIDER
    except Exception:  # noqa: BLE001
        provider = "openai"
    ai_key, ai_name = (("anthropic_api_key", "Anthropic") if provider == "anthropic"
                       else ("openai_api_key", "OpenAI"))
    if _unset(db_path, ai_key):
        out.append(SetupProblem(
            ai_key, f"{ai_name} API key",
            f"Tuning tab → “{ai_name} API key”", "listener"))

    models = [("anthropic_model" if provider == "anthropic" else "openai_model",
               "interpreter")]
    if db_settings.get_bool(db_path, "ai_triage_enabled", True):
        models.append(("ai_triage_model" if provider == "anthropic"
                       else "openai_triage_model", "triage"))
    for key, role in models:
        if _unset(db_path, key):
            out.append(SetupProblem(
                key, f"{ai_name} {role} model",
                f"Tuning tab → “{ai_name} {role} model”", "listener"))

    if _unset(db_path, "tg_bot_token"):
        out.append(SetupProblem(
            "tg_bot_token", "Bot token",
            "Tuning tab → “Bot token” (create a bot with @BotFather)", "bot"))
    if _unset(db_path, "tg_bot_owner_user_id", zero_is_unset=True):
        out.append(SetupProblem(
            "tg_bot_owner_user_id", "Bot owner Telegram user id",
            "Tuning tab → “Bot owner Telegram user id” (message "
            "@userinfobot on Telegram to get yours)", "bot"))
    return out


def summary_html(problems: list[SetupProblem]) -> str:
    """One line for the Settings header."""
    names = ", ".join(p.title for p in problems)
    n = len(problems)
    return (f"<span style='color:#ef5350;'>setup incomplete · {n} "
            f"item{'s' if n != 1 else ''} missing: {names}</span>")


def detail_html(problems: list[SetupProblem]) -> str:
    """One row per missing item: what, which service it stops, where to fix."""
    rows = "".join(
        f"<li><b>{p.title}</b> — the {p.blocks} service won't run without "
        f"it. Fix: {p.fix}.</li>"
        for p in problems
    )
    return f"<ul style='margin:0 0 0 -18px;'>{rows}</ul>"
