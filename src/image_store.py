"""Recent channel chart images, kept on disk for the trading agent.

The pipeline reads a chart once and used to discard it (messages only had a
``has_image`` flag), so "read the last image" had nothing to read. Each
channel image is now saved as ``<db folder>/chart_images/<messages.id>.jpg``
and only the newest ``KEEP`` files are kept.

Never raises into the caller: saving is best-effort and must not break the
live pipeline.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

KEEP = 50
_DIRNAME = "chart_images"


@dataclass
class StoredImage:
    msg_id: int
    path: Path
    text: str
    received_at: str


def images_dir(conn: sqlite3.Connection) -> Path | None:
    """``chart_images`` beside the connection's DB file (None for :memory:)."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_file = row["file"] if row is not None else ""
    except sqlite3.Error:
        return None
    if not db_file:
        return None
    return Path(db_file).parent / _DIRNAME


def save(conn: sqlite3.Connection, msg_id: int, image_bytes: bytes) -> Path | None:
    """Write the image for ``msg_id`` and prune old files. Never raises."""
    try:
        d = images_dir(conn)
        if d is None or not image_bytes:
            return None
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{int(msg_id)}.jpg"
        path.write_bytes(image_bytes)
        _prune(d)
        return path
    except Exception:  # noqa: BLE001 — best-effort, never break the pipeline
        log.exception("image_store.save failed for msg_id=%s", msg_id)
        return None


def _prune(d: Path) -> None:
    files = sorted(
        (p for p in d.glob("*.jpg") if p.stem.isdigit()),
        key=lambda p: int(p.stem),
    )
    for old in files[:-KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def recent(conn: sqlite3.Connection, limit: int = 5) -> list[StoredImage]:
    """Newest stored channel images first (only those still on disk)."""
    d = images_dir(conn)
    if d is None or not d.exists():
        return []
    ids = sorted(
        (int(p.stem) for p in d.glob("*.jpg") if p.stem.isdigit()),
        reverse=True,
    )
    out: list[StoredImage] = []
    for mid in ids:
        row = conn.execute(
            "SELECT text, received_at FROM messages WHERE id=?", (mid,),
        ).fetchone()
        if row is None:
            continue
        out.append(StoredImage(
            msg_id=mid, path=d / f"{mid}.jpg",
            text=row["text"] or "", received_at=str(row["received_at"] or ""),
        ))
        if len(out) >= limit:
            break
    return out


def latest(conn: sqlite3.Connection) -> StoredImage | None:
    imgs = recent(conn, limit=1)
    return imgs[0] if imgs else None
