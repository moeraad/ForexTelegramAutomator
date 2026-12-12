"""Elevated one-shot: copy bundled nssm.exe into System32.

Invoked via ShellExecuteW "runas" from src.gui.services.bootstrap, either
as `python -m src.gui.helpers.bootstrap_nssm_install` (dev) or as
`CopyTrades.exe --helper bootstrap_nssm_install` (frozen).
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

from src.gui.helpers._helper_log import error, info


def _bundled_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "src" / "gui" / "resources" / "nssm.exe"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent / "resources" / "nssm.exe"


def system_path() -> Path:
    """Where nssm.exe is installed: a stable location on PATH. Services
    are registered against THIS copy — the bundled one moves with every
    PyInstaller layout change, which would orphan the services."""
    import os
    return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nssm.exe"


def ensure_nssm() -> Path | None:
    """Path to a usable nssm.exe, installing the bundled copy into
    System32 first when none is on PATH. None when that fails (an error
    dialog has already been shown). Needs elevation to install — the
    service-install helpers that call this already run elevated."""
    found = shutil.which("nssm")
    if found:
        return Path(found)
    if main() != 0:
        return None
    return system_path()


def main() -> int:
    bundled = _bundled_path()
    if not bundled.exists():
        error("CopyTrades — NSSM install", f"bundled nssm.exe missing at {bundled}")
        return 2
    target = system_path()
    try:
        shutil.copy2(bundled, target)
    except OSError as e:
        error("CopyTrades — NSSM install", f"copy failed: {e}")
        return 4
    info(f"installed nssm.exe → {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
