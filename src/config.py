"""Lazy DB-backed config facade.

Boot tier (resolved at import time):
  - DB_PATH       resolved from --db-path CLI / DB_PATH env / default APPDATA
  - BASE_DIR      project root
  - LOGS_DIR      <project_root>/logs

Everything else (API keys, Telegram, AI provider, tuning knobs) lives in
the active DB's `settings` table. Reads happen via module-level
__getattr__ on first access; values are cached per DB_PATH thereafter.

Critical keys with no default cause services to refuse to start until
they are set in the GUI (Config screen and Tuning tab).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent
SUPPORTED_SYMBOLS = {"XAUUSD"}


def _resolve_db_path() -> str:
    for i, arg in enumerate(sys.argv):
        if arg == "--db-path" and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if arg.startswith("--db-path="):
            return arg.split("=", 1)[1]
    env_path = os.environ.get("DB_PATH")
    if env_path:
        return env_path
    stack = os.environ.get("CHANNEL_PROFILE_BOOTSTRAP") or "default"
    appdata = os.environ.get("APPDATA") or str(Path.home())
    return str(Path(appdata) / "CopyTrades" / stack / "copytrades.db")


DB_PATH = _resolve_db_path()
LOGS_DIR = Path(DB_PATH).parent / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)


# Mapping: public Python name → (settings key, type). Derived from the
# settings registry: give a Setting an ``attr`` there to expose it here.
from src import settings_registry

_LAZY: dict[str, tuple[str, str]] = settings_registry.config_attrs()

_TYPE_DEFAULT = {"str": "", "int": 0, "float": 0.0, "bool": False}

_cache: dict[str, dict[str, object]] = {}


def _schema_default(key: str, kind: str):
    """Schema-aware default: prefer the value in db_settings.DEFAULT_SETTINGS,
    fall back to the bare type zero.

    Without this, a setting whose DB row hasn't been seeded yet would
    resolve to the type zero (0.0 / 0 / "" / False) rather than the
    schema's intended default. That was the source of the
    ZeroDivisionError in fingerprint matching: `fingerprint_band_price`
    has a schema default of "5.0", but tests using an ephemeral DB
    without seeded settings would land on 0.0 from `_TYPE_DEFAULT`,
    and the orchestrator's `_bucket(price / band)` would explode.
    """
    from src.db_settings import DEFAULT_SETTINGS
    raw = DEFAULT_SETTINGS.get(key)
    if raw is None or raw == "":
        return _TYPE_DEFAULT[kind]
    try:
        if kind == "int":
            return int(raw)
        if kind == "float":
            return float(raw)
        if kind == "bool":
            return raw not in ("0", "false", "False", "")
        return raw
    except (ValueError, TypeError):
        return _TYPE_DEFAULT[kind]


def _read(name: str) -> object:
    key, kind = _LAZY[name]
    bucket = _cache.setdefault(DB_PATH, {})
    if name in bucket:
        return bucket[name]
    path = Path(DB_PATH)
    fallback = _schema_default(key, kind)
    if not path.exists():
        return fallback
    from src import db_settings
    if kind == "str":
        value = db_settings.get_str(path, key, fallback)
    elif kind == "int":
        value = db_settings.get_int(path, key, fallback)
    elif kind == "float":
        value = db_settings.get_float(path, key, fallback)
    else:
        value = db_settings.get_bool(path, key, fallback)
    bucket[name] = value
    return value


def __getattr__(name: str):
    if name in _LAZY:
        return _read(name)
    raise AttributeError(f"module 'src.config' has no attribute {name!r}")


def invalidate_cache() -> None:
    """Clear cached settings — call after writes / DB swaps."""
    _cache.clear()


def initialize() -> None:
    """Open DB, run migrations, eagerly load all settings. Idempotent.

    Service entrypoints (api/bot/listener) should call this at startup so
    config failures surface immediately rather than on first attribute use.
    """
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    from src import db, db_settings
    with db.connect(DB_PATH) as conn:
        db.init_schema(conn)
    db_settings.seed_defaults(path)
    invalidate_cache()
    for name in _LAZY:
        _read(name)
