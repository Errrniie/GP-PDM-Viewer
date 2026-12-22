"""Section state math and the SectionPanel widget."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from pdm_viewer.ui.section_panel import SLIDER_STEPS, SectionPanel
from pdm_viewer.viewer.section import SectionState, axis_range, plane_point_normal

BOUNDS = ((0.0, 0.0, 0.0), (100.0, 60.0, 40.0))


def test_section_state_defaults():
    state = SectionState()
    assert state.axis == "X"
    assert state.position == 0.0
    assert state.flipped is False
    assert state.enabled is True
    assert state.capping is True
    with pytest.raises(ValueError):
        SectionState(axis="W")


def test_section_state_lowercase_axis():
    assert SectionState(axis="x").axis == "X"
    assert SectionState(axis="z", position=3.0) == SectionState(axis="Z", position=3.0)
    for bad in ("w", "", "xy"):
        with pytest.raises(ValueError):
            SectionState(axis=bad)


def test_axis_range_and_plane():
    assert axis_range(BOUNDS, "X") == (0.0, 100.0)
    assert axis_range(BOUNDS, "Y") == (0.0, 60.0)
    assert axis_range(BOUNDS, "Z") == (0.0, 40.0)
    assert axis_range(None, "Z") == (0.0, 0.0)
    point, normal = plane_point_normal(SectionState(axis="Z", position=20.0))
    assert point == (0.0, 0.0, 20.0)
    assert normal == (0.0, 0.0, -1.0)
    _, flipped = plane_point_normal(SectionState(axis="Y", position=5.0, flipped=True))
    assert flipped == (0.0, 1.0, 0.0)


@pytest.fixture
def panel(qtbot):
    p = SectionPanel()
    qtbot.addWidget(p)
    p.show()
    return p


def test_disabled_until_bounds(panel):
    assert not panel.isEnabled()
    panel.set_bounds(BOUNDS)
    assert panel.isEnabled()
    panel.set_bounds(None)
    assert not panel.isEnabled()


def test_bounds_map_to_range(panel):
    panel.set_bounds(BOUNDS)
    assert panel.range() == (0.0, 100.0)
    assert panel.spin.minimum() == 0.0
    assert panel.spin.maximum() == 100.0
    assert panel.state().position == pytest.approx(50.0)
    assert panel.state().enabled is False


def test_slider_end_emits_state(qtbot, panel):
    panel.set_bounds(BOUNDS)
    with qtbot.waitSignal(panel.state_changed) as blocker:
        panel.slider.setValue(SLIDER_STEPS)
    state = blocker.args[0]
    assert state.axis == "X"
    assert state.position == pytest.approx(100.0)
    assert panel.spin.value() == pytest.approx(100.0)


def test_axis_change_remaps_range(qtbot, panel):
    panel.set_bounds(BOUNDS)
    with qtbot.waitSignal(panel.state_changed) as blocker:
        panel.axis_buttons["Z"].setChecked(True)
    assert blocker.args[0].axis == "Z"
    assert blocker.args[0].position == pytest.approx(20.0)
    assert panel.range() == (0.0, 40.0)


def test_flip_toggles(qtbot, panel):
    panel.set_bounds(BOUNDS)
    with qtbot.waitSignal(panel.state_changed) as blocker:
        qtbot.mouseClick(panel.flip_button, Qt.MouseButton.LeftButton)
    assert blocker.args[0].flipped is True
    qtbot.mouseClick(panel.flip_button, Qt.MouseButton.LeftButton)
    assert panel.state().flipped is False


def test_spin_and_reset(qtbot, panel):
    panel.set_bounds(BOUNDS)
    panel.spin.setValue(25.0)
    assert panel.slider.value() == 250
    panel.set_section_enabled(True)
    assert panel.state().enabled is True
    with qtbot.waitSignal(panel.state_changed) as blocker:
        panel.reset()
    assert blocker.args[0].position == pytest.approx(50.0)
    panel.capping_check.setChecked(False)
    assert panel.state().capping is False
