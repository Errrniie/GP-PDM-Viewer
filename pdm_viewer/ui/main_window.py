"""Main application window: viewport, assembly tree (left dock), file browser and
section panel (right dock, tabbed), toolbar, menus, status bar.

Services (settings, repository, cache, launchers) live in
:class:`pdm_viewer.ui.app_context.AppContext`; see docs/CONVENTIONS.md section 9.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
from pathlib import Path

import shiboken6
from PySide6.QtCore import QByteArray, QSettings, QSize, Qt, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDockWidget,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QWidget,
)

from pdm_viewer import win32_util
from pdm_viewer.cad_editor import EditorNotConfigured
from pdm_viewer.link.addin import AddinWaitCancelled, history_version
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import PrinterNotConfigured
from pdm_viewer.repository.vault_api import (
    DEFAULT_CATEGORIES,
    format_version,
    part_number_from_name,
    split_part_name,
    vault_label,
)
from pdm_viewer.ui import theme
from pdm_viewer.ui.app_context import AppContext, ConnectionState, human_size
from pdm_viewer.ui.assembly_tree import AssemblyTreePanel
from pdm_viewer.ui.file_browser import FileBrowserPanel
from pdm_viewer.ui.hints import show_bambu_single_instance_hint
from pdm_viewer.ui.load_dialog import LoadDialog
from pdm_viewer.ui.load_worker import LoadWorker
from pdm_viewer.ui.panel_toggles import LEFT, RIGHT, PanelToggles
from pdm_viewer.ui.part_details import PartDetailsDialog
from pdm_viewer.ui.section_panel import SectionPanel
from pdm_viewer.ui.settings_dialog import SettingsDialog
from pdm_viewer.ui.thumbnail_service import ThumbnailService
from pdm_viewer.ui.update_controller import UpdateController
from pdm_viewer.ui.vault_browser import VaultBrowserPanel
from pdm_viewer.ui.view_toolbar import ViewToolbar
from pdm_viewer.viewer.thumbnail import ThumbnailCache
from pdm_viewer.viewer.viewport import Viewport

log = logging.getLogger(__name__)

APP_NAME = "PDM Viewer"
STEP_SUFFIXES = (".step", ".stp")
STEP_FILTER = "STEP files (*.step *.stp *.STEP *.STP);;All files (*)"
MAX_RECENT = 10
DEFAULT_SIZE = QSize(1400, 860)
ORG_NAME = "PDMViewer"
STATE_VERSION = 3  # bump when the dock layout changes; older saved states are ignored
TREE_DOCK_WIDTH = 340
RIGHT_DOCK_WIDTH = 300
PART_FILE_SUFFIXES = (".step", ".stp", ".sldprt", ".sldasm", ".slddrw")
"""Suffixes stripped from a local file name before looking for a part number in it."""
THUMBNAIL_STOP_WAIT_MS = 2000  # closeEvent: how long to wait for the item the thumbnail thread is on


def default_qsettings() -> QSettings:
    return QSettings(ORG_NAME, APP_NAME)


def is_step_path(path: Path) -> bool:
    return Path(path).suffix.lower() in STEP_SUFFIXES


def plural(count: int, word: str) -> str:
    """``plural(1, "part") == "1 part"``, ``plural(4, "part") == "4 parts"``."""
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


class MainWindow(QMainWindow):
    """See docs/CONVENTIONS.md sections 7-9 for the public members.

    ``MainWindow(settings, context)``: ``settings`` is the QSettings used for
    window state and recent files; ``context`` is the :class:`AppContext`
    (built from the settings file when omitted).
    """

    model_loaded = Signal(object)  # LoadedModel, after it is displayed
    load_failed = Signal(str)
    _link_progress = Signal(int, int)  # (edit token, seconds left); emitted from the link worker thread
    _batch_progress = Signal(int, str)  # (edit token, status text); emitted from the link worker thread

    def __init__(
        self,
        settings: QSettings | None = None,
        context: AppContext | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings if settings is not None else default_qsettings()
        self.context = context if context is not None else AppContext(parent=self)
        self.show_error_dialogs = True
        self.current_model = None
        self.current_path: Path | None = None
        self._model_summary = "Ready"
        self._worker: LoadWorker | None = None
        self._old_workers: list[LoadWorker] = []
        self._resolved: dict[str, FileEntry | None] = {}
        self._target_source = "browser"  # which selection Edit / Print prefer: "browser" or "part"
        self._info_box: QMessageBox | None = None
        self._closing = False  # set by closeEvent; late launcher results are then ignored
        self._edits_reported = 0  # edit_finished signals received (see _launch)
        self.current_vault_entry: FileEntry | None = None  # the vault entry shown in the viewer, if any
        self._vault_active = False  # the right dock shows the Vault panel instead of Files
        self._thumbnails: ThumbnailService | None = None
        self._details_requested: set[str] = set()
        self._open_token = 0  # bumped by every load / vault download start; a late download result is dropped
        self._link_busy = False  # an Edit / pick Open request to the add-in is running
        self._link_token = 0
        self._link_cancel = threading.Event()  # set by closeEvent: ends a wait for SolidWorks
        self._select_token = 0  # bumped by every select request; a late lookup result is dropped
        self._pick_active = False
        self._agent_error = ""  # the agent's last Reconnect error, shown instead of the next connection error
        self.show_load_dialog = True  # the loading pop-up; also off while show_error_dialogs is False

        self.setWindowTitle(APP_NAME)
        self.setAcceptDrops(True)
        self.setDockNestingEnabled(True)

        self.viewport = Viewport(self)
        self.setCentralWidget(self.viewport)

        self.toolbar = ViewToolbar(self)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.toolbar)
        self._build_docks()
        self.panel_toggles = PanelToggles(self, self.toolbar.set_icon)
        self.toggle_left_panel = self.panel_toggles.left_action
        self.toggle_right_panel = self.panel_toggles.right_action
        self._build_view_actions()
        self._build_app_actions()
        self._connect_toolbar()
        self._connect_panels()
        self._build_menus()
        self._build_status_bar()
        self.updates = UpdateController(self)  # Help menu and the "Update" status bar button
        self.load_dialog = LoadDialog(self, anchor=self.viewport)
        self._default_state = self.saveState(STATE_VERSION)
        self._restore_geometry()
        self.panel_toggles.sync()

        self.context.repository_changed.connect(self._on_repository_changed)
        self.context.edit_finished.connect(self._on_edit_finished)
        self.context.connection_changed.connect(self._on_connection_changed)
        self.context.agent_changed.connect(self._refresh_agent_widgets)
        self.context.agent_reconnect_finished.connect(self._on_agent_reconnect_finished)
        self._on_repository_changed(self.context.repository)
        self._update_target_actions()

    # ------------------------------------------------------------------ build
    def _build_docks(self) -> None:
        self.tree_panel = AssemblyTreePanel(self)
        self.tree_dock = QDockWidget("Assembly", self)
        self.tree_dock.setObjectName("assembly_dock")
        self.tree_dock.setWidget(self.tree_panel)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self.tree_dock)

        self.section_panel = SectionPanel(self)
        self.section_dock = QDockWidget("Section", self)
        self.section_dock.setObjectName("section_dock")
        self.section_dock.setWidget(self.section_panel)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.section_dock)

        self.file_browser = FileBrowserPanel(self)
        self.files_dock = QDockWidget("Files", self)
        self.files_dock.setObjectName("files_dock")
        self.files_dock.setWidget(self.file_browser)
        # The Vault panel takes the Files panel's place when the files come from the server.
        self.vault_browser = VaultBrowserPanel(self.context.run_in_background, self)
        self.vault_browser.hide()
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.files_dock)
        self.tabifyDockWidget(self.section_dock, self.files_dock)
        self.files_dock.raise_()
        self.resizeDocks(
            [self.tree_dock, self.files_dock], [TREE_DOCK_WIDTH, RIGHT_DOCK_WIDTH], Qt.Orientation.Horizontal
        )

    def _action(
        self, text: str, shortcut: str | QKeySequence | None, slot, icon_name: str = "", tip: str = ""
    ) -> QAction:
        act = QAction(text, self)
        if shortcut:
            act.setShortcut(QKeySequence(shortcut))
            act.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        if icon_name:
            self.toolbar.set_icon(act, icon_name)
        if tip:
            act.setToolTip(tip)
        act.triggered.connect(slot)
        self.addAction(act)  # shortcuts work even when the menu bar is hidden
        return act

    def _build_view_actions(self) -> None:
        a = self._action
        self.hide_selected_action = a("Hide Selected", "H", self.hide_selected, "hide", "Hide selected parts (H)")
        self.show_all_action = a("Show All", "Shift+H", self.show_all, "show", "Show all parts (Shift+H)")
        self.isolate_action = a("Isolate Selected", "I", self.isolate_selected, "isolate", "Isolate selection (I)")
        self.zoom_selection_action = a(
            "Zoom to Selection", "Z", self.zoom_to_selection, "zoom_selection", "Zoom to selection (Z)"
        )
        self.clear_selection_action = a("Clear Selection", "Esc", self.viewport.clear_selection)
        self.section_action = QAction("Section View", self)
        self.toolbar.set_icon(self.section_action, "section")
        self.section_action.setToolTip("Section view: cut the model open to see inside (S)")
        self.section_action.setCheckable(True)
        self.section_action.setShortcut(QKeySequence("S"))
        self.section_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self.section_action.toggled.connect(self._on_section_action)
        self.addAction(self.section_action)
        self._set_model_actions_enabled(False)

    def _build_app_actions(self) -> None:
        a = self._action
        self.open_part_action = a(
            "Open Part File", "F2", self.open_selected_part, "open_part",
            "Open the selected part's own STEP file (F2; Enter in the tree)",
        )
        self.edit_action = a("Edit in SolidWorks", "Ctrl+E", self.edit_target, "edit", "Edit in SolidWorks (Ctrl+E)")
        self.print_action = a(
            "Print in Bambu Studio", "Ctrl+P", self.print_target, "print", "Print in Bambu Studio (Ctrl+P)"
        )
        self.settings_action = a("Settings…", "Ctrl+,", self.open_settings, "settings", "Settings (Ctrl+,)")
        self.settings_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        self.clear_cache_action = a("Clear Tessellation Cache…", None, self.clear_cache, "clear_cache")
        self.reset_layout_action = a("Reset Layout", None, self.reset_layout, "layout")
        self.choose_root_action = a("Choose Repository Folder…", None, self.choose_repository_root, "folder")
        self.refresh_files_action = a("Refresh Files", "F5", self.refresh_files, "refresh")

    def _set_model_actions_enabled(self, enabled: bool) -> None:
        for act in (
            self.hide_selected_action,
            self.show_all_action,
            self.isolate_action,
            self.zoom_selection_action,
            self.section_action,
        ):
            act.setEnabled(enabled)

    def _connect_toolbar(self) -> None:
        tb = self.toolbar
        tb.open_action.triggered.connect(self.open_dialog)
        tb.fit_action.triggered.connect(self.viewport.fit_all)
        tb.front_action.triggered.connect(lambda: self.viewport.set_standard_view("front"))
        tb.top_action.triggered.connect(lambda: self.viewport.set_standard_view("top"))
        tb.right_action.triggered.connect(lambda: self.viewport.set_standard_view("right"))
        tb.iso_action.triggered.connect(lambda: self.viewport.set_standard_view("isometric"))
        tb.perspective_action.toggled.connect(self.viewport.set_projection)
        tb.insertAction(tb.front_action, self.zoom_selection_action)
        tb.insertSeparator(tb.front_action)
        tb.addSeparator()
        tb.addAction(self.section_action)
        tb.addSeparator()
        tb.addAction(self.hide_selected_action)
        tb.addAction(self.show_all_action)
        tb.addAction(self.isolate_action)
        tb.add_spacer()
        tb.addAction(self.edit_action)
        tb.addAction(self.print_action)
        tb.addSeparator()
        tb.addAction(self.settings_action)
        tb.show_text(self.edit_action)
        tb.show_text(self.print_action)
        # Side-panel toggles at the right end (VS Code / Cursor style).
        tb.addSeparator()
        tb.addAction(self.toggle_left_panel)
        tb.addAction(self.toggle_right_panel)
        self._style_panel_buttons()

    def _style_panel_buttons(self) -> None:
        """The panel icons show their own state, so their buttons skip the amber 'checked' frame."""
        c = theme.colors()
        for act in (self.toggle_left_panel, self.toggle_right_panel):
            button = self.toolbar.widgetForAction(act)
            if button is None:
                continue
            button.setObjectName(f"{act.objectName()}_button")
            button.setStyleSheet(
                f"QToolButton:checked {{ background: transparent; border: 1px solid transparent; }}"
                f"QToolButton:checked:hover, QToolButton:hover {{ background: {c.hover}; }}"
                f"QToolButton:pressed {{ background: {c.border}; }}"
            )

    def _connect_panels(self) -> None:
        tree, vp = self.tree_panel, self.viewport
        # Tree -> viewport (user actions only; the panel never re-emits programmatic changes).
        tree.nodes_selected.connect(lambda ids: vp.select(ids))
        tree.visibility_requested.connect(lambda ids, visible: vp.set_visible(ids, visible))
        tree.isolate_requested.connect(vp.isolate)
        tree.zoom_requested.connect(vp.zoom_to)
        tree.part_activated.connect(self.open_part)
        tree.nodes_clicked.connect(self._on_part_clicked)
        tree.details_requested.connect(self._on_node_details)
        # Viewport -> tree / status bar.
        vp.selection_changed.connect(self._on_selection_changed)
        vp.part_clicked.connect(lambda node_id: self._on_part_clicked([node_id] if node_id else []))
        vp.visibility_changed.connect(tree.set_hidden)
        # Section panel <-> viewport. The panel's set_state does not emit and the
        # viewport ignores an unchanged state, so the two-way link cannot loop.
        self.section_panel.state_changed.connect(self._on_section_state)
        vp.section_changed.connect(self._on_viewport_section)
        # File browser.
        self.file_browser.file_activated.connect(lambda entry: self.open_entry(entry))
        self.file_browser.file_selected.connect(self._on_file_selected)
        self.file_browser.file_clicked.connect(self._on_file_selected)
        self.file_browser.root_changed.connect(self.context.set_repository_root)
        # Vault browser (same signals, vault FileEntry objects).
        self.vault_browser.file_activated.connect(lambda entry: self.open_entry(entry))
        self.vault_browser.file_selected.connect(self._on_file_selected)
        self.vault_browser.file_clicked.connect(self._on_file_selected)
        self.vault_browser.retry_requested.connect(self._on_vault_retry)
        self.vault_browser.pick_open_requested.connect(self._on_pick_open)
        self.vault_browser.pick_cancelled.connect(self.exit_pick_mode)
        self.vault_browser.details_requested.connect(self.show_part_details)
        self._link_progress.connect(self._on_link_progress)
        self._batch_progress.connect(self._on_batch_progress)

    def _build_menus(self) -> None:
        bar = self.menuBar()
        self.file_menu = bar.addMenu("&File")
        self.file_menu.addAction(self.toolbar.open_action)
        self.recent_menu = QMenu("Open &Recent", self)
        self.file_menu.addMenu(self.recent_menu)
        self.file_menu.addSeparator()
        self.repository_menu = QMenu("&Repository Folder", self)
        self.repository_menu.setIcon(theme.icon("folder"))
        self.file_menu.addMenu(self.repository_menu)
        self.file_menu.addAction(self.refresh_files_action)
        self.file_menu.addSeparator()
        self.file_menu.addAction(self.settings_action)
        self.file_menu.addSeparator()
        self.exit_action = QAction("E&xit", self)
        self.exit_action.setShortcut(QKeySequence.StandardKey.Quit)
        self.exit_action.triggered.connect(self.close)
        self.file_menu.addAction(self.exit_action)
        self._refresh_recent_menu()
        self._refresh_repository_menu()

        self.edit_menu = bar.addMenu("&Edit")
        self.edit_menu.addAction(self.open_part_action)
        self.edit_menu.addSeparator()
        self.edit_menu.addAction(self.edit_action)
        self.edit_menu.addAction(self.print_action)
        self.edit_menu.addSeparator()
        self.edit_menu.addAction(self.clear_selection_action)

        self.view_menu = bar.addMenu("&View")
        self.view_menu.addAction(self.toolbar.fit_action)
        self.view_menu.addAction(self.zoom_selection_action)
        self.view_menu.addSeparator()
        for action in self.toolbar.view_actions():
            self.view_menu.addAction(action)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.toolbar.perspective_action)
        # View selector + Hide/Show Items: the toolbar's own actions, already bound to the
        # viewport and the settings by ViewToolbar.bind_overlays.
        self.view_menu.addAction(self.toolbar.view_selector_action)
        self.view_menu.addMenu(self.toolbar.hide_show_menu)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.hide_selected_action)
        self.view_menu.addAction(self.show_all_action)
        self.view_menu.addAction(self.isolate_action)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.section_action)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.toggle_left_panel)
        self.view_menu.addAction(self.toggle_right_panel)
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.tree_dock.toggleViewAction())
        self.view_menu.addAction(self.files_dock.toggleViewAction())
        self.view_menu.addAction(self.section_dock.toggleViewAction())
        self.view_menu.addSeparator()
        self.view_menu.addAction(self.reset_layout_action)

        self.tools_menu = bar.addMenu("&Tools")
        self.tools_menu.addAction(self.clear_cache_action)
        self.tools_menu.addSeparator()
        self.tools_menu.addAction(self.settings_action)
        self.tools_menu.aboutToShow.connect(self._update_cache_action_text)

    def _build_status_bar(self) -> None:
        status = self.statusBar()
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("status_label")
        self.repo_label = QLabel()
        self.repo_label.setObjectName("repo_label")
        self.connection_label = QLabel()
        self.connection_label.setObjectName("connection_label")
        self.connection_label.hide()  # folder mode: no server, no label
        self.reconnect_button = QPushButton("Reconnect")
        self.reconnect_button.setObjectName("reconnect_button")
        self.reconnect_button.setToolTip("Reconnect to the vault")
        self.reconnect_button.setFlat(True)
        self.reconnect_button.clicked.connect(self._on_reconnect_clicked)
        self.reconnect_button.hide()  # shown only when the vault is disconnected and the agent's pipe exists
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setMaximumWidth(220)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.hide()
        status.addWidget(self.status_label, 1)
        status.addPermanentWidget(self.progress_bar)
        status.addPermanentWidget(self.connection_label)
        status.addPermanentWidget(self.reconnect_button)
        status.addPermanentWidget(self.repo_label)

    def _restore_geometry(self) -> None:
        geometry = self.settings.value("window/geometry")
        restored = False
        if isinstance(geometry, (QByteArray, bytes)):
            restored = self.restoreGeometry(QByteArray(geometry))
        if not restored:
            self.resize(DEFAULT_SIZE)
        state = self.settings.value("window/state")
        if isinstance(state, (QByteArray, bytes)):
            self.restoreState(QByteArray(state), STATE_VERSION)
        self._show_section_dock(False)  # no section at start, even if the saved layout had the tab
        if isinstance(state, (QByteArray, bytes)):
            self.panel_toggles.load_memory(self.settings.value("window/panels"))

    def reset_layout(self) -> None:
        """Default dock layout: Assembly left; Files right, with the Section tab only while a section is on.
        Both side panels are open afterwards."""
        self.restoreState(self._default_state, STATE_VERSION)
        for dock in (self.tree_dock, self.section_dock, self.files_dock):
            dock.setFloating(False)
            dock.show()
        self._show_section_dock(self.section_action.isChecked())
        self.toolbar.show()
        self.files_dock.raise_()
        self.resizeDocks(
            [self.tree_dock, self.files_dock], [TREE_DOCK_WIDTH, RIGHT_DOCK_WIDTH], Qt.Orientation.Horizontal
        )
        self.panel_toggles.clear_memory()
        self.panel_toggles.sync()

    # ------------------------------------------------------------ side panels
    def set_panel_open(self, side: str, is_open: bool) -> None:
        """Collapse (``False``) or restore (``True``) the ``"left"`` or ``"right"`` side panel."""
        self.panel_toggles.set_open(self._panel_area(side), is_open)

    def is_panel_open(self, side: str) -> bool:
        return self.panel_toggles.is_open(self._panel_area(side))

    @staticmethod
    def _panel_area(side: str) -> Qt.DockWidgetArea:
        side = side.lower()
        if side == "left":
            return LEFT
        if side == "right":
            return RIGHT
        raise ValueError(f"side must be 'left' or 'right', not {side!r}")

    # ------------------------------------------------------------------ theme
    def apply_theme(self, name: str) -> str:
        """Apply ``name`` to the application and re-colour every icon. Returns the theme used."""
        app = QApplication.instance()
        used = theme.apply_theme(app, name) if isinstance(app, QApplication) else theme.normalize_theme(name)
        self.refresh_icons()
        return used

    def refresh_icons(self) -> None:
        self.toolbar.refresh_icons()
        self.tree_panel.refresh_icons()
        self.file_browser.refresh_icons()
        self.vault_browser.refresh_icons()
        self.repository_menu.setIcon(theme.icon("folder"))
        self._style_panel_buttons()
        self.load_dialog.refresh_style()

    # ------------------------------------------------------- view commands
    def hide_selected(self) -> None:
        self.viewport.hide(self.viewport.selected())

    def show_all(self) -> None:
        self.viewport.show_all()

    def isolate_selected(self) -> None:
        selected = self.viewport.selected()
        if selected:
            self.viewport.isolate(selected)

    def zoom_to_selection(self) -> None:
        selected = self.viewport.selected()
        if selected:
            self.viewport.zoom_to(selected)
        else:
            self.viewport.fit_all()

    def _on_section_action(self, enabled: bool) -> None:
        self.section_panel.set_section_enabled(enabled)
        self._show_section_dock(enabled)

    def _show_section_dock(self, shown: bool) -> None:
        """The Section tab exists only while the section view is on."""
        self.panel_toggles.set_available(self.section_dock, shown)

    def _on_section_state(self, state) -> None:
        self.viewport.set_section(state)
        self._sync_section_action(state)

    def _on_viewport_section(self, state) -> None:
        """Viewport -> panel / action (covers ``viewport.set_section`` called in code)."""
        self.section_panel.set_state(state)
        self._sync_section_action(state)

    def _sync_section_action(self, state) -> None:
        enabled = bool(state is not None and state.enabled)
        if self.section_action.isChecked() != enabled:
            self.section_action.blockSignals(True)
            self.section_action.setChecked(enabled)
            self.section_action.blockSignals(False)
            self._show_section_dock(enabled)

    def _on_selection_changed(self, ids: list[str]) -> None:
        self.tree_panel.select_nodes(ids)
        if ids:
            self._target_source = "part"
        self.status_label.setText(self.selection_text(ids))
        if len(ids) == 1:
            entry = self.resolve_node(ids[0])
            if entry is not None:
                self._ensure_vault_details(entry)
        self._update_target_actions()

    def _ensure_vault_details(self, entry: FileEntry) -> None:
        """Load a resolved vault part's lock / version in the background (once), then refresh the status text."""
        info = entry.vault
        repo = self.context.repository
        if info is None or info.details_loaded or not getattr(repo, "is_remote", False):
            return
        pn = info.part_number
        if pn in self._details_requested:
            return
        self._details_requested.add(pn)

        def done(_result, error) -> None:
            if error is not None:
                log.info("Vault details for %s: %s", pn, error)
                return
            if self._closing or not shiboken6.isValid(self) or self.context.repository is not repo:
                return
            self._resolved.clear()
            if self.current_model is not None:
                self.status_label.setText(self.selection_text(self.viewport.selected()))
            self._update_target_actions()

        self.context.run_in_background(lambda: repo.details(pn), done)

    def selection_text(self, ids: list[str]) -> str:
        """Status text for a selection: one part by name (plus its resolved file),
        several by count, none = model summary."""
        model = self.current_model
        if not ids or model is None:
            return self._model_summary
        if len(ids) == 1:
            node = model.node(ids[0])
            if node is not None:
                parts = split_part_name(node.name)
                text = f"Selected: {vault_label(parts.key, parts.title) if parts is not None else node.name}"
                entry = self.resolve_node(ids[0])
                if entry is not None:
                    text += f" → {self.context.relative_display(entry)}"
                return text
        return f"{plural(len(ids), 'part')} selected"

    # ------------------------------------------------------------ part linking
    def resolve_node(self, node_id: str) -> FileEntry | None:
        """The STEP file of a part: ``resolve_part(product name)``, then the instance name. Cached."""
        if node_id in self._resolved:
            return self._resolved[node_id]
        model = self.current_model
        node = model.node(node_id) if model is not None else None
        entry = None
        if node is not None:
            entry = self.context.resolve_part(node.name, node.instance_name)
        self._resolved[node_id] = entry
        return entry

    def selected_part_id(self) -> str:
        """The single selected part (viewport selection, else the tree's current part row), or ""."""
        selected = self.viewport.selected()
        if len(selected) == 1:
            return selected[0]
        if not selected:
            return self.tree_panel.current_part_id()
        return ""

    def open_selected_part(self) -> None:
        node_id = self.selected_part_id()
        if not node_id:
            self.status_label.setText("Select a single part to open its STEP file")
            return
        self.open_part(node_id)

    def open_part(self, node_id: str) -> FileEntry | None:
        """R2: resolve a part to its own STEP file, select it in Files and open it in the viewer."""
        model = self.current_model
        node = model.node(node_id) if model is not None else None
        if node is None:
            return None
        entry = self.resolve_node(node_id)
        if entry is None or (entry.path is None and entry.vault is None):
            if self.context.is_server:
                message = f"No vault part found for {node.name}"
            else:
                root = self.context.repository_root or "(no repository folder)"
                message = f"No STEP file named {node.name} in {root}"
            self.status_label.setText(message)
            self._show_info("Part file not found", message)
            return None
        self.browser.select_entry(entry.id)
        if entry.vault is not None:
            self.open_entry(entry)
        else:
            self.open_file(Path(entry.path))
        return entry

    # ------------------------------------------------------------ edit / print
    @property
    def browser(self):
        """The panel in the right dock: the Vault panel in server mode, else the Files panel."""
        return self.vault_browser if self._vault_active else self.file_browser

    def refresh_files(self) -> None:
        self.browser.refresh()

    def _on_file_selected(self, entry: FileEntry | None) -> None:
        if entry is not None:
            self._target_source = "browser"
        self._update_target_actions()

    def _on_part_clicked(self, ids: list[str]) -> None:
        """A click on a part (tree row or 3D view), even a re-click on the current selection,
        makes the model selection the Edit / Print target again."""
        if ids:
            self._target_source = "part"
            self._update_target_actions()

    def action_target(self) -> FileEntry | None:
        """The file Edit / Print act on.

        The most recent of (a) the file selected in Files and (b) the single part
        selected in the 3D view / tree (resolved to its STEP file); if that one is
        empty, the other; otherwise the file open in the viewer.
        """
        browser = self.browser.current_entry()
        part_id = self.selected_part_id() if self.current_model is not None else ""
        part = self.resolve_node(part_id) if part_id else None
        order = (part, browser) if self._target_source == "part" else (browser, part)
        for entry in order:
            if entry is not None:
                return entry
        if self.current_vault_entry is not None:
            return self.current_vault_entry
        if self.current_path is not None:
            return self.context.entry_for_path(self.current_path)
        return None

    def multi_targets(self) -> tuple[list[FileEntry], list[str]] | None:
        """``(files, names without a file)`` when several parts of the model are the Edit / Print target.

        None when they are not: fewer than two parts selected, or a file was selected in Files / Vault
        after them. The tree rows count, so a selected subassembly row means the subassembly's own
        file (its parts when it has none). Each file is listed once, however often it is used.
        """
        model = self.current_model
        selected = self.viewport.selected() if model is not None else []
        if len(selected) < 2:
            return None
        if self._target_source != "part" and self.browser.current_entry() is not None:
            return None
        rows = self.tree_panel.selected_node_ids()
        if set(self.tree_panel.current_leaf_ids()) != set(selected):
            rows = selected  # the tree's filter hides some of the selected parts
        entries: dict[str, FileEntry] = {}
        missing: list[str] = []

        def add(node) -> None:
            entry = self._entry_for_node(node.node_id)
            if entry is not None:
                entries.setdefault(entry.id, entry)
            elif node.children:
                for child in node.children:
                    add(child)
            elif node.name not in missing:
                missing.append(node.name)

        chosen = set(rows)
        for node_id in rows:
            pieces = node_id.split("/")
            if any("/".join(pieces[:n]) in chosen for n in range(1, len(pieces))):
                continue  # inside an assembly that is selected itself
            node = model.node(node_id)
            if node is not None:
                add(node)
        return list(entries.values()), missing

    def _entry_for_node(self, node_id: str) -> FileEntry | None:
        """The file of any tree node; the root is the file open in the viewer."""
        if self.current_model is not None and node_id == self.current_model.root.node_id:
            if self.current_vault_entry is not None:
                return self.current_vault_entry
            if self.current_path is not None:
                return self.context.entry_for_path(self.current_path)
        return self.resolve_node(node_id)

    def _update_target_actions(self) -> None:
        many = self.multi_targets()
        if many is not None and (len(many[0]) != 1 or many[1]):
            for act, verb in ((self.edit_action, "Edit in SolidWorks"), (self.print_action, "Print in Bambu Studio")):
                act.setEnabled(True)
                shortcut = act.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
                act.setToolTip(f"{verb}: {plural(len(many[0]), 'selected file')} ({shortcut})")
            return
        target = many[0][0] if many is not None else self.action_target()
        for act, verb in ((self.edit_action, "Edit in SolidWorks"), (self.print_action, "Print in Bambu Studio")):
            act.setEnabled(target is not None)
            shortcut = act.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            name = f": {target.name}" if target is not None else ""
            act.setToolTip(f"{verb}{name} ({shortcut})")

    def edit_target(self) -> None:
        self._launch("edit")

    def print_target(self) -> None:
        self._launch("print")

    def _launch(self, kind: str) -> None:
        many = self.multi_targets()
        if many is not None and (len(many[0]) != 1 or many[1]):
            entries, missing = many
            if not entries:
                self._report_batch(kind, 0, [], missing)
            elif kind == "edit":
                self._edit_many(entries, missing)
            else:
                self._print_many(entries, missing)
            return
        self._launch_entry(kind, many[0][0] if many is not None else self.action_target())

    def _launch_entry(self, kind: str, entry: FileEntry | None, *, from_pick: bool = False) -> None:
        verb = "edit" if kind == "edit" else "print"
        if entry is None:
            self.status_label.setText(f"Nothing to {verb}: select a file in Files or a part in the model")
            return
        if kind == "edit":
            # A vault part (a vault entry, or a local file whose name is a part number) is opened
            # by the add-in from the vault; its STEP is never imported into SolidWorks.
            part = self.vault_part_of(entry, self._categories())
            if part is not None:
                self.edit_via_addin(*part, from_pick=from_pick)
                return
        elif entry.vault is not None:
            self._print_vault(entry)
            return
        try:
            if kind == "edit":
                # Never blocks: the outcome arrives through context.edit_finished
                # (_on_edit_finished), possibly before open_in_editor returns. A worker
                # can finish before its queued signal is delivered, so "not reported
                # yet" is the right test here, not future.done().
                reported = self._edits_reported
                self.context.open_in_editor(entry)
                if self._edits_reported == reported:
                    self.status_label.setText(f"Opening {entry.name} in SolidWorks…")
                return
        except EditorNotConfigured as exc:
            self._not_configured(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - show any (synchronous) launcher failure to the user
            self._launch_failed(verb, entry.name, exc)
            return
        self._send_to_printer(entry)

    def _categories(self) -> tuple[str, ...]:
        known = getattr(self.context.repository, "known_categories", None)
        return known() if known is not None else DEFAULT_CATEGORIES

    # -------------------------------------------------- edit / print several parts
    def _edit_many(self, entries: list[FileEntry], missing: list[str]) -> None:
        """Open every entry in SolidWorks, one after the other, on a worker thread.

        Vault parts go through the add-in (never as an imported STEP), like a single Edit; the
        other files are loaded into the same SolidWorks.
        """
        if self._link_busy:
            self.status_label.setText("Already waiting for SolidWorks…")
            return
        parts: list[tuple[str, int | None]] = []
        files: list[FileEntry] = []
        for entry in entries:
            part = self.vault_part_of(entry, self._categories())
            if part is None:
                files.append(entry)
            elif part not in parts:
                parts.append(part)
        self._link_busy = True
        self._link_token += 1
        token, total = self._link_token, len(parts) + len(files)
        context, cancelled = self.context, self._link_cancel.is_set
        self.status_label.setText(f"Opening {plural(total, 'file')} in SolidWorks…")

        def report(index: int, name: str) -> None:
            try:
                self._batch_progress.emit(token, f"Opening {name} in SolidWorks… ({index + 1} of {total})")
            except RuntimeError:  # the window was deleted meanwhile
                pass

        def work() -> tuple[int, list[tuple[str, str]]]:
            opened = 0
            failed: list[tuple[str, str]] = []
            if parts:
                result = context.open_many_via_addin(
                    parts, on_part=report, cancelled=cancelled,
                    on_progress=lambda seconds: self._emit_link_progress(token, seconds),
                )
                opened += len(result.opened)
                failed += result.failed
            if files:
                outcome = context.open_many_in_editor(
                    files, on_file=lambda i, entry: report(len(parts) + i, entry.name), cancelled=cancelled
                )
                for entry, _result, error in outcome:
                    if error is None:
                        opened += 1
                    else:
                        failed.append((entry.name, str(error) or type(error).__name__))
            return opened, failed

        def done(result, error) -> None:
            if token != self._link_token or self._closing or not shiboken6.isValid(self):
                return
            self._link_busy = False
            if isinstance(error, AddinWaitCancelled):
                return
            if isinstance(error, EditorNotConfigured):
                self._not_configured(str(error))
                return
            if error is not None:
                self._launch_failed("edit", plural(total, "file"), error)
                return
            self._report_batch("edit", *result, missing)

        context.run_in_background(work, done)

    @Slot(int, str)
    def _on_batch_progress(self, token: int, text: str) -> None:
        if token == self._link_token and self._link_busy and not self._closing:
            self.status_label.setText(text)

    def _print_many(self, entries: list[FileEntry], missing: list[str]) -> None:
        """Send every entry to Bambu Studio in one go; vault parts are downloaded first (background)."""
        if all(entry.vault is None for entry in entries):
            self._send_many_to_printer(entries, [], missing)
            return
        repo = self.context.repository
        if not getattr(repo, "is_remote", False):
            self._launch_failed("print", plural(len(entries), "file"), "not connected to the vault")
            return
        self.status_label.setText(f"Downloading {plural(len(entries), 'file')} for Bambu Studio…")

        def work() -> tuple[list[FileEntry], list[tuple[str, str]]]:
            ready: list[FileEntry] = []
            failed: list[tuple[str, str]] = []
            for entry in entries:
                try:
                    path = repo.fetch(entry.id) if entry.vault is not None else entry.path
                    ready.append(dataclasses.replace(entry, path=Path(path)))
                except Exception as exc:  # noqa: BLE001 - one part without a STEP must not stop the others
                    failed.append((entry.name, str(getattr(exc, "message", None) or exc)))
            return ready, failed

        def done(result, error) -> None:
            if self._closing or not shiboken6.isValid(self):
                return
            if error is not None:
                self._launch_failed("print", plural(len(entries), "file"), error)
                return
            self._send_many_to_printer(*result, missing)

        self.context.run_in_background(work, done)

    def _send_many_to_printer(
        self, entries: list[FileEntry], failed: list[tuple[str, str]], missing: list[str]
    ) -> None:
        result = None
        if entries:
            try:
                printer = self.context.printer()
                send_many = getattr(printer, "send_many", None)
                if send_many is not None:
                    result = send_many(entries)
                else:
                    for entry in entries:
                        result = printer.send(entry)
            except PrinterNotConfigured as exc:
                self._not_configured(str(exc))
                return
            except Exception as exc:  # noqa: BLE001 - show any (synchronous) launcher failure to the user
                self._launch_failed("print", plural(len(entries), "file"), exc)
                return
        self._report_batch("print", len(entries), failed, missing)
        if getattr(result, "show_single_instance_hint", False) and self.show_error_dialogs:
            show_bambu_single_instance_hint(self, self.context)

    def _report_batch(self, kind: str, opened: int, failed: list[tuple[str, str]], missing: list[str]) -> None:
        """Status text of a multi-part Edit / Print, plus one box that names every part left out."""
        app = "SolidWorks" if kind == "edit" else "Bambu Studio"
        text = f"Opened {plural(opened, 'file')} in {app}"
        left_out = len(failed) + len(missing)
        if not left_out:
            self.status_label.setText(text)
            return
        self.status_label.setText(f"{text}; {left_out} not opened")
        lines = [f"{name}: {why}" for name, why in failed]
        where = "the vault" if self.context.is_server else "the repository folder"
        lines += [f"{name}: no file with this name in {where}" for name in missing]
        self._show_info(f"{left_out} not opened", f"{text}. Not opened:\n\n" + "\n".join(lines))

    # ------------------------------------------------------------- part details
    def _on_node_details(self, node_id: str) -> None:
        entry = self._entry_for_node(node_id)
        if entry is not None:
            self.show_part_details(entry)
            return
        node = self.current_model.node(node_id) if self.current_model is not None else None
        message = f"No file found for {node.name if node is not None else node_id}"
        self.status_label.setText(message)
        self._show_info("Part Details", message)

    def show_part_details(self, entry: FileEntry) -> PartDetailsDialog:
        """The details window of a part (non-modal): name, lock, versions."""
        repo = self.context.repository if getattr(self.context.repository, "is_remote", False) else None
        dialog = PartDetailsDialog(entry, repo, self.context.run_in_background, self)

        def open_in_viewer(chosen: FileEntry) -> None:
            dialog.close()
            self.open_entry(chosen)

        def edit(chosen: FileEntry) -> None:
            dialog.close()
            self._launch_entry("edit", chosen, from_pick=self._pick_active)

        dialog.open_requested.connect(open_in_viewer)
        dialog.edit_requested.connect(edit)
        dialog.show()
        return dialog

    @staticmethod
    def vault_part_of(entry: FileEntry, categories: tuple[str, ...] = DEFAULT_CATEGORIES,
                      ) -> tuple[str, int | None] | None:
        """``(part key, version or None)`` when Edit must go through the add-in, else None.

        A vault entry always; a local file when its name is a part file name (strict rule, see
        ``part_number_from_name``). The version is only sent when it is older than the latest
        (``history_version``). A local file's latest is unknown here, so it sends a version only
        for an explicit ``@v<N>`` copy of an older version.
        """
        if entry.vault is not None:
            info = entry.vault
            return info.part_number, history_version(info.version, info.latest_version, entry.id)
        name = Path(entry.path).name if entry.path is not None else str(entry.name)
        if Path(name).suffix.lower() in PART_FILE_SUFFIXES:
            name = Path(name).stem
        parsed = part_number_from_name(name, categories)
        if parsed is None:
            return None
        key, version = parsed
        return key, history_version(version, None, name)

    # ------------------------------------------------------------ add-in link (Phase 9)
    def edit_via_addin(self, part_number: str, version: int | None = None, *, from_pick: bool = False) -> bool:
        """Ask the add-in to open ``part_number`` in SolidWorks, on a worker thread (never blocks).

        Status bar: "Opening <pn> in SolidWorks…", "Waiting for SolidWorks… <n> s", or the
        error text as is. False when a request is already running.
        """
        if self._link_busy:
            self.status_label.setText("Already waiting for SolidWorks…")
            return False
        self._link_busy = True
        self._link_token += 1
        token = self._link_token
        cancel = self._link_cancel
        context = self.context
        if from_pick:
            self.vault_browser.set_pick_busy(True)
        self.status_label.setText(f"Opening {part_number} in SolidWorks…")

        def work() -> str:
            return context.open_in_solidworks_via_addin(
                part_number,
                version,
                on_progress=lambda seconds: self._emit_link_progress(token, seconds),
                cancelled=cancel.is_set,
            )

        def done(result, error) -> None:
            if token != self._link_token or self._closing or not shiboken6.isValid(self):
                return
            self._link_busy = False
            if from_pick:
                self.vault_browser.set_pick_busy(False)
            if error is None:
                if from_pick:
                    self.exit_pick_mode()
                self.status_label.setText(str(result) or f"Opening {part_number} in SolidWorks…")
                return
            if isinstance(error, AddinWaitCancelled):
                return
            if isinstance(error, EditorNotConfigured):
                self._not_configured(str(error))
                return
            message = str(error) or type(error).__name__
            self.status_label.setText(message)
            if self.show_error_dialogs:
                QMessageBox.critical(self, f"{APP_NAME} — edit failed", message)

        context.run_in_background(work, done)
        return True

    def _emit_link_progress(self, token: int, seconds: int) -> None:
        try:
            self._link_progress.emit(token, seconds)  # worker thread: queued to the GUI thread
        except RuntimeError:  # the window was deleted meanwhile
            pass

    @Slot(int, int)
    def _on_link_progress(self, token: int, seconds_left: int) -> None:
        if token == self._link_token and self._link_busy and not self._closing:
            self.status_label.setText(f"Waiting for SolidWorks… {seconds_left} s")

    def bring_to_front(self) -> None:
        """Show the window above the others (restores it when minimised)."""
        if self.isMinimized():
            self.setWindowState((self.windowState() & ~Qt.WindowState.WindowMinimized) | Qt.WindowState.WindowActive)
        self.show()
        self.raise_()
        self.activateWindow()
        if QGuiApplication.platformName() == "windows":
            win32_util.bring_window_to_front(int(self.winId()))

    def _link_unavailable(self, message: str) -> None:
        self.status_label.setText(message)
        self._show_info("Vault", message)

    def enter_pick_mode(self, project: str = "") -> None:
        """Front + pick mode in the Vault panel (``project``: show that project). The add-in's File > Open."""
        self.bring_to_front()
        message = self.context.use_server_for_session()
        if message:
            self._link_unavailable(message)
            return
        self._pick_active = True
        self.set_panel_open("right", True)
        self.files_dock.show()
        self.files_dock.raise_()
        self.vault_browser.set_pick_mode(True, project)
        self.status_label.setText("Choose a part or assembly, then press Open in SolidWorks")

    def exit_pick_mode(self) -> None:
        self._pick_active = False
        self.vault_browser.set_pick_mode(False)

    def _on_pick_open(self, part_number: str, version) -> None:
        self.edit_via_addin(part_number, version, from_pick=True)

    def select_part(self, part_number: str, version: int | None = None) -> None:
        """Front, select ``part_number`` in the Vault panel and load its STEP (that version when given)."""
        self.bring_to_front()
        message = self.context.use_server_for_session()
        if message:
            self._link_unavailable(message)
            return
        repo = self.context.repository
        self._select_token += 1
        token = self._select_token
        key = part_number if version is None else f"{part_number}@{version}"
        label = part_number if version is None else f"{part_number} version {format_version(version)}"
        self.status_label.setText(f"Looking up {label}…")

        def done(entry, error) -> None:
            if (
                token != self._select_token
                or self._closing
                or not shiboken6.isValid(self)
                or repo is not self.context.repository
            ):
                return
            if error is not None:
                message = str(getattr(error, "message", None) or error)
                self.status_label.setText(message)
                self.vault_browser.show_error(message)
                return
            info = entry.vault
            folder = ""
            if info is not None and info.project:
                folder = f"{info.project}/{info.subassembly}" if info.subassembly else info.project
            if folder:
                self.vault_browser.reveal_part(folder, part_number)
            self.open_entry(entry)

        self.context.run_in_background(lambda: repo.entry(key), done)

    def _send_to_printer(self, entry: FileEntry) -> None:
        """Hand ``entry`` (with a local path) to Bambu Studio. GUI thread."""
        try:
            result = self.context.printer().send(entry)
        except PrinterNotConfigured as exc:
            self._not_configured(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - show any (synchronous) launcher failure to the user
            self._launch_failed("print", entry.name, exc)
            return
        self.status_label.setText(f"Opened {entry.name} in Bambu Studio")
        if getattr(result, "show_single_instance_hint", False) and self.show_error_dialogs:
            show_bambu_single_instance_hint(self, self.context)

    def _print_vault(self, entry: FileEntry) -> None:
        """Fetch the STEP in the background, then print the cached file (launcher call on the GUI thread)."""
        repo = self.context.repository
        if not getattr(repo, "is_remote", False):
            self._launch_failed("print", entry.name, "not connected to the vault")
            return
        self.status_label.setText(f"Downloading {entry.name} for Bambu Studio…")

        def done(path, error) -> None:
            if self._closing or not shiboken6.isValid(self):
                return
            if error is not None:
                self._launch_failed("print", entry.name, error)
                return
            self._send_to_printer(dataclasses.replace(entry, path=Path(path)))

        self.context.run_in_background(lambda: repo.fetch(entry.id), done)

    def _launch_failed(self, verb: str, name: str, exc: object) -> None:
        message = f"Could not {verb} {name}: {exc}"
        self.status_label.setText(f"Error: {message}")
        if self.show_error_dialogs:
            QMessageBox.critical(self, f"{APP_NAME} — {verb} failed", message)

    def _on_edit_finished(self, entry, result, error) -> None:
        """Outcome of ``context.open_in_editor`` (always on the GUI thread)."""
        self._edits_reported += 1
        if self._closing or not shiboken6.isValid(self):
            return  # finished after the window closed: nothing to show
        name = getattr(entry, "name", str(entry))
        if error is not None:
            self._launch_failed("edit", name, error)
            return
        reused = " (running instance)" if getattr(result, "reused", False) else ""
        self.status_label.setText(f"Opened {name} in SolidWorks{reused}")

    def _not_configured(self, message: str) -> None:
        self.status_label.setText(message)
        if not self.show_error_dialogs:
            return
        if self._ask_open_settings(message):
            self.open_settings()

    def _ask_open_settings(self, message: str) -> bool:
        """Modal box with the not-configured message; True when "Open Settings…" was clicked."""
        box = QMessageBox(QMessageBox.Icon.Warning, f"{APP_NAME} — not configured", message, parent=self)
        settings_button = box.addButton("Open Settings…", QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.setDefaultButton(settings_button)
        box.exec()
        return box.clickedButton() is settings_button

    # ---------------------------------------------------------------- settings
    def open_settings(self) -> None:
        dialog = SettingsDialog(self.context.settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.apply_settings(dialog.settings())

    def apply_settings(self, new) -> set[str]:
        """Adopt edited Settings: saved; repository / cache rebuilt and theme applied when they changed."""
        changed = self.context.apply_settings(new)
        if "theme" in changed:
            self.apply_theme(new.theme)
        self._resolved.clear()
        self._update_target_actions()
        if changed:
            self.status_label.setText("Settings saved")
        return changed

    def choose_repository_root(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Choose repository folder", self.context.repository_root or ""
        )
        if folder:
            self.context.set_repository_root(folder)

    def _on_repository_changed(self, repo) -> None:
        self._resolved.clear()
        self._details_requested.clear()
        root = self.context.repository_root
        if self.context.is_server:
            self._show_vault(repo)
        elif repo is None:
            self._show_files()
            self.file_browser.set_repository(None, root_text=root or "(no repository folder)")
            self.file_browser.set_message(
                f"{self.context.repository_message}\n\nChoose the folder that contains your STEP files."
            )
            self.repo_label.setText("No repository")
        else:
            self._show_files()
            self.file_browser.set_message("")
            self.file_browser.set_repository(repo)
            self.repo_label.setText(f"Repository: {getattr(repo, 'root', root)}")
        self.repo_label.setToolTip("" if self.context.is_server else root)
        self.repo_label.setVisible(not self.context.is_server)  # the server's address is not shown
        self._refresh_repository_menu()
        if self.current_model is not None:
            self.status_label.setText(self.selection_text(self.viewport.selected()))
        self._update_target_actions()

    def _show_files(self) -> None:
        """Folder mode: the Files panel in the dock, no connection label, no thumbnail thread."""
        if self._vault_active or self.files_dock.widget() is not self.file_browser:
            self._vault_active = False
            self._stop_thumbnails()
            self.vault_browser.set_repository(None)
            self.files_dock.setWidget(self.file_browser)
            self.file_browser.show()
            self.files_dock.setWindowTitle("Files")
        self.connection_label.hide()
        self._refresh_agent_widgets()

    def _show_vault(self, repo) -> None:
        """Server mode: the Vault panel in the dock, the connection label in the status bar."""
        if self.files_dock.widget() is not self.vault_browser:
            self.files_dock.setWidget(self.vault_browser)
            self.vault_browser.show()
        self._vault_active = True
        self.files_dock.setWindowTitle("Vault")
        self._stop_thumbnails()
        self.connection_label.show()
        self.connection_label.setStyleSheet("")
        self._refresh_agent_widgets()
        if repo is None:
            self.vault_browser.set_repository(None)
            self.vault_browser.show_error(self.context.repository_message)
            self.connection_label.setText("Vault: no server")
            return
        self._thumbnails = ThumbnailService(
            ThumbnailCache(self.context.vault_cache_dir / "thumbs"), tess_cache=self.context.cache, parent=self
        )
        self.vault_browser.set_repository(repo, self._thumbnails)
        self.connection_label.setText("Vault: connecting…")
        self.context.check_connection()

    def _stop_thumbnails(self) -> None:
        service, self._thumbnails = self._thumbnails, None
        if service is not None:
            service.stop()  # ends after the item in progress; the old thread never blocks the GUI
            service.deleteLater()

    def _on_connection_changed(self, state: ConnectionState) -> None:
        if self._closing or not self._vault_active:
            return
        self.connection_label.setText(state.short_text)
        self.connection_label.setStyleSheet("" if state.connected else "color: #d9534f;")
        url = self.context.server_url
        self.connection_label.setToolTip(url if state.connected else f"{state.text}\n{url}")
        if state.connected:
            if self.vault_browser.error_text():
                self.vault_browser.refresh()  # it failed before the connection came back
        else:
            # A Reconnect that just failed explains why; the connection text stays in the label and the panel.
            self.status_label.setText(self._agent_error or state.short_text)
            self.vault_browser.show_error(state.text)
        self._agent_error = ""
        self._refresh_agent_widgets()

    def _refresh_agent_widgets(self, _state: object = None) -> None:
        """Reconnect button: only in vault mode, while the agent runs and the vault is disconnected."""
        if self._closing:
            return
        context = self.context
        down = any(s is not None and not s.connected for s in (context.agent_state, context.connection))
        self.reconnect_button.setVisible(
            self._vault_active and context.agent_present and (down or context.agent_busy)
        )
        self.reconnect_button.setEnabled(not context.agent_busy)

    def _on_reconnect_clicked(self) -> None:
        if not self.context.reconnect_agent():
            return
        self._agent_error = ""
        self.reconnect_button.setEnabled(False)
        self.status_label.setText("Reconnecting to the vault…")
        self.connection_label.setText("Vault: connecting…")
        self.connection_label.setStyleSheet("")

    def _on_agent_reconnect_finished(self, state: object, error: object) -> None:
        if self._closing:
            return
        self._agent_error = f"Tailscale: {error}" if error else ""
        if error:
            self.status_label.setText(self._agent_error)
        self._refresh_agent_widgets()

    def _on_vault_retry(self) -> None:
        self.connection_label.setText("Vault: connecting…")
        self.connection_label.setStyleSheet("")
        self.context.check_connection()

    def _refresh_repository_menu(self) -> None:
        menu = self.repository_menu
        menu.clear()
        menu.addAction(self.choose_root_action)
        roots = self.context.recent_roots()
        if roots:
            menu.addSeparator()
            current = self.context.repository_root
            for root in roots:
                act = menu.addAction(root)
                act.setCheckable(True)
                act.setChecked(Path(root) == Path(current) if current else False)
                act.triggered.connect(lambda _checked=False, r=root: self.context.set_repository_root(r))

    # ------------------------------------------------------------------- cache
    def _update_cache_action_text(self) -> None:
        if self.context.cache is None:
            self.clear_cache_action.setText("Clear Tessellation Cache (no cache)")
            self.clear_cache_action.setEnabled(False)
            return
        self.clear_cache_action.setEnabled(True)
        size = human_size(self.context.cache_size())
        self.clear_cache_action.setText(f"Clear Tessellation Cache ({size})…")

    def clear_cache(self) -> None:
        cache = self.context.cache
        if cache is None:
            self.status_label.setText("No tessellation cache is configured")
            return
        size = human_size(self.context.cache_size())
        if not self._confirm(
            "Clear tessellation cache",
            f"Delete {size} of cached geometry in\n{cache.cache_dir}?\n\n"
            "Files load more slowly the next time they are opened.",
        ):
            return
        try:
            self.context.clear_cache()
        except OSError as exc:
            self._report_error(f"Could not clear the cache: {exc}", load_error=False)
            return
        self.status_label.setText(f"Tessellation cache cleared ({size} freed)")

    def _confirm(self, title: str, text: str) -> bool:
        """Yes/No question; always True when dialogs are off (``--smoke``)."""
        if not self.show_error_dialogs:
            return True
        answer = QMessageBox.question(self, f"{APP_NAME} — {title}", text)
        return answer == QMessageBox.StandardButton.Yes

    def _show_info(self, title: str, text: str) -> None:
        """Non-modal information box (skipped when dialogs are off)."""
        if not self.show_error_dialogs:
            return
        if self._info_box is not None:
            self._info_box.close()
        box = QMessageBox(QMessageBox.Icon.Information, f"{APP_NAME} — {title}", text, parent=self)
        box.setModal(False)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.finished.connect(lambda _r: setattr(self, "_info_box", None))
        box.show()
        self._info_box = box

    # ---------------------------------------------------------------- recents
    def recent_files(self) -> list[str]:
        value = self.settings.value("recent_files", [])
        if isinstance(value, str):
            value = [value]
        return [str(v) for v in (value or [])]

    def _add_recent(self, path: Path) -> None:
        entry = str(Path(path).resolve())
        files = [f for f in self.recent_files() if f.lower() != entry.lower()]
        files.insert(0, entry)
        self.settings.setValue("recent_files", files[:MAX_RECENT])
        self._refresh_recent_menu()

    def _refresh_recent_menu(self) -> None:
        self.recent_menu.clear()
        files = self.recent_files()
        for f in files:
            action = self.recent_menu.addAction(f)
            action.triggered.connect(lambda _checked=False, p=f: self.open_file(Path(p)))
        if files:
            self.recent_menu.addSeparator()
            self.recent_menu.addAction("Clear List", self._clear_recent)
        self.recent_menu.setEnabled(bool(files))

    def _clear_recent(self) -> None:
        self.settings.setValue("recent_files", [])
        self._refresh_recent_menu()

    # ---------------------------------------------------------------- loading
    def open_dialog(self) -> None:
        if self.current_path:
            start = str(self.current_path.parent)
        else:
            start = self.context.repository_root if self.context.repository is not None else ""
        filename, _ = QFileDialog.getOpenFileName(self, "Open STEP file", start, STEP_FILTER)
        if filename:
            self.open_file(Path(filename))

    def open_entry(self, entry: FileEntry) -> None:
        """Open a repository entry (fetches it to a local path first).

        A vault entry is downloaded by a background job (never on the GUI thread, never inside a
        load thread, so closing the window never waits for a download); the cached file is then
        loaded like a local one with the entry attached. Opening anything else meanwhile drops
        a late download result.
        """
        repo = self.context.repository
        if entry.vault is not None:
            if not getattr(repo, "is_remote", False):
                self._report_error(f"Cannot open {entry.name}: not connected to the vault")
                return
            self._download_and_open(repo, entry)
            return
        path = entry.path
        if repo is not None:
            try:
                path = repo.fetch(entry.id)
            except (OSError, ValueError) as exc:
                if path is None:
                    self._report_error(f"Cannot open {entry.name}: {exc}")
                    return
        if path is None:
            self._report_error(f"Cannot open {entry.name}: no local file")
            return
        self.open_file(Path(path))

    def _download_and_open(self, repo, entry: FileEntry) -> None:
        self._open_token += 1
        token = self._open_token
        self.status_label.setText(f"Downloading {entry.name}…")

        def done(path, error) -> None:
            if token != self._open_token or self._closing or not shiboken6.isValid(self):
                return  # superseded by another open, or the window is closing
            if error is not None:
                self._report_error(str(getattr(error, "message", None) or error))
                return
            self._start_load(Path(path), entry=entry)

        self.context.run_in_background(lambda: repo.fetch(entry.id), done)

    def is_loading(self) -> bool:
        return self._worker is not None

    def open_file(self, path: Path) -> None:
        """Load ``path`` on a worker thread (through the tessellation cache); display it when done.

        Recent files: a path is added to the recent list only after it loaded
        successfully (failed loads are not recorded). If another ``open_file``
        starts before this one finishes, this load is superseded: it runs to
        completion in the background, but its result (success or failure) is
        discarded and it is neither displayed nor recorded.

        A directory is rejected immediately ("… is a folder, not a STEP file");
        ``load_failed`` is emitted and no load starts.
        """
        path = Path(path)
        if path.is_dir():
            self._report_error(f"{path.name or path} is a folder, not a STEP file")
            return
        self._start_load(path)

    def _start_load(self, path: Path, *, entry: FileEntry | None = None) -> None:
        self._open_token += 1
        if self._worker is not None:
            # Let the previous load finish in the background; its result is ignored.
            self._detach_worker(self._worker)
        worker = LoadWorker(path, cache=self.context.cache)
        worker.entry = entry  # the vault entry being opened (None for local files)
        label = path.name
        # Bound methods of this (GUI-thread) QObject => queued connections, so the
        # slots run in the GUI thread. self.sender() identifies the worker.
        worker.progress.connect(self._on_progress)
        worker.finished.connect(self._on_finished)
        worker.failed.connect(self._on_failed)
        worker.thread_handle.finished.connect(self._reap)
        self._worker = worker
        # A section set in code while this load runs is kept (see _on_finished).
        self._section_at_load_start = self.viewport.section()
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.status_label.setText(f"Loading {label}…")
        if self.load_dialog_enabled():
            self.load_dialog.start(label)  # appears only if still loading after its delay
        else:
            self.load_dialog.cancel()
        worker.start()

    def load_dialog_enabled(self) -> bool:
        """The loading pop-up is used unless turned off (``show_load_dialog``) or dialogs are
        off altogether (``show_error_dialogs = False``: ``--smoke``, screenshots)."""
        return bool(self.show_load_dialog and self.show_error_dialogs)

    def _detach_worker(self, worker: LoadWorker) -> None:
        self._old_workers.append(worker)
        self._worker = None

    def _reap(self) -> None:
        thread = self.sender()
        self._old_workers = [w for w in self._old_workers if w.thread_handle is not thread]

    def _on_progress(self, value: int, text: str) -> None:
        if self._closing or self.sender() is not self._worker:
            return
        self.progress_bar.setValue(value)
        self.status_label.setText(text)
        self.load_dialog.set_progress(value, text)

    def _on_finished(self, model) -> None:
        worker = self.sender()
        if self._closing or worker is None or worker is not self._worker:
            return
        self._detach_worker(worker)
        self.progress_bar.hide()
        self.load_dialog.finish()
        self.current_model = model
        self.current_path = model.source
        entry = getattr(worker, "entry", None)
        self.current_vault_entry = entry if entry is not None and entry.vault is not None else None
        self._resolved.clear()
        # Reset selection/visibility/section for the new model before displaying it.
        # Exception: a section set (in code) after this load started is honoured.
        pending = self.viewport.section()
        keep = pending is not None and pending is not getattr(self, "_section_at_load_start", None)
        if not keep:
            self.viewport.set_section(None)
        self.section_panel.set_bounds(model.bounds)
        self.section_panel.set_state(pending if keep else None)
        self._sync_section_action(pending if keep else None)
        self.tree_panel.set_model(model)
        self.viewport.display_model(model)
        self.viewport.fit_all()
        self._set_model_actions_enabled(True)
        name = self._vault_title(self.current_vault_entry) or model.source.name
        self.setWindowTitle(f"{APP_NAME} — {name}")
        cached = " (cached)" if getattr(model, "from_cache", False) else ""
        self._model_summary = f"{name} — {plural(model.part_count, 'part')}{cached}"
        vault = self.current_vault_entry.vault if self.current_vault_entry is not None else None
        if vault is not None and self._is_older_version(vault) and vault.kind == "assembly":
            self._model_summary += " — children shown at their current versions"
        self.status_label.setText(self._model_summary)
        # Vault downloads are not recorded: their cache paths are not meant to be reopened as plain files.
        if self.current_vault_entry is None:
            self._add_recent(model.source)
        self._update_target_actions()
        self.model_loaded.emit(model)

    @staticmethod
    def _is_older_version(vault) -> bool:
        return vault.version is not None and vault.latest_version is not None and vault.version < vault.latest_version

    def _vault_title(self, entry: FileEntry | None) -> str:
        """``GB4-MEC-0001  Demo block  \u00b7 0002 (older version)`` for a vault part, else ""."""
        vault = entry.vault if entry is not None else None
        if vault is None:
            return ""
        version = vault.version if vault.version is not None else vault.latest_version
        text = vault_label(vault.part_number, vault.description, version)
        return f"{text} (older version)" if self._is_older_version(vault) else text

    def _on_failed(self, message: str) -> None:
        worker = self.sender()
        if self._closing or worker is None or worker is not self._worker:
            return
        self._detach_worker(worker)
        self.progress_bar.hide()
        # When the loading pop-up is on screen it shows the error for a moment and closes;
        # otherwise (fast failure, or the user hid it) the usual error box is used.
        shown_in_dialog = self.load_dialog.fail(message)
        self._report_error(message, dialog=not shown_in_dialog)

    def _report_error(self, message: str, *, load_error: bool = True, dialog: bool = True) -> None:
        self.status_label.setText(f"Error: {message}")
        if self.show_error_dialogs and dialog and not self._closing:  # no boxes from a closed window
            title = "open failed" if load_error else "error"
            QMessageBox.critical(self, f"{APP_NAME} — {title}", message)
        if load_error:
            self.load_failed.emit(message)

    # ---------------------------------------------------------- drag and drop
    @staticmethod
    def _dropped_step(event) -> Path | None:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return None
        for url in mime.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if is_step_path(path):
                    return path
        return None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if self._dropped_step(event) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self._dropped_step(event) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        path = self._dropped_step(event)
        if path is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.open_file(path)

    # ------------------------------------------------------------------ close
    def wait_for_workers(self, msecs: int | None = 30000) -> None:
        """Wait for every load thread (``None`` = no time limit)."""
        for worker in [w for w in (self._worker, *self._old_workers) if w is not None]:
            worker.wait(msecs)

    def cancel_workers(self) -> None:
        """Ask every running load to stop at its next progress report."""
        for worker in [w for w in (self._worker, *self._old_workers) if w is not None]:
            worker.cancel()

    def save_window_state(self) -> None:
        self.settings.setValue("window/geometry", self.saveGeometry())
        self.settings.setValue("window/state", self.saveState(STATE_VERSION))
        self.settings.setValue("window/panels", self.panel_toggles.save_memory())
        self.settings.sync()

    def showEvent(self, event) -> None:  # noqa: N802
        self._closing = False  # a closed window that is shown again works normally
        super().showEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # From here on, results that are still queued (a load finishing or failing, an
        # edit completing) are dropped: no UI updates and no modal boxes during teardown.
        self._closing = True
        self._link_cancel.set()  # a wait for SolidWorks ends at its next poll (the thread is a daemon)
        self.context.shutdown_agent()  # goodbye to the session agent (bounded wait)
        if self._worker is not None:
            self._detach_worker(self._worker)
        self.save_window_state()
        self.load_dialog.cancel()
        # The thumbnail thread ends after its current item; waiting is bounded, never a long download.
        if self._thumbnails is not None:
            self._thumbnails.shutdown(THUMBNAIL_STOP_WAIT_MS)
        self.context.close_background()
        # Loads are cancelled at their next progress report; a STEP read or transfer
        # already inside OCCT cannot be interrupted, so wait for it without a limit:
        # a QThread destroyed while running aborts the process at exit.
        self.cancel_workers()
        self.wait_for_workers(None)
        if self._info_box is not None:
            self._info_box.close()
        super().closeEvent(event)
