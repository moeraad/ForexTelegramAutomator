"""Left navigation rail using qfluentwidgets' NavigationInterface.

Drop-in replacement for the old QToolButton-based rail. Preserves the
same public surface so MainWindow doesn't need to change:

    nav = NavRail()
    nav.item_selected.connect(self._switch_view)
    nav.set_active("live")

The rail shows each item's icon and text label. The menu button at the top
collapses it to icons only (and back); the choice is remembered in
state.json.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QWidget

from qfluentwidgets import (
    FluentIcon,
    InfoBadge,
    InfoBadgePosition,
    NavigationDisplayMode,
    NavigationInterface,
    NavigationItemPosition,
)

# Wide enough for the longest label ("Manual Trade", "Suggestions") beside
# its icon without eliding.
_EXPANDED_WIDTH = 190


# (route_key, FluentIcon, label), one list per group. The rail draws a
# separator between groups.
_GROUPS = [
    [   # Trading
        ("live",        FluentIcon.SPEED_HIGH,  "Live"),
        ("manual",      FluentIcon.SEND,        "Manual Trade"),
        ("assistant",   FluentIcon.ROBOT,       "Assistant"),
        ("journal",     FluentIcon.HISTORY,     "Journal"),
        ("risk",        FluentIcon.CERTIFICATE, "Risk"),
    ],
    [   # Analysis
        ("pipeline",    FluentIcon.FLAG,        "Pipeline"),
        ("evaluation",  FluentIcon.SEARCH,      "Evaluation"),
        ("audit",       FluentIcon.ZOOM,        "Audit"),
        ("cost",        FluentIcon.PIE_SINGLE,  "Cost"),
    ],
    [   # AI tuning
        ("profile",     FluentIcon.PEOPLE,      "Profile"),
        ("prompts",     FluentIcon.CHAT,        "Prompts"),
        ("replay",      FluentIcon.UPDATE,      "Replay"),
        ("suggestions", FluentIcon.TILES,       "Suggestions"),
    ],
    [   # Setup
        ("config",      FluentIcon.IOT,         "Config"),
        ("routes",      FluentIcon.SHARE,       "Routes"),
        ("bindings",    FluentIcon.LINK,        "Bindings"),
        ("settings",    FluentIcon.SETTING,     "Settings"),
    ],
]


class NavRail(QWidget):
    """Compatibility wrapper over qfluentwidgets.NavigationInterface."""

    item_selected = Signal(str)

    def __init__(self, active: str = "live") -> None:
        super().__init__()
        self.setObjectName("NavRail")
        # Width follows the navigation widget, which sizes itself for the
        # labelled (expanded) or icon-only (compact) state.
        from PySide6.QtWidgets import QSizePolicy
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        # The menu button toggles labels on/off. showReturnButton=False —
        # no back arrow.
        self._nav = NavigationInterface(
            self, showMenuButton=True, showReturnButton=False
        )
        self._nav.setExpandWidth(_EXPANDED_WIDTH)
        # qfluentwidgets only expands in place when the window is wider
        # than this threshold; below it the labels open as a floating
        # overlay that closes on the next click. 0 = always in place.
        self._nav.setMinimumExpandWidth(0)

        # Track item widgets per route so set_badge() can attach an
        # InfoBadge to the actual navigation widget (REVIEW.md §3 — the
        # previous "Live  ●3" text-suffix hack wasn't screen-reader
        # friendly because the count lived inside the label, not as a
        # discrete role).
        self._items: dict[str, object] = {}
        self._badges: dict[str, InfoBadge] = {}
        for index, group in enumerate(_GROUPS):
            if index:
                self._nav.addSeparator(NavigationItemPosition.TOP)
            for route, icon, label in group:
                widget = self._nav.addItem(
                    routeKey=route,
                    icon=icon,
                    text=label,
                    onClick=lambda checked=False, k=route: self.item_selected.emit(k),
                    selectable=True,
                    position=NavigationItemPosition.TOP,
                    tooltip=label,
                )
                self._items[route] = widget
                # Set accessibleName so AT-SPI / NVDA / VoiceOver announce the
                # item by label even though the rail renders icon-only.
                # Also make the item Tab-focusable so the operator can drive
                # the app without a mouse (REVIEW.md §3 Accessibility).
                # `tooltip` is honoured by NavigationInterface.addItem above,
                # so hovering an icon shows the human-readable label.
                try:
                    widget.setAccessibleName(label)
                    widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                    # Belt + braces — also set toolTip directly in case the
                    # qfluentwidgets `tooltip` kwarg isn't honoured by this
                    # version.
                    widget.setToolTip(label)
                except Exception:
                    pass

        # Lay the nav widget directly in this container with no margins.
        from PySide6.QtWidgets import QVBoxLayout
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._nav)

        self.set_active(active)

        from src.gui.services.stack_state import load_state
        if load_state().nav_labels:
            self._nav.expand(useAni=False)
        # Connected after the initial expand so restoring the saved state
        # doesn't count as the operator changing it.
        self._nav.displayModeChanged.connect(self._on_display_mode_changed)

    def labels_visible(self) -> bool:
        return self._nav.panel.displayMode == NavigationDisplayMode.EXPAND

    def _on_display_mode_changed(self, mode) -> None:
        """Remember whether the operator left the labels on or off."""
        from dataclasses import replace
        from src.gui.services.stack_state import load_state, save_state
        show = mode == NavigationDisplayMode.EXPAND
        try:
            state = load_state()
            if state.nav_labels != show:
                save_state(replace(state, nav_labels=show))
        except OSError:
            pass   # a failed preference write must not break navigation

    def set_active(self, key: str) -> None:
        try:
            self._nav.setCurrentItem(key)
        except Exception:
            pass

    def set_badge(self, key: str, count: int | str | None) -> None:
        """Attach (or clear) an InfoBadge on the nav item.

        Implemented as a real qfluentwidgets InfoBadge anchored to the
        navigation widget. The label text stays clean and screen
        readers announce the count as a separate accessible element
        rather than as part of the item label (REVIEW.md §3 Accessibility).
        """
        target = self._items.get(key)
        if target is None:
            return
        # Clear case — drop any prior badge for this route.
        existing = self._badges.pop(key, None)
        if existing is not None:
            try:
                existing.deleteLater()
            except Exception:
                pass
        if count in (None, 0, "", "0"):
            return
        try:
            badge = InfoBadge.attension(
                text=str(count),
                parent=target,
                target=target,
                position=InfoBadgePosition.TOP_RIGHT,
            )
        except Exception:
            return
        # Accessible name so screen readers say e.g. "3 new" alongside
        # the item's accessibleName.
        try:
            badge.setAccessibleName(f"{count} new")
        except Exception:
            pass
        self._badges[key] = badge
