"""FileBrowserPanel populated from LocalFolderRepository(fixtures)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from pdm_viewer.model.entry import FileEntry
from pdm_viewer.repository import LocalFolderRepository
from pdm_viewer.ui.file_browser import ENTRY_ROLE, FileBrowserPanel


@pytest.fixture
def panel(qtbot, fixtures_dir: Path) -> FileBrowserPanel:
    widget = FileBrowserPanel()
    qtbot.addWidget(widget)
    widget.resize(320, 480)
    widget.set_repository(LocalFolderRepository(fixtures_dir))
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def _texts(model, parent=None):
    parent = parent if parent is not None else model.invisibleRootItem()
    return [parent.child(r).text() for r in range(parent.rowCount())]


def test_root_listing(panel, fixtures_dir):
    assert _texts(panel.model) == ["parts", "asm_demo", "box"]
    assert panel.root_label.full_text() == str(fixtures_dir.resolve())
    parts = panel.model.item(0)
    # Lazy: only a placeholder until expanded.
    assert parts.rowCount() == 1 and parts.child(0).text() == ""
    box = panel.model.item(2).data(ENTRY_ROLE)
    assert isinstance(box, FileEntry) and box.id == "box.step"


def test_expand_populates(panel):
    parts = panel.model.item(0)
    panel.tree.expand(parts.index())
    assert _texts(panel.model, parts) == ["GB4-PRT-0001", "GB4-PRT-0002", "GB4-PRT-0003"]


def test_double_click_emits_file_activated(panel, qtbot):
    index = panel.model.item(2).index()
    rect = panel.tree.visualRect(index)
    with qtbot.waitSignal(panel.file_activated, timeout=2000) as blocker:
        qtbot.mouseClick(panel.tree.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
        qtbot.mouseDClick(panel.tree.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    entry = blocker.args[0]
    assert isinstance(entry, FileEntry) and entry.id == "box.step" and entry.name == "box"


def test_enter_emits_file_activated(panel, qtbot):
    panel.tree.setCurrentIndex(panel.model.item(1).index())
    with qtbot.waitSignal(panel.file_activated, timeout=2000) as blocker:
        qtbot.keyClick(panel.tree, Qt.Key.Key_Return)
    assert blocker.args[0].id == "asm_demo.step"


def test_selection_emits_file_selected(panel, qtbot):
    with qtbot.waitSignal(panel.file_selected, timeout=2000) as blocker:
        panel.tree.setCurrentIndex(panel.model.item(2).index())
    assert blocker.args[0].id == "box.step"
    with qtbot.waitSignal(panel.file_selected, timeout=2000) as blocker:
        panel.tree.setCurrentIndex(panel.model.item(0).index())
    assert blocker.args[0] is None
    assert panel.current_entry() is None


def test_select_entry(panel):
    assert panel.select_entry("parts/GB4-PRT-0002.step") is True
    entry = panel.current_entry()
    assert entry is not None and entry.id == "parts/GB4-PRT-0002.step"
    assert panel.tree.isExpanded(panel.model.item(0).index())
    assert panel.select_entry("parts/missing.step") is False
    assert panel.select_entry("box.step") is True
    assert panel.current_entry().id == "box.step"


def test_refresh_keeps_state_and_sees_new_files(qtbot, tmp_path, fixtures_dir):
    root = tmp_path / "copy"
    shutil.copytree(fixtures_dir, root)
    widget = FileBrowserPanel()
    qtbot.addWidget(widget)
    widget.set_repository(LocalFolderRepository(root))
    assert widget.select_entry("parts/GB4-PRT-0001.step")
    shutil.copy(root / "parts" / "GB4-PRT-0001.step", root / "parts" / "GB4-PRT-0000.step")
    widget.refresh()
    assert widget.current_entry().id == "parts/GB4-PRT-0001.step"
    parts = widget.model.item(0)
    assert _texts(widget.model, parts)[0] == "GB4-PRT-0000"


def test_choose_folder_emits_root_changed(panel, qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(lambda *a, **k: str(tmp_path)))
    with qtbot.waitSignal(panel.root_changed, timeout=2000) as blocker:
        panel.choose_button.click()
    assert blocker.args == [str(tmp_path)]


def test_no_repository(qtbot):
    widget = FileBrowserPanel()
    qtbot.addWidget(widget)
    widget.set_repository(None)
    assert widget.model.rowCount() == 0
    assert widget.select_entry("box.step") is False
    widget.refresh()  # no-op
