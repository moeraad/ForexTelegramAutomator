"""Stack picker dialog.

Lists every stack registered in the config. Used at GUI startup when the
last-used stack is unknown, OR when GUI_FORCE_PICKER=1. New channels are
added from the Config screen, not from here.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
)

from src.gui.services.stack_registry import Stack


class PickerWindow(QDialog):
    def __init__(self, stacks: list[Stack]) -> None:
        super().__init__()
        self.setWindowTitle("CopyTrades - Choose channel")
        self.resize(460, 360)
        self._stacks: list[Stack] = list(stacks)
        self.selected_stack: Stack | None = None

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Pick a channel."))

        self.list_widget = QListWidget()
        self._refresh_list()
        layout.addWidget(self.list_widget, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.list_widget.itemDoubleClicked.connect(lambda _i: self._on_accept())

    def _refresh_list(self) -> None:
        self.list_widget.clear()
        for stack in self._stacks:
            item = QListWidgetItem(
                f"{stack.name}   .   profile: {stack.profile_path.stem}"
            )
            item.setData(Qt.ItemDataRole.UserRole, stack)
            self.list_widget.addItem(item)
        if self._stacks:
            self.list_widget.setCurrentRow(0)

    def _on_accept(self) -> None:
        item = self.list_widget.currentItem()
        if item is None:
            QMessageBox.information(
                self, "Select a channel",
                "Pick a channel from the list first.",
            )
            return
        self.selected_stack = item.data(Qt.ItemDataRole.UserRole)
        self.accept()
