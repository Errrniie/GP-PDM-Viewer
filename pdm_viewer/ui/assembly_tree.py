"""Assembly tree panel (left dock): hierarchy, visibility checkboxes, selection sync.

The panel never talks to the viewport directly. It emits requests
(``nodes_selected``, ``visibility_requested``, ``isolate_requested``,
``zoom_requested``) with LEAF node ids, and the owner pushes viewport state back
with ``select_nodes`` and ``set_hidden``. Programmatic updates never re-emit
signals, so a two-way connection cannot loop.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QModelIndex, QPoint, QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.repository.vault_api import format_version, split_part_name
from pdm_viewer.ui import theme

if TYPE_CHECKING:
    from pdm_viewer.model.assembly import AssemblyNode
    from pdm_viewer.model.loader import LoadedModel

NODE_ID_ROLE = Qt.ItemDataRole.UserRole + 1
IS_LEAF_ROLE = Qt.ItemDataRole.UserRole + 2
SEARCH_ROLE = Qt.ItemDataRole.UserRole + 3
"""Text the filter looks in: the full part name and the name as shown."""
COLUMNS = ("Project", "Category", "ID", "Name")
COL_PROJECT, COL_CATEGORY, COL_ID, COL_NAME = range(4)
COL_TREE = COL_PROJECT  # the column with the branches, checkbox and icon; its item carries the roles
MIN_WIDTH = 320  # the four columns stay readable
INDENTATION = 14


def row_texts(name: str) -> tuple[str, str, str, str]:
    """``GB4-MEC-0001_Demo-block`` -> ("GB4", "MEC", "0001", "Demo block"); any other name goes in Name as is."""
    parts = split_part_name(name)
    if parts is None:
        return "", "", "", name
    title = parts.title
    if parts.version is not None:
        title = f"{title}  \u00b7 {format_version(parts.version)}".strip()
    return parts.project, parts.category, parts.serial, title


def leaf_ids_under(model: LoadedModel | None, node_id: str) -> list[str]:
    """Leaf (part) node_ids at or below ``node_id``, depth-first. [] if unknown."""
    if model is None:
        return []
    node = model.node(node_id)
    if node is None:
        return []
    return [n.node_id for n in node.iter_nodes() if n.node_id in model.shapes]


def leaf_ids_for(model: LoadedModel | None, node_ids: Iterable[str]) -> list[str]:
    """Union of ``leaf_ids_under`` for several ids, de-duplicated, in order."""
    seen: set[str] = set()
    out: list[str] = []
    for node_id in node_ids:
        for leaf in leaf_ids_under(model, node_id):
            if leaf not in seen:
                seen.add(leaf)
                out.append(leaf)
    return out


class _FilterProxy(QSortFilterProxyModel):
    """Case-insensitive substring filter on the part name; ancestors of matches stay visible."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setRecursiveFilteringEnabled(True)
        self.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setFilterKeyColumn(COL_TREE)
        self.setFilterRole(SEARCH_ROLE)


class AssemblyTreePanel(QWidget):
    """See docs/CONVENTIONS.md section 8."""

    nodes_selected = Signal(list)  # leaf node_ids under the selected rows (user selection only)
    part_activated = Signal(str)  # leaf node_id double-clicked
    nodes_clicked = Signal(list)  # leaf node_ids under the selection after any row click (also a re-click)
    visibility_requested = Signal(list, bool)  # leaf node_ids, visible
    isolate_requested = Signal(list)  # leaf node_ids
    zoom_requested = Signal(list)  # leaf node_ids
    details_requested = Signal(str)  # node_id (part or assembly)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("assembly_tree_panel")
        self._model: LoadedModel | None = None
        self._items: dict[str, QStandardItem] = {}
        self._hidden: set[str] = set()
        self._updating = False  # guard: programmatic changes do not emit

        self._asm_icon = theme.icon("assembly")
        self._part_icon = theme.icon("part")

        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Filter parts…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.set_filter)

        self.expand_button = QToolButton(self)
        self.expand_button.setText("+")
        self.expand_button.setIcon(theme.icon("expand"))
        self.expand_button.setToolTip("Expand all")
        self.collapse_button = QToolButton(self)
        self.collapse_button.setText("−")
        self.collapse_button.setIcon(theme.icon("collapse"))
        self.collapse_button.setToolTip("Collapse all")

        self.item_model = QStandardItemModel(0, len(COLUMNS), self)
        self.item_model.setHorizontalHeaderLabels(list(COLUMNS))
        self.item_model.itemChanged.connect(self._on_item_changed)
        self.proxy = _FilterProxy(self)
        self.proxy.setSourceModel(self.item_model)

        self.tree = QTreeView(self)
        self.tree.setModel(self.proxy)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setUniformRowHeights(True)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.tree.doubleClicked.connect(self._on_double_clicked)
        self.tree.clicked.connect(lambda _index: self.nodes_clicked.emit(self.current_leaf_ids()))
        self.tree.selectionModel().selectionChanged.connect(self._on_selection_changed)
        header = self.tree.header()
        header.setStretchLastSection(False)
        for column in (COL_PROJECT, COL_CATEGORY, COL_ID):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COL_NAME, QHeaderView.ResizeMode.Stretch)
        self.tree.setIndentation(INDENTATION)
        self.setMinimumWidth(MIN_WIDTH)
        self.tree.setAlternatingRowColors(True)

        self.expand_button.clicked.connect(self.tree.expandAll)
        self.collapse_button.clicked.connect(self.tree.collapseAll)

        self.hide_action = QAction("Hide", self)
        self.show_action = QAction("Show", self)
        self.isolate_action = QAction("Isolate", self)
        self.show_all_action = QAction("Show All", self)
        self.zoom_action = QAction("Zoom To", self)
        self.expand_all_action = QAction("Expand All", self)
        self.collapse_all_action = QAction("Collapse All", self)
        # Enter / Return on the tree opens the current part's own STEP file (R2).
        self.open_part_action = QAction(theme.icon("open_part"), "Open Part File", self)
        self.open_part_action.setShortcuts([QKeySequence(Qt.Key.Key_Return), QKeySequence(Qt.Key.Key_Enter)])
        self.open_part_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.open_part_action.triggered.connect(self.activate_current_part)
        self.tree.addAction(self.open_part_action)
        self.details_action = QAction("Part Details…", self)
        self.details_action.triggered.connect(self._request_details)
        self.hide_action.triggered.connect(lambda: self._request_visibility(False))
        self.show_action.triggered.connect(lambda: self._request_visibility(True))
        self.isolate_action.triggered.connect(self._request_isolate)
        self.show_all_action.triggered.connect(self._request_show_all)
        self.zoom_action.triggered.connect(self._request_zoom)
        self.expand_all_action.triggered.connect(self.tree.expandAll)
        self.collapse_all_action.triggered.connect(self.tree.collapseAll)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(self.search_edit, 1)
        top.addWidget(self.expand_button)
        top.addWidget(self.collapse_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.addLayout(top)
        layout.addWidget(self.tree, 1)
        self.setEnabled(False)

    # ------------------------------------------------------------------ build
    @property
    def model(self) -> LoadedModel | None:
        return self._model

    def set_model(self, model: LoadedModel | None) -> None:
        """Rebuild the tree for ``model`` (``None`` clears). Everything starts visible."""
        self._updating = True
        try:
            self.tree.selectionModel().clearSelection()
            self.item_model.removeRows(0, self.item_model.rowCount())
            self._items.clear()
            self._hidden = set()
            self._model = model
            if model is not None:
                self._add_node(model.root, self.item_model.invisibleRootItem())
        finally:
            self._updating = False
        self.tree.expandAll()
        self.setEnabled(model is not None)

    def _add_node(self, node: AssemblyNode, parent: QStandardItem) -> None:
        assert self._model is not None
        is_leaf = node.node_id in self._model.shapes
        texts = row_texts(node.name)
        row = [QStandardItem(text) for text in texts]
        for item in row:
            item.setEditable(False)
            item.setToolTip(node.name)
            item.setData(node.node_id, NODE_ID_ROLE)
        first = row[COL_TREE]
        first.setIcon(self._part_icon if is_leaf else self._asm_icon)
        first.setCheckable(True)
        first.setCheckState(Qt.CheckState.Checked)
        first.setData(is_leaf, IS_LEAF_ROLE)
        first.setData(f"{node.name}\n{' '.join(texts)}", SEARCH_ROLE)
        parent.appendRow(row)
        self._items[node.node_id] = first
        for child in node.children:
            self._add_node(child, first)

    # ---------------------------------------------------------------- queries
    def node_ids(self) -> list[str]:
        """Every node_id in the tree, depth-first."""
        return list(self._items)

    def item_for(self, node_id: str) -> QStandardItem | None:
        """The first item of the row of ``node_id`` (checkbox, icon, roles)."""
        return self._items.get(node_id)

    def index_for(self, node_id: str) -> QModelIndex:
        """View (proxy) index of ``node_id``; invalid if unknown or filtered out."""
        item = self._items.get(node_id)
        if item is None:
            return QModelIndex()
        return self.proxy.mapFromSource(item.index())

    def visible_node_ids(self) -> list[str]:
        """node_ids of rows that pass the current filter, depth-first."""
        return [i for i in self._items if self.index_for(i).isValid()]

    def selected_node_ids(self) -> list[str]:
        """node_ids of the selected rows (assemblies included), in tree order."""
        rows = {
            self.proxy.mapToSource(index).data(NODE_ID_ROLE)
            for index in self.tree.selectionModel().selectedRows(COL_TREE)
        }
        return [i for i in self._items if i in rows]

    def current_leaf_ids(self) -> list[str]:
        """Leaf ids under the selected rows (an assembly row means all its leaves)."""
        return leaf_ids_for(self._model, self.selected_node_ids())

    def all_leaf_ids(self) -> list[str]:
        return list(self._model.shapes) if self._model is not None else []

    # ------------------------------------------------------------- selection
    def select_nodes(self, node_ids: Iterable[str]) -> None:
        """Select the rows for ``node_ids`` and scroll to the first. Does not emit.

        If the current selection already covers exactly the same leaves (e.g. an
        assembly row whose leaves were selected), the selection is left as is.
        """
        ids = [i for i in node_ids if i in self._items]
        wanted = set(leaf_ids_for(self._model, ids))
        if wanted == set(self.current_leaf_ids()) and (wanted or not self.selected_node_ids()):
            return
        selection = QItemSelection()
        first = QModelIndex()
        for node_id in ids:
            index = self.index_for(node_id)
            if not index.isValid():
                continue
            selection.select(index, index)
            if not first.isValid():
                first = index
        self._updating = True
        try:
            flags = (
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows
            )
            self.tree.selectionModel().select(selection, flags)
            if first.isValid():
                self.tree.selectionModel().setCurrentIndex(first, QItemSelectionModel.SelectionFlag.NoUpdate)
                parent = first.parent()
                while parent.isValid():
                    self.tree.expand(parent)
                    parent = parent.parent()
                self.tree.scrollTo(first)
        finally:
            self._updating = False

    def _on_selection_changed(self, *_args) -> None:
        if self._updating:
            return
        self.nodes_selected.emit(self.current_leaf_ids())

    def current_part_id(self) -> str:
        """Leaf node_id of the current row (or of the only selected leaf), else ""."""
        if self._model is None:
            return ""
        index = self.tree.currentIndex()
        if index.isValid():
            node_id = self.proxy.mapToSource(index).siblingAtColumn(COL_TREE).data(NODE_ID_ROLE)
            if node_id and node_id in self._model.shapes:
                return str(node_id)
        leaves = self.current_leaf_ids()
        return leaves[0] if len(leaves) == 1 else ""

    def activate_current_part(self) -> None:
        """Emit ``part_activated`` for the current part row (Enter / "Open Part File")."""
        node_id = self.current_part_id()
        if node_id:
            self.part_activated.emit(node_id)

    def refresh_icons(self) -> None:
        """Re-apply themed icons (call after the theme changed)."""
        self._asm_icon = theme.icon("assembly")
        self._part_icon = theme.icon("part")
        self.expand_button.setIcon(theme.icon("expand"))
        self.collapse_button.setIcon(theme.icon("collapse"))
        self.open_part_action.setIcon(theme.icon("open_part"))
        for item in self._items.values():
            is_leaf = bool(item.data(IS_LEAF_ROLE))
            item.setIcon(self._part_icon if is_leaf else self._asm_icon)

    def _on_double_clicked(self, index: QModelIndex) -> None:
        source = self.proxy.mapToSource(index)
        node_id = source.siblingAtColumn(COL_TREE).data(NODE_ID_ROLE)
        if node_id and self._model is not None and node_id in self._model.shapes:
            self.part_activated.emit(str(node_id))

    # ------------------------------------------------------------ visibility
    def hidden(self) -> set[str]:
        return set(self._hidden)

    def set_hidden(self, node_ids: Iterable[str]) -> None:
        """Mirror the viewport's hidden set in the checkboxes. Does not emit."""
        self._hidden = set(node_ids)
        self._refresh_checks()

    def _refresh_checks(self) -> None:
        if self._model is None:
            return
        self._updating = True
        try:
            self._refresh_node(self._model.root)
        finally:
            self._updating = False

    def _refresh_node(self, node: AssemblyNode) -> tuple[bool, bool]:
        """Set the check state of ``node``'s item. Returns (any_visible, any_hidden)."""
        if self._model is not None and node.node_id in self._model.shapes:
            visible = node.node_id not in self._hidden
            any_visible, any_hidden = visible, not visible
        else:
            any_visible = any_hidden = False
            for child in node.children:
                v, h = self._refresh_node(child)
                any_visible |= v
                any_hidden |= h
        if any_visible and any_hidden:
            state = Qt.CheckState.PartiallyChecked
        elif any_hidden:
            state = Qt.CheckState.Unchecked
        else:
            state = Qt.CheckState.Checked
        item = self._items.get(node.node_id)
        if item is not None and item.checkState() != state:
            item.setCheckState(state)
        return any_visible, any_hidden

    def _on_item_changed(self, item: QStandardItem) -> None:
        if self._updating or item.column() != COL_TREE:
            return
        node_id = item.data(NODE_ID_ROLE)
        if not node_id:
            return
        visible = item.checkState() != Qt.CheckState.Unchecked
        leaves = leaf_ids_under(self._model, str(node_id))
        if not leaves:
            return
        if visible:
            self._hidden -= set(leaves)
        else:
            self._hidden |= set(leaves)
        self._refresh_checks()
        self.visibility_requested.emit(leaves, visible)

    # --------------------------------------------------------------- filter
    def set_filter(self, text: str) -> None:
        """Show rows whose part name contains ``text`` (case-insensitive) and their ancestors."""
        if self.search_edit.text() != text:
            self.search_edit.blockSignals(True)
            self.search_edit.setText(text)
            self.search_edit.blockSignals(False)
        self.proxy.setFilterFixedString(text)
        self.tree.expandAll()

    # ---------------------------------------------------------- context menu
    def _show_context_menu(self, pos: QPoint) -> None:
        has_selection = bool(self.current_leaf_ids())
        for action in (self.hide_action, self.show_action, self.isolate_action, self.zoom_action):
            action.setEnabled(has_selection)
        self.open_part_action.setEnabled(bool(self.current_part_id()))
        self.details_action.setEnabled(len(self.selected_node_ids()) == 1)
        menu = QMenu(self)
        menu.addAction(self.open_part_action)
        menu.addAction(self.details_action)
        menu.addSeparator()
        menu.addAction(self.hide_action)
        menu.addAction(self.show_action)
        menu.addAction(self.isolate_action)
        menu.addAction(self.show_all_action)
        menu.addSeparator()
        menu.addAction(self.zoom_action)
        menu.addSeparator()
        menu.addAction(self.expand_all_action)
        menu.addAction(self.collapse_all_action)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _request_details(self) -> None:
        rows = self.selected_node_ids()
        if len(rows) == 1:
            self.details_requested.emit(rows[0])

    def _request_visibility(self, visible: bool) -> None:
        leaves = self.current_leaf_ids()
        if leaves:
            self.visibility_requested.emit(leaves, visible)

    def _request_show_all(self) -> None:
        leaves = self.all_leaf_ids()
        if leaves:
            self.visibility_requested.emit(leaves, True)

    def _request_isolate(self) -> None:
        leaves = self.current_leaf_ids()
        if leaves:
            self.isolate_requested.emit(leaves)

    def _request_zoom(self) -> None:
        leaves = self.current_leaf_ids()
        if leaves:
            self.zoom_requested.emit(leaves)
