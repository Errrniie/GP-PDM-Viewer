"""Viewport under the offscreen Qt platform: no OpenGL, everything is a safe no-op."""

from __future__ import annotations

import pytest

from pdm_viewer.model import load_step
from pdm_viewer.viewer import STANDARD_VIEWS, SectionState, Viewport


@pytest.fixture
def viewport(qtbot):
    vp = Viewport()
    qtbot.addWidget(vp)
    vp.show()
    return vp


@pytest.fixture
def asm_viewport(viewport, fixtures_dir):
    viewport.display_model(load_step(fixtures_dir / "asm_demo.step"))
    return viewport


def test_offscreen_construction(viewport):
    assert viewport.is_ready is False


def test_display_model_stores_model(viewport, fixtures_dir):
    model = load_step(fixtures_dir / "box.step")
    viewport.display_model(model)
    assert viewport.model is model
    viewport.clear()
    assert viewport.model is None


def test_camera_noops_when_not_ready(viewport, tmp_path):
    for name in STANDARD_VIEWS:
        viewport.set_standard_view(name)
    viewport.fit_all()
    viewport.set_projection(True)
    assert viewport.perspective is True
    viewport.rotate_by(15, 0)
    viewport.pan_by(10, 10)
    from PySide6.QtCore import QPoint

    assert viewport.select_at(QPoint(10, 10)) == ""
    assert viewport.screenshot(tmp_path / "x.png") is False


def test_unknown_view_rejected(viewport):
    with pytest.raises(ValueError):
        viewport.set_standard_view("diagonal")


def test_selection_tracked_when_not_ready(qtbot, asm_viewport):
    vp = asm_viewport
    with qtbot.waitSignal(vp.selection_changed) as blocker:
        vp.select(["0/2"])
    assert blocker.args == [["0/2"]]
    assert vp.selected() == ["0/2"]
    vp.select(["0/0", "unknown", "0/3"])  # unknown and assembly ids are ignored
    assert vp.selected() == ["0/0"]
    vp.select(["0/1"], exclusive=False)
    assert vp.selected() == ["0/0", "0/1"]
    vp.toggle_selected("0/0")
    assert vp.selected() == ["0/1"]
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.select(["0/1"])  # unchanged
    vp.clear_selection()
    assert vp.selected() == []


def test_visibility_tracked_when_not_ready(qtbot, asm_viewport):
    vp = asm_viewport
    with qtbot.waitSignal(vp.visibility_changed) as blocker:
        vp.hide(["0/0"])
    assert blocker.args == [{"0/0"}]
    assert vp.hidden() == {"0/0"}
    vp.show(["0/0"])
    assert vp.hidden() == set()
    vp.isolate(["0/3/0"])
    assert vp.hidden() == {"0/0", "0/1", "0/2"}
    vp.select(["0/1"])  # selecting a hidden part is allowed and does not show it
    assert vp.hidden() == {"0/0", "0/1", "0/2"}
    vp.set_visible(["0/1"], True)
    assert vp.hidden() == {"0/0", "0/2"}
    vp.show_all()
    assert vp.hidden() == set()
    vp.zoom_to(["0/1"])
    vp.fit_all()


def test_widget_show_hide_still_work(viewport):
    viewport.hide()
    assert not viewport.isVisible()
    viewport.show()
    assert viewport.isVisible()


def test_section_tracked_when_not_ready(qtbot, asm_viewport):
    vp = asm_viewport
    assert vp.section() is None
    state = SectionState(axis="Z", position=10.0)
    with qtbot.waitSignal(vp.section_changed) as blocker:
        vp.set_section(state)
    assert blocker.args == [state]
    assert vp.section() == state
    vp.set_section(None)
    assert vp.section() is None


def test_clear_resets_selection_and_hidden(asm_viewport):
    asm_viewport.select(["0/0"])
    asm_viewport.hide(["0/1"])
    asm_viewport.clear()
    assert asm_viewport.selected() == []
    assert asm_viewport.hidden() == set()


def test_select_only_unknown_ids_keeps_selection(qtbot, asm_viewport):
    vp = asm_viewport
    vp.select(["0/0"])
    with qtbot.assertNotEmitted(vp.selection_changed):
        vp.select(["nope"])
        vp.select(["0/3"])  # assembly id: not a leaf
        vp.select(["nope"], exclusive=False)
    assert vp.selected() == ["0/0"]
    vp.select([])  # explicit empty exclusive selection clears
    assert vp.selected() == []


def test_isolate_empty_is_noop(qtbot, asm_viewport):
    vp = asm_viewport
    vp.hide(["0/1"])
    with qtbot.assertNotEmitted(vp.visibility_changed):
        vp.isolate([])
        vp.isolate(["nope"])
    assert vp.hidden() == {"0/1"}
