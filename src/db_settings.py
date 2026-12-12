"""Typed accessors over the `settings` table.

All app config (except DB_PATH itself) flows through here. Secrets are
stored as plain text (an operator decision, so a backup restores on any
PC); ``SECRET_KEYS`` only marks which values to mask in the UI and blank
in a diagnostics export. Critical keys have no default — call sites check
`is_set(key)` or rely on `missing_critical_keys()` to decide whether
the app can run.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from src import settings_registry


# All three are DERIVED from src/settings_registry.py — the single place a
# setting is declared (type, default, secret, critical, scope). To add or
# change a setting, edit the registry, not these.

# Keys that must be present before any service can start.
CRITICAL_KEYS = settings_registry.critical_keys()

# Keys holding credentials: masked in the UI, blanked in diagnostics exports.
SECRET_KEYS = settings_registry.secret_keys()

# Sensible defaults for non-critical keys. Seeded once on empty DB.
DEFAULT_SETTINGS: dict[str, str] = settings_registry.defaults()


def _open(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _read_raw(db_path: Path, key: str) -> str | None:
    if not db_path.exists():
        return None
    try:
        with _open(db_path) as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
    except sqlite3.OperationalError:
        # DB file exists but the settings table hasn't been created yet
        # (orphan empty DB from a prior run, or pre-migration state).
        return None
    return row[0] if row else None


def _write_raw(db_path: Path, key: str, value: str) -> None:
    with _open(db_path) as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        conn.commit()


def is_set(db_path: Path, key: str) -> bool:
    raw = _read_raw(db_path, key)
    return raw is not None and raw != ""


def get_str(db_path: Path, key: str, default: str = "") -> str:
    raw = _read_raw(db_path, key)
    if raw is None:
        return default
    return raw


def get_int(db_path: Path, key: str, default: int = 0) -> int:
    raw = get_str(db_path, key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def get_float(db_path: Path, key: str, default: float = 0.0) -> float:
    raw = get_str(db_path, key, "")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def get_bool(db_path: Path, key: str, default: bool = False) -> bool:
    raw = get_str(db_path, key, "")
    if not raw:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def set_str(db_path: Path, key: str, value: str) -> None:
    _write_raw(db_path, key, value)


def set_int(db_path: Path, key: str, value: int) -> None:
    _write_raw(db_path, key, str(int(value)))


def set_bool(db_path: Path, key: str, value: bool) -> None:
    _write_raw(db_path, key, "1" if value else "0")


def seed_defaults(db_path: Path) -> None:
    """Insert default rows for any non-critical key not yet present."""
    with _open(db_path) as conn:
        for key, val in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                (key, val),
            )
        conn.commit()


def missing_critical_keys(db_path: Path) -> list[str]:
    """Return critical keys that are absent or empty."""
    return [k for k in CRITICAL_KEYS if not is_set(db_path, k)]
