"""Part details window: name, project, lock and the version history of one part.

Opened from the right-click menu of a part (Assembly tree or Vault list), so the panels themselves
stay free of it. Network calls run through ``run_in_background``, like in the Vault panel.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

import shiboken6
from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.model.entry import FileEntry
from pdm_viewer.repository.vault_api import VersionInfo, format_version, parse_timestamp, split_part_name

log = logging.getLogger(__name__)

VERSION_ROLE = Qt.ItemDataRole.UserRole + 1
"""Item data role holding a ``VersionInfo`` (version rows)."""
VERSION_COLUMNS = ("Version", "Date", "Author", "Comment")

Runner = Callable[[Callable[[], Any], Callable[[Any, Any], None]], None]


def local_time_text(created_at: str) -> str:
    """``2026-12-04T23:00:34`` (UTC) -> local ``2026-12-05 00:00``; the raw text if it cannot be parsed."""
    try:
        return parse_timestamp(created_at).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return created_at


def version_row_text(number: int, latest: int | None) -> str:
    """``0003`` for a version row; the newest one is marked: ``0003 (latest)``."""
    text = format_version(number)
    return f"{text} (latest)" if latest is not None and number == latest else text


def version_entry(part: FileEntry, info: VersionInfo, latest: int | None) -> FileEntry:
    """The ``pn@v`` entry for a version row, built from data already loaded (no network)."""
    vault = part.vault
    assert vault is not None
    new_vault = dataclasses.replace(vault, version=info.number, step_sha256=info.step_sha256, latest_version=latest)
    return dataclasses.replace(part, id=f"{vault.part_number}@{info.number}", vault=new_vault, path=None)


class PartDetailsDialog(QDialog):
    """Signals: ``open_requested(FileEntry)`` (show in the viewer), ``edit_requested(FileEntry)`` (SolidWorks).

    Both carry the selected version, or the part as given when no version row is selected.
    """

    open_requested = Signal(object)
    edit_requested = Signal(object)

    def __init__(self, entry: FileEntry, repo: Any, run_in_background: Runner, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.entry = entry
        self._latest: int | None = entry.vault.latest_version if entry.vault is not None else None

        self.form = QFormLayout()
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self.values: dict[str, QLabel] = {}
        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        self.message_label.hide()

        self.versions_model = QStandardItemModel(self)
        self.versions_model.setHorizontalHeaderLabels(list(VERSION_COLUMNS))
        self.versions_view = QTreeView()
        self.versions_view.setModel(self.versions_model)
        self.versions_view.setRootIsDecorated(False)
        self.versions_view.setUniformRowHeights(True)
        self.versions_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.versions_view.header().setStretchLastSection(True)
        self.versions_view.doubleClicked.connect(self._on_version_double_clicked)

        self.open_button = QPushButton("Open in Viewer")
        self.open_button.clicked.connect(lambda: self._emit(self.open_requested))
        self.edit_button = QPushButton("Edit in SolidWorks")
        self.edit_button.clicked.connect(lambda: self._emit(self.edit_requested))
        close_button = QPushButton("Close")
        close_button.clicked.connect(self.close)
        for button in (self.open_button, self.edit_button, close_button):
            button.setAutoDefault(False)
        buttons = QHBoxLayout()
        buttons.addWidget(self.open_button)
        buttons.addWidget(self.edit_button)
        buttons.addStretch(1)
        buttons.addWidget(close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.message_label)
        layout.addWidget(self.versions_view, 1)
        layout.addLayout(buttons)
        self.resize(560, 420)

        self._fill()
        if entry.vault is None or repo is None:
            self.versions_view.hide()
            self.adjustSize()
            return
        key = entry.vault.part_number

        def work() -> tuple[Any, FileEntry | None, list[VersionInfo]]:
            details = repo.details(key)
            return details, repo.resolve_part(key), repo.versions(key)

        run_in_background(work, self._on_loaded)

    def _set(self, label: str, text: str) -> None:
        if label in self.values:
            self.values[label].setText(text)
        elif text:
            value = QLabel(text)
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.values[label] = value
            self.form.addRow(label, value)

    def _fill(self) -> None:
        info = self.entry.vault
        parts = split_part_name(info.part_number if info is not None else self.entry.name)
        if info is not None:
            title = info.description.replace("-", " ") or info.part_number
        else:
            title = parts.title if parts is not None and parts.title else self.entry.name
        self.setWindowTitle(f"Part Details — {title}")
        self._set("Name", title)
        if parts is not None:
            self._set("Project", parts.project)
            self._set("Category", parts.category)
            self._set("ID", parts.serial)
        if info is not None:
            self._set("Subassembly", info.subassembly)
            if info.details_loaded:
                latest = info.latest_version
                self._set("Latest version", format_version(latest) if latest is not None else "no version yet")
                self._set("Locked by", info.locked_by or "nobody")
            return
        self._set("File", str(self.entry.path or self.entry.id))
        if self.entry.modified is not None:
            self._set("Modified", datetime.fromtimestamp(self.entry.modified).strftime("%Y-%m-%d %H:%M"))

    def _on_loaded(self, result: Any, error: Any) -> None:
        if not shiboken6.isValid(self):
            return
        if error is not None:
            self.message_label.setText(str(getattr(error, "message", None) or error))
            self.message_label.show()
            return
        details, fresh, versions = result
        self._latest = details.latest_version
        if self._latest is None:
            self._latest = max((v.number for v in versions), default=None)
        if fresh is not None and fresh.vault is not None and self.entry.vault is not None:
            # Keep the version this window was opened for; everything else is fresher.
            vault = dataclasses.replace(
                fresh.vault, version=self.entry.vault.version,
                step_sha256=fresh.vault.step_sha256 if self.entry.vault.version is None else self.entry.vault.step_sha256,
            )
            self.entry = dataclasses.replace(self.entry, vault=vault)
        self._fill()
        for info in versions:
            row = [
                QStandardItem(version_row_text(info.number, self._latest)),
                QStandardItem(local_time_text(info.created_at)),
                QStandardItem(info.author),
                QStandardItem(info.comment),
            ]
            row[0].setData(info, VERSION_ROLE)
            row[3].setToolTip(info.comment)
            if not info.step_sha256:
                row[0].setToolTip("No STEP for this version")
            self.versions_model.appendRow(row)
        for col in range(3):
            self.versions_view.resizeColumnToContents(col)

    def selected_entry(self) -> FileEntry:
        """The part at the selected version row (as given when none is selected)."""
        return self._entry_at(self.versions_view.currentIndex())

    def _entry_at(self, index: QModelIndex) -> FileEntry:
        info = index.siblingAtColumn(0).data(VERSION_ROLE) if index.isValid() else None
        return version_entry(self.entry, info, self._latest) if isinstance(info, VersionInfo) else self.entry

    def _emit(self, signal: Any) -> None:
        signal.emit(self.selected_entry())

    def _on_version_double_clicked(self, index: QModelIndex) -> None:
        self.open_requested.emit(self._entry_at(index))
