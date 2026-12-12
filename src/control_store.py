"""Control-plane store: ``%APPDATA%/CopyTrades/control.db``.

One SQLite file that is the single home for

  - the v2 topology document (accounts, channels, routes, bots ...), and
  - every secret that belongs to a topology entity (Telethon API hash,
    Telethon session), stored as plain text so a backup restores on
    any PC. Anyone who can read this file can read them.

``src.app_config`` and ``src.account_secrets`` are the only callers —
nothing else should open this file.

Design notes
  - Every function takes ``root`` (the CopyTrades APPDATA directory) so
    tests point at a tmp dir and services resolve it the same way they
    resolve ``stacks_config.json``.
  - Reads NEVER create the file: before first setup every read just
    reports "nothing here".
  - Rollback journal (SQLite default), not WAL: the file is tiny and
    written rarely, and a single file keeps backup/restore trivial.
  - The topology is one JSON document in one row, replaced inside a
    transaction — a reader sees the old or the new config, never a
    half-written one.
    ``rev`` increments on every write; it is recorded for future
    lost-update detection but not enforced yet.
  - Destination DBs keep runtime state (actions, positions, market
    price); this file holds configuration only.
"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


log = logging.getLogger(__name__)

DB_NAME = "control.db"
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_doc (
  id         INTEGER PRIMARY KEY CHECK (id = 1),
  rev        INTEGER NOT NULL,
  doc        TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS secrets (
  owner_kind TEXT NOT NULL,
  owner_id   TEXT NOT NULL,
  name       TEXT NOT NULL,
  value      TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (owner_kind, owner_id, name)
);
"""

# (owner_kind, owner_id, name) — e.g. ("account", "acc_primary", "session").
SecretKey = tuple[str, str, str]


def db_path(root: Path) -> Path:
    return Path(root) / DB_NAME


def exists(root: Path) -> bool:
    return db_path(root).is_file()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(root: Path, *, create: bool) -> sqlite3.Connection | None:
    """Open the store. ``create=False`` returns None when it doesn't exist."""
    p = db_path(root)
    if not p.is_file():
        if not create:
            return None
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0)
    conn.execute("PRAGMA busy_timeout = 10000")
    if create:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
    return conn


# ---- Topology document -----------------------------------------------------

def read_config(root: Path) -> tuple[str, int] | None:
    """Return ``(json_text, rev)`` or None when no document is stored."""
    try:
        conn = _connect(root, create=False)
    except sqlite3.Error:
        log.exception("control store unreadable at %s", db_path(root))
        return None
    if conn is None:
        return None
    with closing(conn):
        try:
            row = conn.execute(
                "SELECT doc, rev FROM config_doc WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError:
            # File exists but has no schema (zero-byte orphan).
            return None
    return (row[0], int(row[1])) if row else None


def has_config(root: Path) -> bool:
    """True once a topology document has been saved."""
    return read_config(root) is not None


def write_config(
    root: Path, doc: str, *,
    set_secrets: dict[SecretKey, str] | None = None,
    delete_secrets: list[SecretKey] | None = None,
) -> int:
    """Replace the topology document and apply secret changes atomically.

    Either everything lands or nothing does — a crash mid-save can't
    leave a config that references a secret which was never written.
    Returns the new ``rev``.
    """
    conn = _connect(root, create=True)
    assert conn is not None
    now = _now()
    with closing(conn):
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT rev FROM config_doc WHERE id = 1"
            ).fetchone()
            rev = (int(row[0]) if row else 0) + 1
            conn.execute(
                "INSERT INTO config_doc(id, rev, doc, updated_at) "
                "VALUES(1, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "rev = excluded.rev, doc = excluded.doc, "
                "updated_at = excluded.updated_at",
                (rev, doc, now),
            )
            for (kind, owner, name), value in (set_secrets or {}).items():
                _put_secret(conn, kind, owner, name, value, now)
            for kind, owner, name in (delete_secrets or []):
                _del_secret(conn, kind, owner, name)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return rev


# ---- Secrets ---------------------------------------------------------------

def _put_secret(conn, kind: str, owner: str, name: str, value: str, now: str) -> None:
    if not value:
        _del_secret(conn, kind, owner, name)
        return
    conn.execute(
        "INSERT INTO secrets(owner_kind, owner_id, name, value, updated_at) "
        "VALUES(?, ?, ?, ?, ?) "
        "ON CONFLICT(owner_kind, owner_id, name) DO UPDATE SET "
        "value = excluded.value, updated_at = excluded.updated_at",
        (kind, owner, name, value, now),
    )


def _del_secret(conn, kind: str, owner: str, name: str) -> None:
    conn.execute(
        "DELETE FROM secrets WHERE owner_kind = ? AND owner_id = ? AND name = ?",
        (kind, owner, name),
    )


def get_secret(root: Path, kind: str, owner: str, name: str) -> str:
    """The stored value, or "" when absent or the store is missing."""
    try:
        conn = _connect(root, create=False)
    except sqlite3.Error:
        log.exception("control store unreadable at %s", db_path(root))
        return ""
    if conn is None:
        return ""
    with closing(conn):
        try:
            row = conn.execute(
                "SELECT value FROM secrets "
                "WHERE owner_kind = ? AND owner_id = ? AND name = ?",
                (kind, owner, name),
            ).fetchone()
        except sqlite3.OperationalError:
            return ""
    return str(row[0]) if row and row[0] else ""


def set_secret(root: Path, kind: str, owner: str, name: str, value: str) -> None:
    """Store (or, for an empty value, delete) one secret. Creates the store."""
    conn = _connect(root, create=True)
    assert conn is not None
    with closing(conn):
        _put_secret(conn, kind, owner, name, value, _now())
        conn.commit()


def delete_secret(root: Path, kind: str, owner: str, name: str) -> None:
    conn = _connect(root, create=False)
    if conn is None:
        return
    with closing(conn):
        try:
            _del_secret(conn, kind, owner, name)
            conn.commit()
        except sqlite3.OperationalError:
            pass


def list_secret_keys(root: Path) -> list[SecretKey]:
    """Which secrets exist — names only, never values. For status output."""
    conn = _connect(root, create=False)
    if conn is None:
        return []
    with closing(conn):
        try:
            rows = conn.execute(
                "SELECT owner_kind, owner_id, name FROM secrets "
                "ORDER BY owner_kind, owner_id, name"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    return [(r[0], r[1], r[2]) for r in rows]
