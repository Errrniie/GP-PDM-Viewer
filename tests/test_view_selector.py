"""Space-bar view selector (PLAN-v2 item 2), offscreen, both viewport backends.

Layers, from cheap to expensive:

* pure helpers (``selector_geometry``, ``owner_orientation``, label tables, ``keeps_space_key``);
* selector state / signals / keys on the bare widget (no OCCT view offscreen);
* the selector cube, part (de)activation, camera orientations and the camera animation on a
  **real windowless OCCT scene** (driver + ``AIS_InteractiveContext`` + ``V3d_View`` never bound
  to a window: nothing draws, but display state, selection modes, ``SetProj`` and
  ``AIS_AnimationCamera`` all work);
* click handling (selector face / edge / corner, click outside, drag, hover) through real Qt
  mouse events, with a proxy for the interactive context that decides what is "under the cursor"
  (real picking needs a rendered window and is covered by ``test_overlays_realwindow.py``);
* the window integration: Space/Esc focus rules, the tree filter and tree checkbox keep Space,
  Esc = Clear Selection when the selector is hidden, the toolbar action mirrors the state.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QEnterEvent, QKeyEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDial,
    QDoubleSpinBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QScrollBar,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTextEdit,
    QToolButton,
    QTreeView,
    QWidget,
)

from pdm_viewer.model import load_step
from pdm_viewer.ui.main_window import MainWindow
from pdm_viewer.viewer import STANDARD_VIEWS, Viewport, set_backend
from pdm_viewer.viewer.view_selector import (
    ANIMATION_MS,
    FACE_VIEWS,
    SELECTOR_MIN_EXTENT_FACTOR,
    SELECTOR_SIZE_FACTOR,
    SELECTOR_TRANSPARENCY,
    SIDE_LABELS,
    make_selector_cube,
    orientation,
    owner_orientation,
    selector_geometry,
)
from pdm_viewer.viewer.viewport import BACKEND_ENV_VAR, BACKENDS
from pdm_viewer.viewer.view_selector import SELECTOR_FIT_MARGIN
from pdm_viewer.viewer.viewport_base import ViewportBase

FIXTURES = Path(__file__).resolve().parent / "fixtures"
Left = Qt.MouseButton.LeftButton
Middle = Qt.MouseButton.MiddleButton
Right = Qt.MouseButton.RightButton
NoBtn = Qt.MouseButton.NoButton
NoMod = Qt.KeyboardModifier.NoModifier


# ------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def _backend_clean(monkeypatch):
    monkeypatch.delenv(BACKEND_ENV_VAR, raising=False)
    previous = set_backend(None)
    yield
    set_backend(previous)


@pytest.fixture(params=BACKENDS)
def backend_name(request) -> str:
    return request.param


@pytest.fixture(scope="module")
def asm_model():
    return load_step(FIXTURES / "asm_demo.step")


@pytest.fixture(scope="module")
def box_model():
    return load_step(FIXTURES / "box.step")


def _viewport(qtbot, backend_name) -> Viewport:
    set_backend(backend_name)
    vp = Viewport()
    qtbot.addWidget(vp)
    vp.resize(400, 300)
    vp.show()
    return vp


@pytest.fixture
def bare(qtbot, backend_name):
    vp = _viewport(qtbot, backend_name)
    assert not vp.is_ready
    return vp


@pytest.fixture
def bare_model(bare, asm_model):
    bare.display_model(asm_model)
    return bare


@pytest.fixture
def occ(qtbot, backend_name, asm_model):
    """Viewport with a real windowless OCCT scene and ``asm_demo``; redraws are counted."""
    vp = _viewport(qtbot, backend_name)
    display, driver = ViewportBase._make_driver()
    vp.view = vp._create_scene(display, driver)
    vp.redraws = 0
    vp.immediate_redraws = 0

    def redraw() -> None:
        vp.redraws += 1

    def redraw_immediate() -> None:
        vp.immediate_redraws += 1

    vp._redraw = redraw  # a native viewport would call V3d_View.Redraw on a windowless view
    vp._redraw_immediate = redraw_immediate
    vp.display_model(asm_model)
    assert vp.is_ready
    yield vp
    vp._stop_animation()
    vp._overlays.forget()
    vp._selector = None
    vp._ais.clear()
    vp.view = None
    vp.context = None
    vp.viewer = None


def modes(vp, obj) -> int:
    from OCP.TColStd import TColStd_ListOfInteger

    out = TColStd_ListOfInteger()
    vp.context.ActivatedModes(obj, out)
    return out.Size()


def direction(vp) -> tuple[float, float, float]:
    d = vp.view.Camera().Direction()
    return (d.X(), d.Y(), d.Z())


def up_vector(vp) -> tuple[float, float, float]:
    u = vp.view.Camera().Up()
    return (u.X(), u.Y(), u.Z())


def wait_animation(qtbot, vp, timeout=3000):
    qtbot.waitUntil(lambda: not vp.is_animating, timeout=timeout)


def key_event(kind, key, mods=NoMod, auto_repeat=False):
    return QKeyEvent(kind, key, mods, "", auto_repeat)


def signals(signal):
    """Record every emission (a list of argument tuples collapsed to the value for one-arg signals)."""
    got = []

    def record(*args):
        got.append(args[0] if len(args) == 1 else args)

    signal.connect(record)
    return got


# ------------------------------------------------------------- selector_geometry
def test_selector_constants():
    assert SELECTOR_SIZE_FACTOR == pytest.approx(0.9)
    assert SELECTOR_MIN_EXTENT_FACTOR == pytest.approx(1.1)
    assert SELECTOR_TRANSPARENCY == pytest.approx(0.6)
    assert 0 < SELECTOR_FIT_MARGIN <= 0.5
    assert 100 <= ANIMATION_MS <= 1000


def test_selector_geometry_centre_and_side_for_a_box():
    bounds = ((0.0, 0.0, 0.0), (50.0, 30.0, 20.0))
    centre, side = selector_geometry(bounds)
    assert centre == pytest.approx((25.0, 15.0, 10.0))
    diag = math.dist(*bounds)
    assert side == pytest.approx(max(diag * 0.9, 50.0 * 1.1))
    assert side >= 50.0 * 1.1  # always wraps the largest extent
    assert side > max(b - a for a, b in zip(*bounds))


def test_selector_geometry_asm_demo(asm_model):
    centre, side = selector_geometry(asm_model.bounds)
    (x0, y0, z0), (x1, y1, z1) = asm_model.bounds
    assert centre == pytest.approx(((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2))
    assert side == pytest.approx(math.dist(*asm_model.bounds) * 0.9)
    assert side >= max(x1 - x0, y1 - y0, z1 - z0) * 1.1


def test_selector_geometry_long_thin_part_is_driven_by_the_extent():
    bounds = ((0.0, 0.0, 0.0), (1000.0, 1.0, 1.0))
    _, side = selector_geometry(bounds)
    diag = math.dist(*bounds)
    assert side == pytest.approx(max(diag * 0.9, 1000.0 * 1.1))
    assert side == pytest.approx(1100.0)


def test_selector_geometry_offset_bounds_centre():
    centre, _ = selector_geometry(((100.0, -40.0, 5.0), (140.0, 60.0, 25.0)))
    assert centre == pytest.approx((120.0, 10.0, 15.0))


def test_selector_geometry_degenerate_bounds():
    centre, side = selector_geometry(((5.0, 5.0, 5.0), (5.0, 5.0, 5.0)))
    assert centre == pytest.approx((5.0, 5.0, 5.0))
    assert side > 0 and math.isfinite(side)
    _, flat_side = selector_geometry(((0.0, 0.0, 0.0), (10.0, 10.0, 0.0)))
    assert flat_side > 0


def test_selector_geometry_view_cap():
    bounds = ((0.0, 0.0, 0.0), (100.0, 50.0, 20.0))
    _, free = selector_geometry(bounds)
    assert selector_geometry(bounds, max_side=free * 2)[1] == pytest.approx(free)  # a loose cap changes nothing
    assert selector_geometry(bounds, max_side=free)[1] == pytest.approx(free)
    assert selector_geometry(bounds, max_side=free / 4)[1] == pytest.approx(free / 4)
    centre, capped = selector_geometry(bounds, max_side=7.5)
    assert capped == pytest.approx(7.5) and centre == pytest.approx((50.0, 25.0, 10.0))  # the cap never moves it
    # None / zero / negative caps are "no cap"
    for bad in (None, 0, 0.0, -5.0):
        assert selector_geometry(bounds, max_side=bad)[1] == pytest.approx(free)


@pytest.mark.parametrize(
    "bounds",
    [
        ((0.0, 0.0, 0.0), (100.0, 50.0, 20.0)),
        ((0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),
        ((-500.0, 10.0, 0.0), (500.0, 12.0, 3.0)),  # a long thin plate
        ((0.0, 0.0, 0.0), (0.001, 0.002, 0.001)),  # tiny
        ((1e4, 1e4, 1e4), (1e4 + 2000.0, 1e4 + 10.0, 1e4 + 10.0)),  # far from the origin
    ],
)
def test_selector_geometry_new_contract_uncapped_and_always_encloses(bounds):
    """Step D polish: the viewport never caps the cube to the view (the camera backs out instead),
    so the geometry depends on the model only: side = max(0.9 x diagonal, 1.1 x largest extent)."""
    (x0, y0, z0), (x1, y1, z1) = bounds
    extent = (x1 - x0, y1 - y0, z1 - z0)
    diagonal = math.sqrt(sum(e * e for e in extent))
    centre, side = selector_geometry(bounds)
    assert side == pytest.approx(max(SELECTOR_SIZE_FACTOR * diagonal, SELECTOR_MIN_EXTENT_FACTOR * max(extent)))
    assert side >= max(extent) * SELECTOR_MIN_EXTENT_FACTOR - 1e-12  # wraps the largest extent
    assert centre == pytest.approx(((x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2))
    assert selector_geometry(bounds, None) == selector_geometry(bounds)  # max_side optional, default "no cap"


def test_selector_geometry_does_not_take_the_view_size_into_account():
    import inspect

    import pdm_viewer.viewer.view_selector as vs

    params = inspect.signature(selector_geometry).parameters
    assert list(params) == ["bounds", "max_side"]  # no view / viewport parameter
    assert params["max_side"].default is None
    assert not hasattr(vs, "SELECTOR_VIEW_FRACTION")  # the old view-fraction cap is gone


# --------------------------------------------------------- label / orientation tables
def test_side_labels_and_face_views_tables_agree():
    assert set(SIDE_LABELS) == set(FACE_VIEWS)
    assert sorted(SIDE_LABELS.values()) == ["BACK", "BOTTOM", "FRONT", "LEFT", "RIGHT", "TOP"]
    for orient, view in FACE_VIEWS.items():
        assert view in STANDARD_VIEWS
        assert SIDE_LABELS[orient].lower() == view  # FRONT <-> "front", TOP <-> "top" ...


def test_owner_orientation_with_fakes():
    sentinel = object()
    assert owner_orientation(SimpleNamespace(MainOrientation=lambda: sentinel)) is sentinel
    assert owner_orientation(None) is None
    assert owner_orientation(object()) is None
    assert owner_orientation(SimpleNamespace(other=1)) is None

    def boom():
        raise RuntimeError("no orientation")

    assert owner_orientation(SimpleNamespace(MainOrientation=boom)) is None


def test_owner_orientation_with_a_real_view_cube_owner():
    from OCP.AIS import AIS_ViewCube, AIS_ViewCubeOwner

    cube = AIS_ViewCube()
    for name in ("V3d_Zpos", "V3d_XposYnegZpos", "V3d_XnegYpos"):
        assert owner_orientation(AIS_ViewCubeOwner(cube, orientation(name))) == orientation(name)


def test_orientation_helper_resolves_names_and_rejects_garbage():
    from OCP.V3d import V3d_TypeOfOrientation

    assert orientation("V3d_Zpos") == V3d_TypeOfOrientation.V3d_Zpos
    with pytest.raises(AttributeError):
        orientation("V3d_Nonsense")


# ------------------------------------------------------------------ keeps_space_key
@pytest.mark.parametrize(
    "factory, expected",
    [
        (lambda: QLineEdit(), True),
        (lambda: QTextEdit(), True),
        (lambda: QPlainTextEdit(), True),
        (lambda: QSpinBox(), True),
        (lambda: QDoubleSpinBox(), True),
        (lambda: QDateEdit(), True),
        (lambda: QTreeView(), True),
        (lambda: QListWidget(), True),
        (lambda: QTableWidget(), True),
        (lambda: QComboBox(), False),
        (lambda: QPushButton("x"), True),
        (lambda: QCheckBox("x"), True),
        (lambda: QToolButton(), True),
        (lambda: QSlider(), True),
        (lambda: QSlider(Qt.Orientation.Horizontal), True),  # the Section panel slider (Step D polish)
        (lambda: QScrollBar(), True),  # any QAbstractSlider
        (lambda: QDial(), True),
        (lambda: QRadioButton("x"), True),  # any QAbstractButton
        (lambda: QLabel("x"), False),
        (lambda: QWidget(), False),
    ],
)
def test_keeps_space_key_matrix(qtbot, factory, expected):
    widget = factory()
    qtbot.addWidget(widget)
    assert ViewportBase.keeps_space_key(widget) is expected


def test_keeps_space_key_editable_combo_and_none(qtbot):
    combo = QComboBox()
    qtbot.addWidget(combo)
    combo.setEditable(True)
    assert ViewportBase.keeps_space_key(combo) is True
    combo.setEditable(False)
    assert ViewportBase.keeps_space_key(combo) is False
    assert ViewportBase.keeps_space_key(None) is False


def test_keeps_space_key_is_also_reachable_from_the_viewport_class(bare):
    assert bare.keeps_space_key(QLineEdit()) is True
    assert Viewport.keeps_space_key(QSpinBox()) is True
    assert issubclass(QSpinBox, QAbstractSpinBox)


# ------------------------------------------------------------ state, signal (bare)
def test_selector_starts_hidden(bare):
    assert bare.view_selector_visible() is False
    assert bare.is_animating is False


def test_show_returns_false_without_a_model_and_stays_hidden(bare):
    got = signals(bare.view_selector_changed)
    assert bare.show_view_selector() is False
    assert bare.view_selector_visible() is False
    assert bare.toggle_view_selector() is False
    assert got == []


def test_show_hide_toggle_with_signal(bare_model):
    vp = bare_model
    got = signals(vp.view_selector_changed)
    assert vp.show_view_selector() is True
    assert vp.view_selector_visible() is True and got == [True]
    assert vp.show_view_selector() is True  # idempotent: no second signal
    assert got == [True]
    vp.hide_view_selector()
    assert vp.view_selector_visible() is False and got == [True, False]
    vp.hide_view_selector()  # idempotent
    assert got == [True, False]
    assert vp.toggle_view_selector() is True
    assert vp.toggle_view_selector() is False
    assert got == [True, False, True, False]


def test_display_model_hides_the_selector(bare_model, box_model):
    vp = bare_model
    vp.show_view_selector()
    got = signals(vp.view_selector_changed)
    vp.display_model(box_model)
    assert vp.view_selector_visible() is False and got == [False]


def test_clear_hides_the_selector_and_show_then_fails(bare_model):
    vp = bare_model
    vp.show_view_selector()
    vp.clear()
    assert vp.view_selector_visible() is False
    assert vp.show_view_selector() is False  # the model is gone


@pytest.mark.parametrize("view", STANDARD_VIEWS)
def test_set_standard_view_hides_the_selector(bare_model, view):
    vp = bare_model
    vp.show_view_selector()
    vp.set_standard_view(view)
    assert vp.view_selector_visible() is False


def test_set_standard_view_unknown_name_leaves_the_selector_alone(bare_model):
    vp = bare_model
    vp.show_view_selector()
    with pytest.raises(ValueError):
        vp.set_standard_view("nonsense")
    assert vp.view_selector_visible() is True


def test_selection_api_keeps_working_while_the_selector_is_shown(bare_model):
    vp = bare_model
    vp.show_view_selector()
    vp.select(["0/1"])
    vp.hide(["0/2"])
    assert vp.selected() == ["0/1"] and vp.hidden() == {"0/2"}
    assert vp.view_selector_visible() is True  # tree clicks / API do not close it


def test_apply_selector_view_hides_the_selector_even_when_not_ready(bare_model):
    vp = bare_model
    vp.show_view_selector()
    vp.apply_selector_view("top")
    assert vp.view_selector_visible() is False
    vp.show_view_selector()
    vp.apply_selector_view("V3d_XposYnegZpos", animate=False)
    assert vp.view_selector_visible() is False


@pytest.mark.parametrize("bad", ["", "nonsense", "V3d_Nonsense", "front side"])
def test_apply_selector_view_unknown_name_raises_and_keeps_the_selector(bare_model, bad):
    vp = bare_model
    vp.show_view_selector()
    with pytest.raises(ValueError):
        vp.apply_selector_view(bad)
    assert vp.view_selector_visible() is True


def test_apply_selector_view_accepts_standard_names_case_insensitively(bare_model):
    vp = bare_model
    for name in ("TOP", "Front", "isometric", "V3d_Zpos"):
        vp.show_view_selector()
        vp.apply_selector_view(name)
        assert vp.view_selector_visible() is False


# -------------------------------------------------------------------- keys (bare)
def test_space_toggles_via_key_press_event(bare_model):
    vp = bare_model
    vp.setFocus()
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert vp.view_selector_visible() is True
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert vp.view_selector_visible() is False


def test_space_without_a_model_does_nothing(bare):
    QTest.keyClick(bare, Qt.Key.Key_Space)
    assert bare.view_selector_visible() is False


def test_key_press_event_direct_and_auto_repeat(bare_model):
    vp = bare_model
    vp.keyPressEvent(key_event(QEvent.Type.KeyPress, Qt.Key.Key_Space))
    assert vp.view_selector_visible() is True
    vp.keyPressEvent(key_event(QEvent.Type.KeyPress, Qt.Key.Key_Space, auto_repeat=True))
    assert vp.view_selector_visible() is True  # a held key does not flicker the selector
    vp.keyPressEvent(key_event(QEvent.Type.KeyPress, Qt.Key.Key_Space))
    assert vp.view_selector_visible() is False


def test_ctrl_space_does_not_toggle(bare_model):
    QTest.keyClick(bare_model, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
    assert bare_model.view_selector_visible() is False


def test_escape_hides_a_shown_selector_without_changing_the_view(bare_model):
    vp = bare_model
    vp.show_view_selector()
    QTest.keyClick(vp, Qt.Key.Key_Escape)
    assert vp.view_selector_visible() is False


def test_escape_with_the_selector_hidden_is_not_consumed(bare_model):
    ev = key_event(QEvent.Type.KeyPress, Qt.Key.Key_Escape)
    ev.setAccepted(True)
    bare_model.keyPressEvent(ev)
    assert ev.isAccepted() is False  # propagates to the parent / window shortcut


def test_shortcut_override_rules(bare_model):
    vp = bare_model

    def override(key):
        ev = key_event(QEvent.Type.ShortcutOverride, key)
        ev.setAccepted(False)
        vp.event(ev)
        return ev.isAccepted()

    assert override(Qt.Key.Key_Space) is True  # Space always belongs to the view while it has focus
    assert override(Qt.Key.Key_Escape) is False  # Esc reaches Clear Selection ...
    vp.show_view_selector()
    assert override(Qt.Key.Key_Escape) is True  # ... unless the selector is open
    assert override(Qt.Key.Key_H) is False
    assert override(Qt.Key.Key_S) is False


def test_other_keys_still_work_with_the_selector_open(occ):
    occ.show_view_selector()
    occ.fit_all()
    QTest.keyClick(occ, Qt.Key.Key_F)
    QTest.keyClick(occ, Qt.Key.Key_Left)
    assert occ.view_selector_visible() is True  # fitting / rotating does not close it


# --------------------------------------------------- real windowless scene: the cube
def test_selector_cube_is_built_around_the_model(occ, asm_model):
    occ.show_view_selector()
    cube = occ._selector
    assert cube is not None and occ.context.IsDisplayed(cube)
    centre, side = selector_geometry(asm_model.bounds)
    assert cube.Size() == pytest.approx(side)
    assert cube.LocalTransformation().TranslationPart().Coord() == pytest.approx(centre)
    assert cube.TransformPersistence() is None  # world space, not pinned to a corner
    assert cube.BoxTransparency() == pytest.approx(SELECTOR_TRANSPARENCY, abs=1e-3)
    from OCP.V3d import V3d_TypeOfOrientation as O

    for orient, label in SIDE_LABELS.items():
        assert cube.BoxSideLabel(getattr(O, orient)).ToCString() == label
    assert cube.ClipPlanes().ToOverrideGlobal() is True and cube.ClipPlanes().Size() == 0


def test_selector_is_not_part_bookkeeping(occ, asm_model):
    occ.show_view_selector()
    assert set(occ._ais) == set(asm_model.shapes)
    assert occ.node_id_for(occ._selector) == ""
    assert occ.selected() == [] and occ.hidden() == set()


def test_selector_cube_wraps_the_whole_model(occ, asm_model):
    (x0, y0, z0), (x1, y1, z1) = asm_model.bounds
    occ.show_view_selector()
    cx, cy, cz = occ._selector.LocalTransformation().TranslationPart().Coord()
    half = occ._selector.Size() / 2
    for lo, hi, c in ((x0, x1, cx), (y0, y1, cy), (z0, z1, cz)):
        assert c - half < lo and c + half > hi


def test_parts_are_not_pickable_while_the_selector_is_shown(occ):
    parts = list(occ._ais.values())
    assert all(modes(occ, p) >= 1 for p in parts)
    occ.show_view_selector()
    assert all(modes(occ, p) == 0 for p in parts)
    assert modes(occ, occ._selector) >= 1  # the cube's faces / edges / corners are
    occ.hide_view_selector()
    assert all(modes(occ, p) >= 1 for p in parts)  # picking is back


def test_hide_removes_the_cube_from_the_scene(occ):
    occ.show_view_selector()
    cube = occ._selector
    occ.hide_view_selector()
    assert occ._selector is None and not occ.context.IsDisplayed(cube)


def test_show_requests_a_redraw_and_signal_order(occ):
    before = occ.redraws
    occ.show_view_selector()
    assert occ.redraws > before


def test_hidden_parts_stay_hidden_and_unpickable_through_a_selector_cycle(occ):
    occ.hide(["0/1"])
    hidden_ais = occ._ais["0/1"]
    occ.show_view_selector()
    assert not occ.context.IsDisplayed(hidden_ais)
    occ.hide_view_selector()
    assert not occ.context.IsDisplayed(hidden_ais)
    assert occ.hidden() == {"0/1"}
    assert modes(occ, occ._ais["0/0"]) >= 1
    occ.show_all()
    assert occ.context.IsDisplayed(hidden_ais) and modes(occ, hidden_ais) >= 1


def test_showing_a_part_while_the_selector_is_open_does_not_make_it_pickable(occ):
    occ.hide(["0/1"])
    occ.show_view_selector()
    occ.show_all()
    part = occ._ais["0/1"]
    assert occ.context.IsDisplayed(part) and modes(occ, part) == 0
    occ.hide_view_selector()
    assert modes(occ, part) >= 1  # reactivated with the rest


def test_hiding_a_part_while_the_selector_is_open_keeps_it_hidden_after_closing(occ):
    occ.show_view_selector()
    occ.hide(["0/0"])
    occ.hide_view_selector()
    assert not occ.context.IsDisplayed(occ._ais["0/0"])
    assert occ.hidden() == {"0/0"}


def test_selection_state_survives_a_selector_cycle(occ):
    occ.select(["0/0", "0/2"])
    occ.show_view_selector()
    occ.hide_view_selector()
    assert occ.selected() == ["0/0", "0/2"]
    assert occ.context.NbSelected() == 2


def test_selector_cycles_do_not_leak_objects(occ):
    for _ in range(5):
        occ.show_view_selector()
        occ.hide_view_selector()
    assert occ._selector is None
    assert set(occ._ais) == set(load_step(FIXTURES / "asm_demo.step").shapes)


def test_toggle_twice_is_a_noop_for_the_scene(occ):
    before = [(k, modes(occ, a), bool(occ.context.IsDisplayed(a))) for k, a in occ._ais.items()]
    occ.toggle_view_selector()
    occ.toggle_view_selector()
    after = [(k, modes(occ, a), bool(occ.context.IsDisplayed(a))) for k, a in occ._ais.items()]
    assert before == after


def test_set_standard_view_and_display_model_hide_the_scene_selector(occ, box_model):
    occ.show_view_selector()
    cube = occ._selector
    occ.set_standard_view("front")
    assert not occ.view_selector_visible() and not occ.context.IsDisplayed(cube)
    assert direction(occ) == pytest.approx((0, 1, 0), abs=1e-6)
    occ.show_view_selector()
    occ.display_model(box_model)
    assert not occ.view_selector_visible() and occ._selector is None
    assert all(modes(occ, a) >= 1 for a in occ._ais.values())  # the new parts are pickable


def test_selector_cube_is_never_capped_by_the_view(occ, asm_model):
    """Step D polish: zoomed far in, the cube still encloses the model (the camera backs out)."""

    class Win:
        def Size(self):  # noqa: N802
            return (800, 600)

        def SetSize(self, *args):  # noqa: N802
            pass

    class View:
        def __init__(self, real):
            self._real = real

        def Convert(self, *args):  # noqa: N802
            if len(args) == 1:
                return args[0] * 0.01  # zoomed far in: a pixel is 0.01 units
            return self._real.Convert(*args)

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_window = occ._window
    occ._window = Win()
    real = occ.view
    occ.view = View(real)
    try:
        occ.show_view_selector()
        assert occ._selector.Size() == pytest.approx(selector_geometry(asm_model.bounds)[1])
    finally:
        occ.view = real
        occ._window = real_window


# --------------------------------------------------------------- camera orientations
EXPECTED_DIRECTIONS = {
    "front": (0, 1, 0),
    "back": (0, -1, 0),
    "top": (0, 0, -1),
    "bottom": (0, 0, 1),
    "left": (1, 0, 0),
    "right": (-1, 0, 0),
    "isometric": (-1 / math.sqrt(3), 1 / math.sqrt(3), -1 / math.sqrt(3)),
}


@pytest.mark.parametrize("name", STANDARD_VIEWS)
def test_apply_selector_view_standard_names(occ, name):
    occ.show_view_selector()
    occ.apply_selector_view(name, animate=False)
    assert direction(occ) == pytest.approx(EXPECTED_DIRECTIONS[name], abs=1e-6)
    assert occ.view_selector_visible() is False and occ._selector is None
    assert not occ.is_animating


def _signed_axes(name: str) -> tuple[int, int, int]:
    body = name.removeprefix("V3d_")
    vec = [0, 0, 0]
    for axis, letter in enumerate("XYZ"):
        if f"{letter}pos" in body:
            vec[axis] = 1
        elif f"{letter}neg" in body:
            vec[axis] = -1
    return tuple(vec)  # type: ignore[return-value]


def _axis_orientation_names() -> list[str]:
    from OCP.V3d import V3d_TypeOfOrientation

    return [n for n in V3d_TypeOfOrientation.__members__ if n[4] in "XYZ" and ("pos" in n or "neg" in n)]


def test_all_26_cube_orientations_are_known():
    names = _axis_orientation_names()
    assert len(names) == 26  # 6 faces + 12 edges + 8 corners
    assert len({_signed_axes(n) for n in names}) == 26


@pytest.mark.parametrize("name", _axis_orientation_names())
def test_every_face_edge_and_corner_orientation_points_the_camera_there(occ, name):
    """Click on a cube part V3d_XposYnegZpos => the camera looks from that side at the model."""
    sx, sy, sz = _signed_axes(name)
    norm = math.sqrt(sx * sx + sy * sy + sz * sz)
    occ.show_view_selector()
    occ.apply_selector_view(name, animate=False)
    d = direction(occ)
    assert d == pytest.approx((-sx / norm, -sy / norm, -sz / norm), abs=1e-6)  # eye on the (sx, sy, sz) side
    u = up_vector(occ)
    assert sum(a * b for a, b in zip(d, u)) == pytest.approx(0, abs=1e-6)  # up is perpendicular to the view
    if (sx, sy) != (0, 0):
        assert u[2] > 0  # Z stays up unless looking along Z
    assert occ.view_selector_visible() is False


@pytest.mark.parametrize("orient, view", sorted(FACE_VIEWS.items()))
def test_face_orientation_equals_the_matching_standard_view(occ, orient, view):
    occ.apply_selector_view(orient, animate=False)
    by_orientation = [*direction(occ), *up_vector(occ)]
    occ.apply_selector_view(view, animate=False)
    assert [*direction(occ), *up_vector(occ)] == pytest.approx(by_orientation, abs=1e-6)


def test_the_label_on_each_face_is_the_view_you_get(occ):
    for orient, label in SIDE_LABELS.items():
        occ.apply_selector_view(orient, animate=False)
        occ.apply_selector_view(label.lower(), animate=False)  # "TOP" -> "top" is a valid view name
        assert direction(occ) == pytest.approx(EXPECTED_DIRECTIONS[label.lower()], abs=1e-6)


# ------------------------------------------------- open animates out, dismiss animates back
def camera_state(vp):
    cam = vp.view.Camera()
    return cam.Eye().Coord() + cam.Center().Coord() + cam.Direction().Coord() + cam.Up().Coord() + (cam.Scale(),)


def zoomed_in(vp):
    """A non-default camera (front view, zoomed in) to restore to."""
    vp.set_standard_view("front")
    vp._stop_animation()
    vp.view.Camera().SetScale(vp.view.Camera().Scale() * 0.05)
    return camera_state(vp)


@pytest.fixture(autouse=True)
def _windowless_fit_backs_out(request, monkeypatch):
    """The windowless OCCT view has no pixel size, so the real fit (``_camera_fitting_selector``) cannot
    decide anything here (it is covered with a real window in ``test_overlays_realwindow.py``). For the
    camera save / restore logic let it return a camera 3x farther out, like a real "does not fit" case."""
    if "occ" not in request.fixturenames:
        return
    occ = request.getfixturevalue("occ")

    def fitting():
        from OCP.Graphic3d import Graphic3d_Camera

        end = Graphic3d_Camera()
        end.Copy(occ.view.Camera())
        end.SetScale(end.Scale() * 3.0)
        return end

    monkeypatch.setattr(occ, "_camera_fitting_selector", fitting)


def open_selector(qtbot, vp):
    assert vp.show_view_selector() is True
    wait_animation(qtbot, vp)


def test_opening_the_selector_animates_the_camera_out_without_blocking(qtbot, occ):
    before = zoomed_in(occ)
    t0 = time.perf_counter()
    occ.show_view_selector()
    assert (time.perf_counter() - t0) * 1000 < ANIMATION_MS  # returns at once, a QTimer drives the frames
    assert occ.is_animating is True and occ.view_selector_visible() is True
    assert occ._selector_camera is not None  # the pre-open camera is kept for Esc
    wait_animation(qtbot, occ)
    assert occ.view.Camera().Scale() == pytest.approx(before[-1] * 3.0, rel=1e-6)  # backed out to the fit
    assert direction(occ) == pytest.approx((0, 1, 0), abs=1e-6)  # same direction, only moved out


def test_opening_when_the_cube_already_fits_does_not_move_the_camera(qtbot, occ, monkeypatch):
    monkeypatch.setattr(occ, "_camera_fitting_selector", lambda: None)  # the real fit says "already visible"
    before = camera_state(occ)
    occ.show_view_selector()
    assert occ.is_animating is False and occ.view_selector_visible() is True
    assert camera_state(occ) == pytest.approx(before, abs=1e-9)
    assert occ._selector_camera is not None  # still saved, so Esc is a harmless restore
    occ.hide_view_selector()
    wait_animation(qtbot, occ)
    assert camera_state(occ) == pytest.approx(before, abs=1e-9)


@pytest.mark.parametrize("how", ["toggle", "hide", "key_esc"])
def test_dismissing_the_selector_animates_back_to_the_exact_pre_open_camera(qtbot, occ, how):
    before = zoomed_in(occ)
    open_selector(qtbot, occ)
    assert camera_state(occ) != pytest.approx(before, abs=1e-3)
    if how == "toggle":
        occ.toggle_view_selector()
    elif how == "hide":
        occ.hide_view_selector()
    else:
        occ.setFocus()
        QTest.keyClick(occ, Qt.Key.Key_Escape)
    assert occ.view_selector_visible() is False  # hides at once
    assert occ.is_animating is True  # the camera is on its way back (non-blocking)
    assert occ._selector_camera is None
    wait_animation(qtbot, occ)
    assert camera_state(occ) == pytest.approx(before, abs=1e-6)  # eye / at / up / scale


def test_dismissing_emits_view_changed_once_when_the_camera_lands(qtbot, occ):
    zoomed_in(occ)
    open_selector(qtbot, occ)
    got = signals(occ.view_changed)
    occ.hide_view_selector()
    assert got == []
    wait_animation(qtbot, occ)
    assert len(got) == 1


def test_hide_without_restore_keeps_the_current_camera(qtbot, occ):
    zoomed_in(occ)
    open_selector(qtbot, occ)
    opened = camera_state(occ)
    occ.hide_view_selector(restore_camera=False)
    assert occ.view_selector_visible() is False and occ.is_animating is False
    assert occ._selector_camera is None
    QTest.qWait(ANIMATION_MS + 100)
    assert camera_state(occ) == pytest.approx(opened, abs=1e-9)


def test_hide_while_the_open_animation_still_runs_returns_to_the_saved_camera(qtbot, occ):
    before = zoomed_in(occ)
    occ.show_view_selector()
    QTest.qWait(40)  # mid-flight
    occ.hide_view_selector()
    wait_animation(qtbot, occ)
    assert camera_state(occ) == pytest.approx(before, abs=1e-6)


def test_showing_again_does_not_resave_a_mid_animation_camera(qtbot, occ):
    before = zoomed_in(occ)
    occ.show_view_selector()
    QTest.qWait(40)
    occ.show_view_selector()  # already visible: a no-op, must not re-save the in-flight camera
    occ.hide_view_selector()
    wait_animation(qtbot, occ)
    assert camera_state(occ) == pytest.approx(before, abs=1e-6)


def test_hide_when_not_shown_is_a_noop(qtbot, occ):
    before = camera_state(occ)
    occ.hide_view_selector()
    assert not occ.is_animating and camera_state(occ) == pytest.approx(before, abs=1e-12)


@pytest.mark.parametrize("view", ["top", "isometric", "left"])
def test_set_standard_view_hides_without_restoring(qtbot, occ, view):
    zoomed_in(occ)
    open_selector(qtbot, occ)
    occ.set_standard_view(view)
    assert occ.view_selector_visible() is False and occ._selector_camera is None
    wait_animation(qtbot, occ)
    assert direction(occ) == pytest.approx(EXPECTED_DIRECTIONS[view], abs=1e-6)  # not the saved front camera


def test_display_model_and_clear_hide_without_restoring(qtbot, occ, box_model):
    zoomed_in(occ)
    open_selector(qtbot, occ)
    occ.display_model(box_model)
    assert occ.view_selector_visible() is False and occ._selector_camera is None
    QTest.qWait(ANIMATION_MS + 100)
    assert not occ.is_animating
    open_selector(qtbot, occ)
    occ.clear()
    assert occ.view_selector_visible() is False and occ._selector_camera is None
    QTest.qWait(ANIMATION_MS + 100)
    assert not occ.is_animating


# --------------------------------------------------------------------- animation
def test_animation_reaches_the_target_without_blocking(qtbot, occ):
    occ.apply_selector_view("top", animate=False)
    occ.show_view_selector()
    wait_animation(qtbot, occ)  # Step D polish: opening backs the camera out (its own animation)
    start = direction(occ)
    changed = signals(occ.view_changed)
    t0 = time.perf_counter()
    occ.apply_selector_view("front", animate=True)
    call_ms = (time.perf_counter() - t0) * 1000
    assert occ.is_animating is True and occ.view_selector_visible() is False
    assert call_ms < ANIMATION_MS  # the call returns at once; a QTimer drives the frames
    assert direction(occ) == pytest.approx(start, abs=0.05)  # still (about) where it started
    wait_animation(qtbot, occ)
    assert direction(occ) == pytest.approx((0, 1, 0), abs=1e-6)
    assert up_vector(occ) == pytest.approx((0, 0, 1), abs=1e-6)
    assert (time.perf_counter() - t0) * 1000 < ANIMATION_MS * 6
    assert len(changed) == 1  # view_changed once, when it lands
    assert occ.redraws >= 3  # frames were requested along the way


def test_animation_passes_through_intermediate_cameras(qtbot, occ):
    occ.apply_selector_view("top", animate=False)
    occ.apply_selector_view("front", animate=True)
    seen = []
    deadline = time.time() + 3
    while occ.is_animating and time.time() < deadline:
        QApplication.processEvents()
        seen.append(direction(occ))
        QTest.qWait(15)
    mids = [d for d in seen if abs(d[1]) > 0.05 and abs(d[2] + 1) > 0.05]
    assert mids, f"camera jumped straight to the end: {seen[:3]}"
    assert direction(occ) == pytest.approx((0, 1, 0), abs=1e-6)


def test_apply_selector_view_non_animated_is_immediate(occ):
    occ.apply_selector_view("right", animate=False)
    assert not occ.is_animating
    assert direction(occ) == pytest.approx((-1, 0, 0), abs=1e-6)


def test_a_new_selector_view_replaces_a_running_animation(qtbot, occ):
    occ.apply_selector_view("top", animate=False)
    occ.apply_selector_view("front", animate=True)
    QTest.qWait(40)
    occ.apply_selector_view("left", animate=True)
    wait_animation(qtbot, occ)
    assert direction(occ) == pytest.approx((1, 0, 0), abs=1e-6)


def test_set_standard_view_during_an_animation_wins(qtbot, occ):
    occ.apply_selector_view("top", animate=False)
    occ.apply_selector_view("front", animate=True)
    QTest.qWait(40)
    occ.set_standard_view("back")
    assert not occ.is_animating
    QTest.qWait(ANIMATION_MS + 100)  # no late timer tick may drag the camera away
    assert direction(occ) == pytest.approx((0, -1, 0), abs=1e-6)


def test_clear_and_release_during_an_animation_are_safe(qtbot, occ):
    occ.apply_selector_view("front", animate=True)
    assert occ.is_animating
    occ.clear()
    QTest.qWait(ANIMATION_MS + 100)
    assert not occ.is_animating  # nothing left running against a cleared scene


def test_release_occt_during_an_animation_is_safe(qtbot, occ, backend_name):
    if backend_name != "gl":
        pytest.skip("only the GL backend releases and re-creates its OCCT view")
    occ.apply_selector_view("front", animate=True)
    occ._release_occt()
    QTest.qWait(ANIMATION_MS + 100)  # the stale QTimer must not touch the released view
    assert not occ.is_ready and not occ.is_animating


def test_view_changed_emitted_by_the_non_animated_path(occ):
    got = signals(occ.view_changed)
    occ.apply_selector_view("bottom", animate=False)
    assert len(got) == 1


# ---------------------------------------------- click handling with real mouse events
class PickContext:
    """Proxy for the real ``AIS_InteractiveContext``: the test decides what is under the cursor."""

    def __init__(self, real):
        self._real = real
        self.owner = None  # what DetectedOwner() returns
        self.interactive = None  # what DetectedInteractive() returns
        self.move_to: list[tuple[int, int]] = []

    def MoveTo(self, x, y, *a):  # noqa: N802
        self.move_to.append((x, y))

    def HasDetected(self):  # noqa: N802
        return self.owner is not None or self.interactive is not None

    def DetectedOwner(self):  # noqa: N802
        return self.owner

    def DetectedInteractive(self):  # noqa: N802
        return self.interactive

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def clicking(occ):
    occ.context = PickContext(occ.context)
    yield occ
    occ.context = occ.context._real


def cube_owner(vp, name):
    from OCP.AIS import AIS_ViewCubeOwner

    return AIS_ViewCubeOwner(vp._selector, orientation(name))


def send(vp, kind, pos, button, buttons, mods=NoMod):
    p = QPointF(pos)
    QApplication.sendEvent(vp, QMouseEvent(kind, p, p, button, buttons, mods))


def click(vp, pos=QPoint(200, 150), button=Left, mods=NoMod):
    send(vp, QEvent.Type.MouseButtonPress, pos, button, button, mods)
    send(vp, QEvent.Type.MouseButtonRelease, pos, button, NoBtn, mods)


def hover(vp, pos):
    send(vp, QEvent.Type.MouseMove, pos, NoBtn, NoBtn)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("V3d_Zpos", (0, 0, -1)),  # TOP face
        ("V3d_Yneg", (0, 1, 0)),  # FRONT face
        ("V3d_Xpos", (-1, 0, 0)),  # RIGHT face
        ("V3d_Zneg", (0, 0, 1)),  # BOTTOM face
        ("V3d_XposYneg", (-1 / math.sqrt(2), 1 / math.sqrt(2), 0)),  # an edge
        ("V3d_XposYnegZpos", (-1 / math.sqrt(3), 1 / math.sqrt(3), -1 / math.sqrt(3))),  # the iso corner
        ("V3d_XnegYposZneg", (1 / math.sqrt(3), -1 / math.sqrt(3), 1 / math.sqrt(3))),
    ],
)
def test_clicking_a_cube_part_hides_it_and_animates_to_that_view(qtbot, clicking, name, expected):
    vp = clicking
    vp.apply_selector_view("isometric" if name != "V3d_XposYnegZpos" else "back", animate=False)
    vp.select(["0/0"])
    vp.show_view_selector()
    vp.context.owner = cube_owner(vp, name)
    vp.context.interactive = vp._selector
    clicked = signals(vp.part_clicked)
    vp.setFocus()
    click(vp)
    assert vp.view_selector_visible() is False
    assert vp.is_animating is True  # the camera is on its way (350 ms, timer driven)
    wait_animation(qtbot, vp)
    assert direction(vp) == pytest.approx(expected, abs=1e-6)
    assert clicked == []  # the click was consumed by the cube: no part click ...
    assert vp.selected() == ["0/0"]  # ... and the selection was not cleared


def test_click_on_top_face_is_done_within_a_second(qtbot, clicking):
    vp = clicking
    vp.show_view_selector()
    vp.context.owner = cube_owner(vp, "V3d_Zpos")
    vp.context.interactive = vp._selector
    t0 = time.perf_counter()
    click(vp)
    wait_animation(qtbot, vp, timeout=1000)
    assert time.perf_counter() - t0 < 1.0
    assert direction(vp) == pytest.approx((0, 0, -1), abs=1e-6)


def test_click_outside_the_cube_hides_it_and_does_the_normal_click(clicking):
    vp = clicking
    vp.select(["0/0"])
    before = vp.view.Camera().Eye().Coord()
    vp.show_view_selector()
    clicked = signals(vp.part_clicked)
    got_selection = signals(vp.selection_changed)
    click(vp)  # nothing under the cursor
    assert vp.view_selector_visible() is False
    vp._stop_animation()  # Step D polish: the camera returns to the pre-open camera
    assert vp.view.Camera().Eye().Coord() == pytest.approx(before, abs=1e-6)
    assert clicked == [""]  # a normal click on empty space ...
    assert vp.selected() == [] and got_selection[-1] == []  # ... which clears the selection


def test_click_outside_the_cube_on_a_part_selects_the_part(clicking):
    vp = clicking
    vp.show_view_selector()
    ais = vp._ais["0/2"]
    vp.context.interactive = ais  # a part is under the cursor (its owner is not a view-cube part)
    vp.context.owner = SimpleNamespace(name="part owner")
    clicked = signals(vp.part_clicked)
    click(vp)
    assert vp.view_selector_visible() is False
    assert clicked == ["0/2"]
    assert vp.selected() == ["0/2"]
    assert vp._selector_camera is None  # the camera is on its way back (Step D polish)


def test_face_click_goes_to_the_face_view_not_the_saved_camera(qtbot, clicking):
    vp = clicking
    zoomed_in(vp)
    open_selector(qtbot, vp)
    vp.context.owner = cube_owner(vp, "V3d_Zpos")
    vp.context.interactive = vp._selector
    click(vp)
    assert vp.view_selector_visible() is False and vp._selector_camera is None
    wait_animation(qtbot, vp)
    assert direction(vp) == pytest.approx((0, 0, -1), abs=1e-6)  # TOP, not the saved front camera


def test_click_outside_restores_the_camera_and_still_does_the_normal_click(qtbot, clicking):
    vp = clicking
    vp.select(["0/0"])
    before = zoomed_in(vp)
    open_selector(qtbot, vp)
    clicked = signals(vp.part_clicked)
    click(vp)  # nothing under the cursor
    assert vp.view_selector_visible() is False
    assert vp.is_animating is True  # on its way back
    wait_animation(qtbot, vp)
    assert camera_state(vp) == pytest.approx(before, abs=1e-6)
    assert clicked == [""] and vp.selected() == []


def test_click_outside_on_a_part_selects_it_then_restores_the_camera(qtbot, clicking):
    vp = clicking
    before = zoomed_in(vp)
    open_selector(qtbot, vp)
    vp.context.interactive = vp._ais["0/2"]
    vp.context.owner = SimpleNamespace(name="part owner")
    clicked = signals(vp.part_clicked)
    click(vp)
    wait_animation(qtbot, vp)
    assert clicked == ["0/2"] and vp.selected() == ["0/2"]
    assert camera_state(vp) == pytest.approx(before, abs=1e-6)


def test_ctrl_click_outside_toggles_like_a_normal_click(clicking):
    vp = clicking
    vp.select(["0/0"])
    vp.show_view_selector()
    vp.context.interactive = vp._ais["0/1"]
    vp.context.owner = SimpleNamespace()
    click(vp, mods=Qt.KeyboardModifier.ControlModifier)
    assert vp.view_selector_visible() is False
    assert vp.selected() == ["0/0", "0/1"]


def test_a_drag_starting_on_the_selector_is_not_a_click(clicking):
    vp = clicking
    vp.show_view_selector()
    opening = vp._animation  # Step D polish: opening may back the camera out
    vp.context.owner = cube_owner(vp, "V3d_Zpos")
    vp.context.interactive = vp._selector
    start = QPoint(200, 150)
    send(vp, QEvent.Type.MouseButtonPress, start, Left, Left)
    send(vp, QEvent.Type.MouseMove, start + QPoint(30, 20), NoBtn, Left)
    send(vp, QEvent.Type.MouseButtonRelease, start + QPoint(30, 20), Left, NoBtn)
    assert vp.view_selector_visible() is True and vp._animation is opening


def test_a_right_click_does_not_pick_a_cube_face(clicking):
    vp = clicking
    vp.show_view_selector()
    vp.context.owner = cube_owner(vp, "V3d_Zpos")
    vp.context.interactive = vp._selector
    click(vp, button=Right)  # a right click without movement does nothing (pan needs a drag)
    assert vp.view_selector_visible() is True and not vp.is_animating


def test_hover_on_cube_faces_requests_immediate_redraws_only_on_change(clicking):
    vp = clicking
    vp.show_view_selector()
    vp.context.owner = cube_owner(vp, "V3d_Zpos")
    vp.context.interactive = vp._selector
    hovered = signals(vp.part_hovered)
    base = vp.immediate_redraws
    hover(vp, QPoint(100, 100))
    assert vp.immediate_redraws == base + 1  # a new face under the cursor
    hover(vp, QPoint(101, 100))
    assert vp.immediate_redraws == base + 1  # same face: no redraw
    vp.context.owner = cube_owner(vp, "V3d_Xpos")
    hover(vp, QPoint(102, 100))
    assert vp.immediate_redraws == base + 2  # another face
    assert hovered == []  # the cube is not a part: no part_hovered


def test_hover_over_a_part_still_emits_part_hovered_without_the_selector(clicking):
    vp = clicking
    vp.context.interactive = vp._ais["0/0"]
    vp.context.owner = SimpleNamespace()
    hovered = signals(vp.part_hovered)
    hover(vp, QPoint(50, 50))
    assert hovered == ["0/0"]


def test_corner_cube_click_goes_to_that_view_and_hides_the_selector_state(qtbot, occ):
    occ.set_overlay_visible("view_cube", True)
    cube = occ._overlays.corner_cube
    occ.context = PickContext(occ.context)
    from OCP.AIS import AIS_ViewCubeOwner

    occ.context.owner = AIS_ViewCubeOwner(cube, orientation("V3d_Xneg"))
    occ.context.interactive = cube
    occ.select(["0/1"])
    clicked = signals(occ.part_clicked)
    click(occ)
    wait_animation(qtbot, occ)
    assert direction(occ) == pytest.approx((1, 0, 0), abs=1e-6)  # LEFT
    assert clicked == [] and occ.selected() == ["0/1"]
    assert occ.view_selector_visible() is False
    occ.context = occ.context._real


def test_corner_cube_click_on_empty_space_is_a_normal_click(occ):
    occ.set_overlay_visible("view_cube", True)
    occ.context = PickContext(occ.context)
    occ.select(["0/1"])
    click(occ)
    assert occ.selected() == []  # nothing under the cursor: empty-space click
    occ.context = occ.context._real


def test_clicks_do_nothing_special_when_no_cube_is_shown(clicking):
    vp = clicking
    vp.context.interactive = vp._ais["0/3/0"]
    vp.context.owner = SimpleNamespace()
    click(vp)
    assert vp.selected() == ["0/3/0"] and not vp.is_animating


# -------------------------------------------------------- window integration (focus, keys)
def _window(qtbot, tmp_path, backend_name, model=None) -> MainWindow:
    set_backend(backend_name)
    settings = QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings=settings)
    qtbot.addWidget(window)
    window.show()
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow, timeout=3000)
    if model is not None:
        loaded = []
        window.model_loaded.connect(loaded.append)
        window.open_file(model)
        qtbot.waitUntil(lambda: bool(loaded), timeout=30000)
    return window


@pytest.fixture
def loaded_window(qtbot, tmp_path, backend_name):
    return _window(qtbot, tmp_path, backend_name, FIXTURES / "asm_demo.step")


def enter(vp):
    QApplication.sendEvent(vp, QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10)))


def test_space_in_the_viewport_toggles_the_selector_and_the_toolbar_action(loaded_window):
    w = loaded_window
    vp, action = w.viewport, w.toolbar.view_selector_action
    vp.setFocus()
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert vp.view_selector_visible() and action.isChecked()
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert not vp.view_selector_visible() and not action.isChecked()


def test_toolbar_action_and_view_menu_entry_drive_the_selector(loaded_window):
    w = loaded_window
    vp, action = w.viewport, w.toolbar.view_selector_action
    assert action in w.view_menu.actions()  # the same QAction in the View menu
    action.trigger()
    assert vp.view_selector_visible() is True and action.isChecked() is True
    action.trigger()
    assert vp.view_selector_visible() is False and action.isChecked() is False


def test_toolbar_action_with_no_model_does_not_stay_checked(qtbot, tmp_path, backend_name):
    w = _window(qtbot, tmp_path, backend_name)
    w.toolbar.view_selector_action.trigger()
    assert w.viewport.view_selector_visible() is False
    assert w.toolbar.view_selector_action.isChecked() is False


def test_action_check_follows_programmatic_changes(loaded_window):
    w = loaded_window
    w.viewport.show_view_selector()
    assert w.toolbar.view_selector_action.isChecked()
    w.viewport.set_standard_view("front")  # a toolbar view button closes it
    assert not w.toolbar.view_selector_action.isChecked()
    w.viewport.show_view_selector()
    w.toolbar.top_action.trigger()
    assert not w.viewport.view_selector_visible()
    assert not w.toolbar.view_selector_action.isChecked()


def test_loading_another_file_closes_the_selector_and_unchecks_the_action(qtbot, loaded_window):
    w = loaded_window
    w.viewport.show_view_selector()
    loaded = []
    w.model_loaded.connect(loaded.append)
    w.open_file(FIXTURES / "box.step")
    qtbot.waitUntil(lambda: bool(loaded), timeout=30000)
    assert not w.viewport.view_selector_visible()
    assert not w.toolbar.view_selector_action.isChecked()


def test_space_typed_in_the_tree_filter_stays_in_the_filter(loaded_window):
    w = loaded_window
    edit = w.tree_panel.search_edit
    edit.setFocus()
    QTest.keyClick(edit, Qt.Key.Key_Space)
    QTest.keyClick(edit, Qt.Key.Key_Space)
    assert edit.text() == "  "
    assert not w.viewport.view_selector_visible()


def test_space_in_the_tree_toggles_the_part_checkbox_not_the_selector(loaded_window):
    w = loaded_window
    tree = w.tree_panel.tree
    index = w.tree_panel.index_for("0/0")
    assert index.isValid()
    tree.setFocus()
    tree.setCurrentIndex(index)
    assert w.viewport.hidden() == set()
    QTest.keyClick(tree, Qt.Key.Key_Space)
    assert w.viewport.hidden() == {"0/0"}  # the checkbox toggled: the part is hidden ...
    assert not w.viewport.view_selector_visible()  # ... and the selector did not open
    QTest.keyClick(tree, Qt.Key.Key_Space)
    assert w.viewport.hidden() == set()
    assert not w.viewport.view_selector_visible()


def test_hovering_the_viewport_takes_focus(loaded_window):
    w = loaded_window
    vp = w.viewport
    w.toolbar.fit_action  # noqa: B018 - make sure the toolbar exists
    w.statusBar().setFocus()
    w.tree_panel.expand_button.setFocus()  # a button uses Space itself: it keeps the focus
    assert not vp.hasFocus()
    enter(vp)
    assert not vp.hasFocus()
    w.tree_panel.expand_button.clearFocus()
    assert QApplication.focusWidget() is None
    enter(vp)
    assert vp.hasFocus()


@pytest.mark.parametrize("which", ["filter", "tree"])
def test_hovering_the_viewport_does_not_steal_focus_from_text_or_tree(loaded_window, which):
    w = loaded_window
    widget = w.tree_panel.search_edit if which == "filter" else w.tree_panel.tree
    widget.setFocus()
    assert widget.hasFocus()
    enter(w.viewport)
    assert widget.hasFocus() and not w.viewport.hasFocus()
    QTest.keyClick(widget, Qt.Key.Key_Space)  # typed where the user is typing
    assert not w.viewport.view_selector_visible()


def test_hovering_does_not_steal_focus_from_a_spin_box(loaded_window):
    w = loaded_window
    spins = w.findChildren(QAbstractSpinBox)
    if not spins:
        pytest.skip("no spin box in this window")
    spin = spins[0]
    w.section_dock.show()
    spin.setFocus()
    if not spin.hasFocus():
        pytest.skip("spin box is not focusable in this layout (dock hidden)")
    enter(w.viewport)
    assert spin.hasFocus()


def test_hovering_does_not_steal_focus_from_the_section_panel_slider(loaded_window):
    w = loaded_window
    slider = w.section_panel.slider
    w.section_dock.show()
    w.section_dock.raise_()
    slider.setFocus()
    if not slider.hasFocus():
        pytest.skip("the section slider is not focusable in this layout")
    assert ViewportBase.keeps_space_key(QApplication.focusWidget()) is True
    enter(w.viewport)
    assert slider.hasFocus() and not w.viewport.hasFocus()
    before = slider.value()
    QTest.keyClick(slider, Qt.Key.Key_Space)  # not a selector toggle, belongs to the slider
    assert not w.viewport.view_selector_visible()
    assert slider.value() == before


def test_hovering_does_not_steal_focus_from_a_push_button(loaded_window):
    w = loaded_window
    button = QPushButton("x", w)
    button.show()
    button.setFocus()
    assert button.hasFocus()
    enter(w.viewport)
    assert button.hasFocus() and not w.viewport.hasFocus()


def test_hovering_a_background_window_does_not_take_focus(qtbot, loaded_window):
    w = loaded_window
    other = QLineEdit()
    qtbot.addWidget(other)
    other.show()
    other.activateWindow()
    qtbot.waitUntil(other.isActiveWindow, timeout=3000)
    assert not w.isActiveWindow()
    enter(w.viewport)
    assert not w.viewport.hasFocus()


def test_click_gives_the_viewport_focus_even_from_the_filter(loaded_window):
    w = loaded_window
    w.tree_panel.search_edit.setFocus()
    click(w.viewport)
    assert w.viewport.hasFocus()


def test_escape_clears_the_selection_when_the_selector_is_hidden(loaded_window):
    w = loaded_window
    vp = w.viewport
    vp.select(["0/0"])
    vp.setFocus()
    QTest.keyClick(vp, Qt.Key.Key_Escape)
    assert vp.selected() == []  # reached the window's Clear Selection shortcut


def test_escape_only_hides_the_selector_when_it_is_shown(loaded_window):
    w = loaded_window
    vp = w.viewport
    vp.select(["0/0"])
    vp.setFocus()
    vp.show_view_selector()
    QTest.keyClick(vp, Qt.Key.Key_Escape)
    assert vp.view_selector_visible() is False
    assert vp.selected() == ["0/0"]  # first Esc closes the selector only
    QTest.keyClick(vp, Qt.Key.Key_Escape)
    assert vp.selected() == []  # the next one clears the selection


def test_space_then_escape_leaves_the_camera_alone(qtbot, loaded_window, backend_name):
    w = loaded_window
    vp = w.viewport
    vp.setFocus()
    QTest.keyClick(vp, Qt.Key.Key_Space)
    QTest.keyClick(vp, Qt.Key.Key_Escape)
    assert not vp.is_animating and not vp.view_selector_visible()


def test_h_shortcut_still_works_and_space_does_not_interfere(loaded_window):
    w = loaded_window
    vp = w.viewport
    vp.select(["0/0"])
    vp.setFocus()
    QTest.keyClick(vp, Qt.Key.Key_H)
    assert vp.hidden() == {"0/0"}
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert vp.view_selector_visible() is True
    QTest.keyClick(vp, Qt.Key.Key_Space)
    assert vp.hidden() == {"0/0"}
