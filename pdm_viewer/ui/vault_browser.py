"""Vault browser panel: project / subassembly tree, part list with thumbnails, version list.

Takes the Files panel's place in the right dock when the files come from the vault server.
The panel never touches the network on the GUI thread: every repository call that can do
I/O runs through ``run_in_background(fn, on_done)`` (``AppContext.run_in_background``), and
``on_done(result, error)`` runs on the GUI thread. Answers that arrive after the repository
changed or the panel was refreshed are dropped (``_epoch``).

Signals mirror :class:`~pdm_viewer.ui.file_browser.FileBrowserPanel`: ``file_activated``,
``file_selected`` and ``file_clicked`` carry vault ``FileEntry`` objects, so the main
window's Edit / Print target logic works unchanged.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import shiboken6
from PySide6.QtCore import QEvent, QModelIndex, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QKeyEvent, QPainter, QPen, QPixmap, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.link.addin import history_version
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.repository.vault_api import (
    NotConnected,
    NotRegistered,
    ServerError,
    Unreachable,
    VersionInfo,
    format_version,
    parse_timestamp,
)
from pdm_viewer.ui import theme

log = logging.getLogger(__name__)

ENTRY_ROLE = Qt.ItemDataRole.UserRole
"""Item data role holding the item's FileEntry (folders in the tree, parts in the list)."""
VERSION_ROLE = Qt.ItemDataRole.UserRole + 1
"""Item data role holding a ``VersionInfo`` (version rows)."""

TRUNCATED_TEXT = (
    "This project has 50 or more parts; the server lists only the first 50, so this list may be incomplete."
)
PART_COLUMNS = ("Name", "Version", "Lock")
COL_NAME, COL_VERSION, COL_LOCK = range(3)
VERSION_COLUMNS = ("Version", "Date", "Author", "Comment")
ICON_HEIGHTS = 3  # icon edge = this many text lines high (DPI friendly: no fixed pixel size)
ROW_PADDING = 6  # row height = icon edge + this

GLOBAL_ERRORS = (NotConnected, NotRegistered, Unreachable, ServerError)
"""Failures that affect every request: they fill the panel banner. Others mark one row."""

PICK_TEXT = "Choose a part or assembly, then press Open in SolidWorks"

Runner = Callable[[Callable[[], Any], Callable[[Any, Any], None]], None]


def error_text(exc: object) -> str:
    """The readable text of a failure (``VaultError.message`` when there is one)."""
    return str(getattr(exc, "message", None) or exc or type(exc).__name__)


def local_time_text(created_at: str) -> str:
    """``2026-12-04T23:00:34`` (UTC) -> local ``2026-12-05 00:00``; the raw text if it cannot be parsed."""
    try:
        return parse_timestamp(created_at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return created_at


def version_text(entry: FileEntry) -> str:
    info = entry.vault
    if info is None:
        return ""
    if not info.details_loaded:
        return "…"
    return format_version(info.latest_version) if info.latest_version is not None else "no version"


def version_row_text(number: int, latest: int | None) -> str:
    """``0003`` for a version row; the newest one is marked: ``0003 (latest)``."""
    text = format_version(number)
    return f"{text} (latest)" if latest is not None and number == latest else text


def lock_text(entry: FileEntry) -> str:
    info = entry.vault
    if info is None or not info.details_loaded:
        return ""
    return "\U0001f512" if info.locked_by else "free"


def part_tooltip(entry: FileEntry) -> str:
    """Hover text of a part row: who has it locked first, then the full name and the key the list leaves out."""
    info = entry.vault
    if info is None:
        return entry.name
    lines = [f"Locked by {info.locked_by}"] if info.locked_by else []
    return "\n".join([*lines, *(t for t in (info.description, info.part_number) if t)])


class VaultBrowserPanel(QWidget):
    """Signals:
    file_activated(FileEntry): a part (latest version) or a version row was double-clicked / Enter.
    file_selected(FileEntry | None): the current part changed (None for nothing).
    file_clicked(FileEntry): a part row was clicked, even if it was already current.
    retry_requested(): the user pressed Retry (the owner re-runs the connection check).
    pick_open_requested(part_number, version): "Open in SolidWorks" in pick mode (``version`` is the
        selected version row's number, or None for the latest).
    pick_cancelled(): "Cancel" in pick mode.
    """

    file_activated = Signal(object)
    file_selected = Signal(object)
    file_clicked = Signal(object)
    retry_requested = Signal()
    pick_open_requested = Signal(str, object)
    pick_cancelled = Signal()

    def __init__(self, run_in_background: Runner, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._run_bg = run_in_background
        self._repo: Any = None
        self._thumbs: Any = None
        self._epoch = 0
        self._folder_id = ""
        self._list_token = 0
        self._version_token = 0
        self._select_pn_after_load = ""
        self._details_pending: set[str] = set()
        self._details_failed: set[str] = set()
        self._thumb_requested: set[str] = set()
        self._thumb_failed: set[str] = set()
        self._thumb_paths: dict[str, Path] = {}
        self._versions: list[VersionInfo] = []
        self._visible_scheduled = False
        self._list_ready = False  # the parts list of ``_folder_id`` is filled
        self._tree_ready = False
        self._pending_reveal: tuple[str, str] | None = None  # (folder id, part key) once the tree loads
        self._pick_mode = False
        self._pick_project = ""
        self._pick_busy = False

        # header
        self.refresh_button = QToolButton()
        self.refresh_button.setIcon(theme.icon("refresh"))
        self.refresh_button.setToolTip("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addStretch(1)  # the dock's title already says "Vault"
        header.addWidget(self.refresh_button)

        # pick mode banner (Phase 9: the add-in's File > Open)
        self.pick_banner = QFrame()
        self.pick_banner.setObjectName("vault_pick_banner")
        self.pick_label = QLabel(PICK_TEXT)
        self.pick_label.setObjectName("vault_pick_label")
        self.pick_label.setWordWrap(True)
        self.pick_open_button = QPushButton("Open in SolidWorks")
        self.pick_open_button.setObjectName("vault_pick_open")
        self.pick_open_button.setEnabled(False)
        self.pick_open_button.clicked.connect(self._on_pick_open)
        self.pick_cancel_button = QPushButton("Cancel")
        self.pick_cancel_button.setObjectName("vault_pick_cancel")
        self.pick_cancel_button.clicked.connect(self.pick_cancelled)
        pick_layout = QVBoxLayout(self.pick_banner)
        pick_layout.setContentsMargins(4, 4, 4, 4)
        pick_layout.addWidget(self.pick_label)
        pick_buttons = QHBoxLayout()
        pick_buttons.addStretch(1)
        pick_buttons.addWidget(self.pick_open_button)
        pick_buttons.addWidget(self.pick_cancel_button)
        pick_layout.addLayout(pick_buttons)
        self.pick_banner.setStyleSheet(
            "QFrame#vault_pick_banner { border: 1px solid #e0a030; border-radius: 4px; }"
        )
        self.pick_banner.hide()

        # error banner
        self.banner = QFrame()
        self.banner.setObjectName("vault_banner")
        self.banner_label = QLabel()
        self.banner_label.setWordWrap(True)
        self.banner_label.setStyleSheet("color: #d9534f;")
        self.banner_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.retry_button = QPushButton("Retry")
        self.retry_button.clicked.connect(self._on_retry)
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(0, 0, 0, 0)
        banner_layout.addWidget(self.banner_label, 1)
        banner_layout.addWidget(self.retry_button)
        self.banner.hide()

        # tree
        self.tree_model = QStandardItemModel(self)
        self.tree = QTreeView()
        self.tree.setModel(self.tree_model)
        self.tree.setHeaderHidden(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setUniformRowHeights(True)
        self.tree.selectionModel().currentChanged.connect(self._on_folder_changed)

        # parts
        self.parts_model = QStandardItemModel(self)
        self.parts_model.setHorizontalHeaderLabels(list(PART_COLUMNS))
        self.parts_view = QTreeView()
        self.parts_view.setObjectName("vault_parts")
        self.parts_view.setModel(self.parts_model)
        self.parts_view.setRootIsDecorated(False)
        self.parts_view.setUniformRowHeights(True)
        self.parts_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.parts_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.parts_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # Everything fits the panel's width: the name takes what is left and wraps beside the thumbnail.
        self.parts_view.setWordWrap(True)
        self.parts_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        phead = self.parts_view.header()
        phead.setStretchLastSection(False)
        phead.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        phead.setSectionResizeMode(COL_VERSION, QHeaderView.ResizeMode.ResizeToContents)
        phead.setSectionResizeMode(COL_LOCK, QHeaderView.ResizeMode.ResizeToContents)
        self.parts_view.selectionModel().currentChanged.connect(self._on_part_changed)
        self.parts_view.clicked.connect(self._on_part_clicked)
        self.parts_view.doubleClicked.connect(self._on_part_double_clicked)
        self.parts_view.verticalScrollBar().valueChanged.connect(self._schedule_visible)
        self.parts_view.installEventFilter(self)
        self.truncated_label = QLabel(TRUNCATED_TEXT)
        self.truncated_label.setObjectName("vault_truncated")
        self.truncated_label.setWordWrap(True)
        self.truncated_label.hide()
        parts_box = QWidget()
        parts_layout = QVBoxLayout(parts_box)
        parts_layout.setContentsMargins(0, 0, 0, 0)
        parts_layout.addWidget(self.parts_view, 1)
        parts_layout.addWidget(self.truncated_label)

        # versions
        self.versions_model = QStandardItemModel(self)
        self.versions_model.setHorizontalHeaderLabels(list(VERSION_COLUMNS))
        self.versions_view = QTreeView()
        self.versions_view.setObjectName("vault_versions")
        self.versions_view.setModel(self.versions_model)
        self.versions_view.setRootIsDecorated(False)
        self.versions_view.setUniformRowHeights(True)
        self.versions_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.versions_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.versions_view.header().setStretchLastSection(True)
        self.versions_view.doubleClicked.connect(self._on_version_double_clicked)
        self.versions_view.installEventFilter(self)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.tree)
        self.splitter.addWidget(parts_box)
        self.splitter.addWidget(self.versions_view)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setStretchFactor(2, 2)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(header)
        layout.addWidget(self.pick_banner)
        layout.addWidget(self.banner)
        layout.addWidget(self.splitter, 1)

        self._apply_icon_size()

    # ------------------------------------------------------------- icons / DPI
    def icon_logical_size(self) -> int:
        return max(self.fontMetrics().height() * ICON_HEIGHTS, 16)

    def icon_pixel_size(self) -> int:
        """Edge of the thumbnail pixmaps in device pixels (logical size x devicePixelRatioF)."""
        return max(int(round(self.icon_logical_size() * self.devicePixelRatioF())), 1)

    def _apply_icon_size(self) -> None:
        side = self.icon_logical_size()
        self.parts_view.setIconSize(QSize(side, side))
        self._placeholder_icon = QIcon(self.placeholder_pixmap())

    def placeholder_pixmap(self) -> QPixmap:
        """The icon shown until a thumbnail arrives (drawn at the device pixel size)."""
        dpr = self.devicePixelRatioF()
        px = self.icon_pixel_size()
        pm = QPixmap(px, px)
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(128, 128, 128)
        fill = QColor(color)
        fill.setAlpha(40)
        pen = QPen(color)
        pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(pen)
        painter.setBrush(fill)
        edge = px / dpr
        painter.drawRoundedRect(1, 1, edge - 2, edge - 2, 4, 4)
        painter.end()
        return pm

    def thumbnail_icon(self, path: Path) -> QIcon:
        """An icon from a thumbnail PNG, scaled once to the device pixel size."""
        pm = QPixmap(str(path))
        if pm.isNull():
            return self._placeholder_icon
        px = self.icon_pixel_size()
        pm = pm.scaled(px, px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        pm.setDevicePixelRatio(self.devicePixelRatioF())
        return QIcon(pm)

    def refresh_icons(self) -> None:
        self.refresh_button.setIcon(theme.icon("refresh"))
        self._apply_icon_size()
        for row in range(self.parts_model.rowCount()):
            self._update_icon(row)

    # ------------------------------------------------------------- public API
    def repository(self) -> Any:
        return self._repo

    def set_repository(self, repo: Any, thumbnails: Any = None) -> None:
        """Show ``repo`` (an ApiRepository or a fake); ``thumbnails`` is a ThumbnailService or None."""
        if self._thumbs is not None and shiboken6.isValid(self._thumbs):
            for signal, slot in (
                (self._thumbs.thumbnail_ready, self._on_thumbnail),
                (self._thumbs.failed, self._on_thumbnail_failed),
            ):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self._repo = repo
        self._thumbs = thumbnails
        if thumbnails is not None:
            thumbnails.thumbnail_ready.connect(self._on_thumbnail)
            thumbnails.failed.connect(self._on_thumbnail_failed)
        self._reset()
        if repo is not None:
            self._load_tree()

    def refresh(self) -> None:
        """Drop the repository's session caches and reload the tree and the current list."""
        if self._repo is None:
            return
        folder = self._folder_id
        pn = self._current_pn()
        invalidate = getattr(self._repo, "invalidate", None)
        if callable(invalidate):
            invalidate()
        self._reset()
        self._load_tree(select_folder=folder, select_pn=pn)

    def current_entry(self) -> FileEntry | None:
        """FileEntry of the current part row, or None."""
        return self._entry_at_row(self.parts_view.currentIndex().row())

    def select_entry(self, file_id: str) -> bool:
        """Select the part ``file_id`` (a key, or ``key@version``) if it is in the current list."""
        pn = file_id.partition("@")[0]
        for row in range(self.parts_model.rowCount()):
            entry = self._entry_at_row(row)
            if entry is not None and entry.vault is not None and entry.vault.part_number == pn:
                self.parts_view.setCurrentIndex(self.parts_model.index(row, 0))
                return True
        return False

    def select_folder(self, folder_id: str) -> bool:
        """Select a project or ``project/subassembly`` in the tree (once the tree is loaded)."""
        item = self._find_folder_item(folder_id)
        if item is None:
            return False
        self.tree.setCurrentIndex(item.index())
        return True

    def reveal_part(self, folder_id: str, part_number: str) -> bool:
        """Select ``folder_id`` in the tree and then the row of ``part_number`` in its list.

        Works before the tree has loaded (done when it arrives) and while a list is loading.
        False only when the folder is known not to exist (tree loaded without it).
        """
        if not self._tree_ready:
            self._pending_reveal = (folder_id, part_number)
            return True
        if self._find_folder_item(folder_id) is None:
            if "/" in folder_id:
                return self.reveal_part(folder_id.partition("/")[0], part_number)  # no such subassembly
            return False
        self._select_pn_after_load = part_number
        if self._folder_id == folder_id and self._list_ready:
            self._consume_select_after_load()
        else:
            self.select_folder(folder_id)  # loads the list; its done-callback selects the row
        return True

    def selected_version(self) -> int | None:
        """Number of the selected version row, or None when no version row is selected."""
        index = self.versions_view.currentIndex()
        item = self.versions_model.item(index.row(), 0) if index.isValid() else None
        info = item.data(VERSION_ROLE) if item is not None else None
        return info.number if isinstance(info, VersionInfo) else None

    def is_pick_mode(self) -> bool:
        return self._pick_mode

    def set_pick_mode(self, enabled: bool, project: str = "") -> None:
        """Show / hide the pick banner; with ``project`` the tree shows that project's parts."""
        self._pick_mode = bool(enabled)
        if not enabled:
            self._pick_busy = False
        self._pick_project = project if enabled else ""
        self.pick_label.setText(PICK_TEXT)
        self.pick_banner.setVisible(self._pick_mode)
        self._update_pick_button()
        if enabled and project:
            if self._tree_ready:
                self.select_folder(project)
            else:
                self._pending_reveal = (project, "")

    def set_pick_busy(self, busy: bool) -> None:
        """True while an Open request runs: the Open button stays disabled."""
        self._pick_busy = bool(busy)
        self._update_pick_button()

    def _update_pick_button(self) -> None:
        self.pick_open_button.setEnabled(
            self._pick_mode and not self._pick_busy and self.current_entry() is not None
        )

    def _on_pick_open(self) -> None:
        entry = self.current_entry()
        if entry is not None and entry.vault is not None:
            version = self.selected_version()
            latest = entry.vault.latest_version
            if latest is None and self._versions:
                latest = max(v.number for v in self._versions)
            self.pick_open_requested.emit(entry.vault.part_number, history_version(version, latest, entry.id))

    def part_rows(self) -> list[FileEntry]:
        """The entries currently listed, in row order."""
        return [e for e in (self._entry_at_row(r) for r in range(self.parts_model.rowCount())) if e is not None]

    def show_error(self, text: str) -> None:
        self.banner_label.setText(text)
        self.banner.setVisible(bool(text))

    def clear_error(self) -> None:
        self.banner_label.setText("")
        self.banner.hide()

    def error_text(self) -> str:
        return self.banner_label.text() if not self.banner.isHidden() else ""

    # ------------------------------------------------------------- internals
    def _reset(self) -> None:
        self._epoch += 1
        self._folder_id = ""
        self._list_ready = False
        self._tree_ready = False
        self._details_pending.clear()
        self._details_failed.clear()
        self._thumb_requested.clear()
        self._thumb_failed.clear()
        self._versions = []
        self.tree_model.clear()
        self.parts_model.removeRows(0, self.parts_model.rowCount())
        self.versions_model.removeRows(0, self.versions_model.rowCount())
        self.truncated_label.hide()
        self.clear_error()

    def _guarded(self, epoch: int, fn: Callable[[Any], None]) -> Callable[[Any, Any], None]:
        """Wrap a done-callback: ignore it when the panel is gone or the epoch moved on; route errors to the banner."""

        def done(result: Any, error: Any) -> None:
            if not shiboken6.isValid(self) or epoch != self._epoch:
                return
            if error is not None:
                self._on_error(error)
                return
            fn(result)

        return done

    def _on_error(self, error: object) -> None:
        log.info("Vault browser: %s", error_text(error))
        self.show_error(error_text(error))

    def _on_retry(self) -> None:
        self.refresh()
        self.retry_requested.emit()

    # ---- tree
    def _load_tree(self, select_folder: str = "", select_pn: str = "") -> None:
        repo = self._repo

        def work() -> list[tuple[FileEntry, list[FileEntry]]]:
            return [(project, repo.list(project.id)) for project in repo.list("")]

        def done(tree: list[tuple[FileEntry, list[FileEntry]]]) -> None:
            self.clear_error()
            icon = theme.icon("folder")
            root = self.tree_model.invisibleRootItem()
            for project, subs in tree:
                parent = self._folder_item(project, icon)
                root.appendRow(parent)
                for sub in subs:
                    parent.appendRow(self._folder_item(sub, icon))
            self.tree.expandAll()
            self._tree_ready = True
            if select_folder:
                self._select_pn_after_load = select_pn
                self.select_folder(select_folder)
            if self._pending_reveal is not None:
                folder, pn = self._pending_reveal
                self._pending_reveal = None
                self.reveal_part(folder, pn)
            elif self._pick_project and not select_folder:
                self.select_folder(self._pick_project)

        self._run_bg(work, self._guarded(self._epoch, done))

    @staticmethod
    def _folder_item(entry: FileEntry, icon: QIcon) -> QStandardItem:
        item = QStandardItem(entry.name)
        item.setEditable(False)
        item.setIcon(icon)
        item.setData(entry, ENTRY_ROLE)
        return item

    def _find_folder_item(self, folder_id: str) -> QStandardItem | None:
        stack = [self.tree_model.invisibleRootItem()]
        while stack:
            parent = stack.pop()
            for row in range(parent.rowCount()):
                child = parent.child(row)
                entry = child.data(ENTRY_ROLE)
                if isinstance(entry, FileEntry) and entry.id == folder_id:
                    return child
                stack.append(child)
        return None

    def _on_folder_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        entry = current.data(ENTRY_ROLE) if current.isValid() else None
        if not isinstance(entry, FileEntry) or entry.kind != "folder":
            return
        self._load_parts(entry.id)

    # ---- parts
    def _load_parts(self, folder_id: str) -> None:
        repo = self._repo
        if repo is None:
            return
        self._folder_id = folder_id
        self._list_ready = False
        self._list_token += 1
        token = self._list_token
        code, _, sub = folder_id.partition("/")

        def work() -> tuple[list[FileEntry], bool]:
            parts = repo.project_parts(code)
            items = [e for e in parts.items if not sub or (e.vault is not None and e.vault.subassembly == sub)]
            return items, bool(parts.truncated)

        def done(result: tuple[list[FileEntry], bool]) -> None:
            if token != self._list_token:
                return
            items, truncated = result
            self.clear_error()
            self._fill_parts(items)
            self.truncated_label.setVisible(truncated)
            self._list_ready = True
            self._consume_select_after_load()
            self._schedule_visible()

        self._run_bg(work, self._guarded(self._epoch, done))

    def _consume_select_after_load(self) -> None:
        if self._select_pn_after_load:
            pn, self._select_pn_after_load = self._select_pn_after_load, ""
            self.select_entry(pn)

    def _fill_parts(self, items: list[FileEntry]) -> None:
        self.parts_model.removeRows(0, self.parts_model.rowCount())
        self.versions_model.removeRows(0, self.versions_model.rowCount())
        self._versions = []
        for entry in items:
            self.parts_model.appendRow([QStandardItem() for _ in PART_COLUMNS])
            self._set_row(self.parts_model.rowCount() - 1, entry)

    def _set_row(self, row: int, entry: FileEntry) -> None:
        info = entry.vault
        texts = (
            (info.description if info else "") or entry.name,
            version_text(entry),
            lock_text(entry),
        )
        tooltip = part_tooltip(entry)
        for col, text in enumerate(texts):
            item = self.parts_model.item(row, col)
            item.setText(text)
            item.setEditable(False)
            item.setToolTip(tooltip)
        self.parts_model.item(row, 0).setData(entry, ENTRY_ROLE)
        self._update_icon(row)

    def _update_icon(self, row: int) -> None:
        entry = self._entry_at_row(row)
        sha = entry.vault.step_sha256 if entry is not None and entry.vault is not None else None
        path = self._thumb_paths.get(sha) if sha else None
        item = self.parts_model.item(row, COL_NAME)
        item.setIcon(self.thumbnail_icon(path) if path else self._placeholder_icon)
        side = self.icon_logical_size()
        item.setSizeHint(QSize(side, side + ROW_PADDING))  # a long name must not make the rows taller

    def _entry_at_row(self, row: int) -> FileEntry | None:
        if row < 0 or row >= self.parts_model.rowCount():
            return None
        entry = self.parts_model.item(row, 0).data(ENTRY_ROLE)
        return entry if isinstance(entry, FileEntry) else None

    def _row_of(self, pn: str) -> int:
        for row in range(self.parts_model.rowCount()):
            entry = self._entry_at_row(row)
            if entry is not None and entry.vault is not None and entry.vault.part_number == pn:
                return row
        return -1

    def _current_pn(self) -> str:
        entry = self.current_entry()
        return entry.vault.part_number if entry is not None and entry.vault is not None else ""

    # ---- visible rows: details + thumbnails
    def _schedule_visible(self, *_args: object) -> None:
        if self._visible_scheduled:
            return
        self._visible_scheduled = True
        QTimer.singleShot(0, self._load_visible)

    def visible_part_numbers(self) -> list[str]:
        """Part numbers of the rows currently inside the list's viewport."""
        view = self.parts_view
        area = view.viewport().rect()
        found: list[str] = []
        for row in range(self.parts_model.rowCount()):
            rect = view.visualRect(self.parts_model.index(row, 0))
            if rect.isValid() and area.intersects(rect):
                entry = self._entry_at_row(row)
                if entry is not None and entry.vault is not None:
                    found.append(entry.vault.part_number)
        return found

    def _load_visible(self) -> None:
        self._visible_scheduled = False
        repo = self._repo
        if repo is None or not shiboken6.isValid(self):
            return
        for pn in self.visible_part_numbers():
            row = self._row_of(pn)
            entry = self._entry_at_row(row)
            if entry is None or entry.vault is None:
                continue
            if entry.vault.details_loaded:
                self._ensure_thumbnail(entry)
            elif pn not in self._details_pending and pn not in self._details_failed:
                self._request_details(pn)

    def _request_details(self, pn: str) -> None:
        repo = self._repo
        self._details_pending.add(pn)

        def work() -> FileEntry | None:
            repo.details(pn)
            return repo.resolve_part(pn)

        def done(entry: FileEntry | None) -> None:
            self._details_pending.discard(pn)
            row = self._row_of(pn)
            if entry is None or row < 0:
                return
            was_current = row == self.parts_view.currentIndex().row()
            self._set_row(row, entry)
            self._ensure_thumbnail(entry)
            if was_current:
                self.file_selected.emit(entry)

        def failed(result: Any, error: Any) -> None:
            if not shiboken6.isValid(self) or epoch != self._epoch:
                return
            self._details_pending.discard(pn)
            if error is None:
                done(result)
                return
            self._details_failed.add(pn)
            if isinstance(error, GLOBAL_ERRORS):
                self._on_error(error)
                return
            row = self._row_of(pn)  # only this part is affected: mark its row, no banner
            if row >= 0:
                self.parts_model.item(row, COL_VERSION).setText("?")
                self.parts_model.item(row, COL_LOCK).setText("")
                for col in range(len(PART_COLUMNS)):
                    self.parts_model.item(row, col).setToolTip(error_text(error))

        epoch = self._epoch
        self._run_bg(work, failed)

    def _ensure_thumbnail(self, entry: FileEntry) -> None:
        info = entry.vault
        if info is None or not info.step_sha256 or info.latest_version is None:
            return
        sha = info.step_sha256
        if (
            sha in self._thumb_paths
            or sha in self._thumb_requested
            or sha in self._thumb_failed
            or self._thumbs is None
        ):
            return
        cached = self._thumbs.cached(sha)
        if cached is not None:
            self._on_thumbnail(sha, cached)
            return
        self._thumb_requested.add(sha)
        repo, pn, version = self._repo, info.part_number, info.latest_version
        self._thumbs.request(sha, lambda: repo.fetch(f"{pn}@{version}"))

    def _on_thumbnail(self, sha: str, path: object) -> None:
        self._thumb_paths[sha] = Path(path)  # type: ignore[arg-type]
        for row in range(self.parts_model.rowCount()):
            entry = self._entry_at_row(row)
            if entry is not None and entry.vault is not None and entry.vault.step_sha256 == sha:
                self._update_icon(row)

    def _on_thumbnail_failed(self, sha: str, message: str) -> None:
        self._thumb_requested.discard(sha)
        self._thumb_failed.add(sha)  # not asked for again this session (cleared by refresh)
        for row in range(self.parts_model.rowCount()):
            entry = self._entry_at_row(row)
            if entry is not None and entry.vault is not None and entry.vault.step_sha256 == sha:
                self.parts_model.item(row, 0).setToolTip(f"{part_tooltip(entry)}\nNo preview: {message}")

    # ---- part selection / versions
    def _on_part_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        entry = self._entry_at_row(current.row()) if current.isValid() else None
        self.file_selected.emit(entry)
        self._load_versions(entry)
        self._update_pick_button()

    def _on_part_clicked(self, index: QModelIndex) -> None:
        entry = self._entry_at_row(index.row())
        if entry is not None:
            self.file_clicked.emit(entry)

    def _on_part_double_clicked(self, index: QModelIndex) -> None:
        entry = self._entry_at_row(index.row())
        if entry is not None:
            self.file_activated.emit(entry)

    def _load_versions(self, entry: FileEntry | None) -> None:
        self._version_token += 1
        token = self._version_token
        self.versions_model.removeRows(0, self.versions_model.rowCount())
        self._versions = []
        repo = self._repo
        if entry is None or entry.vault is None or repo is None:
            return
        pn = entry.vault.part_number

        def work() -> list[VersionInfo]:
            return repo.versions(pn)

        def done(versions: list[VersionInfo]) -> None:
            if token != self._version_token:
                return
            self._versions = list(versions)
            latest = max((v.number for v in versions), default=None)
            for info in versions:
                row = [
                    QStandardItem(version_row_text(info.number, latest)),
                    QStandardItem(local_time_text(info.created_at)),
                    QStandardItem(info.author),
                    QStandardItem(info.comment),
                ]
                for item in row:
                    item.setEditable(False)
                row[0].setData(info, VERSION_ROLE)
                if not info.step_sha256:
                    row[0].setToolTip("No STEP for this version")
                self.versions_model.appendRow(row)
            for col in range(3):
                self.versions_view.resizeColumnToContents(col)

        self._run_bg(work, self._guarded(self._epoch, done))

    def version_entry(self, part: FileEntry, info: VersionInfo) -> FileEntry:
        """The ``pn@v`` entry for a version row, built from data already loaded (no network)."""
        vault = part.vault
        assert vault is not None
        latest = vault.latest_version
        if latest is None and self._versions:
            latest = max(v.number for v in self._versions)
        new_vault = dataclasses.replace(
            vault, version=info.number, step_sha256=info.step_sha256, latest_version=latest
        )
        return dataclasses.replace(part, id=f"{vault.part_number}@{info.number}", vault=new_vault, path=None)

    def _activate_version_row(self, row: int) -> None:
        part = self.current_entry()
        item = self.versions_model.item(row, 0) if row >= 0 else None
        info = item.data(VERSION_ROLE) if item is not None else None
        if part is not None and isinstance(info, VersionInfo):
            self.file_activated.emit(self.version_entry(part, info))

    def _on_version_double_clicked(self, index: QModelIndex) -> None:
        self._activate_version_row(index.row())

    # ---- events
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt API)
        if event.type() == QEvent.Type.KeyPress:
            key_event: Any = event
            if isinstance(key_event, QKeyEvent) and key_event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if obj is self.parts_view:
                    entry = self.current_entry()
                    if entry is not None:
                        self.file_activated.emit(entry)
                        return True
                elif obj is self.versions_view:
                    self._activate_version_row(self.versions_view.currentIndex().row())
                    return True
        return super().eventFilter(obj, event)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._schedule_visible()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._schedule_visible()
