"""Main view toolbar: open, fit, standard views, projection, view selector, Hide/Show Items.

The main window appends its own actions (section, visibility, Edit, Print,
Settings). Icons come from :func:`pdm_viewer.ui.theme.icon`; call
``refresh_icons()`` after the theme changes.

Hide/Show Items (PLAN-v2 item 2): ``hide_show_button`` is an instant-popup
drop-down showing ``hide_show_menu`` (Planes, Origin, Axis Triad, View Cube,
Hide All, Show All). :meth:`ViewToolbar.bind_overlays` connects those actions to
a viewport's overlay API and persists the checked set in the settings
(``show_planes``, ``show_origin``, ``show_triad``, ``show_view_cube``). A toolbar
created with a parent that has ``viewport`` and ``context`` attributes (the main
window) binds itself.
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QMenu, QSizePolicy, QToolBar, QToolButton, QWidget

from pdm_viewer.ui import theme

# Overlay name (Viewport.overlays() key) -> Settings field that persists it.
OVERLAY_SETTINGS: dict[str, str] = {
    "planes": "show_planes",
    "origin": "show_origin",
    "triad": "show_triad",
    "view_cube": "show_view_cube",
}
OVERLAY_DEFAULTS: dict[str, bool] = {"planes": True, "origin": False, "triad": True, "view_cube": False}


class ViewToolbar(QToolBar):
    """Actions are public attributes so menus can reuse the same QAction objects."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Toolbar", parent)
        self.setObjectName("view_toolbar")
        self.setMovable(False)
        self.setIconSize(QSize(20, 20))
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._icons: dict[QAction, str] = {}

        self.open_action = self.make_action("Open…", "open", "Open a STEP file (Ctrl+O)")
        self.open_action.setShortcut(QKeySequence.StandardKey.Open)

        self.fit_action = self.make_action("Fit All", "fit", "Fit all (F)")

        self.front_action = self.make_action("Front", "front", "Front view")
        self.top_action = self.make_action("Top", "top", "Top view")
        self.right_action = self.make_action("Right", "right", "Right view")
        self.iso_action = self.make_action("Isometric", "iso", "Isometric view")

        self.perspective_action = self.make_action(
            "Perspective", "perspective", "Toggle perspective / orthographic projection"
        )
        self.perspective_action.setCheckable(True)

        # The text shows "Space" as a hint only: no QAction shortcut, so Space is never taken
        # from text fields or the tree (the viewport handles the key itself).
        self.view_selector_action = self.make_action(
            "View Selector\tSpace", "view_selector", "View selector: pick a view on a cube around the model (Space)"
        )
        self.view_selector_action.setObjectName("view_selector_action")
        self.view_selector_action.setCheckable(True)

        self._build_hide_show_menu()

        self.addAction(self.open_action)
        self.addSeparator()
        self.addAction(self.fit_action)
        self.addSeparator()
        for action in self.view_actions():
            self.addAction(action)
        self.addAction(self.view_selector_action)
        self.addAction(self.perspective_action)
        self.addSeparator()
        self.hide_show_button_action = self.addWidget(self.hide_show_button)

        self._viewport = None
        self._context = None
        if parent is not None and hasattr(parent, "viewport") and hasattr(parent, "context"):
            self.bind_overlays(parent.viewport, parent.context)

    # -------------------------------------------------------- Hide/Show Items
    def _build_hide_show_menu(self) -> None:
        menu = QMenu("Hide/Show Items", self)
        menu.setObjectName("hide_show_menu")
        self.hide_show_menu = menu

        def item(text: str, name: str, tip: str) -> QAction:
            action = QAction(text, self)
            action.setObjectName(name)
            action.setCheckable(True)
            action.setToolTip(tip)
            menu.addAction(action)
            return action

        self.show_planes_action = item("Planes", "show_planes_action", "Front, Top and Right reference planes")
        self.show_origin_action = item("Origin", "show_origin_action", "Axis triad at the model origin")
        self.show_triad_action = item("Axis Triad", "show_triad_action", "Axis triad in the lower-left corner")
        self.show_view_cube_action = item(
            "View Cube", "show_view_cube_action", "Small view cube in the upper-right corner"
        )
        menu.addSeparator()
        self.hide_all_items_action = QAction("Hide All", self)
        self.hide_all_items_action.setObjectName("hide_all_items_action")
        self.show_all_items_action = QAction("Show All", self)
        self.show_all_items_action.setObjectName("show_all_items_action")
        menu.addAction(self.hide_all_items_action)
        menu.addAction(self.show_all_items_action)
        self.overlay_actions: dict[str, QAction] = {
            "planes": self.show_planes_action,
            "origin": self.show_origin_action,
            "triad": self.show_triad_action,
            "view_cube": self.show_view_cube_action,
        }
        for name, action in self.overlay_actions.items():
            action.setChecked(OVERLAY_DEFAULTS[name])

        button = QToolButton(self)
        button.setObjectName("hide_show_button")
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setMenu(menu)
        button.setToolTip("Hide/Show Items")
        button.setText("Hide/Show Items")
        self.hide_show_button = button
        self._button_icons: dict[QToolButton, str] = {button: "hide_show_items"}
        button.setIcon(theme.icon("hide_show_items"))

    def bind_overlays(self, viewport, context=None) -> None:
        """Drive ``viewport``'s overlays and view selector from this toolbar's actions.

        Initial state comes from ``context.settings`` (when given); every change is
        written back there and saved with ``context.save()``. Only the first call binds.
        """
        if self._viewport is not None:
            return
        self._viewport = viewport
        self._context = context
        if context is not None:
            viewport.set_overlays(self._settings_flags(context.settings))
            context.settings_changed.connect(self._on_settings_changed)
        self._sync_overlay_checks(viewport.overlays())
        for name, action in self.overlay_actions.items():
            action.toggled.connect(lambda checked, n=name: viewport.set_overlay_visible(n, checked))
        self.hide_all_items_action.triggered.connect(
            lambda: viewport.set_overlays(dict.fromkeys(OVERLAY_SETTINGS, False))
        )
        self.show_all_items_action.triggered.connect(
            lambda: viewport.set_overlays(dict.fromkeys(OVERLAY_SETTINGS, True))
        )
        viewport.overlays_changed.connect(self._on_overlays_changed)
        self.view_selector_action.triggered.connect(self._on_view_selector_action)
        viewport.view_selector_changed.connect(self._sync_view_selector_check)

    @staticmethod
    def _settings_flags(settings) -> dict[str, bool]:
        return {name: bool(getattr(settings, field, OVERLAY_DEFAULTS[name])) for name, field in OVERLAY_SETTINGS.items()}

    def _on_settings_changed(self, settings) -> None:
        if self._viewport is not None:
            self._viewport.set_overlays(self._settings_flags(settings))

    def _sync_overlay_checks(self, flags: dict[str, bool]) -> None:
        for name, action in self.overlay_actions.items():
            if name in flags and action.isChecked() != flags[name]:
                blocked = action.blockSignals(True)
                action.setChecked(flags[name])
                action.blockSignals(blocked)

    def _on_overlays_changed(self, flags: dict) -> None:
        self._sync_overlay_checks(flags)
        context = self._context
        if context is None:
            return
        changed = False
        for name, field in OVERLAY_SETTINGS.items():
            if name in flags and getattr(context.settings, field, None) != bool(flags[name]):
                setattr(context.settings, field, bool(flags[name]))
                changed = True
        if changed:
            context.save()

    def _on_view_selector_action(self) -> None:
        if self._viewport is not None:
            self._viewport.toggle_view_selector()
            self._sync_view_selector_check(self._viewport.view_selector_visible())

    def _sync_view_selector_check(self, visible: bool) -> None:
        blocked = self.view_selector_action.blockSignals(True)
        self.view_selector_action.setChecked(bool(visible))
        self.view_selector_action.blockSignals(blocked)

    def make_action(self, text: str, icon_name: str, tip: str = "") -> QAction:
        """A QAction owned by the toolbar with a themed icon (not added to the bar)."""
        action = QAction(text, self)
        self.set_icon(action, icon_name)
        if tip:
            action.setToolTip(tip)
        return action

    def set_icon(self, action: QAction, icon_name: str) -> None:
        """Give ``action`` the themed icon ``icon_name``; it is re-applied by ``refresh_icons``."""
        self._icons[action] = icon_name
        action.setIcon(theme.icon(icon_name))

    def refresh_icons(self) -> None:
        for action, name in self._icons.items():
            action.setIcon(theme.icon(name))
        for button, name in self._button_icons.items():
            button.setIcon(theme.icon(name))

    def add_spacer(self) -> QWidget:
        spacer = QWidget(self)
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.addWidget(spacer)
        return spacer

    def show_text(self, action: QAction) -> None:
        """Show the action's text beside its icon (used for Edit / Print)."""
        button = self.widgetForAction(action)
        if isinstance(button, QToolButton):
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)

    def view_actions(self) -> list[QAction]:
        return [self.front_action, self.top_action, self.right_action, self.iso_action]
