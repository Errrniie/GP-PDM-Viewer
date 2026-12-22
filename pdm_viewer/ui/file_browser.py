"""File browser panel (plan section 5.2, phase 4).

Shows what a :class:`~pdm_viewer.repository.base.Repository` exposes as a lazily
populated tree. The panel never constructs a repository: the owner calls
``set_repository`` and rebuilds the repository when ``root_changed`` fires.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from PySide6.QtCore import QEvent, QModelIndex, QObject, Qt, Signal
from PySide6.QtGui import QKeyEvent, QResizeEvent, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.model.entry import FileEntry
from pdm_viewer.repository.base import Repository
from pdm_viewer.ui import theme

log = logging.getLogger(__name__)

ENTRY_ROLE = Qt.ItemDataRole.UserRole
"""Item data role holding the item's FileEntry (files and folders)."""
LOADED_ROLE = Qt.ItemDataRole.UserRole + 1
"""True once a folder item's children have been listed."""
PLACEHOLDER_ROLE = Qt.ItemDataRole.UserRole + 2
"""True on the dummy child that makes an unloaded folder expandable."""


class ElidedLabel(QLabel):
    """QLabel that elides its text in the middle to fit its width."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(20)
        self.set_full_text(text)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self._update_elided()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 (Qt API)
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        width = max(self.width() - 4, 10)
        self.setText(self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, width))


def _tooltip(entry: FileEntry) -> str:
    lines = [str(entry.path) if entry.path else entry.id]
    if entry.size is not None:
        lines.append(f"{entry.size / 1024:.1f} KB")
    if entry.modified is not None:
        lines.append("Modified " + datetime.fromtimestamp(entry.modified).strftime("%Y-%m-%d %H:%M"))
    return "\n".join(lines)


class FileBrowserPanel(QWidget):
    """Repository tree for the right dock.

    Signals:
        file_activated(FileEntry): a file was double-clicked or Enter was pressed on it.
        file_selected(FileEntry | None): the current item changed (None for folders/nothing).
        root_changed(str): the user picked a new root folder via "Choose folder...".
    """

    file_activated = Signal(object)
    file_selected = Signal(object)
    file_clicked = Signal(object)
    """FileEntry of a file row the user clicked, even if it was already current."""
    root_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._repo: Repository | None = None
        self._root_text = ""

        self.root_label = ElidedLabel("(no repository)")
        self.root_label.setObjectName("file_browser_root")
        self.choose_button = QToolButton()
        self.choose_button.setText("Choose folder…")
        self.choose_button.setIcon(theme.icon("folder"))
        self.choose_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.choose_button.setToolTip("Choose the repository root folder")
        self.choose_button.clicked.connect(self._choose_folder)
        self.refresh_button = QToolButton()
        self.refresh_button.setIcon(theme.icon("refresh"))
        self.refresh_button.setToolTip("Refresh")
        self.refresh_button.clicked.connect(self.refresh)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(self.root_label, 1)
        header.addWidget(self.choose_button)
        header.addWidget(self.refresh_button)

        self.model = QStandardItemModel(self)
        self.tree = QTreeView()
        self.tree.setModel(self.model)
        self.tree.setHeaderHidden(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setUniformRowHeights(True)
        self.tree.expanded.connect(self._on_expanded)
        self.tree.doubleClicked.connect(self._on_double_clicked)
        self.tree.clicked.connect(self._on_clicked)
        self.tree.selectionModel().currentChanged.connect(self._on_current_changed)
        self.tree.installEventFilter(self)

        # Shown instead of the tree when there is no repository (e.g. the root folder is missing).
        self.hint_label = QLabel()
        self.hint_label.setObjectName("file_browser_hint")
        self.hint_label.setWordWrap(True)
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.hint_button = QPushButton("Choose folder\u2026")
        self.hint_button.setIcon(theme.icon("folder"))
        self.hint_button.clicked.connect(self._choose_folder)
        self.hint = QWidget()
        hint_layout = QVBoxLayout(self.hint)
        hint_layout.addStretch(1)
        hint_layout.addWidget(self.hint_label)
        hint_layout.addWidget(self.hint_button, 0, Qt.AlignmentFlag.AlignHCenter)
        hint_layout.addStretch(2)
        self.hint.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(header)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self.hint, 1)

        self._folder_icon = theme.icon("folder")
        self._file_icon = theme.icon("file")

    # ------------------------------------------------------------- public API
    def repository(self) -> Repository | None:
        return self._repo

    def set_repository(self, repo: Repository | None, root_text: str | None = None) -> None:
        """Show ``repo``. ``root_text`` labels the header; defaults to ``repo.root`` if present."""
        self._repo = repo
        if root_text is None:
            root = getattr(repo, "root", None) if repo is not None else None
            root_text = str(root) if root is not None else ("(no repository)" if repo is None else "")
        self._root_text = root_text
        self.root_label.set_full_text(root_text)
        self._rebuild()

    def root_text(self) -> str:
        return self._root_text

    def set_message(self, text: str) -> None:
        """Show ``text`` and a "Choose folder" button instead of the tree ("" restores the tree)."""
        self.hint_label.setText(text)
        self.hint.setVisible(bool(text))
        self.tree.setVisible(not text)

    def message(self) -> str:
        """The hint shown instead of the tree, or ""."""
        return self.hint_label.text() if not self.hint.isHidden() else ""

    def refresh_icons(self) -> None:
        """Re-apply themed icons (call after the theme changed)."""
        self._folder_icon = theme.icon("folder")
        self._file_icon = theme.icon("file")
        self.choose_button.setIcon(self._folder_icon)
        self.hint_button.setIcon(self._folder_icon)
        self.refresh_button.setIcon(theme.icon("refresh"))
        for item in self._iter_items():
            entry = item.data(ENTRY_ROLE)
            if isinstance(entry, FileEntry):
                item.setIcon(self._folder_icon if entry.kind == "folder" else self._file_icon)

    def refresh(self) -> None:
        """Re-list the repository, keeping expanded folders and the selection where possible."""
        if self._repo is None:
            return
        invalidate = getattr(self._repo, "invalidate", None)
        if callable(invalidate):
            invalidate()
        expanded = self._expanded_folder_ids()
        current = self.current_entry()
        self._rebuild()
        for folder_id in sorted(expanded, key=lambda s: s.count("/")):
            item = self._find_loaded_item(folder_id)
            if item is not None:
                self.tree.expand(item.index())
        if current is not None:
            self.select_entry(current.id)

    def current_entry(self) -> FileEntry | None:
        """FileEntry of the current item if it is a file, else None."""
        return self._file_entry_at(self.tree.currentIndex())

    def select_entry(self, file_id: str) -> bool:
        """Expand the parents of ``file_id`` and select it. Returns False if not found.

        Ids are walked as ``/``-separated prefixes (the local-folder convention);
        if that fails, already loaded items are searched.
        """
        if self._repo is None or not file_id:
            return False
        parent: QStandardItem = self.model.invisibleRootItem()
        parts = file_id.split("/")
        target: QStandardItem | None = None
        for i in range(len(parts)):
            prefix = "/".join(parts[: i + 1])
            child = self._child_with_id(parent, prefix)
            if child is None:
                break
            if i == len(parts) - 1:
                target = child
            else:
                self._populate(child)
                self.tree.expand(child.index())
                parent = child
        if target is None:
            target = self._find_loaded_item(file_id)
        if target is None:
            return False
        idx = target.index()
        p = idx.parent()
        while p.isValid():
            self.tree.expand(p)
            p = p.parent()
        self.tree.setCurrentIndex(idx)
        self.tree.scrollTo(idx)
        return True

    # -------------------------------------------------------------- internals
    def _rebuild(self) -> None:
        self.model.clear()
        if self._repo is None:
            self.file_selected.emit(None)
            return
        root_item = self.model.invisibleRootItem()
        self._fill(root_item, None)
        self.file_selected.emit(self.current_entry())

    def _make_item(self, entry: FileEntry) -> QStandardItem:
        item = QStandardItem(entry.name)
        item.setEditable(False)
        item.setData(entry, ENTRY_ROLE)
        item.setToolTip(_tooltip(entry))
        if entry.kind == "folder":
            item.setIcon(self._folder_icon)
            item.setData(False, LOADED_ROLE)
            placeholder = QStandardItem("")
            placeholder.setEditable(False)
            placeholder.setSelectable(False)
            placeholder.setData(True, PLACEHOLDER_ROLE)
            item.appendRow(placeholder)
        else:
            item.setIcon(self._file_icon)
        return item

    def _fill(self, parent: QStandardItem, folder_id: str | None) -> None:
        assert self._repo is not None
        try:
            entries = self._repo.list(folder_id)
        except (OSError, ValueError) as exc:
            log.warning("Cannot list %r: %s", folder_id, exc)
            err = QStandardItem(f"(cannot list: {exc})")
            err.setEditable(False)
            err.setSelectable(False)
            parent.appendRow(err)
            return
        for entry in entries:
            parent.appendRow(self._make_item(entry))

    def _populate(self, item: QStandardItem) -> None:
        """List a folder item's children once, replacing the placeholder."""
        entry = item.data(ENTRY_ROLE)
        if not isinstance(entry, FileEntry) or entry.kind != "folder" or item.data(LOADED_ROLE):
            return
        item.setData(True, LOADED_ROLE)
        item.removeRows(0, item.rowCount())
        self._fill(item, entry.id)

    def _on_expanded(self, index: QModelIndex) -> None:
        item = self.model.itemFromIndex(index)
        if item is not None:
            self._populate(item)

    def _file_entry_at(self, index: QModelIndex) -> FileEntry | None:
        if not index.isValid():
            return None
        entry = index.data(ENTRY_ROLE)
        if isinstance(entry, FileEntry) and entry.kind == "file":
            return entry
        return None

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        self.file_selected.emit(self._file_entry_at(current))

    def _on_clicked(self, index: QModelIndex) -> None:
        entry = self._file_entry_at(index)
        if entry is not None:
            self.file_clicked.emit(entry)

    def _on_double_clicked(self, index: QModelIndex) -> None:
        entry = self._file_entry_at(index)
        if entry is not None:
            self.file_activated.emit(entry)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 (Qt API)
        if obj is self.tree and event.type() == QEvent.Type.KeyPress:
            key_event: Any = event
            if isinstance(key_event, QKeyEvent) and key_event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                entry = self.current_entry()
                if entry is not None:
                    self.file_activated.emit(entry)
                    return True
        return super().eventFilter(obj, event)

    def _child_with_id(self, parent: QStandardItem, item_id: str) -> QStandardItem | None:
        for row in range(parent.rowCount()):
            child = parent.child(row)
            entry = child.data(ENTRY_ROLE) if child is not None else None
            if isinstance(entry, FileEntry) and entry.id == item_id:
                return child
        return None

    def _iter_items(self, parent: QStandardItem | None = None):
        if parent is None:
            parent = self.model.invisibleRootItem()
        for row in range(parent.rowCount()):
            child = parent.child(row)
            if child is None:
                continue
            yield child
            yield from self._iter_items(child)

    def _find_loaded_item(self, item_id: str) -> QStandardItem | None:
        for item in self._iter_items():
            entry = item.data(ENTRY_ROLE)
            if isinstance(entry, FileEntry) and entry.id == item_id:
                return item
        return None

    def _expanded_folder_ids(self) -> set[str]:
        ids: set[str] = set()
        for item in self._iter_items():
            entry = item.data(ENTRY_ROLE)
            if isinstance(entry, FileEntry) and entry.kind == "folder" and self.tree.isExpanded(item.index()):
                ids.add(entry.id)
        return ids

    def _choose_folder(self) -> None:
        start = self._root_text if self._repo is not None else ""
        folder = QFileDialog.getExistingDirectory(self, "Choose repository folder", start)
        if folder:
            self.root_changed.emit(folder)
