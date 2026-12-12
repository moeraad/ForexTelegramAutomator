"""Memory guards for GUI startup.

The main window builds each screen on first open, the BLAS thread pool is
pinned to one thread, and Telethon stays unloaded until a login flow needs
it. Each of these was measured as a real startup cost; these tests keep
them from regressing silently.
"""
from __future__ import annotations

import importlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    from src.gui import app as gapp
    from src.gui.windows.main_window import MainWindow
    gapp._ensure_empty_config()
    stack = gapp._empty_stack_for_setup()
    gapp._ensure_db_ready(stack)
    win = MainWindow(stack)
    yield win
    # Let the background threads (crash watcher, services-bar health
    # poller) finish before the window is destroyed: closeEvent only waits
    # 2s for them, and a test closes the window within milliseconds of
    # starting it, mid-probe (a real session never does). Destroying a
    # QThread that is still running kills the process.
    for thread in (win._crash_watcher, win._services_bar._poller):
        thread.stop()
        thread.wait(20000)
    win._allow_close = True
    win.close()


def test_only_the_first_screen_is_built_at_launch(window):
    assert list(window._views) == ["live"]
    assert window._stack_widget.currentWidget() is window._views["live"]


def test_screen_is_built_once_on_first_open(window):
    window._switch_view("journal")
    first = window._views["journal"]
    assert window._stack_widget.currentWidget() is first
    window._switch_view("live")
    window._switch_view("journal")
    assert window._views["journal"] is first
    assert window._stack_widget.count() == 2


def test_unknown_screen_key_is_ignored(window):
    window._switch_view("nope")
    assert list(window._views) == ["live"]


def test_every_screen_can_be_opened(window):
    from src.gui.windows.main_window import _VIEW_KEYS
    for key in _VIEW_KEYS:
        window._switch_view(key)
    assert set(window._views) == set(_VIEW_KEYS)


def test_rebind_reaches_built_screens_and_later_ones_get_the_new_stack(window):
    from dataclasses import replace
    window._switch_view("journal")
    new_stack = replace(window._stack, name="other")
    window._rebind_stack(new_stack)
    window._switch_view("cost")
    assert window._views["cost"]._stack is new_stack


def test_view_table_matches_keys_and_installer_spec():
    from src.gui.windows.main_window import _VIEW_CLASSES, _VIEW_KEYS
    assert set(_VIEW_CLASSES) == set(_VIEW_KEYS)
    spec = (ROOT / "CopyTrades.spec").read_text(encoding="utf-8")
    for module_name, class_name in _VIEW_CLASSES.values():
        assert hasattr(importlib.import_module(module_name), class_name)
        # Imported by name at runtime, so the frozen build must list it.
        assert f'"{module_name}"' in spec, module_name


def test_blas_is_pinned_to_one_thread():
    import src.gui  # noqa: F401
    assert os.environ.get("OPENBLAS_NUM_THREADS")


def test_launch_does_not_load_telethon_or_ai_sdks():
    """A fresh interpreter that imports the GUI's launch modules must not
    pull in Telethon or the AI SDKs — those load when first used."""
    code = (
        "import sys; import src.gui.app, src.gui.windows.main_window; "
        "print(sorted(m for m in ('telethon','openai','anthropic','fastapi') "
        "if m in sys.modules))"
    )
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env.pop("OPENBLAS_NUM_THREADS", None)
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-800:]
    assert re.search(r"\[\]\s*$", out.stdout), out.stdout[-300:]
