"""VS Code / Cursor style side-panel toggles (plan v2 item 1).

:class:`PanelToggles` owns two checkable actions for a ``QMainWindow``:

* ``left_action``  ("Toggle Left Panel",  Ctrl+B)
* ``right_action`` ("Toggle Right Panel", Ctrl+Alt+B)

Unchecking an action **collapses** that side: every docked (non-floating) dock
widget in the area is hidden, and each one's width plus which tab was raised
is remembered. Checking it again **restores** the remembered docks at the same
widths with the same tabs raised. When there is nothing remembered (the side
was emptied with the docks' own close buttons or the View menu, or the
memory came from an older session that no longer matches), every dock in the
area is shown.

The actions follow the docks: hiding the last open dock on a side unchecks the
side's action; showing any dock there checks it again (and drops the memory,
since the side is open). Double-clicking the splitter between the central
widget and an open side collapses that side.

A dock that only exists while its tool is in use (Section) is switched with
``set_available(dock, bool)``: an unavailable dock is hidden, and neither toggle shows or counts it.

The icons (``panel-left-on/off``, ``panel-right-on/off``) are given through
the ``set_icon(action, name)`` callable (normally ``ViewToolbar.set_icon``) so
theme changes re-colour them.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

import shiboken6
from PySide6.QtCore import QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QMouseEvent
from PySide6.QtWidgets import QDockWidget, QMainWindow

LEFT = Qt.DockWidgetArea.LeftDockWidgetArea
RIGHT = Qt.DockWidgetArea.RightDockWidgetArea
LEFT_SHORTCUT = "Ctrl+B"
RIGHT_SHORTCUT = "Ctrl+Alt+B"
ICON_NAMES: dict[Qt.DockWidgetArea, tuple[str, str]] = {
    LEFT: ("panel-left-on", "panel-left-off"),
    RIGHT: ("panel-right-on", "panel-right-off"),
}
SIDE_NAMES: dict[Qt.DockWidgetArea, str] = {LEFT: "left", RIGHT: "right"}


@dataclass
class SideMemory:
    """What a collapsed side looked like: open docks (by objectName) with their widths,
    and the docks that were the raised tab of their group (or not tabbed at all)."""

    widths: dict[str, int] = field(default_factory=dict)
    raised: list[str] = field(default_factory=list)


class PanelToggles(QObject):
    """Collapse / restore the left and right dock areas of ``window``.

    Public members: ``left_action``, ``right_action``, ``action(area)``,
    ``is_open(area)``, ``set_open(area, open)``, ``collapse(area)``, ``restore(area)``,
    ``set_available(dock, available)``, ``docks(area)``, ``open_docks(area)``, ``memory(area)``, ``clear_memory()``,
    ``sync()``, ``save_memory() -> str`` / ``load_memory(str)`` (JSON for QSettings).
    Signal ``side_toggled(area, open)`` after every collapse / restore / sync change.
    """

    side_toggled = Signal(object, bool)

    def __init__(
        self,
        window: QMainWindow,
        set_icon: Callable[[QAction, str], None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent if parent is not None else window)
        self.window = window
        self._set_icon = set_icon
        self._memory: dict[Qt.DockWidgetArea, SideMemory] = {}
        self._busy = False
        self._watched: set[int] = set()
        self._unavailable: set[int] = set()
        self._shown_seq: dict[int, int] = {}
        self._seq = 0

        self.left_action = self._make_action(LEFT, "Toggle &Left Panel", LEFT_SHORTCUT)
        self.right_action = self._make_action(RIGHT, "Toggle &Right Panel", RIGHT_SHORTCUT)
        self.watch_docks()
        window.installEventFilter(self)
        self.sync()

    # ------------------------------------------------------------------ build
    def _make_action(self, area: Qt.DockWidgetArea, text: str, shortcut: str) -> QAction:
        act = QAction(text, self.window)
        act.setObjectName(f"toggle_{SIDE_NAMES[area]}_panel")
        act.setCheckable(True)
        act.setChecked(True)
        act.setShortcut(QKeySequence(shortcut))
        act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        native = QKeySequence(shortcut).toString(QKeySequence.SequenceFormat.NativeText)
        act.setToolTip(f"Show / hide the {SIDE_NAMES[area]} panel ({native})")
        act.setStatusTip(act.toolTip())
        act.triggered.connect(lambda checked, a=area: self.set_open(a, checked))
        act.toggled.connect(lambda checked, a=area: self._update_icon(a, checked))
        self.window.addAction(act)  # shortcut works with the menu bar / toolbar hidden
        if self._set_icon is not None:
            self._set_icon(act, ICON_NAMES[area][0])
        return act

    def watch_docks(self) -> None:
        """Connect to every dock widget of the window (call again after adding docks)."""
        for dock in self.window.findChildren(QDockWidget):
            key = id(dock)
            if key in self._watched:
                continue
            self._watched.add(key)
            dock.visibilityChanged.connect(lambda visible, d=dock: self._on_dock_visibility(d, visible))
            dock.topLevelChanged.connect(lambda _floating: self._on_docks_changed())
            dock.dockLocationChanged.connect(lambda _area: self._on_docks_changed())
            dock.toggleViewAction().toggled.connect(lambda _checked: self._on_docks_changed())

    def _update_icon(self, area: Qt.DockWidgetArea, is_open: bool) -> None:
        if self._set_icon is None:
            return
        on, off = ICON_NAMES[area]
        self._set_icon(self.action(area), on if is_open else off)

    # ---------------------------------------------------------------- queries
    def action(self, area: Qt.DockWidgetArea) -> QAction:
        if area == LEFT:
            return self.left_action
        if area == RIGHT:
            return self.right_action
        raise ValueError(f"No panel toggle for {area!r}")

    def docks(self, area: Qt.DockWidgetArea) -> list[QDockWidget]:
        """Available docked (not floating) dock widgets in ``area``, open or not."""
        return [
            d for d in self.window.findChildren(QDockWidget)
            if id(d) not in self._unavailable and not d.isFloating() and self.window.dockWidgetArea(d) == area
        ]

    def open_docks(self, area: Qt.DockWidgetArea) -> list[QDockWidget]:
        """Docks in ``area`` that are shown (a non-current tab counts as shown)."""
        return [d for d in self.docks(area) if d.isVisibleTo(self.window)]

    def is_open(self, area: Qt.DockWidgetArea) -> bool:
        return bool(self.open_docks(area))

    def memory(self, area: Qt.DockWidgetArea) -> SideMemory | None:
        """What ``collapse`` remembered for ``area`` (None when the side is open / unknown)."""
        return self._memory.get(area)

    def clear_memory(self) -> None:
        self._memory.clear()

    def _is_raised(self, dock: QDockWidget) -> bool:
        """True for an untabbed dock or the current tab of its group."""
        group = [d for d in self.window.tabifiedDockWidgets(dock) if d.isVisibleTo(self.window)]
        if not group:
            return True
        if self.window.isVisible():
            members = [dock, *group]
            showing = [d for d in members if not d.visibleRegion().isEmpty()]
            if len(showing) == 1:
                return showing[0] is dock
        # Window not shown: the dock that most recently became the visible tab.
        best = max([dock, *group], key=lambda d: self._shown_seq.get(id(d), -1))
        return best is dock

    # ---------------------------------------------------------------- actions
    def set_available(self, dock: QDockWidget, available: bool) -> None:
        """Show ``dock`` as the raised tab, or hide it and keep it out of its side until it is available again."""
        if available:
            self._unavailable.discard(id(dock))
            dock.show()
            dock.raise_()
        else:
            self._unavailable.add(id(dock))
            dock.hide()
        dock.toggleViewAction().setVisible(available)  # View menu and the docks' context menu
        self.sync()

    def set_open(self, area: Qt.DockWidgetArea, is_open: bool) -> None:
        if is_open:
            self.restore(area)
        else:
            self.collapse(area)

    def toggle(self, area: Qt.DockWidgetArea) -> None:
        self.set_open(area, not self.is_open(area))

    def collapse(self, area: Qt.DockWidgetArea) -> None:
        """Hide every open dock in ``area``, remembering widths and raised tabs."""
        docks = self.open_docks(area)
        if docks:
            memory = SideMemory(
                widths={d.objectName(): max(1, d.width()) for d in docks},
                raised=[d.objectName() for d in docks if self._is_raised(d)],
            )
            self._busy = True
            try:
                for dock in docks:
                    dock.hide()
            finally:
                self._busy = False
            self._memory[area] = memory
        self.sync()

    def restore(self, area: Qt.DockWidgetArea) -> None:
        """Show the docks ``collapse`` hid (or all docks of the area) at their old widths."""
        all_docks = self.docks(area)
        by_name = {d.objectName(): d for d in all_docks}
        memory = self._memory.get(area)
        if memory is not None:
            docks = [by_name[n] for n in memory.widths if n in by_name]
            if not docks:  # the remembered docks moved elsewhere: fall back to everything here
                memory, docks = None, all_docks
        else:
            docks = all_docks
        if docks:
            self._busy = True
            try:
                for dock in docks:
                    dock.show()
                if memory is not None:
                    raised = [by_name[n] for n in memory.raised if n in by_name]
                    for dock in raised:
                        dock.raise_()
                    sized = [d for d in docks if d.objectName() in memory.widths]
                    self.window.resizeDocks(
                        sized, [memory.widths[d.objectName()] for d in sized], Qt.Orientation.Horizontal
                    )
            finally:
                self._busy = False
        self._memory.pop(area, None)
        self.sync()

    def sync(self) -> None:
        """Check each side's action when any dock there is open (signals blocked for ``triggered``)."""
        for area in (LEFT, RIGHT):
            act = self.action(area)
            is_open = self.is_open(area)
            if is_open:
                self._memory.pop(area, None)  # the side is open again; old memory is stale
            if act.isChecked() != is_open:
                act.setChecked(is_open)  # emits toggled (icon) but not triggered
                self.side_toggled.emit(area, is_open)

    # ----------------------------------------------------------- dock events
    def _on_dock_visibility(self, dock: QDockWidget, visible: bool) -> None:
        if visible:
            self._seq += 1
            self._shown_seq[id(dock)] = self._seq
        self._on_docks_changed()

    def _on_docks_changed(self) -> None:
        # Docks also emit while the window is being destroyed; ignore that.
        if self._busy or not shiboken6.isValid(self.window) or not shiboken6.isValid(self):
            return
        self.sync()

    # ------------------------------------------------- splitter double-click
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if (
            obj is self.window
            and event.type() == QEvent.Type.MouseButtonDblClick
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
        ):
            area = self.separator_side_at(event.position().toPoint())
            if area is not None:
                self.collapse(area)
                return True
        return super().eventFilter(obj, event)

    def separator_side_at(self, pos: QPoint) -> Qt.DockWidgetArea | None:
        """The side whose splitter (between it and the central widget) is at window ``pos``."""
        central = self.window.centralWidget()
        if central is None or self.window.childAt(pos) is not None:
            return None
        rect = central.geometry()
        if not rect.top() <= pos.y() <= rect.bottom():
            return None
        # childAt() is None, so pos is on a splitter or a margin, never inside a dock.
        left = [d.geometry().right() for d in self._showing(LEFT)]
        if left and max(left) < pos.x() < rect.left():
            return LEFT
        right = [d.geometry().left() for d in self._showing(RIGHT)]
        if right and rect.right() < pos.x() < min(right):
            return RIGHT
        return None

    def _showing(self, area: Qt.DockWidgetArea) -> list[QDockWidget]:
        """Open docks actually on screen (a non-current tab has an empty visible region)."""
        return [d for d in self.open_docks(area) if d.isVisible() and not d.visibleRegion().isEmpty()]

    # ------------------------------------------------------------ persistence
    def save_memory(self) -> str:
        """JSON of the remembered collapsed sides, for ``QSettings``."""
        data = {
            SIDE_NAMES[area]: {"widths": mem.widths, "raised": mem.raised}
            for area, mem in self._memory.items()
        }
        return json.dumps(data)

    def load_memory(self, text: object) -> None:
        """Adopt ``save_memory`` output for sides that are currently collapsed (bad input is ignored)."""
        if not isinstance(text, str) or not text:
            return
        try:
            data = json.loads(text)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        for area, name in SIDE_NAMES.items():
            entry = data.get(name)
            if not isinstance(entry, dict) or self.is_open(area):
                continue
            widths = entry.get("widths")
            raised = entry.get("raised")
            if not isinstance(widths, dict):
                continue
            clean = {str(k): int(v) for k, v in widths.items() if isinstance(v, (int, float)) and v > 0}
            if clean:
                self._memory[area] = SideMemory(
                    widths=clean,
                    raised=[str(r) for r in raised] if isinstance(raised, list) else [],
                )
