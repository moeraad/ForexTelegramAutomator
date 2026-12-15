"""Wipe every app log and start fresh (Services tab -> Clear logs).

Each destination keeps its logs in ``<db folder>/logs``: system.log,
trades.log, api_http.log, the NSSM service wrappers' nssm-*.out/err.log, and
ai_calls.jsonl, plus their rotated backups. The running services hold most of
them open, and Windows will not delete an open file, so the flow is:

  1. optionally zip every log folder into ``%APPDATA%/CopyTrades/log_archives``;
  2. stop the services that are running;
  3. delete the log files (a file still in use is emptied in place when it
     belongs to a Python handler, which appends, and skipped otherwise);
  4. rewrite ai_calls.jsonl keeping only TODAY's lines (UTC), because the
     daily AI budget brake (cost_guard) adds up today's spend from it;
  5. start again the services that were running, and stamp a first line in
     each fresh system.log so the clean start is visible.

The MT5 Experts log belongs to MT5 and is not touched.

Everything that talks to Windows services is injected, so the flow is
testable without NSSM.
"""
from __future__ import annotations

import json
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

AI_LOG_NAME = "ai_calls.jsonl"
# Files a Python logging handler writes in append mode: safe to empty in
# place while the writer is still running (its next write lands at offset 0).
_PYTHON_HANDLER_LOGS = ("system.log", "trades.log", "api_http.log")


@dataclass
class ClearResult:
    archive: Path | None = None
    deleted: list[Path] = field(default_factory=list)
    emptied: list[Path] = field(default_factory=list)
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    ai_lines_kept: int = 0
    not_stopped: list[str] = field(default_factory=list)
    not_restarted: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.skipped and not self.not_restarted


def is_log_file(path: Path) -> bool:
    """True for the files this module may delete: logs and rotated backups.

    Matches ``x.log``, ``x.log.3`` (Python rotation) and NSSM's rotated
    ``nssm-api.out-20261214T101500.123.log``. Anything else in the folder is
    left alone.
    """
    name = path.name.lower()
    return (
        name.endswith(".log")
        or ".log." in name
        or name == AI_LOG_NAME
        or name.startswith(AI_LOG_NAME + ".")
    )


def log_dirs_from_config(cfg, nssm_get: Callable[[str, str], str] | None = None) -> list[Path]:
    """Every folder the configured services write logs into.

    From each service's database folder (``<db>/../logs``) and, when
    ``nssm_get`` is given, from the NSSM AppStdout/AppStderr paths actually
    registered for it (catches a service installed with an older layout).
    """
    from src.gui.services.service_spec import derive_service_spec

    dirs: list[Path] = []
    for entry in derive_service_spec(cfg):
        db_path = entry.get("db_path") or ""
        if db_path:
            dirs.append(Path(db_path).parent / "logs")
        if nssm_get is not None and entry.get("service"):
            for key in ("AppStdout", "AppStderr"):
                try:
                    p = nssm_get(entry["service"], key)
                except Exception:  # noqa: BLE001 — best effort
                    p = ""
                if p:
                    dirs.append(Path(p).parent)
    return _unique_existing(dirs)


def _unique_existing(dirs: Iterable[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for d in dirs:
        try:
            key = str(d.resolve()).lower()
        except OSError:
            continue
        if key in seen or not d.is_dir():
            continue
        seen.add(key)
        out.append(d)
    return out


def archive_logs(dirs: list[Path], archive_dir: Path, *, now: datetime | None = None) -> Path | None:
    """Zip every log file in ``dirs`` into one archive. None when nothing to zip."""
    files = [(d, f) for d in dirs for f in sorted(d.iterdir()) if f.is_file() and is_log_file(f)]
    if not files:
        return None
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    zip_path = archive_dir / f"logs-{stamp}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for d, f in files:
            # <destination folder>/logs/<file>, so two destinations don't collide.
            zf.write(f, arcname=f"{d.parent.name}/{d.name}/{f.name}")
    return zip_path


def _today_lines(path: Path, today: str) -> list[str]:
    keep: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                ts = str(json.loads(line).get("ts", ""))
            except (json.JSONDecodeError, AttributeError):
                continue
            if ts.startswith(today):
                keep.append(line if line.endswith("\n") else line + "\n")
    return keep


def clear_log_dir(d: Path, result: ClearResult, *, today: str) -> None:
    """Delete (or empty) every log file in ``d``; keep today's AI-call lines."""
    for f in sorted(d.iterdir()):
        if not f.is_file() or not is_log_file(f):
            continue
        if f.name == AI_LOG_NAME:
            try:
                keep = _today_lines(f, today)
                with f.open("w", encoding="utf-8") as out:
                    out.writelines(keep)
                result.ai_lines_kept += len(keep)
                result.emptied.append(f)
            except OSError as e:
                result.skipped.append((f, str(e)))
            continue
        try:
            f.unlink()
            result.deleted.append(f)
            continue
        except FileNotFoundError:
            continue
        except OSError as e:
            reason = str(e)
        if f.name in _PYTHON_HANDLER_LOGS:
            try:
                with f.open("r+b") as fh:
                    fh.truncate(0)
                result.emptied.append(f)
                continue
            except OSError as e:
                reason = str(e)
        result.skipped.append((f, f"in use: {reason}"))


def stamp_fresh_start(dirs: list[Path], *, now: datetime | None = None) -> None:
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S,000")
    for d in dirs:
        try:
            with (d / "system.log").open("a", encoding="utf-8") as f:
                f.write(f"{ts} [gui] INFO ===== logs cleared — fresh start =====\n")
        except OSError:
            pass


def clear_logs(
    dirs: list[Path],
    services: list[str],
    *,
    archive_dir: Path | None,
    is_running: Callable[[str], bool],
    stop: Callable[[str], tuple[bool, str]],
    start: Callable[[str], tuple[bool, str]],
    stop_timeout_sec: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
) -> ClearResult:
    """Run the whole flow. ``archive_dir`` None skips the backup copy."""
    result = ClearResult()
    if archive_dir is not None:
        result.archive = archive_logs(dirs, archive_dir, now=now)

    was_running = [s for s in services if is_running(s)]
    for svc in was_running:
        ok, msg = stop(svc)
        if not ok:
            result.not_stopped.append(f"{svc}: {msg}")
    deadline = time.monotonic() + stop_timeout_sec
    while any(is_running(s) for s in was_running) and time.monotonic() < deadline:
        sleep(0.5)
    still = [s for s in was_running if is_running(s)]
    for svc in still:
        if not any(x.startswith(f"{svc}:") for x in result.not_stopped):
            result.not_stopped.append(f"{svc}: still running")

    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    try:
        for d in dirs:
            clear_log_dir(d, result, today=today)
        stamp_fresh_start(dirs, now=now)
    finally:
        # Always bring back what was running, even if clearing failed.
        for svc in was_running:
            if svc in still:
                continue
            ok, msg = start(svc)
            if not ok:
                result.not_restarted.append(f"{svc}: {msg}")
    return result


def default_archive_dir() -> Path:
    import os
    base = Path(os.environ.get("APPDATA") or Path.home()) / "CopyTrades"
    return base / "log_archives"
