"""Mouse map of the viewport (both backends, offscreen).

Right-drag = pan, middle = rotate, Ctrl+middle = pan, Shift+middle = zoom, wheel = zoom,
middle double-click = fit, left click = select. A right click without movement does
nothing (no selection change, no ``part_clicked``, no context menu).

The offscreen platform never creates the OCCT view, so the ``drag_mode`` state machine
is checked on the bare widget, and the camera effects are checked with a fake
``V3d_View`` / ``AIS_InteractiveContext`` injected into the viewport (it records the
calls the mouse handlers make).
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QContextMenuEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication

from pdm_viewer.viewer import Viewport, set_backend
from pdm_viewer.viewer.viewport import BACKEND_ENV_VAR, BACKENDS
from pdm_viewer.viewer.viewport_base import CLICK_TOLERANCE_PX, drag_mode_for

NoMod = Qt.KeyboardModifier.NoModifier
Ctrl = Qt.KeyboardModifier.ControlModifier
Shift = Qt.KeyboardModifier.ShiftModifier
Left, Middle, Right, NoBtn = (
    Qt.MouseButton.LeftButton,
    Qt.MouseButton.MiddleButton,
    Qt.MouseButton.RightButton,
    Qt.MouseButton.NoButton,
)

START = QPoint(100, 80)


# ----------------------------------------------------------------- helpers
def send(vp, kind, pos, button, buttons, mods=NoMod):
    p = QPointF(pos)
    ev = QMouseEvent(kind, p, p, button, buttons, mods)
    QApplication.sendEvent(vp, ev)
    return ev


def press(vp, pos, button, buttons=None, mods=NoMod):
    return send(vp, QEvent.Type.MouseButtonPress, pos, button, button if buttons is None else buttons, mods)


def move(vp, pos, buttons, mods=NoMod):
    return send(vp, QEvent.Type.MouseMove, pos, NoBtn, buttons, mods)


def release(vp, pos, button, buttons=NoBtn, mods=NoMod):
    return send(vp, QEvent.Type.MouseButtonRelease, pos, button, buttons, mods)


def dbl(vp, pos, button, mods=NoMod):
    return send(vp, QEvent.Type.MouseButtonDblClick, pos, button, button, mods)


def wheel(vp, delta, pos=START, mods=NoMod):
    p = QPointF(pos)
    ev = QWheelEvent(p, p, QPoint(0, 0), QPoint(0, delta), NoBtn, mods, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(vp, ev)
    return ev


class FakeView:
    """Records the V3d_View calls the mouse handlers make."""

    def __init__(self):
        self.calls: list[tuple] = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def record(*args):
            self.calls.append((name, *args))
            return None

        return record

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    def camera_calls(self):
        camera = {"StartRotation", "Rotation", "Pan", "Zoom", "StartZoomAtPoint", "ZoomAtPoint", "FitAll"}
        return [c for c in self.calls if c[0] in camera]


class FakeContext:
    """Stands in for AIS_InteractiveContext: ``detected`` is what picking returns."""

    def __init__(self):
        self.detected = None
        self.calls: list[tuple] = []

    def MoveTo(self, *args):  # noqa: N802
        self.calls.append(("MoveTo", *args[:2]))

    def HasDetected(self):  # noqa: N802
        return self.detected is not None

    def DetectedInteractive(self):  # noqa: N802
        return self.detected

    def ClearSelected(self, *a):  # noqa: N802
        self.calls.append(("ClearSelected",))

    def AddOrRemoveSelected(self, ais, *a):  # noqa: N802
        self.calls.append(("AddOrRemoveSelected", ais))

    def IsDisplayed(self, ais):  # noqa: N802
        return True

    def Display(self, *a):  # noqa: N802
        pass

    def Erase(self, *a):  # noqa: N802
        pass

    def RemoveAll(self, *a):  # noqa: N802
        pass


class FakeAis:
    def __init__(self, name):
        self.name = name


@pytest.fixture(autouse=True)
def _backend_clean(monkeypatch):
    monkeypatch.delenv(BACKEND_ENV_VAR, raising=False)
    previous = set_backend(None)
    yield
    set_backend(previous)


@pytest.fixture(params=BACKENDS)
def backend_name(request) -> str:
    return request.param


@pytest.fixture
def make_viewport(backend_name, qtbot):
    """Factory: ``make_viewport()`` -> bare (not ready) viewport."""
    created = []

    def factory():
        set_backend(backend_name)
        vp = Viewport()
        qtbot.addWidget(vp)
        vp.resize(320, 240)
        vp.show()
        created.append(vp)
        return vp

    yield factory
    for vp in created:
        vp.view = None  # never let a fake leak into widget teardown


@pytest.fixture
def vp(make_viewport):
    return make_viewport()


@pytest.fixture
def live(make_viewport):
    """Viewport with a fake OCCT view + context injected, so is_ready is True."""
    vp = make_viewport()
    vp.view = FakeView()
    vp.context = FakeContext()
    vp._ais = {"A": FakeAis("A"), "B": FakeAis("B")}
    assert vp.is_ready
    return vp


# ------------------------------------------------------ pure mapping function
@pytest.mark.parametrize(
    "button, mods, expected",
    [
        (Right, NoMod, "pan"),
        (Right, Ctrl, "pan"),
        (Right, Shift, "pan"),
        (Middle, NoMod, "rotate"),
        (Middle, Ctrl, "pan"),
        (Middle, Shift, "zoom"),
        (Middle, Ctrl | Shift, "pan"),
        (Left, NoMod, ""),
        (Left, Ctrl, ""),
        (Left, Shift, ""),
        (Qt.MouseButton.BackButton, NoMod, ""),
        (Qt.MouseButton.ForwardButton, NoMod, ""),
        (NoBtn, NoMod, ""),
    ],
)
def test_drag_mode_for(button, mods, expected):
    assert drag_mode_for(button, mods) == expected


# ------------------------------------------------- drag_mode state machine (bare widget)
def test_initial_state(vp):
    assert vp.drag_mode == ""


@pytest.mark.parametrize(
    "button, mods, expected",
    [
        (Right, NoMod, "pan"),
        (Middle, NoMod, "rotate"),
        (Middle, Ctrl, "pan"),
        (Middle, Shift, "zoom"),
        (Left, NoMod, ""),
    ],
)
def test_press_starts_and_release_ends_drag(vp, button, mods, expected):
    press(vp, START, button, mods=mods)
    assert vp.drag_mode == expected
    move(vp, START + QPoint(30, 10), button, mods)
    assert vp.drag_mode == expected  # moving does not end it
    release(vp, START + QPoint(30, 10), button)
    assert vp.drag_mode == ""


def test_right_drag_pan_mode_offscreen_moves_do_not_crash(vp):
    press(vp, START, Right)
    for i in range(1, 20):
        move(vp, START + QPoint(i * 3, i * 2), Right)
    assert vp.drag_mode == "pan"
    release(vp, START + QPoint(57, 38), Right)
    assert vp.drag_mode == ""


def test_releasing_non_starting_button_does_not_end_drag(vp):
    press(vp, START, Right)
    assert vp.drag_mode == "pan"
    # A release of a button that did not start this drag, while right is still held.
    release(vp, START + QPoint(5, 5), Left, buttons=Right)
    assert vp.drag_mode == "pan"
    release(vp, START + QPoint(5, 5), Middle, buttons=Right)
    assert vp.drag_mode == "pan"
    release(vp, START + QPoint(5, 5), Right)
    assert vp.drag_mode == ""


def test_middle_drag_survives_foreign_release(vp):
    press(vp, START, Middle)
    release(vp, START, Right, buttons=Middle)
    assert vp.drag_mode == "rotate"
    release(vp, START, Middle)
    assert vp.drag_mode == ""


def test_release_without_press_is_harmless(vp):
    release(vp, START, Right)
    release(vp, START, Middle)
    release(vp, START, Left)
    assert vp.drag_mode == ""


def test_second_drag_after_first(vp):
    press(vp, START, Right)
    release(vp, START, Right)
    press(vp, START, Middle)
    assert vp.drag_mode == "rotate"
    release(vp, START, Middle)
    press(vp, START, Right)
    assert vp.drag_mode == "pan"
    release(vp, START, Right)
    assert vp.drag_mode == ""


def test_drag_mode_decided_at_press_not_by_later_modifiers(vp):
    press(vp, START, Middle)  # plain middle: rotate
    move(vp, START + QPoint(10, 0), Middle, Ctrl)  # Ctrl pressed mid-drag
    assert vp.drag_mode == "rotate"
    release(vp, START, Middle)


def test_left_press_never_starts_a_drag(vp):
    press(vp, START, Left)
    move(vp, START + QPoint(40, 40), Left)
    assert vp.drag_mode == ""
    release(vp, START + QPoint(40, 40), Left)


def test_hover_move_without_buttons_keeps_mode_empty(vp):
    move(vp, START, NoBtn)
    assert vp.drag_mode == ""


def test_lost_release_is_recovered_by_next_buttonless_release(vp):
    """A release carrying buttons == NoButton always ends the drag (e.g. a lost release)."""
    press(vp, START, Right)
    release(vp, START, Left, buttons=NoBtn)
    assert vp.drag_mode == ""


# ----------------------------------------------------- right click without move
def test_right_click_no_move_offscreen(qtbot, vp):
    vp.select(["A"])
    with qtbot.assertNotEmitted(vp.part_clicked), qtbot.assertNotEmitted(vp.selection_changed):
        press(vp, START, Right)
        release(vp, START, Right)
    assert vp.selected() == ["A"]
    assert vp.drag_mode == ""


def test_right_click_no_move_live(qtbot, live):
    live.select(["A"])
    live.context.detected = live._ais["B"]  # a different part is under the cursor
    live.view.calls.clear()
    live.context.calls.clear()
    with qtbot.assertNotEmitted(live.part_clicked), qtbot.assertNotEmitted(live.selection_changed):
        press(live, START, Right)
        release(live, START, Right)
    assert live.selected() == ["A"]
    assert live.view.camera_calls() == []
    assert live.view.named("Pan") == []
    assert live.context.calls == []  # not even picked
    assert live.drag_mode == ""


def test_right_click_on_empty_space_keeps_selection(qtbot, live):
    live.select(["A", "B"])
    live.context.detected = None
    with qtbot.assertNotEmitted(live.selection_changed), qtbot.assertNotEmitted(live.part_clicked):
        press(live, START, Right)
        release(live, START, Right)
    assert live.selected() == ["A", "B"]


def test_right_click_with_ctrl_does_not_toggle(qtbot, live):
    live.select(["A"])
    live.context.detected = live._ais["B"]
    with qtbot.assertNotEmitted(live.selection_changed):
        press(live, START, Right, mods=Ctrl)
        release(live, START, Right, mods=Ctrl)
    assert live.selected() == ["A"]


def test_right_click_context_menu_event_is_accepted(vp):
    vp.select(["A"])
    ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10), QPoint(10, 10))
    ev.ignore()
    QApplication.sendEvent(vp, ev)
    assert ev.isAccepted()
    assert vp.selected() == ["A"]


def test_context_menu_event_not_propagated_to_parent(qtbot, backend_name):
    """The accepted event must not reach a parent that would show a menu."""
    from PySide6.QtWidgets import QWidget

    seen: list[str] = []

    class Host(QWidget):
        def contextMenuEvent(self, event):  # noqa: N802
            seen.append("menu")
            event.accept()

    host = Host()
    qtbot.addWidget(host)
    set_backend(backend_name)
    child = Viewport(host)
    host.resize(300, 200)
    host.show()
    ev = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10), QPoint(10, 10))
    ev.ignore()
    QApplication.sendEvent(child, ev)
    assert seen == []
    assert ev.isAccepted()


def test_right_click_with_tiny_jitter_is_still_not_a_selection(qtbot, live):
    live.context.detected = live._ais["A"]
    with qtbot.assertNotEmitted(live.part_clicked):
        press(live, START, Right)
        release(live, START + QPoint(1, 1), Right)
    assert live.selected() == []


# ------------------------------------------------------------------ right-drag pan
def test_right_drag_pans_with_expected_deltas(live):
    press(live, START, Right)
    move(live, START + QPoint(10, 4), Right)
    move(live, START + QPoint(25, -6), Right)
    release(live, START + QPoint(25, -6), Right)
    pans = live.view.named("Pan")
    ratio = int(round(live.devicePixelRatioF()))
    assert len(pans) == 2
    # Pan(dx, dy) takes dy up-positive, so the Qt y delta is negated.
    assert pans[0][1:3] == (10 * ratio, -4 * ratio)
    assert pans[1][1:3] == (15 * ratio, 10 * ratio)
    assert live.view.named("StartRotation") == [] and live.view.named("Rotation") == []
    assert live.view.named("Zoom") == []


def test_right_drag_emits_view_changed_per_move(qtbot, live):
    press(live, START, Right)
    with qtbot.waitSignals([live.view_changed, live.view_changed]):
        move(live, START + QPoint(5, 5), Right)
        move(live, START + QPoint(9, 9), Right)
    release(live, START + QPoint(9, 9), Right)


def test_right_drag_zero_motion_does_not_pan(live):
    press(live, START, Right)
    move(live, START, Right)  # same position
    assert live.view.named("Pan") == []
    release(live, START, Right)


def test_right_drag_does_not_select(qtbot, live):
    live.context.detected = live._ais["A"]
    with qtbot.assertNotEmitted(live.part_clicked), qtbot.assertNotEmitted(live.selection_changed):
        press(live, START, Right)
        move(live, START + QPoint(40, 0), Right)
        release(live, START + QPoint(40, 0), Right)
    assert live.selected() == []


def test_pan_stops_after_release(live):
    press(live, START, Right)
    move(live, START + QPoint(5, 0), Right)
    release(live, START + QPoint(5, 0), Right)
    live.view.calls.clear()
    move(live, START + QPoint(30, 30), NoBtn)  # plain hover now
    assert live.view.named("Pan") == []


def test_pan_moves_ignored_after_foreign_release(live):
    press(live, START, Right)
    move(live, START + QPoint(5, 0), Right)
    release(live, START + QPoint(5, 0), Left, buttons=Right)
    move(live, START + QPoint(15, 0), Right)
    assert len(live.view.named("Pan")) == 2  # panning continued
    release(live, START + QPoint(15, 0), Right)


# -------------------------------------------------------------- middle button
def test_middle_drag_rotates(live):
    press(live, START, Middle)
    assert len(live.view.named("StartRotation")) == 1
    move(live, START + QPoint(12, 3), Middle)
    move(live, START + QPoint(20, 8), Middle)
    release(live, START + QPoint(20, 8), Middle)
    assert len(live.view.named("Rotation")) == 2
    assert live.view.named("Pan") == [] and live.view.named("Zoom") == []


def test_ctrl_middle_pans(live):
    press(live, START, Middle, mods=Ctrl)
    move(live, START + QPoint(7, 7), Middle, Ctrl)
    release(live, START + QPoint(7, 7), Middle, mods=Ctrl)
    assert len(live.view.named("Pan")) == 1
    assert live.view.named("Rotation") == [] and live.view.named("StartRotation") == []


def test_shift_middle_zooms(live):
    press(live, START, Middle, mods=Shift)
    move(live, START + QPoint(0, 20), Middle, Shift)
    release(live, START + QPoint(0, 20), Middle, mods=Shift)
    assert len(live.view.named("Zoom")) == 1
    assert live.view.named("Pan") == [] and live.view.named("Rotation") == []


def test_middle_click_does_not_select(qtbot, live):
    live.context.detected = live._ais["A"]
    with qtbot.assertNotEmitted(live.part_clicked):
        press(live, START, Middle)
        release(live, START, Middle)
    assert live.selected() == []


# ---------------------------------------------------------------------- wheel
@pytest.mark.parametrize("delta", [120, -120, 240, 60])
def test_wheel_zooms_at_cursor(qtbot, live, delta):
    with qtbot.waitSignal(live.view_changed):
        wheel(live, delta)
    assert len(live.view.named("StartZoomAtPoint")) == 1
    assert len(live.view.named("ZoomAtPoint")) == 1
    x, y, x2, y2 = live.view.named("ZoomAtPoint")[0][1:]
    assert (x2 - x) == (y2 - y)
    assert (x2 - x > 0) == (delta > 0)


def test_wheel_zero_delta_ignored(qtbot, live):
    with qtbot.assertNotEmitted(live.view_changed):
        wheel(live, 0)
    assert live.view.camera_calls() == []


def test_wheel_offscreen_is_noop(qtbot, vp):
    with qtbot.assertNotEmitted(vp.view_changed):
        wheel(vp, 120)
    assert vp.drag_mode == ""


def test_wheel_does_not_start_a_drag(live):
    wheel(live, 120)
    assert live.drag_mode == ""


# ------------------------------------------------------- middle double-click = fit
def test_middle_double_click_fits(qtbot, live):
    with qtbot.waitSignal(live.view_changed):
        dbl(live, START, Middle)
    assert len(live.view.named("FitAll")) == 1
    assert len(live.view.named("ZFitAll")) == 1


def test_middle_double_click_offscreen_is_noop(vp):
    dbl(vp, START, Middle)
    assert vp.drag_mode == ""


@pytest.mark.parametrize("button", [Left, Right])
def test_other_double_clicks_do_not_fit(live, button):
    dbl(live, START, button)
    assert live.view.named("FitAll") == []


def test_double_click_sequence_press_dbl_release_ends_cleanly(live):
    """Qt delivers press, release, dblclick, release for a double click."""
    press(live, START, Middle)
    release(live, START, Middle)
    dbl(live, START, Middle)
    release(live, START, Middle)
    assert live.drag_mode == ""


# ------------------------------------------------------------- left click = select
def test_left_click_selects_picked_part(qtbot, live):
    live.context.detected = live._ais["A"]
    clicked: list[str] = []
    live.part_clicked.connect(clicked.append)
    with qtbot.waitSignals([live.part_clicked, live.selection_changed]):
        press(live, START, Left)
        release(live, START, Left)
    assert live.selected() == ["A"]
    assert clicked == ["A"]
    assert live.drag_mode == ""
    assert live.view.camera_calls() == []


def test_left_click_empty_space_clears_selection(qtbot, live):
    live.select(["A"])
    live.context.detected = None
    with qtbot.waitSignal(live.part_clicked) as blocker:
        press(live, START, Left)
        release(live, START, Left)
    assert blocker.args == [""]
    assert live.selected() == []


def test_ctrl_left_click_toggles(live):
    live.select(["A"])
    live.context.detected = live._ais["B"]
    press(live, START, Left, mods=Ctrl)
    release(live, START, Left, mods=Ctrl)
    assert live.selected() == ["A", "B"]
    press(live, START, Left, mods=Ctrl)
    release(live, START, Left, mods=Ctrl)
    assert live.selected() == ["A"]
    live.context.detected = None  # Ctrl+click on nothing keeps the selection
    press(live, START, Left, mods=Ctrl)
    release(live, START, Left, mods=Ctrl)
    assert live.selected() == ["A"]


def test_left_drag_beyond_tolerance_is_not_a_click(qtbot, live):
    live.context.detected = live._ais["A"]
    far = START + QPoint(CLICK_TOLERANCE_PX + 5, 0)
    with qtbot.assertNotEmitted(live.part_clicked):
        press(live, START, Left)
        move(live, far, Left)
        release(live, far, Left)
    assert live.selected() == []
    assert live.view.camera_calls() == []


def test_left_click_within_tolerance_is_a_click(qtbot, live):
    live.context.detected = live._ais["A"]
    with qtbot.waitSignal(live.part_clicked):
        press(live, START, Left)
        release(live, START + QPoint(2, 1), Left)
    assert live.selected() == ["A"]


def test_left_click_after_a_right_drag_still_selects(qtbot, live):
    press(live, START, Right)
    move(live, START + QPoint(30, 30), Right)
    release(live, START + QPoint(30, 30), Right)
    live.context.detected = live._ais["B"]
    with qtbot.waitSignal(live.part_clicked):
        press(live, START, Left)
        release(live, START, Left)
    assert live.selected() == ["B"]


def test_left_release_during_right_pan_does_not_select(qtbot, live):
    """Right button pans; a stray left release (press elsewhere) must not select."""
    live.context.detected = live._ais["A"]
    press(live, START, Right)
    with qtbot.assertNotEmitted(live.part_clicked):
        release(live, START, Left, buttons=Right)
    assert live.drag_mode == "pan"
    release(live, START, Right)


def test_left_click_offscreen_tracks_nothing(qtbot, vp):
    with qtbot.assertNotEmitted(vp.part_clicked):
        press(vp, START, Left)
        release(vp, START, Left)
    assert vp.selected() == []


# ------------------------------------------------------------------- hover
def test_hover_emits_part_hovered_and_does_not_touch_camera(qtbot, live):
    live.context.detected = live._ais["A"]
    with qtbot.waitSignal(live.part_hovered) as blocker:
        move(live, START, NoBtn)
    assert blocker.args == ["A"]
    live.context.detected = None
    with qtbot.waitSignal(live.part_hovered) as blocker:
        move(live, START + QPoint(3, 3), NoBtn)
    assert blocker.args == [""]
    assert live.view.camera_calls() == []


def test_no_hover_picking_while_dragging(live):
    live.context.detected = live._ais["A"]
    press(live, START, Right)
    live.context.calls.clear()
    move(live, START + QPoint(10, 10), Right)
    assert live.context.calls == []
    release(live, START + QPoint(10, 10), Right)


# --------------------------------------------------------------- keyboard
def test_f_key_fits_and_arrows_still_work(qtbot, live):
    from PySide6.QtTest import QTest

    QTest.keyClick(live, Qt.Key.Key_F)
    assert len(live.view.named("FitAll")) == 1
    QTest.keyClick(live, Qt.Key.Key_Left)
    assert len(live.view.named("Rotate")) == 1
    QTest.keyClick(live, Qt.Key.Key_Right, Ctrl)
    assert len(live.view.named("Pan")) == 1
