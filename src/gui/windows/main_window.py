"""MainWindow shell: nav rail + header + QStackedWidget of views.

Day 1 wires the chrome. Views are stubs filled in Days 2+.
"""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtWidgets import (
    QHBoxLayout,
    QMainWindow,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from src.gui.panels.header_bar import HeaderBar
from src.gui.panels.nav_rail import NavRail
from src.gui.panels.services_bar import ServicesBar
from src.gui.services.halt_controller import HaltController
from src.gui.services.notifications import NotifEvent, NotificationWatcher
from src.gui.services.risk_budget import RiskMetrics, RiskMonitor
from src.gui.services.stack_registry import Stack, discover_stacks
from src.gui.services.stack_state import load_state, save_state
from src.gui.services.tray import TrayController
import importlib


_VIEW_KEYS = (
    "live", "manual", "journal", "pipeline", "evaluation", "cost", "risk",
    "replay", "profile", "prompts", "config", "routes", "audit",
    "bindings", "suggestions", "settings",
)

# key -> (module, class). A screen's module is imported and its widget
# built the first time the screen is opened, not at launch: building all
# 16 up front cost ~1,900 widgets and pulled every view's dependencies
# (charting, Telethon via the wizards) into memory whether used or not.
_VIEW_CLASSES: dict[str, tuple[str, str]] = {
    "live": ("src.gui.views.live_view", "LiveView"),
    "manual": ("src.gui.views.manual_trade_view", "ManualTradeView"),
    "journal": ("src.gui.views.journal_view", "JournalView"),
    "pipeline": ("src.gui.views.pipeline_view", "PipelineView"),
    "evaluation": ("src.gui.views.evaluation_view", "EvaluationView"),
    "cost": ("src.gui.views.cost_view", "CostView"),
    "risk": ("src.gui.views.risk_view", "RiskView"),
    "replay": ("src.gui.views.replay_view", "ReplayView"),
    "profile": ("src.gui.views.profile_view", "ProfileView"),
    "prompts": ("src.gui.views.prompts_view", "PromptsView"),
    "config": ("src.gui.views.config_view", "ConfigView"),
    "routes": ("src.gui.views.routes_matrix_view", "RoutesMatrixView"),
    "audit": ("src.gui.views.audit_view", "AuditView"),
    "bindings": ("src.gui.views.bot_bindings_view", "BotBindingsView"),
    "suggestions": ("src.gui.views.suggestions_view", "SuggestionsView"),
    "settings": ("src.gui.views.settings_view", "SettingsView"),
}


class MainWindow(QMainWindow):
    def __init__(self, stack: Stack) -> None:
        super().__init__()
        self._stacks = discover_stacks()
        self._stack = stack
        self._halt = HaltController(stack.db_path, parent=self)
        self._risk_monitor = RiskMonitor(stack.db_path, parent=self)
        self._notif_watcher = NotificationWatcher(stack.db_path, parent=self)
        self._tray = TrayController(parent=self)
        self._allow_close = False
        self._today_pnl_text = ""

        self.setWindowTitle("CopyTrades")
        self.resize(1280, 820)
        self._build_ui()
        self._wire_tray()
        self._halt.start()
        self._risk_monitor.start()
        self._notif_watcher.start()

        from src.gui.services.crash_watcher import CrashWatcher
        from src.gui.services.thread_registry import register
        self._crash_watcher = CrashWatcher(self._stack, parent=self)
        self._crash_watcher.crashed.connect(self._on_service_crashed)
        self._crash_watcher.recovered.connect(self._on_service_recovered)
        register(self._crash_watcher, stop_fn=self._crash_watcher.stop)
        self._crash_watcher.start()

        from PySide6.QtCore import QTimer
        self._nav_badge_timer = QTimer(self)
        self._nav_badge_timer.setInterval(5000)
        self._nav_badge_timer.timeout.connect(self._refresh_nav_badges)
        self._nav_badge_timer.start()
        self._refresh_nav_badges()

        state = load_state()
        if state.last_active_view in _VIEW_KEYS:
            self._switch_view(state.last_active_view)
        else:
            # Same default as before (the first screen), without
            # recording it as the operator's choice.
            self._stack_widget.setCurrentWidget(self._view(_VIEW_KEYS[0]))

    def _refresh_nav_badges(self) -> None:
        """Poll the stack DB and update nav-item badges:
          - Live      : count of actions in non-terminal status
          - Cost      : '!' when today's spend > 80% of budget, '×' if over cap
        """
        import sqlite3
        try:
            with sqlite3.connect(str(self._stack.db_path)) as conn:
                live = conn.execute(
                    "SELECT COUNT(*) FROM actions "
                    "WHERE status IN ('pending', 'sent', 'claimed', 'watching')"
                ).fetchone()[0]
        except sqlite3.OperationalError:
            live = 0
        self._nav.set_badge("live", live or None)

        # Cost badge: read ai_calls.jsonl + budget.
        try:
            from src import db_settings
            from src.cost_guard import todays_cost_usd
            log = self._stack.db_path.parent / "logs" / "ai_calls.jsonl"
            today_cost = todays_cost_usd(log)
            budget = db_settings.get_float(self._stack.db_path, "cost_daily_budget_usd", 0.0)
            badge: str | None = None
            if budget > 0:
                pct = today_cost / budget
                if pct >= 1.0:
                    badge = "×"
                elif pct >= 0.8:
                    badge = "!"
            self._nav.set_badge("cost", badge)
        except Exception:
            pass

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._tray.is_available() and not self._allow_close:
            event.ignore()
            self.hide()
            self._tray.notify(
                "CopyTrades is still running",
                "Right-click the tray icon for menu or Quit.",
                "info",
            )
            return
        self._halt.stop()
        self._risk_monitor.stop()
        self._notif_watcher.stop()
        from src.gui.services.thread_registry import stop_all
        stop_all(timeout_ms=2000)
        super().closeEvent(event)

    def _wire_tray(self) -> None:
        self._tray.show_window.connect(self._on_show_request)
        self._tray.toggle_halt.connect(self._on_tray_halt)
        self._tray.quit_requested.connect(self._on_tray_quit)
        self._tray.update_state(self._stack.name, self._halt.is_halted())
        self._halt.state_changed.connect(self._on_halt_state_changed)
        self._notif_watcher.event.connect(self._on_notif)
        self._risk_monitor.metrics_updated.connect(self._on_risk_metrics)
        self._risk_monitor.triggered.connect(self._on_risk_triggered)

    def _on_show_request(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tray_halt(self) -> None:
        self._halt.toggle()

    def _on_tray_quit(self) -> None:
        self._allow_close = True
        self.close()
        from PySide6.QtWidgets import QApplication
        QApplication.instance().quit()

    def _on_halt_state_changed(self, halted: bool) -> None:
        self._tray.update_state(self._stack.name, halted, self._today_pnl_text)

    def _on_notif(self, event: NotifEvent) -> None:
        self._tray.notify(event.title, event.body, event.severity)

    def _on_risk_metrics(self, m: RiskMetrics) -> None:
        self._today_pnl_text = f"${m.today_pnl:+.2f}"
        self._tray.update_state(self._stack.name, self._halt.is_halted(), self._today_pnl_text)
        closed = m.today_wins + m.today_losses
        if closed:
            wr = f"{(m.today_wins / closed) * 100:.0f}%"
        else:
            wr = "—"
        summary = (
            f"Today  {self._today_pnl_text}  ·  "
            f"Trades {m.today_trade_count}  ·  "
            f"Wins {m.today_wins}/{closed}  ·  WR {wr}"
        )
        self._header.set_summary(summary)

    def _on_risk_triggered(self, breaches: list) -> None:
        self._tray.notify(
            "Risk budget triggered HALT",
            "; ".join(breaches)[:200],
            "error",
        )

    def _build_ui(self) -> None:
        self._nav = NavRail()
        self._nav.item_selected.connect(self._switch_view)

        self._header = HeaderBar(self._stacks, self._stack, self._halt)
        self._header.stack_change_requested.connect(self._rebind_stack)
        self._header.new_stack_requested.connect(self._open_new_stack_wizard)
        self._services_bar = ServicesBar(self._stack)

        # Screens are created on first open — see _view().
        self._views: dict[str, QWidget] = {}
        self._stack_widget = QStackedWidget()

        right = QWidget()
        right_layout = QVBoxLayout(right)
        # 8 px outer margins so the panel's rounded border doesn't get
        # clipped against the window edges.
        right_layout.setContentsMargins(8, 8, 8, 0)
        right_layout.setSpacing(0)
        self._top_panel = self._build_top_panel(self._header, self._services_bar)
        right_layout.addWidget(self._top_panel)

        from src.gui.panels.crash_banner import CrashBanner
        self._crash_banner = CrashBanner()
        self._crash_banner.restart_requested.connect(self._on_crash_restart)
        right_layout.addWidget(self._crash_banner)

        right_layout.addWidget(self._stack_widget, 1)

        central = QWidget()
        central_layout = QHBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self._nav)
        central_layout.addWidget(right, 1)

        self.setCentralWidget(central)
        self.statusBar().showMessage(self._status_text())

    def _build_top_panel(self, *children: QWidget) -> QWidget:
        """Wrap HeaderBar + ServicesBar in a single rounded card so the
        top stripe reads as a discrete control panel. Mirrors the
        ribbon's visual language (surface bg, border_strong rim, 6 px
        radius). Works because we made the HeaderBar/ServicesBar
        backgrounds transparent — they now show through to the panel's
        own surface fill instead of clipping its corners with their own
        opaque bands. Theme-aware: re-applies on dark/light toggle.
        """
        from PySide6.QtCore import Qt as _Qt
        panel = QWidget()
        panel.setObjectName("TopPanel")
        # WA_StyledBackground enables QSS-driven bg/border painting on
        # a bare QWidget — without it, the rules silently no-op.
        panel.setAttribute(_Qt.WidgetAttribute.WA_StyledBackground, True)
        v = QVBoxLayout(panel)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        for c in children:
            v.addWidget(c)

        def _apply() -> None:
            try:
                from src.gui.theme import current_palette
                pal = current_palette()
                panel.setStyleSheet(
                    f"QWidget#TopPanel {{"
                    f"  background-color: {pal.surface};"
                    f"  border: 1px solid {pal.border_strong};"
                    f"  border-radius: 6px;"
                    f"}}"
                )
            except Exception:
                pass

        _apply()
        try:
            from src.gui.theme import bus as theme_bus
            theme_bus.theme_changed.connect(lambda _pal: _apply())
        except Exception:
            pass
        return panel

    def _view(self, key: str) -> QWidget:
        """Return the screen for ``key``, building it on first use.

        A screen built later is constructed with the CURRENT stack, so it
        needs no catch-up ``rebind`` for stack switches it missed.
        """
        view = self._views.get(key)
        if view is None:
            module_name, class_name = _VIEW_CLASSES[key]
            cls = getattr(importlib.import_module(module_name), class_name)
            if key == "risk":
                view = cls(self._stack, self._risk_monitor)
            else:
                view = cls(self._stack)
            self._views[key] = view
            self._stack_widget.addWidget(view)
        return view

    def _switch_view(self, key: str) -> None:
        if key not in _VIEW_CLASSES:
            return
        self._nav.set_active(key)
        self._stack_widget.setCurrentWidget(self._view(key))
        save_state(replace(load_state(), last_active_view=key))

    def _rebind_stack(self, new_stack: Stack) -> None:
        if new_stack.name == self._stack.name:
            return
        self._stack = new_stack
        self._halt.rebind(new_stack.db_path)
        self._risk_monitor.rebind(new_stack.db_path)
        self._notif_watcher.rebind(new_stack.db_path)
        self._tray.update_state(new_stack.name, self._halt.is_halted(), self._today_pnl_text)
        self._services_bar.rebind(new_stack)
        self._crash_watcher.set_stack(new_stack)
        for view in self._views.values():
            if hasattr(view, "rebind"):
                view.rebind(new_stack)
        self.statusBar().showMessage(self._status_text())

    def _open_new_stack_wizard(self) -> None:
        """Launch the full setup wizard with stack=None so a brand-new
        stack can be created end-to-end (identity + AI + bot + TG +
        services). On success, refresh the stack list and switch active
        stack to the freshly-created one.
        """
        from src.gui.windows.telegram_wizard import TelegramWizard
        wiz = TelegramWizard(None, self)
        result = wiz.exec()
        if not result or wiz.stack is None:
            return
        new_stack = wiz.stack
        self._stacks = discover_stacks()
        self._header.switcher.set_stacks(self._stacks, new_stack)
        from src.gui.app import _ensure_db_ready
        _ensure_db_ready(new_stack)
        self._rebind_stack(new_stack)

    def _on_service_crashed(self, service: str, tail: list, log_path: str) -> None:
        self._crash_banner.push_alert(service, list(tail), log_path)

    def _on_service_recovered(self, service: str) -> None:
        self._crash_banner.dismiss_service(service)

    def _on_crash_restart(self, service: str) -> None:
        from PySide6.QtWidgets import QMessageBox
        from src.gui.services import nssm_client
        ok, msg = nssm_client.nssm_restart(service)
        if not ok:
            QMessageBox.warning(
                self, "Restart failed",
                f"nssm restart {service} failed:\n\n{msg}\n\n"
                "Service restart typically needs admin rights. Run as "
                "administrator, or restart from the Services panel.",
            )

    def _status_text(self) -> str:
        return (
            f"connected to {self._stack.api_url}  ·  "
            f"DB: {self._stack.db_path.name}  ·  v0.1.0"
        )
