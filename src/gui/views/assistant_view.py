"""Assistant: chat with the trading agent from the app.

Same agent as the Telegram bot (src/trade_agent.py). The operator types a
request (optionally attaching a chart image); the agent answers and, when
asked for a trade, proposes actions that show Confirm / Cancel buttons.
Nothing reaches MT5 until Confirm; confirm re-checks the live state.
"""
from __future__ import annotations

import html
import sqlite3
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from src.gui.services.stack_registry import Stack
from src.gui.theme import current_palette

# Running workers are held here: a QThread destroyed while running aborts
# the process, and the view can be torn down mid-request.
_live_workers: set[QThread] = set()
_HISTORY_KEEP = 12
_ai_clients: dict[str, object] = {}


def _ai_for(db_path: Path):
    """AI client reading its keys from this stack's settings."""
    from src import config
    config.DB_PATH = str(db_path)
    config.invalidate_cache()
    key = str(db_path)
    if key not in _ai_clients:
        from src.ai import AIClient
        from src.llm_provider import default_interpreter_model
        _ai_clients[key] = AIClient(model=default_interpreter_model())
    return _ai_clients[key]


class _AgentWorker(QThread):
    done = Signal(object, str)  # AgentReply | None, error text

    def __init__(self, db_path: Path, text: str, image: bytes | None,
                 history: list) -> None:
        super().__init__()
        self._db_path = db_path
        self._text = text
        self._image = image
        self._history = history

    def run(self) -> None:
        from src import db, trade_agent
        try:
            ai = _ai_for(self._db_path)
            conn = db.connect(str(self._db_path))
            try:
                reply = trade_agent.handle(
                    conn, ai, self._text, user_image=self._image,
                    history=self._history, source="app",
                    ai_log_path=self._db_path.parent / "logs" / "ai_calls.jsonl",
                )
            finally:
                conn.close()
            self.done.emit(reply, "")
        except Exception as e:  # noqa: BLE001 — shown to the operator
            self.done.emit(None, f"{type(e).__name__}: {e}")


class AssistantView(QWidget):
    def __init__(self, stack: Stack, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stack = stack
        self._history: list[tuple[str, str]] = []
        self._image: bytes | None = None
        self._image_name = ""
        self._worker: _AgentWorker | None = None
        self._proposal_id: int | None = None
        self._build_ui()

    def rebind(self, stack: Stack) -> None:
        self._stack = stack
        self._history.clear()
        self._clear_proposal()
        self._log("system", f"Switched to {stack.name}.")

    # ---- UI ------------------------------------------------------------------

    def _build_ui(self) -> None:
        pal = current_palette()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        title = QLabel("<b>Assistant</b>")
        layout.addWidget(title)
        hint = QLabel(
            f"<span style='color:{pal.text_muted};'>Ask in plain words, e.g. "
            "\"read the last image and set a limit order\", \"close half\" or "
            "\"move SL to breakeven\". The assistant proposes; nothing is sent "
            "to MT5 until you click Confirm. The same assistant answers in "
            "the Telegram bot.</span>"
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self._chat = QTextBrowser()
        self._chat.setOpenExternalLinks(False)
        layout.addWidget(self._chat, 1)

        self._card = QFrame()
        self._card.setFrameShape(QFrame.Shape.StyledPanel)
        card_l = QVBoxLayout(self._card)
        self._card_text = QLabel()
        self._card_text.setWordWrap(True)
        card_l.addWidget(self._card_text)
        btns = QHBoxLayout()
        self._confirm_btn = QPushButton("✅ Confirm")
        self._confirm_btn.clicked.connect(self._on_confirm)
        self._cancel_btn = QPushButton("❌ Cancel")
        self._cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(self._confirm_btn)
        btns.addWidget(self._cancel_btn)
        btns.addStretch()
        card_l.addLayout(btns)
        self._card.hide()
        layout.addWidget(self._card)

        row = QHBoxLayout()
        self._attach_btn = QPushButton("Attach image…")
        self._attach_btn.clicked.connect(self._on_attach)
        row.addWidget(self._attach_btn)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Message the assistant…")
        self._input.returnPressed.connect(self._on_send)
        row.addWidget(self._input, 1)
        self._send_btn = QPushButton("Send")
        self._send_btn.clicked.connect(self._on_send)
        row.addWidget(self._send_btn)
        layout.addLayout(row)

    def _log(self, who: str, text: str) -> None:
        label = {"operator": "You", "assistant": "Assistant"}.get(who, "")
        body = html.escape(text).replace("\n", "<br>")
        if label:
            self._chat.append(f"<p><b>{label}:</b> {body}</p>")
        else:
            muted = current_palette().text_muted
            self._chat.append(f"<p style='color:{muted};'><i>{body}</i></p>")

    def _set_busy(self, busy: bool) -> None:
        for w in (self._send_btn, self._input, self._attach_btn):
            w.setEnabled(not busy)

    # ---- actions ------------------------------------------------------------

    def _on_attach(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Attach a chart image", "", "Images (*.png *.jpg *.jpeg *.webp)",
        )
        if not path:
            return
        try:
            self._image = Path(path).read_bytes()
        except OSError as e:
            self._log("system", f"Could not read the image: {e}")
            return
        self._image_name = Path(path).name
        self._attach_btn.setText(f"📎 {self._image_name}")

    def _on_send(self) -> None:
        text = self._input.text().strip()
        if not text and self._image is None:
            return
        if self._worker is not None:
            return
        self._log("operator", text + (f"  [📎 {self._image_name}]" if self._image else ""))
        self._input.clear()
        self._set_busy(True)
        worker = _AgentWorker(self._stack.db_path, text, self._image,
                              list(self._history))
        self._history.append(("operator", text or "(image)"))
        self._image = None
        self._image_name = ""
        self._attach_btn.setText("Attach image…")
        worker.done.connect(self._on_reply)
        worker.finished.connect(lambda w=worker: _live_workers.discard(w))
        _live_workers.add(worker)
        self._worker = worker
        worker.start()

    def _on_reply(self, reply, error: str) -> None:
        self._worker = None
        self._set_busy(False)
        if reply is None:
            self._log("system", f"Assistant error: {error}")
            return
        self._log("assistant", reply.text or "(no answer)")
        self._history.append(("assistant", reply.text or ""))
        del self._history[:-_HISTORY_KEEP]
        if reply.proposal_id is not None:
            from src.trade_agent import PROPOSAL_TTL_SEC
            self._proposal_id = reply.proposal_id
            self._card_text.setText(
                f"<b>Proposed (request #{reply.proposal_id}):</b><br>"
                + html.escape(reply.summary).replace("\n", "<br>")
                + f"<br><i>Nothing is sent until you click Confirm "
                f"(expires in {PROPOSAL_TTL_SEC // 60} min).</i>"
            )
            self._card.show()

    def _clear_proposal(self) -> None:
        self._proposal_id = None
        self._card.hide()

    def _db(self) -> sqlite3.Connection:
        from src import db
        return db.connect(str(self._stack.db_path))

    def _on_confirm(self) -> None:
        if self._proposal_id is None:
            return
        from src import trade_agent
        conn = self._db()
        try:
            result = trade_agent.confirm(
                conn, self._proposal_id,
                ai_log_path=self._stack.db_path.parent / "logs" / "ai_calls.jsonl",
            )
        finally:
            conn.close()
        self._log("system", result)
        self._clear_proposal()

    def _on_cancel(self) -> None:
        if self._proposal_id is None:
            return
        from src import trade_agent
        conn = self._db()
        try:
            result = trade_agent.cancel(conn, self._proposal_id)
        finally:
            conn.close()
        self._log("system", result)
        self._clear_proposal()
