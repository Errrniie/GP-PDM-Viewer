"""AssemblyTreePanel built from asm_demo.step."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt

from pdm_viewer.model import load_step
from pdm_viewer.ui.assembly_tree import AssemblyTreePanel, leaf_ids_for, leaf_ids_under


FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="module")
def asm_model():
    return load_step(FIXTURES_DIR / "asm_demo.step")


@pytest.fixture
def panel(qtbot, asm_model):
    p = AssemblyTreePanel()
    qtbot.addWidget(p)
    p.set_model(asm_model)
    p.show()
    return p


def test_leaf_helpers(asm_model):
    assert leaf_ids_under(asm_model, "0") == ["0/0", "0/1", "0/2", "0/3/0"]
    assert leaf_ids_under(asm_model, "0/3") == ["0/3/0"]
    assert leaf_ids_under(asm_model, "0/1") == ["0/1"]
    assert leaf_ids_under(asm_model, "nope") == []
    assert leaf_ids_under(None, "0") == []
    assert leaf_ids_for(asm_model, ["0/3", "0/3/0", "0/0"]) == ["0/3/0", "0/0"]


def test_rows_and_names(panel, asm_model):
    assert panel.node_ids() == ["0", "0/0", "0/1", "0/2", "0/3", "0/3/0"]
    assert panel.isEnabled()
    assert panel.item_for("0/2").text() == "GB4-PRT-0002-2"
    assert panel.item_for("0/3/0").text() == "GB4-PRT-0003-1"
    product = panel.item_for("0/2").parent().child(panel.item_for("0/2").row(), 1)
    assert product.text() == "GB4-PRT-0002"
    assert "GB4-PRT-0002" in panel.item_for("0/2").toolTip()


def test_set_model_none_clears(panel):
    panel.set_model(None)
    assert panel.node_ids() == []
    assert not panel.isEnabled()


def test_select_assembly_gives_leaves(qtbot, panel):
    with qtbot.assertNotEmitted(panel.nodes_selected):
        panel.select_nodes(["0/3"])
    assert panel.selected_node_ids() == ["0/3"]
    assert panel.current_leaf_ids() == ["0/3/0"]
    # Same leaves pushed back from the viewport: the assembly row stays selected.
    panel.select_nodes(["0/3/0"])
    assert panel.selected_node_ids() == ["0/3"]
    panel.select_nodes(["0/0", "0/1"])
    assert panel.selected_node_ids() == ["0/0", "0/1"]
    panel.select_nodes([])
    assert panel.selected_node_ids() == []


def test_user_selection_emits_leaves(qtbot, panel):
    index = panel.index_for("0/3")
    with qtbot.waitSignal(panel.nodes_selected) as blocker:
        panel.tree.selectionModel().select(
            index, panel.tree.selectionModel().SelectionFlag.ClearAndSelect
            | panel.tree.selectionModel().SelectionFlag.Rows,
        )
    assert blocker.args == [["0/3/0"]]


def test_uncheck_assembly_requests_hide(qtbot, panel):
    with qtbot.waitSignal(panel.visibility_requested) as blocker:
        panel.item_for("0/3").setCheckState(Qt.CheckState.Unchecked)
    assert blocker.args == [["0/3/0"], False]
    assert panel.item_for("0/3/0").checkState() == Qt.CheckState.Unchecked
    assert panel.item_for("0").checkState() == Qt.CheckState.PartiallyChecked
    with qtbot.waitSignal(panel.visibility_requested) as blocker:
        panel.item_for("0/3").setCheckState(Qt.CheckState.Checked)
    assert blocker.args == [["0/3/0"], True]
    assert panel.item_for("0").checkState() == Qt.CheckState.Checked


def test_set_hidden_updates_checks(qtbot, panel):
    with qtbot.assertNotEmitted(panel.visibility_requested):
        panel.set_hidden({"0/0"})
    assert panel.item_for("0/0").checkState() == Qt.CheckState.Unchecked
    assert panel.item_for("0").checkState() == Qt.CheckState.PartiallyChecked
    assert panel.item_for("0/1").checkState() == Qt.CheckState.Checked
    panel.set_hidden({"0/0", "0/1", "0/2", "0/3/0"})
    assert panel.item_for("0").checkState() == Qt.CheckState.Unchecked
    assert panel.item_for("0/3").checkState() == Qt.CheckState.Unchecked
    panel.set_hidden(set())
    assert panel.item_for("0").checkState() == Qt.CheckState.Checked


def test_search_filters_rows(panel):
    panel.search_edit.setText("0002")
    visible = panel.visible_node_ids()
    leaves = [i for i in visible if i in panel.model.shapes]
    assert leaves == ["0/1", "0/2"]
    assert visible == ["0", "0/1", "0/2"]
    panel.search_edit.setText("prt-0003")  # case-insensitive, keeps ancestors
    assert panel.visible_node_ids() == ["0", "0/3", "0/3/0"]
    panel.search_edit.clear()
    assert len(panel.visible_node_ids()) == 6


def test_double_click_leaf_activates(qtbot, panel):
    with qtbot.waitSignal(panel.part_activated) as blocker:
        panel.tree.doubleClicked.emit(panel.index_for("0/2"))
    assert blocker.args == ["0/2"]
    with qtbot.assertNotEmitted(panel.part_activated):
        panel.tree.doubleClicked.emit(panel.index_for("0/3"))


def test_context_actions(qtbot, panel):
    panel.select_nodes(["0/3", "0/0"])
    with qtbot.waitSignal(panel.visibility_requested) as blocker:
        panel.hide_action.trigger()
    assert blocker.args == [["0/0", "0/3/0"], False]
    with qtbot.waitSignal(panel.isolate_requested) as blocker:
        panel.isolate_action.trigger()
    assert blocker.args == [["0/0", "0/3/0"]]
    with qtbot.waitSignal(panel.zoom_requested) as blocker:
        panel.zoom_action.trigger()
    assert blocker.args == [["0/0", "0/3/0"]]
    with qtbot.waitSignal(panel.visibility_requested) as blocker:
        panel.show_all_action.trigger()
    assert blocker.args == [["0/0", "0/1", "0/2", "0/3/0"], True]
