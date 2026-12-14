"""SETTINGS view: tabs for Channels (stacks_config), .env, and Services."""
from __future__ import annotations

from dataclasses import dataclass, field as dc_field

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from src import db_settings
from src.gui.services import nssm_client
from src.gui.services.env_io import EnvLine, is_secret, parse_env, write_env
from src.gui.services.stack_registry import Stack
from src.gui.theme import current_palette


class SettingsView(QWidget):
    def __init__(self, stack: Stack) -> None:
        super().__init__()
        self._stack = stack
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        title_row = QHBoxLayout()
        title = QLabel("<span style='font-size:16px; font-weight:700;'>SETTINGS</span>")
        title.setTextFormat(Qt.TextFormat.RichText)
        from src.gui.panels._a11y import mark_heading
        mark_heading(title, "Settings")
        title_row.addWidget(title)
        self._status_label = QLabel("")
        # Use the muted-role token so light/dark palettes pick up the
        # right shade automatically (REVIEW.md §3 Theming).
        self._status_label.setProperty("role", "muted")
        self._status_label.setStyleSheet("padding-left: 16px;")
        title_row.addWidget(self._status_label)
        title_row.addStretch()
        # Stack creation lives in the header bar's channel switcher
        # ("+ New stack"). The per-stack setup-wizard re-run was removed
        # from this view — operators run it from the channel switcher or
        # from the main-window "Add stack" entry. Settings here are
        # field-level (Tuning / Services / Backup), not lifecycle.
        layout.addLayout(title_row)

        # What exactly is missing and where to fix it — shown only while
        # setup is incomplete.
        self._setup_detail = QLabel()
        self._setup_detail.setTextFormat(Qt.TextFormat.RichText)
        self._setup_detail.setWordWrap(True)
        self._setup_detail.setVisible(False)
        layout.addWidget(self._setup_detail)

        self._tabs = QTabWidget()
        self._tuning_tab = _TuningTab(stack)
        # v2 cleanup: legacy _ServicesTab (flat 3-tuple) replaced by the
        # entity-grouped ServicesTab. Operators manage entities via
        # Config.
        from src.gui.views._services_tab import ServicesTab
        self._services_tab = ServicesTab(stack)
        from src.gui.views._backup_tab import BackupTab
        self._backup_tab = BackupTab()
        self._tabs.addTab(self._tuning_tab, "Tuning")
        self._tabs.addTab(self._services_tab, "Services")
        self._tabs.addTab(self._backup_tab, "Backup")
        layout.addWidget(self._tabs, 1)

        self._refresh_status()

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(3000)
        self._status_timer.timeout.connect(self._refresh_status)
        self._status_timer.start()

    def rebind(self, stack: Stack) -> None:
        self._stack = stack
        self._tuning_tab.rebind(stack)
        self._services_tab.rebind(stack)
        self._refresh_status()

    def _refresh_status(self) -> None:
        from src.gui.services import setup_check
        problems = setup_check.setup_problems(self._stack.db_path)
        self._setup_detail.setVisible(bool(problems))
        if problems:
            self._status_label.setText(setup_check.summary_html(problems))
            detail = setup_check.detail_html(problems)
            if self._setup_detail.text() != detail:
                self._setup_detail.setText(detail)
        else:
            running = sum(
                1 for svc in self._stack.service_names if nssm_client.service_running(svc)
            )
            total = len(self._stack.service_names)
            _tm = current_palette().text_muted
            self._status_label.setText(
                f"<span style='color:{_tm};'>services: {running}/{total} running</span>"
            )
        self._status_label.setTextFormat(Qt.TextFormat.RichText)


@dataclass(frozen=True)
class _Field:
    key: str
    label: str
    kind: str  # "str" | "int" | "float" | "bool" | "choice" | "secret"
    tooltip: str = ""
    opts: tuple = dc_field(default_factory=tuple)
    editable: bool = False  # for "choice": user can type a value not in the list


_LABEL_COL_WIDTH = 260


# Model dropdowns -> provider whose catalog fills them.
_MODEL_FIELDS: dict[str, str] = {
    "anthropic_model": "anthropic",
    "ai_triage_model": "anthropic",
    "openai_model": "openai",
    "openai_triage_model": "openai",
}


class _ModelRefreshWorker(QThread):
    """Fetches provider model lists off the UI thread."""
    done = Signal(list, dict)   # providers refreshed, {provider: error}

    def __init__(self, keys: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self._keys = dict(keys)

    def run(self) -> None:
        from src import model_catalog
        ok: list[str] = []
        errors: dict[str, str] = {}
        for provider, key in self._keys.items():
            try:
                model_catalog.refresh(provider, key)
                ok.append(provider)
            except model_catalog.CatalogError as e:
                errors[provider] = str(e)
            except Exception as e:  # noqa: BLE001 — never kill the thread
                errors[provider] = type(e).__name__
        self.done.emit(ok, errors)


class _TuningTab(QWidget):
    """Structured editor for non-critical DB settings.

    Labels align across all sections via a fixed-width first column.
    Each field gets an ⓘ icon to its right; hover shows a tooltip
    explaining the value.
    """

    def __init__(self, stack: Stack) -> None:
        super().__init__()
        self._stack = stack
        self._widgets: dict[str, QWidget] = {}
        self._row_widgets: dict[str, tuple[QWidget, QWidget, QWidget]] = {}
        self._model_worker: _ModelRefreshWorker | None = None
        # Providers asked for while a fetch was already running.
        self._models_queued: set[str] = set()
        self._key_timers: dict[str, QTimer] = {}
        self._build_ui()
        self._load()
        self._wire_visibility()
        self._wire_key_entry()
        self._update_visibility()
        self._refresh_models(only_if_stale=True)

    def rebind(self, stack: Stack) -> None:
        self._stack = stack
        self._load()
        self._update_visibility()

    # ---- Model lists (fetched from the provider, cached on disk) ---------

    def _apply_model_lists(self, *, from_db: bool = False) -> None:
        """Fill the model dropdowns from the last fetch.

        Each keeps its selection (or the saved setting) if the provider still
        lists it; otherwise it shows "Select model". Nothing is ever picked
        for the operator. Before any fetch has succeeded the saved model is
        all there is to show.
        """
        from src import model_catalog
        gone: list[str] = []
        for key, provider in _MODEL_FIELDS.items():
            w = self._widgets.get(key)
            if not isinstance(w, QComboBox):
                continue
            saved = db_settings.get_str(self._stack.db_path, key, "")
            wanted = saved if from_db else (w.currentData() or saved)
            names = model_catalog.models(provider)
            if not names and wanted and model_catalog.fetched_at(provider) is None:
                names = [wanted]
            elif wanted and wanted not in names:
                gone.append(wanted)
            w.blockSignals(True)
            w.clear()
            w.addItem("Select model", "")
            for name in names:
                w.addItem(name, name)
            w.setCurrentIndex(max(0, w.findData(wanted)) if wanted else 0)
            w.blockSignals(False)
        if gone:
            self._models_note.setText(
                "No longer offered by the provider: "
                + ", ".join(sorted(set(gone))) + " — select another and Save.")

    def _typed_api_key(self, provider: str) -> str:
        """The key in the field (saved or not yet), else the saved one."""
        setting = f"{provider}_api_key"
        w = self._widgets.get(setting)
        edit = w.findChild(QLineEdit, "secret_input") if w is not None else None
        typed = edit.text().strip() if edit is not None else ""
        return typed or db_settings.get_str(self._stack.db_path, setting, "")

    def _wire_key_entry(self) -> None:
        """Fetch a provider's models once its API key has been typed."""
        for provider in ("openai", "anthropic"):
            w = self._widgets.get(f"{provider}_api_key")
            edit = w.findChild(QLineEdit, "secret_input") if w is not None else None
            if edit is None:
                continue
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(800)  # wait for typing to stop
            timer.timeout.connect(
                lambda p=provider: self._refresh_models(provider=p))
            self._key_timers[provider] = timer
            # textEdited fires for typing and pasting, not for _load().
            edit.textEdited.connect(
                lambda text, t=timer: t.start() if len(text.strip()) >= 20
                else t.stop())

    def _refresh_models(
        self, only_if_stale: bool = False, provider: str = "",
    ) -> None:
        """Fetch the providers' model lists on a worker thread.

        Skips providers with no API key. With ``only_if_stale`` (tab open)
        it also skips lists fetched in the last 24h and stays silent; the
        buttons and key entry force a fetch and report the outcome.
        """
        from src import model_catalog
        wanted = [provider] if provider else ["openai", "anthropic"]
        if self._model_worker is not None and self._model_worker.isRunning():
            if not only_if_stale:
                self._models_queued.update(wanted)
            return
        keys: dict[str, str] = {}
        for name in wanted:
            if only_if_stale and not model_catalog.is_stale(name):
                continue
            key = self._typed_api_key(name)
            if key:
                keys[name] = key
        if not keys:
            if not only_if_stale:
                self._models_note.setText("Model list: enter an AI API key first.")
            return
        if not only_if_stale:
            self._models_note.setText("Model list: fetching…")
        from src.gui.services.thread_registry import register
        worker = _ModelRefreshWorker(keys, parent=self)
        worker.done.connect(
            lambda ok, errors, quiet=only_if_stale:
                self._on_models_refreshed(ok, errors, quiet))
        worker.finished.connect(self._run_queued_model_fetch)
        register(worker)
        self._model_worker = worker
        worker.start()

    def _run_queued_model_fetch(self) -> None:
        if not self._models_queued:
            return
        queued, self._models_queued = self._models_queued, set()
        self._model_worker = None
        self._refresh_models(provider=queued.pop() if len(queued) == 1 else "")

    def _on_models_refreshed(self, ok: list, errors: dict, quiet: bool) -> None:
        if ok and not quiet:
            self._models_note.setText(
                "Model list updated from " + ", ".join(ok) + ".")
        if ok:
            self._apply_model_lists()  # may replace the note with a warning
        if errors:
            detail = "; ".join(f"{p}: {msg}" for p, msg in errors.items())
            self._models_note.setText(f"Model list not updated — {detail}")

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)

        self._meta = QLabel()
        self._meta.setStyleSheet(f"color: {current_palette().text_muted};")
        layout.addWidget(self._meta)

        # Compact ribbon (Office-style) replaces the previous flat
        # toolbar. Single "Settings" group with Save + Reload, both
        # tinted by variant token.
        from src.gui.panels.ribbon_bar import RibbonAction, RibbonBar, RibbonGroup
        ribbon = RibbonBar([
            RibbonGroup("Settings", [
                RibbonAction("SAVE", "Save", "Commit settings changes",
                             variant="success", callback=self._save),
                RibbonAction("SYNC", "Reload", "Discard pending edits and re-read from disk",
                             variant="primary", callback=self._load),
                RibbonAction("SYNC", "Models", "Fetch the current model list from the AI provider",
                             variant="primary", callback=self._refresh_models),
            ]),
        ])
        layout.addWidget(ribbon)
        self._models_note = QLabel("")
        self._models_note.setStyleSheet(f"color: {current_palette().text_muted};")
        layout.addWidget(self._models_note)
        _tm3 = current_palette().text_muted
        note = QLabel(
            f"<span style='color:{_tm3};'>changes apply on the next service restart</span>"
        )
        note.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(note)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(8, 8, 8, 8)
        content_layout.setSpacing(14)

        for title, fields in _TUNING_SECTIONS:
            content_layout.addWidget(self._make_section_card_group(title, fields))

        content_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

    def _make_section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            f"color: {current_palette().text_muted}; font-size: 11px; font-weight: 700; "
            "letter-spacing: 1.5px; padding-top: 4px; border-bottom: 1px solid #2a2e39;"
        )
        return lbl

    def _make_section_card_group(self, title: str, fields: list[_Field]) -> QWidget:
        """Build a Fluent SettingCardGroup with one SettingCard per field.

        Delegates the per-card construction to the shared
        ``_setting_cards.make_setting_card`` helper so this stays in
        lockstep with Profile → Editor (REVIEW.md follow-up).
        """
        from qfluentwidgets import FluentIcon, SettingCardGroup
        from src.gui.panels._setting_cards import (
            make_setting_card,
            truncate_subtitle,
        )
        group = SettingCardGroup(title)
        for f in fields:
            widget = self._make_widget(f)
            self._widgets[f.key] = widget
            subtitle = truncate_subtitle(f.tooltip)
            shown = widget
            if f.key in _MODEL_FIELDS:
                shown = self._with_refresh_button(widget, _MODEL_FIELDS[f.key])
            card = make_setting_card(
                icon=FluentIcon.EDIT if f.kind == "text" else FluentIcon.SETTING,
                title=f.label,
                subtitle=subtitle,
                widget=shown,
                kind="expand" if f.kind == "text" else "compact",
            )
            group.addSettingCard(card)
            # Visibility plumbing: just the card now (instead of the
            # old label/value/info triple).
            self._row_widgets[f.key] = (card, card, card)
        return group

    def _with_refresh_button(self, combo: QWidget, provider: str) -> QWidget:
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(combo, 1)
        btn = QPushButton("Refresh")
        btn.setToolTip("Fetch the current model list from the provider")
        btn.clicked.connect(
            lambda _=False, p=provider: self._refresh_models(provider=p))
        row.addWidget(btn)
        return box

    def _make_section_grid(self, fields: list[_Field]) -> QGridLayout:
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnMinimumWidth(0, _LABEL_COL_WIDTH)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 0)
        for row, f in enumerate(fields):
            label = QLabel(f.label)
            label.setStyleSheet("padding: 4px 0;")  # color inherits from global QSS
            label.setFixedWidth(_LABEL_COL_WIDTH)
            widget = self._make_widget(f)
            self._widgets[f.key] = widget
            icon = self._info_icon(f.tooltip)
            grid.addWidget(label, row, 0)
            grid.addWidget(widget, row, 1)
            grid.addWidget(icon, row, 2)
            self._row_widgets[f.key] = (label, widget, icon)
        return grid

    def _wire_visibility(self) -> None:
        """Connect provider combos to visibility refresh."""
        w = self._widgets.get("ai_provider")
        if isinstance(w, QComboBox):
            w.currentTextChanged.connect(lambda _t: self._update_visibility())

    def _resolved_provider(self, key: str) -> str:
        w = self._widgets.get(key)
        if isinstance(w, QComboBox):
            return (w.currentText() or w.currentData() or "").strip().lower()
        return ""

    def _update_visibility(self) -> None:
        """Show only the model fields relevant to the selected provider."""
        if not self._row_widgets:
            return
        main_provider = self._resolved_provider("ai_provider") or "openai"

        rules = {
            "anthropic_model": main_provider == "anthropic",
            "openai_model": main_provider == "openai",
            "ai_triage_model": main_provider == "anthropic",
            "openai_triage_model": main_provider == "openai",
        }
        for key, visible in rules.items():
            row = self._row_widgets.get(key)
            if row is None:
                continue
            for w in row:
                w.setVisible(visible)

    def _info_icon(self, tooltip: str) -> QLabel:
        icon = QLabel("ⓘ")
        icon.setStyleSheet(
            f"color: {current_palette().text_muted}; padding: 0 6px; font-size: 14px;"
        )
        icon.setCursor(Qt.CursorShape.WhatsThisCursor)
        icon.setToolTip(tooltip or "(no description yet)")
        return icon

    def _make_widget(self, f: _Field) -> QWidget:
        if f.kind == "bool":
            from qfluentwidgets import SwitchButton
            sw = SwitchButton()
            sw.setToolTip(f.tooltip)
            return sw
        if f.kind == "int":
            sb = QSpinBox()
            lo, hi = f.opts if f.opts else (0, 1_000_000)
            sb.setRange(lo, hi)
            sb.setToolTip(f.tooltip)
            return sb
        if f.kind == "float":
            dsb = QDoubleSpinBox()
            lo, hi, step = f.opts if f.opts else (0.0, 1_000_000.0, 0.1)
            dsb.setRange(lo, hi)
            dsb.setSingleStep(step)
            dsb.setDecimals(2)
            dsb.setToolTip(f.tooltip)
            return dsb
        if f.kind == "choice":
            # Opts can be either:
            #   - a list of bare values: ["scalp", "intraday", ...] —
            #     display text = value (legacy form)
            #   - a list of (label, value) tuples: [("Signal zone",
            #     "signal_zone"), ...] — display the friendly label,
            #     persist the value
            # Both forms coexist because most existing fields only need
            # the bare-value form; the BE settings introduce labels.
            cb = QComboBox()
            items = list(f.opts[0]) if f.opts else []
            for entry in items:
                if isinstance(entry, tuple) and len(entry) == 2:
                    label, value = entry
                    cb.addItem(str(label), value)
                else:
                    cb.addItem(str(entry), entry)
            cb.setEditable(f.editable)
            if f.editable:
                cb.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            cb.setToolTip(f.tooltip)
            # Size to the longest display label so values like
            # "gpt-5-nano-2025-08-07" or "Low end of zone (entry_low)"
            # don't get clipped behind the dropdown arrow.
            fm = cb.fontMetrics()
            display_strings = [
                str(e[0]) if isinstance(e, tuple) and len(e) == 2 else str(e)
                for e in items
            ]
            longest = max(
                (fm.horizontalAdvance(s) for s in display_strings),
                default=0,
            )
            cb.setMinimumWidth(
                260 if f.key in _MODEL_FIELDS else max(220, longest + 50))
            return cb
        if f.kind == "secret":
            container = QWidget()
            row = QHBoxLayout(container)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            edit = QLineEdit()
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            edit.setObjectName("secret_input")
            edit.setToolTip(f.tooltip)
            edit.setMinimumWidth(260)
            row.addWidget(edit, 1)
            # Eye-icon toggle — qfluentwidgets TransparentToolButton renders
            # cleanly on both light/dark palettes (the previous textual
            # "show" QPushButton was invisible against the SettingCard
            # background on some themes).
            try:
                from qfluentwidgets import (
                    FluentIcon as _FIF,
                    TransparentToggleToolButton,
                )
                btn = TransparentToggleToolButton(_FIF.VIEW)
                btn.setFixedSize(32, 28)
                btn.setToolTip("Show / hide secret")

                def _on_toggle(checked: bool, e=edit, b=btn) -> None:
                    e.setEchoMode(
                        QLineEdit.EchoMode.Normal if checked
                        else QLineEdit.EchoMode.Password
                    )
                    try:
                        b.setIcon(_FIF.HIDE if checked else _FIF.VIEW)
                    except Exception:
                        pass

                btn.toggled.connect(_on_toggle)
            except Exception:
                btn = QPushButton("Show")
                btn.setCheckable(True)
                btn.setMinimumWidth(72)
                btn.toggled.connect(
                    lambda on, e=edit, b=btn: (
                        e.setEchoMode(
                            QLineEdit.EchoMode.Normal if on
                            else QLineEdit.EchoMode.Password
                        ),
                        b.setText("Hide" if on else "Show"),
                    )
                )
            row.addWidget(btn)
            return container
        if f.kind == "text":
            pte = QPlainTextEdit()
            pte.setToolTip(f.tooltip)
            pte.setMinimumHeight(160)
            pte.setMaximumHeight(260)
            return pte
        edit = QLineEdit()
        edit.setToolTip(f.tooltip)
        return edit

    def _load(self) -> None:
        self._meta.setText(f"DB: {self._stack.db_path}")
        db_path = self._stack.db_path
        for _title, fields in _TUNING_SECTIONS:
            for f in fields:
                w = self._widgets.get(f.key)
                if w is None:
                    continue
                if f.kind == "bool":
                    # bool widgets are SwitchButton (or QCheckBox fallback);
                    # both expose setChecked/isChecked the same way.
                    w.setChecked(db_settings.get_bool(db_path, f.key, False))
                elif f.kind == "int":
                    assert isinstance(w, QSpinBox)
                    w.setValue(db_settings.get_int(db_path, f.key, 0))
                elif f.kind == "float":
                    assert isinstance(w, QDoubleSpinBox)
                    w.setValue(db_settings.get_float(db_path, f.key, 0.0))
                elif f.key in _MODEL_FIELDS:
                    continue  # filled below, from the fetched list
                elif f.kind == "choice":
                    assert isinstance(w, QComboBox)
                    val = db_settings.get_str(db_path, f.key, "")
                    idx = w.findData(val)
                    if idx >= 0:
                        w.setCurrentIndex(idx)
                    elif f.editable and val:
                        w.setEditText(val)
                    elif w.count() > 0:
                        w.setCurrentIndex(0)
                elif f.kind == "secret":
                    edit = w.findChild(QLineEdit, "secret_input")
                    if edit is not None:
                        edit.setText(db_settings.get_str(db_path, f.key, ""))
                elif f.kind == "text":
                    assert isinstance(w, QPlainTextEdit)
                    w.setPlainText(db_settings.get_str(db_path, f.key, ""))
                else:
                    assert isinstance(w, QLineEdit)
                    w.setText(db_settings.get_str(db_path, f.key, ""))
        self._apply_model_lists(from_db=True)

    def _save(self) -> None:
        db_path = self._stack.db_path
        try:
            for _title, fields in _TUNING_SECTIONS:
                for f in fields:
                    w = self._widgets.get(f.key)
                    if w is None:
                        continue
                    if f.kind == "bool":
                        db_settings.set_bool(db_path, f.key, w.isChecked())
                    elif f.kind == "int":
                        db_settings.set_int(db_path, f.key, w.value())
                    elif f.kind == "float":
                        db_settings.set_str(db_path, f.key, str(w.value()))
                    elif f.key in _MODEL_FIELDS:
                        # "Select model" leaves the stored value alone.
                        if w.currentData():
                            db_settings.set_str(db_path, f.key, w.currentData())
                    elif f.kind == "choice":
                        if f.editable:
                            db_settings.set_str(db_path, f.key, w.currentText().strip())
                        else:
                            val = w.currentData()
                            db_settings.set_str(db_path, f.key, str(val) if val is not None else "")
                    elif f.kind == "secret":
                        edit = w.findChild(QLineEdit, "secret_input")
                        if edit is not None:
                            new_val = edit.text()
                            # Empty field = "keep the existing saved value".
                            # An operator scanning the Tuning tab without
                            # typing must not silently wipe their API key.
                            # To explicitly clear a secret, they need to
                            # remove the row via SQL or delete the stack.
                            if new_val:
                                db_settings.set_str(db_path, f.key, new_val)
                    elif f.kind == "text":
                        db_settings.set_str(db_path, f.key, w.toPlainText())
                    else:
                        db_settings.set_str(db_path, f.key, w.text())
        except Exception as e:
            QMessageBox.critical(self, "Save failed", f"{type(e).__name__}: {e}")
            return
        QMessageBox.information(
            self, "Saved", "Settings saved. Restart services to apply runtime changes."
        )


_TUNING_SECTIONS: list[tuple[str, list[_Field]]] = [
    ("TELEGRAM BOT", [
        _Field("tg_bot_token", "Bot token", "secret",
               tooltip=(
                   "Telegram bot token (from @BotFather, format "
                   "<digits>:<base64ish>). Each destination's bot service "
                   "polls Telegram with this token. If two bots share the "
                   "same token, Telegram boots one with Conflict 409 and "
                   "the loser flaps in NSSM restart-throttle. Use a "
                   "DIFFERENT bot per destination."
               )),
        _Field("tg_bot_owner_user_id", "Bot owner Telegram user id", "int",
               tooltip=(
                   "Numeric Telegram user id that receives DM "
                   "notifications + can use /halt /resume /cancel. "
                   "Find yours by messaging @userinfobot."
               ),
               opts=(0, 2_147_483_647)),
    ]),
    ("NETWORK", [
        _Field("api_host", "API host", "str",
               tooltip=(
                   "Network interface the API server binds to. 127.0.0.1 means "
                   "localhost only (the EA on this machine can reach it; nothing "
                   "external can). Use 0.0.0.0 to expose on the LAN — only do "
                   "that with a non-empty EA shared token."
               )),
        _Field("api_port", "API port", "int",
               tooltip=(
                   "TCP port the API listens on. Default 8765. The EA's "
                   "ApiBaseUrl input must match (e.g. http://127.0.0.1:8765). "
                   "Pick a different port per channel if running multiple."
               ),
               opts=(1, 65535)),
        _Field("ea_shared_token", "EA shared token", "secret",
               tooltip=(
                   "Optional secret. When set, every EA HTTP request must "
                   "include X-EA-Token: <this value> or the API returns 401. "
                   "Leave blank for unauthenticated dev mode (localhost-only)."
               )),
    ]),
    ("AI MODELS", [
        _Field("ai_provider", "Provider", "choice",
               tooltip=(
                   "Which AI service the interpreter calls. Anthropic = Claude "
                   "(higher accuracy, pricier). OpenAI = GPT (cheaper, faster "
                   "for simple channels)."
               ),
               # OpenAI first: an unset provider shows (and saves) the
               # dropdown's first entry, which must match the app default.
               opts=(["openai", "anthropic"],)),
        _Field("anthropic_api_key", "Anthropic API key", "secret",
               tooltip=(
                   "Claude API key (sk-ant-…). Stored as plain text in the "
                   "channel's settings table, so it travels with a backup to "
                   "another PC. Leave blank to keep the existing saved key — "
                   "typing a new value replaces it."
               )),
        _Field("openai_api_key", "OpenAI API key", "secret",
               tooltip=(
                   "OpenAI API key (sk-…). Same storage "
                   "as the Anthropic key above. Required for the embedding "
                   "matcher's Layer 2 even when AI_PROVIDER is set to "
                   "anthropic — the matcher uses OpenAI text-embedding-3-small "
                   "regardless of which interpreter you've chosen."
               )),
        _Field("anthropic_model", "Anthropic interpreter", "choice",
               tooltip="Claude model that parses each kept message into action JSON."),
        _Field("openai_model", "OpenAI interpreter", "choice",
               tooltip="OpenAI model that parses each kept message into action JSON."),
    ]),
    ("AI TRIAGE", [
        _Field("ai_triage_enabled", "Triage enabled", "bool",
               tooltip=(
                   "Two-stage pipeline: a cheap model first decides ignore-vs-keep "
                   "for each message before the expensive interpreter runs. Cuts "
                   "interpreter call volume ~70% on noisy channels."
               )),
        _Field("ai_triage_model", "Anthropic triage model", "choice",
               tooltip="Claude model for the cheap ignore-or-keep pre-filter. Pick a small one."),
        _Field("openai_triage_model", "OpenAI triage model", "choice",
               tooltip="OpenAI model for the cheap ignore-or-keep pre-filter. Pick a small one."),
    ]),
    ("AI EVALUATOR", [
        _Field("ai_evaluator_enabled", "Evaluator enabled", "bool",
               tooltip=(
                   "Master on/off for the post-OPEN AI evaluator that scores "
                   "each signal across 15 axes (v1) or runs the layered "
                   "deterministic + LLM-synthesizer pipeline (v2). When OFF, "
                   "trades still flow through normally but no evaluation "
                   "block is attached and the EA falls back to baseline lot "
                   "sizing (no score-tied sizing). Disable to halt evaluator "
                   "spend or while iterating on the evaluator without "
                   "affecting live execution."
               )),
    ]),
    ("AI THINKING", [
        _Field("ai_thinking_enabled", "Extended thinking", "bool",
               tooltip=(
                   "Lets the model reason step-by-step before producing JSON. "
                   "Materially improves parsing of ambiguous shorthand signals "
                   "(e.g. 'ستوبك 26' decoded against MARKET mid). Costs "
                   "thinking tokens — see budget below."
               )),
        _Field("ai_thinking_budget_tokens", "Thinking budget", "int",
               tooltip=(
                   "Max tokens the model can spend on hidden reasoning before "
                   "answering. 4000 is a safe default. Higher = more careful "
                   "but slower and pricier. You only pay for tokens actually used."
               ),
               opts=(256, 64000)),
    ]),
    ("SIGNAL MEMORY", [
        _Field("signal_memory_enabled", "Enabled", "bool",
               tooltip=(
                   "Distilled AI summaries of prior non-ignore messages are "
                   "accumulated and fed back into every call instead of the raw "
                   "20-message chat window. Cleared when an OPEN action lands. "
                   "Disable to use raw recent-chat."
               )),
        _Field("signal_memory_max_entries", "Max entries", "int",
               tooltip=(
                   "How many distilled summaries to keep in the rolling buffer. "
                   "10 is enough for most channels."
               ),
               opts=(1, 100)),
        _Field("signal_memory_max_age_hours", "Max age (hours)", "int",
               tooltip=(
                   "Entries older than this are dropped from the buffer. "
                   "Prevents stale context bleeding into fresh signals."
               ),
               opts=(1, 168)),
    ]),
    ("DEDUP / BACKFILL", [
        _Field("fingerprint_band_price", "Fingerprint band (price)", "float",
               tooltip=(
                   "Resent/quoted signals within this price band collapse into "
                   "one fingerprint bucket — prevents executing the same trade "
                   "twice when a channel re-posts the same setup."
               ),
               opts=(0.0, 100.0, 0.5)),
        _Field("fingerprint_window_hours", "Fingerprint window (hours)", "int",
               tooltip=(
                   "How far back to look for a duplicate fingerprint. "
                   "Newer-than-this with matching params = skip."
               ),
               opts=(1, 168)),
        _Field("backfill_max_age_min", "Backfill max age (min)", "int",
               tooltip=(
                   "On listener reconnect, missed Telegram messages older than "
                   "this are archived (is_backfill=1) but NOT processed. Price "
                   "has likely moved too far for the signal to be safe."
               ),
               opts=(0, 1440)),
    ]),
    ("RISK MANAGEMENT", [
        _Field("max_sl_loss_percent", "Max SL loss (% of balance)", "float",
               tooltip=(
                   "Hard cap on the dollar loss a single trade can take "
                   "if its stop-loss hits. Computed as "
                   "(SL distance × tick value × lot size) vs account "
                   "balance × this percent. If the baseline lot would "
                   "exceed the cap, lot size is shrunk to fit. If even "
                   "minLot would exceed the cap (signal's SL is too "
                   "wide for this account), the trade is rejected with "
                   "reason 'sl_too_wide_for_max_risk_pct'. Default 1.0%. "
                   "Set 0 to disable the cap entirely (lot sizing then "
                   "uses LotsPer100Balance + MaxLotsPerSignal only)."
               ),
               opts=(0.0, 20.0, 0.1)),
        _Field("be_target", "Break-even base price", "choice",
               tooltip=(
                   "Which price to use as the BE anchor when MOVE_SL_BE "
                   "fires.\n\n"
                   "• Signal zone — a position within the signal's "
                   "entry_low/entry_high zone (see next setting). "
                   "Default.\n"
                   "• Entry fill price — the position's actual broker "
                   "fill price (legacy behavior).\n\n"
                   "The cost offset (commission + swap) is added on "
                   "top of whichever base is chosen, so 'true "
                   "break-even' is always honored. Falls back to entry "
                   "fill when signal_zone has no zone data (e.g. naked "
                   "OPEN_INSTANT before ATTACH_SIGNAL)."
               ),
               opts=([
                   ("Signal zone", "signal_zone"),
                   ("Entry fill price", "entry_fill"),
               ],),
               editable=False),
        _Field("be_signal_zone_position", "BE position in signal zone", "choice",
               tooltip=(
                   "When 'Break-even base price' = Signal zone, this "
                   "picks where in the entry_low/entry_high zone the "
                   "BE anchor sits.\n\n"
                   "• Low — entry_low (for a BUY: more room / wider "
                   "SL; for a SELL: tighter SL / more profit locked).\n"
                   "• Middle — midpoint of the zone (neutral default).\n"
                   "• High — entry_high (mirror of Low).\n\n"
                   "Ignored when base price = Entry fill price."
               ),
               opts=([
                   ("Low end of zone (entry_low)", "low"),
                   ("Middle of zone", "mid"),
                   ("High end of zone (entry_high)", "high"),
               ],),
               editable=False),
    ]),
    ("INSTANT OPEN FALLBACK", [
        _Field("instant_risk_percent", "Emergency SL risk (%)", "float",
               tooltip=(
                   "When an OPEN_INSTANT signal fires (channel sent a "
                   "bare 'BUY' / 'SELL' before the structured signal), "
                   "the EA opens at market with an emergency SL placed "
                   "so hitting it loses this percent of balance. The "
                   "real SL/TPs swap in via ATTACH_SIGNAL within a few "
                   "minutes — this only governs the naked period. "
                   "Default 1.0%."
               ),
               opts=(0.1, 10.0, 0.1)),
        _Field("instant_timeout_minutes", "Wait for ATTACH_SIGNAL (min)", "int",
               tooltip=(
                   "How long the EA waits for ATTACH_SIGNAL after an "
                   "OPEN_INSTANT before giving up and installing the "
                   "fallback TP + trailing SL. If you set 0 the "
                   "fallback never engages — naked positions ride on "
                   "the emergency SL until the structured signal "
                   "arrives or the operator closes manually. Default 2."
               ),
               opts=(0, 120)),
        _Field("instant_tp_multiplier", "Fallback TP × SL distance", "float",
               tooltip=(
                   "When the wait timeout fires, the fallback TP is set "
                   "at this multiple of the emergency-SL distance from "
                   "entry. 2.0 = 2:1 reward-to-risk. Higher = bigger "
                   "expected move per trade, fewer hits. Default 2.0."
               ),
               opts=(0.5, 10.0, 0.1)),
        _Field("instant_trail_points", "Fallback trail (MT5 points)", "int",
               tooltip=(
                   "Once the fallback is armed, the SL ratchets along "
                   "behind price at this distance in MT5 points. On "
                   "XAUUSD with the standard tick scheme, 1000 points "
                   "≈ $10.00 — roughly 1× H1 ATR in calm regimes. "
                   "Larger = more room for normal pullbacks; smaller "
                   "= locks profit faster but stops out more often on "
                   "noise. Default 1000."
               ),
               opts=(10, 10000)),
    ]),
    ("CHART IMAGE ATTACH", [
        _Field("chart_attach_enabled", "Read SL/TPs from chart images", "bool",
               tooltip=(
                   "When a bare 'BUY' / 'SELL' opened a trade with only "
                   "an emergency SL, read the SL and TPs from a chart "
                   "image posted with it or after it, and attach them. "
                   "Readings that fail the safety checks are DMed to "
                   "you and the emergency SL stays. Default on."
               )),
        _Field("chart_attach_window_min", "Image counts for (min)", "int",
               tooltip=(
                   "A chart image is matched to the bare BUY/SELL trade "
                   "opened at most this many minutes earlier. Default 30."
               ),
               opts=(1, 240)),
        _Field("chart_attach_wait_sec", "Wait for trade to open (s)", "int",
               tooltip=(
                   "When the image comes in the same message as 'sell "
                   "now', the trade may not be open yet when the chart "
                   "is read. Wait up to this long for it. Default 90."
               ),
               opts=(5, 600)),
        _Field("chart_attach_max_entry_gap", "Max entry gap from fill ($)", "float",
               tooltip=(
                   "Reject the reading when the chart's entry zone is "
                   "further than this from the price the trade actually "
                   "filled at. Catches misread digits. Default 10.0."
               ),
               opts=(0.5, 100.0, 0.5)),
        _Field("chart_attach_max_sl_risk_mult", "Max chart SL × emergency SL", "float",
               tooltip=(
                   "Reject the reading when the chart's SL is further "
                   "from the fill than this many times the emergency "
                   "SL distance, so a misread can't add much risk. "
                   "Default 1.5."
               ),
               opts=(0.5, 5.0, 0.1)),
    ]),
    ("TRADING STYLE", [
        _Field("trading_style", "Default style", "choice",
               tooltip=(
                   "Holding-period intent for this channel. Drives the AI "
                   "evaluator's rubric weights, the probability horizons it "
                   "scores (15m/1h/4h for scalp, up to 7d for position), and "
                   "which data feeds need to be fresh. Scalp leans on session "
                   "phase and level proximity; intraday balances trend and "
                   "macro; swing leans on real yields, DXY trend, and COT; "
                   "position is macro-thesis-dominant. Pick the style that "
                   "matches this channel's typical hold."
               ),
               opts=(["scalp", "intraday", "swing", "position"],),
               editable=False),
        _Field("trading_style_ai_override", "Allow AI per-signal override", "bool",
               tooltip=(
                   "When ON, the AI interpreter may override the default style "
                   "for a single signal if the message text declares one "
                   "(\"اسكالب فقط\" → scalp, \"صفقة طويلة\" → swing). When OFF, "
                   "every signal from this channel uses the default style "
                   "regardless of what the message says. Recommended: ON — "
                   "channels that mix styles signal it explicitly."
               )),
    ]),
    ("MISC", [
        _Field("default_auto_execute_delay_sec", "Auto-execute delay (sec)", "int",
               tooltip=(
                   "Grace window between action insertion and promotion to "
                   "'sent'. 0 = promote on the next tick (no human approval "
                   "gate). The system was designed for 0; raise only if you "
                   "want manual approval before every trade."
               ),
               opts=(0, 3600)),
        _Field("recent_chat_window", "Recent chat window (msgs)", "int",
               tooltip=(
                   "Number of prior messages sent to the AI as context when "
                   "signal_memory_enabled is off. 20 is the default."
               ),
               opts=(1, 200)),
    ]),
]


class _ServicesTab(QWidget):
    # Per-service start/stop/restart lives in the top-right services bar
    # (the canonical "one place" for that). This tab keeps the read-only
    # state view + Install/Uninstall lifecycle buttons.
    HEADERS = ("Service", "State")

    def __init__(self, stack: Stack) -> None:
        super().__init__()
        self._stack = stack
        self._build_ui()
        self._refresh()
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    def rebind(self, stack: Stack) -> None:
        self._stack = stack
        self._refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 0)
        _tm4 = current_palette().text_muted
        info = QLabel(
            f"<span style='color:{_tm4};'>NSSM service lifecycle for the active channel  ·  "
            "stop/start may need admin privileges</span>"
        )
        info.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(info)

        # Install/Uninstall actions affect every service in this stack at
        # once. Both require admin (SCM modifications), so they shell out
        # via run_elevated_python and the user gets one UAC prompt per
        # click. Kept in the Services tab so all lifecycle controls live
        # next to the per-service table they affect.
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 4, 0, 4)
        self._install_btn = QPushButton("Install services")
        self._install_btn.setProperty("variant", "success")  # neon lime — creates services
        self._install_btn.setToolTip(
            "Register the three NSSM services for this channel (api, bot, "
            "listener). Triggers a UAC prompt."
        )
        self._install_btn.clicked.connect(self._on_install_services)
        self._uninstall_btn = QPushButton("Uninstall services")
        self._uninstall_btn.setProperty("variant", "danger")  # hot pink — destructive
        self._uninstall_btn.setToolTip(
            "Stop and unregister all three NSSM services for this channel. "
            "Triggers a UAC prompt. Logs and the database are not touched."
        )
        self._uninstall_btn.clicked.connect(self._on_uninstall_services)
        self._export_diag_btn = QPushButton("Export diagnostics…")
        self._export_diag_btn.setToolTip(
            "Bundle logs, sanitized DB, service crash logs, and optionally "
            "MT5 terminal/experts logs into a ZIP for incident triage. "
            "Filter by time window so the bundle stays small. Secrets are "
            "blanked before zipping."
        )
        self._export_diag_btn.clicked.connect(self._on_export_diagnostics)
        actions_row.addWidget(self._install_btn)
        actions_row.addWidget(self._uninstall_btn)
        actions_row.addWidget(self._export_diag_btn)
        actions_row.addStretch()
        layout.addLayout(actions_row)

        # Phase-4 v2 cleanup: dedicated row for the entity-driven install
        # path. Operators with multi-bot or multi-account setups should
        # prefer this — the legacy per-stack button uses a rigid 3-tuple
        # that silently misses extra bots/accounts.
        v2_row = QHBoxLayout()
        self._install_all_btn = QPushButton("Install ALL services")
        self._install_all_btn.setProperty("variant", "primary")  # cyan — broad action
        self._install_all_btn.setToolTip(
            "Reads stacks_config.json and registers every NSSM service "
            "(one per Destination, Bot, and Account) in a single elevated "
            "pass. Works correctly with multi-bot / multi-account setups."
        )
        self._install_all_btn.clicked.connect(self._on_install_all)
        v2_row.addWidget(self._install_all_btn)
        _tm5 = current_palette().text_muted
        v2_hint = QLabel(
            f"<span style='color:{_tm5};font-size:11px;'>"
            "Replaces per-channel install. Each entity → 1 service. "
            "Open Services.msc to verify after."
            "</span>"
        )
        v2_hint.setTextFormat(Qt.TextFormat.RichText)
        v2_hint.setWordWrap(True)
        v2_row.addWidget(v2_hint, 1)
        layout.addLayout(v2_row)

        self._table = QTableWidget(0, len(self.HEADERS))
        self._table.setHorizontalHeaderLabels(list(self.HEADERS))
        self._table.verticalHeader().setVisible(False)
        from src.gui.panels._table_utils import apply_full_width_headers
        apply_full_width_headers(
            self._table,
            content_columns=tuple(range(self._table.columnCount() - 1)),
        )
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setAlternatingRowColors(True)
        self._table.setShowGrid(False)
        layout.addWidget(self._table, 1)

    def _refresh(self) -> None:
        services = self._stack.service_names
        self._table.setRowCount(len(services))
        for i, svc in enumerate(services):
            self._table.setItem(i, 0, QTableWidgetItem(svc))
            running = nssm_client.service_running(svc)
            exists = nssm_client.service_exists(svc)
            state = "RUNNING" if running else ("STOPPED" if exists else "NOT INSTALLED")
            self._table.setItem(i, 1, QTableWidgetItem(state))

    def _on_export_diagnostics(self) -> None:
        """Open the diagnostics-bundle dialog scoped to the active stack."""
        from src.gui.windows.diagnostics_export_dialog import DiagnosticsExportDialog
        dlg = DiagnosticsExportDialog(self._stack, self)
        dlg.exec()

    def _on_install_all(self) -> None:
        """Install every config entity's service in one pass.

        Walks the config, derives the full service spec (1 API per
        Destination + 1 per Bot + 1 per Account), writes it to a temp
        JSON, and ShellExecuteW's the new ``bootstrap_config_install``
        helper. Operator sees one UAC prompt for the whole config.
        """
        from src.gui.services.bootstrap import install_all_services
        ok, msg = install_all_services()
        if ok:
            QMessageBox.information(self, "Install ALL services", msg)
        else:
            QMessageBox.warning(self, "Install ALL services", msg)
        # Refresh the table so the operator sees the new service rows.
        QTimer.singleShot(1500, self._refresh)
        QTimer.singleShot(4000, self._refresh)

    def _on_install_services(self) -> None:
        """(Re-)register the three NSSM services for the active stack.

        Mirrors the bootstrap path used at GUI startup but is triggered
        on demand from Settings so the operator can fix a partial
        install (or re-register after editing the db path) without
        relaunching the GUI.
        """
        from src.gui.services.elevation import run_elevated_python
        stack = self._stack
        ok = run_elevated_python(
            "src.gui.helpers.bootstrap_services_install",
            [
                stack.name,
                str(stack.project_path),
                *stack.service_names,
                str(stack.db_path),
            ],
        )
        if not ok:
            QMessageBox.warning(
                self,
                "Install services",
                "Elevation was cancelled or the helper failed to launch. "
                "No changes were made.",
            )
            return
        # The helper runs out-of-process; nudge the table a couple of
        # times so the operator sees the new state without waiting for
        # the 5s timer.
        QTimer.singleShot(1500, self._refresh)
        QTimer.singleShot(4000, self._refresh)
        QMessageBox.information(
            self,
            "Install services",
            "Service registration requested. The table will refresh shortly.",
        )

    def _on_uninstall_services(self) -> None:
        """Stop + unregister the three NSSM services for the active stack."""
        stack = self._stack
        confirm = QMessageBox.question(
            self,
            "Uninstall services",
            "This will stop and unregister the following Windows services "
            f"for channel '{stack.name}':\n\n  • "
            + "\n  • ".join(stack.service_names)
            + "\n\nLogs and the database are not touched. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        from src.gui.services.elevation import run_elevated_python
        ok = run_elevated_python(
            "src.gui.helpers.bootstrap_services_uninstall",
            list(stack.service_names),
        )
        if not ok:
            QMessageBox.warning(
                self,
                "Uninstall services",
                "Elevation was cancelled or the helper failed to launch. "
                "No changes were made.",
            )
            return
        QTimer.singleShot(1500, self._refresh)
        QTimer.singleShot(4000, self._refresh)
        QMessageBox.information(
            self,
            "Uninstall services",
            "Service removal requested. The table will refresh shortly.",
        )
