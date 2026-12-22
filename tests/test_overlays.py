"""Scene overlays (PLAN-v2 item 2): reference planes, origin triad, corner view cube, Hide/Show Items.

Everything runs offscreen, on both viewport backends where it means something:

* pure helpers (``plane_rectangles``) are checked with no Qt and no OCP;
* the overlay flags / signals of the viewport API are checked on the bare widget;
* the overlay *objects* are checked against a **real, windowless OCCT scene** (an
  ``OpenGl_GraphicDriver`` + ``AIS_InteractiveContext`` + ``V3d_View`` that is never bound to
  a window, so nothing is drawn and no GL context is needed). That is enough to ask the real
  context whether an object is displayed, which selection modes are active on it, what its
  clip-plane list is and what its bounding box is;
* the toolbar / View menu / settings wiring is checked on the real ``MainWindow``.

Rendering itself (tint in the picture, caps with planes on, dock-sweep speed) is covered by
``tests/test_overlays_realwindow.py``.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QToolButton

from pdm_viewer import config
from pdm_viewer.model import load_step
from pdm_viewer.ui.main_window import MainWindow
from pdm_viewer.ui.view_toolbar import OVERLAY_SETTINGS, ViewToolbar
from pdm_viewer.viewer import DEFAULT_OVERLAYS, OVERLAY_NAMES, SectionState, Viewport, set_backend
from pdm_viewer.viewer.overlays import (
    PLANE_MIN_FRACTION,
    PLANE_SCALE,
    PLANE_TRANSPARENCY,
    PLANES,
    plane_rectangles,
)
from pdm_viewer.viewer.viewport import BACKEND_ENV_VAR, BACKENDS
from pdm_viewer.viewer.viewport_base import ViewportBase

FRONT, TOP, RIGHT = PLANES
FIXTURES = Path(__file__).resolve().parent / "fixtures"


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


@pytest.fixture
def bare(backend_name, qtbot):
    """Viewport with no OCCT view (offscreen: ``is_ready`` is False)."""
    set_backend(backend_name)
    vp = Viewport()
    qtbot.addWidget(vp)
    vp.resize(400, 300)
    vp.show()
    assert vp.backend == backend_name and not vp.is_ready
    return vp


@pytest.fixture
def occ(backend_name, qtbot, asm_model):
    """Viewport with a real windowless OCCT scene and ``asm_demo`` displayed; redraws are counted."""
    set_backend(backend_name)
    vp = Viewport()
    qtbot.addWidget(vp)
    vp.resize(400, 300)
    vp.show()
    display, driver = ViewportBase._make_driver()
    vp.view = vp._create_scene(display, driver)
    vp.redraws = 0

    def count_redraw() -> None:
        vp.redraws += 1

    vp._redraw = count_redraw  # the native backend would call V3d_View.Redraw on a windowless view
    vp._redraw_immediate = count_redraw
    assert vp.is_ready
    vp.display_model(asm_model)
    yield vp
    vp._overlays.forget()
    vp._selector = None
    vp._ais.clear()
    vp.view = None
    vp.context = None
    vp.viewer = None


def modes(vp, obj) -> int:
    """Number of activated selection modes of ``obj`` in the real context (0 = never pickable)."""
    from OCP.TColStd import TColStd_ListOfInteger

    out = TColStd_ListOfInteger()
    vp.context.ActivatedModes(obj, out)
    return out.Size()


def shown(vp, obj) -> bool:
    return bool(vp.context.IsDisplayed(obj))


def bbox(shape):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box, True)
    return box.Get()


def objects_of(vp):
    o = vp._overlays
    return o.planes, o.labels, o.origin


def signals(vp):
    got = []
    vp.overlays_changed.connect(got.append)
    return got


# --------------------------------------------------------- plane_rectangles (pure)
def test_overlay_names_and_defaults():
    assert OVERLAY_NAMES == ("planes", "origin", "triad", "view_cube")
    assert DEFAULT_OVERLAYS == {"planes": True, "origin": False, "triad": True, "view_cube": False}
    assert set(OVERLAY_SETTINGS) == set(OVERLAY_NAMES)
    assert PLANE_TRANSPARENCY == pytest.approx(0.88)
    assert PLANE_SCALE == pytest.approx(1.3)


def test_plane_specs_follow_solidworks_naming_and_tints():
    assert [p.name for p in PLANES] == ["Front", "Top", "Right"]
    assert (FRONT.axes, FRONT.normal_axis) == ((0, 2), 1)  # Front = XZ plane
    assert (TOP.axes, TOP.normal_axis) == ((0, 1), 2)  # Top = XY plane
    assert (RIGHT.axes, RIGHT.normal_axis) == ((1, 2), 0)  # Right = YZ plane
    for spec in PLANES:
        assert sorted((*spec.axes, spec.normal_axis)) == [0, 1, 2]
    blue, green, red = FRONT.color, TOP.color, RIGHT.color
    assert blue[2] == max(blue) and green[1] == max(green) and red[0] == max(red)


def _diag(bounds):
    lo, hi = bounds
    return math.dist(lo, hi)


@pytest.mark.parametrize(
    "bounds",
    [
        ((0.0, 0.0, 0.0), (50.0, 30.0, 20.0)),
        ((-8.0, -8.0, 0.0), (108.0, 80.0, 40.0)),
        ((100.0, -40.0, 5.0), (140.0, 60.0, 25.0)),  # not near the origin
        ((-1.0, -1.0, -1.0), (1.0, 1.0, 1.0)),
    ],
)
def test_plane_rectangles_sizes_centres_and_orientation(bounds):
    lo, hi = bounds
    centre = [(a + b) / 2 for a, b in zip(lo, hi)]
    extent = [b - a for a, b in zip(lo, hi)]
    floor = PLANE_MIN_FRACTION * _diag(bounds)  # a thin axis is padded up to this
    rects = plane_rectangles(bounds)
    assert [spec for spec, _, _ in rects] == list(PLANES)
    for spec, cmin, cmax in rects:
        n = spec.normal_axis
        assert cmin[n] == cmax[n] == pytest.approx(centre[n])  # flat, through the model centre
        for axis in spec.axes:
            size = cmax[axis] - cmin[axis]
            assert size == pytest.approx(max(extent[axis], floor) * PLANE_SCALE)  # 1.3 x the bbox on in-plane axes
            assert (cmin[axis] + cmax[axis]) / 2 == pytest.approx(centre[axis])  # centred
            assert cmin[axis] <= lo[axis] and cmax[axis] >= hi[axis]  # covers the model
            assert cmax[axis] > cmin[axis]


def test_plane_rectangles_asm_demo_matches_loader_bounds(asm_model):
    rects = {spec.name: (cmin, cmax) for spec, cmin, cmax in plane_rectangles(asm_model.bounds)}
    (x0, y0, z0), (x1, y1, z1) = asm_model.bounds
    # asm_demo: x 0..108, y -8..80, z 0..40 (to rounding)
    cmin, cmax = rects["Front"]
    assert cmax[0] - cmin[0] == pytest.approx((x1 - x0) * 1.3)
    assert cmax[2] - cmin[2] == pytest.approx((z1 - z0) * 1.3)
    assert cmin[1] == cmax[1] == pytest.approx((y0 + y1) / 2)
    cmin, cmax = rects["Top"]
    assert cmax[1] - cmin[1] == pytest.approx((y1 - y0) * 1.3)
    cmin, cmax = rects["Right"]
    assert cmin[0] == cmax[0] == pytest.approx((x0 + x1) / 2)


def test_plane_rectangles_box_model(box_model):
    for spec, cmin, cmax in plane_rectangles(box_model.bounds):
        assert all(cmax[a] > cmin[a] for a in spec.axes)
        assert cmax[spec.normal_axis] == cmin[spec.normal_axis]


def test_plane_rectangles_flat_bounds_get_minimum_size():
    """A flat part (no Z extent) still gets visible Front / Right planes (a fraction of the diagonal)."""
    bounds = ((0.0, 0.0, 0.0), (10.0, 10.0, 0.0))
    diag = _diag(bounds)
    by_name = {spec.name: (cmin, cmax) for spec, cmin, cmax in plane_rectangles(bounds)}
    cmin, cmax = by_name["Front"]
    assert cmax[0] - cmin[0] == pytest.approx(10.0 * 1.3)
    assert cmax[2] - cmin[2] == pytest.approx(PLANE_MIN_FRACTION * diag * 1.3)
    assert cmax[2] - cmin[2] > 0
    cmin, cmax = by_name["Right"]
    assert cmax[2] - cmin[2] > 0 and cmax[1] - cmin[1] == pytest.approx(13.0)


def test_plane_rectangles_degenerate_point_bounds_do_not_crash_or_collapse():
    for spec, cmin, cmax in plane_rectangles(((5.0, 5.0, 5.0), (5.0, 5.0, 5.0))):
        for axis in spec.axes:
            assert cmax[axis] > cmin[axis]
            assert math.isfinite(cmax[axis]) and math.isfinite(cmin[axis])


def test_plane_rectangles_thin_rod_keeps_square_enough_planes():
    # 100 long, 1 x 1 in section: the planes spanning the thin axes must not be slivers.
    bounds = ((0.0, 0.0, 0.0), (100.0, 1.0, 1.0))
    by_name = {spec.name: (cmin, cmax) for spec, cmin, cmax in plane_rectangles(bounds)}
    cmin, cmax = by_name["Right"]  # YZ plane: both axes thin
    assert cmax[1] - cmin[1] >= PLANE_MIN_FRACTION * 100 * 1.3 - 1e-9
    assert cmax[2] - cmin[2] >= PLANE_MIN_FRACTION * 100 * 1.3 - 1e-9


# ------------------------------------------------------------ overlay flag API (bare)
def test_defaults(bare):
    assert bare.overlays() == {"planes": True, "origin": False, "triad": True, "view_cube": False}
    assert [bare.overlay_visible(n) for n in OVERLAY_NAMES] == [True, False, True, False]


def test_overlays_returns_a_copy(bare):
    flags = bare.overlays()
    flags["planes"] = False
    assert bare.overlay_visible("planes") is True
    assert bare.overlays()["planes"] is True


def test_set_overlay_visible_toggles_and_emits_once(bare):
    got = signals(bare)
    bare.set_overlay_visible("planes", False)
    assert bare.overlay_visible("planes") is False
    assert got == [{"planes": False, "origin": False, "triad": True, "view_cube": False}]
    bare.set_overlay_visible("origin", True)
    assert bare.overlay_visible("origin") is True
    assert got[-1] == {"planes": False, "origin": True, "triad": True, "view_cube": False}
    assert len(got) == 2


def test_setting_the_same_value_emits_nothing(bare):
    got = signals(bare)
    bare.set_overlay_visible("planes", True)
    bare.set_overlay_visible("origin", False)
    bare.set_overlays(dict(DEFAULT_OVERLAYS))
    bare.set_overlays({})
    assert got == []


def test_set_overlays_applies_several_with_a_single_signal(bare):
    got = signals(bare)
    bare.set_overlays({"planes": False, "origin": True, "view_cube": True})
    assert bare.overlays() == {"planes": False, "origin": True, "triad": True, "view_cube": True}
    assert len(got) == 1 and got[0] == bare.overlays()


def test_set_overlays_coerces_truthy_values(bare):
    bare.set_overlays({"planes": 0, "origin": 1})
    assert bare.overlays()["planes"] is False and bare.overlays()["origin"] is True


@pytest.mark.parametrize("bad", ["", "plane", "Planes", "axes", "cube"])
def test_unknown_names_raise_value_error(bare, bad):
    with pytest.raises(ValueError):
        bare.overlay_visible(bad)
    with pytest.raises(ValueError):
        bare.set_overlay_visible(bad, True)
    with pytest.raises(ValueError):
        bare.set_overlays({bad: True})


def test_set_overlays_with_an_unknown_name_applies_nothing(bare):
    got = signals(bare)
    with pytest.raises(ValueError):
        bare.set_overlays({"planes": False, "bogus": True})
    assert bare.overlays() == dict(DEFAULT_OVERLAYS)  # not even the valid half
    assert got == []


def test_flags_are_tracked_without_a_model_and_survive_load_and_clear(bare, asm_model):
    bare.set_overlays({"planes": False, "view_cube": True})
    bare.display_model(asm_model)
    assert bare.overlays()["planes"] is False and bare.overlays()["view_cube"] is True
    bare.clear()
    assert bare.overlays()["planes"] is False and bare.overlays()["view_cube"] is True


def test_overlay_flags_never_touch_selection_or_visibility(bare, asm_model):
    bare.display_model(asm_model)
    bare.select(["0/0"])
    bare.hide(["0/1"])
    for name in OVERLAY_NAMES:
        bare.set_overlay_visible(name, not bare.overlay_visible(name))
    bare.set_overlays(dict.fromkeys(OVERLAY_NAMES, True))
    assert bare.selected() == ["0/0"]
    assert bare.hidden() == {"0/1"}


# ------------------------------------------------- real windowless OCCT scene: objects
def test_planes_labels_and_origin_are_built_after_load(occ):
    planes, labels, origin = objects_of(occ)
    assert len(planes) == 3 and len(labels) == 3 and origin is not None


def test_plane_geometry_matches_plane_rectangles(occ, asm_model):
    expected = plane_rectangles(asm_model.bounds)
    for ais, (spec, cmin, cmax) in zip(occ._overlays.planes, expected):
        got = bbox(ais.Shape())
        assert got[:3] == pytest.approx(cmin, abs=1e-3), spec.name
        assert got[3:] == pytest.approx(cmax, abs=1e-3), spec.name


def test_planes_displayed_by_default_origin_not(occ):
    planes, labels, origin = objects_of(occ)
    assert all(shown(occ, o) for o in (*planes, *labels))
    assert not shown(occ, origin)


def test_toggling_updates_the_context_display_state(occ):
    planes, labels, origin = objects_of(occ)
    occ.set_overlay_visible("planes", False)
    assert not any(shown(occ, o) for o in (*planes, *labels))
    occ.set_overlay_visible("planes", True)
    assert all(shown(occ, o) for o in (*planes, *labels))
    occ.set_overlay_visible("origin", True)
    assert shown(occ, origin)
    occ.set_overlay_visible("origin", False)
    assert not shown(occ, origin)


def test_toggling_requests_a_redraw(occ):
    before = occ.redraws
    occ.set_overlay_visible("origin", True)
    assert occ.redraws > before
    before = occ.redraws
    occ.set_overlay_visible("origin", True)  # unchanged: no work
    assert occ.redraws == before


def test_hide_all_and_show_all_via_set_overlays(occ):
    planes, labels, origin = objects_of(occ)
    occ.set_overlays(dict.fromkeys(OVERLAY_NAMES, True))
    assert all(shown(occ, o) for o in (*planes, *labels, origin, occ._overlays.corner_cube))
    occ.set_overlays(dict.fromkeys(OVERLAY_NAMES, False))
    assert not any(shown(occ, o) for o in occ._overlays.objects())


def test_overlay_objects_are_never_pickable(occ):
    planes, labels, origin = objects_of(occ)
    occ.set_overlays({"planes": True, "origin": True})
    for obj in (*planes, *labels, origin):
        assert modes(occ, obj) == 0, type(obj).__name__
    occ.set_overlay_visible("planes", False)
    occ.set_overlay_visible("planes", True)  # re-display must not make them pickable
    for obj in (*planes, *labels):
        assert modes(occ, obj) == 0
    parts = list(occ._ais.values())
    assert parts and all(modes(occ, p) >= 1 for p in parts)  # the parts, by contrast, are


def test_overlay_objects_are_not_part_bookkeeping(occ, asm_model):
    leaves = set(asm_model.shapes)
    assert set(occ._ais) == leaves  # no plane / label / origin in the part table
    for obj in occ._overlays.objects():
        assert occ.node_id_for(obj) == ""
    occ.set_overlays(dict.fromkeys(OVERLAY_NAMES, True))
    occ.select(list(leaves))
    assert set(occ.selected()) == leaves and occ.hidden() == set()
    occ.hide(["0/0"])
    assert occ.hidden() == {"0/0"}
    occ.clear_selection()
    assert occ.selected() == []
    occ.select(["plane", "Front", "origin", "triad"])  # overlay names are not leaves
    assert occ.selected() == []


def test_hiding_parts_leaves_overlays_displayed(occ, asm_model):
    planes, labels, origin = objects_of(occ)
    occ.set_overlay_visible("origin", True)
    occ.hide(list(asm_model.shapes))
    assert all(shown(occ, o) for o in (*planes, *labels, origin))
    occ.show_all()
    occ.isolate(["0/0"])
    assert all(shown(occ, o) for o in (*planes, *labels, origin))


def test_overlay_objects_ignore_the_section_clip_plane(occ):
    occ.set_overlays(dict.fromkeys(OVERLAY_NAMES, True))
    occ.set_section(SectionState(axis="X", position=25.0, capping=True))
    assert occ.view.ClipPlanes().Size() == 1  # the section plane is on the view ...
    for obj in occ._overlays.objects():
        planes = obj.ClipPlanes()
        # ... and overlay objects replace the view's list with an empty one
        if type(obj).__name__ == "AIS_ViewCube":
            continue
        assert planes is not None and planes.Size() == 0
        assert planes.ToOverrideGlobal() is True, type(obj).__name__
    corner = occ._overlays.corner_cube
    assert corner.ClipPlanes().ToOverrideGlobal() is True and corner.ClipPlanes().Size() == 0
    for part in occ._ais.values():  # parts are not exempt
        assert part.ClipPlanes() is None or not part.ClipPlanes().ToOverrideGlobal()


def test_section_state_change_does_not_rebuild_or_hide_overlays(occ):
    before = [id(o) for o in occ._overlays.objects()]
    occ.set_section(SectionState(axis="Y", position=10.0, capping=True))
    occ.set_section(None)
    assert [id(o) for o in occ._overlays.objects()] == before
    assert all(shown(occ, o) for o in (*occ._overlays.planes, *occ._overlays.labels))


def test_planes_are_rebuilt_on_every_display_model(occ, asm_model, box_model):
    old_planes = list(occ._overlays.planes)
    old_ids = [id(p) for p in old_planes]
    occ.display_model(box_model)
    new_planes = occ._overlays.planes
    assert len(new_planes) == 3
    assert [id(p) for p in new_planes] != old_ids
    assert not any(shown(occ, p) for p in old_planes)  # the old ones are gone from the scene
    for ais, (spec, cmin, cmax) in zip(new_planes, plane_rectangles(box_model.bounds)):
        assert bbox(ais.Shape())[:3] == pytest.approx(cmin, abs=1e-3)
        assert bbox(ais.Shape())[3:] == pytest.approx(cmax, abs=1e-3)
    assert all(shown(occ, p) for p in new_planes)  # flags re-applied
    occ.display_model(asm_model)
    assert len(occ._overlays.planes) == 3 and all(shown(occ, p) for p in occ._overlays.planes)


def test_rebuilt_planes_respect_the_current_flags(occ, box_model):
    occ.set_overlay_visible("planes", False)
    occ.display_model(box_model)
    assert not any(shown(occ, p) for p in occ._overlays.planes)
    occ.set_overlay_visible("planes", True)
    assert all(shown(occ, p) for p in occ._overlays.planes)


def test_clear_removes_model_overlays_and_keeps_flags(occ):
    occ.set_overlays({"origin": True, "view_cube": True})
    occ.clear()
    assert occ._overlays.planes == [] and occ._overlays.labels == [] and occ._overlays.origin is None
    assert occ.overlays() == {"planes": True, "origin": True, "triad": True, "view_cube": True}
    assert occ.model is None and occ.selected() == [] and occ.hidden() == set()
    cube = occ._overlays.corner_cube  # the corner cube does not depend on a model
    assert cube is not None and shown(occ, cube)


def test_flat_model_gets_planes_in_the_scene(occ, backend_name):
    class Flat:
        shapes: dict = {}
        colors: dict = {}
        bounds = ((0.0, 0.0, 0.0), (10.0, 10.0, 0.0))

    occ.model = Flat()  # only the bounds matter for the overlays
    occ._rebuild_overlays()
    assert len(occ._overlays.planes) == 3
    for ais in occ._overlays.planes:
        x0, y0, z0, x1, y1, z1 = bbox(ais.Shape())
        assert math.isfinite(x1 - x0) and (x1 - x0) + (y1 - y0) + (z1 - z0) > 0
    occ.model = None


def test_corner_cube_is_created_on_demand_and_removed(occ):
    assert occ._overlays.corner_cube is None  # off by default: never built
    occ.set_overlay_visible("view_cube", True)
    cube = occ._overlays.corner_cube
    assert cube is not None and shown(occ, cube)
    assert modes(occ, cube) >= 1  # the corner cube's faces are meant to be clicked
    assert occ.node_id_for(cube) == ""
    occ.set_overlay_visible("view_cube", False)
    assert not shown(occ, cube)
    occ.set_overlay_visible("view_cube", True)
    assert occ._overlays.corner_cube is cube and shown(occ, cube)  # reused, not rebuilt


def _persistence_offset(cube) -> tuple[int, int]:
    off = cube.TransformPersistence().Offset2d()
    return off.x(), off.y()


@pytest.mark.parametrize("ratio", [1.0, 1.5, 2.0, 3.0])
def test_make_corner_cube_scales_size_font_and_offset_with_the_pixel_ratio(ratio):
    from pdm_viewer.viewer.view_selector import CORNER_CUBE_FONT_FACTOR, make_corner_cube

    base = make_corner_cube(70.0, 1.0)
    cube = make_corner_cube(70.0, ratio)
    assert base.Size() == pytest.approx(70.0)
    assert cube.Size() == pytest.approx(70.0 * ratio)
    assert cube.FontHeight() == pytest.approx(70.0 * ratio * CORNER_CUBE_FONT_FACTOR)
    assert _persistence_offset(cube) == (int(70.0 * ratio * 1.1),) * 2
    assert cube.Size() / base.Size() == pytest.approx(ratio)


@pytest.mark.parametrize("bad", [0.0, 0.5, -2.0])
def test_make_corner_cube_never_shrinks_below_the_logical_size(bad):
    from pdm_viewer.viewer.view_selector import make_corner_cube

    assert make_corner_cube(70.0, bad).Size() == pytest.approx(70.0)


@pytest.mark.parametrize("ratio", [1.0, 2.0])
def test_viewport_corner_cube_follows_devicePixelRatioF(occ, monkeypatch, ratio):
    from pdm_viewer.viewer.overlays import CORNER_CUBE_SIZE

    monkeypatch.setattr(occ, "devicePixelRatioF", lambda: ratio)
    occ.set_overlay_visible("view_cube", True)
    cube = occ._overlays.corner_cube
    assert occ._overlays.pixel_ratio == pytest.approx(ratio)
    assert cube.Size() == pytest.approx(CORNER_CUBE_SIZE * ratio)
    assert cube.FontHeight() > 0.0
    assert modes(occ, cube) >= 1  # still pickable


def test_corner_cube_is_rebuilt_when_the_screen_dpr_changes(occ, monkeypatch):
    """Dragging the window from a DPR-1 to a DPR-2 screen: the old cube is removed, a larger one shown."""
    from pdm_viewer.viewer.overlays import CORNER_CUBE_SIZE

    ratio = {"v": 1.0}
    monkeypatch.setattr(occ, "devicePixelRatioF", lambda: ratio["v"])
    occ.set_overlay_visible("view_cube", True)
    small = occ._overlays.corner_cube
    assert small.Size() == pytest.approx(CORNER_CUBE_SIZE)
    ratio["v"] = 2.0
    occ._rebuild_overlays()  # what a screen change / display_model triggers
    big = occ._overlays.corner_cube
    assert big is not small
    assert big.Size() == pytest.approx(CORNER_CUBE_SIZE * 2.0)
    assert shown(occ, big) and not shown(occ, small)
    occ._rebuild_overlays()  # same ratio again: reused
    assert occ._overlays.corner_cube is big


def test_overlays_survive_a_gl_reinitialisation(occ, backend_name):
    """``_release_occt`` + ``_finish_init`` is what a GL context loss / reparent does."""
    if backend_name != "gl":
        pytest.skip("only the GL backend re-initialises its context")
    occ.set_overlays({"origin": True, "view_cube": True, "planes": True})
    occ.select(["0/0"])
    occ._release_occt()
    assert not occ.is_ready and occ._overlays.objects() == []
    assert occ.overlays()["origin"] is True and occ.selected() == ["0/0"]
    display, driver = ViewportBase._make_driver()
    view = occ._create_scene(display, driver)
    occ._finish_init(view)
    assert occ.is_ready
    assert len(occ._overlays.planes) == 3 and occ._overlays.origin is not None
    assert all(shown(occ, o) for o in (*occ._overlays.planes, occ._overlays.origin, occ._overlays.corner_cube))
    assert occ.selected() == ["0/0"]


def test_fit_all_uses_only_the_part_bounds(occ, asm_model):
    """Planes (1.3 x the model) and the view cube must not enlarge the fit box."""
    recorded: list[tuple] = []

    class Spy:
        def __init__(self, real):
            self._real = real

        def FitAll(self, *args):  # noqa: N802
            recorded.append(args)
            return self._real.FitAll(*args)

        def __getattr__(self, name):
            return getattr(self._real, name)

    occ.view = Spy(occ.view)
    boxes = []
    for flags in (
        dict.fromkeys(OVERLAY_NAMES, False),
        {"planes": True, "origin": False, "triad": True, "view_cube": False},
        dict.fromkeys(OVERLAY_NAMES, True),
    ):
        occ.set_overlays(flags)
        recorded.clear()
        occ.fit_all()
        box_args = [a for a in recorded if hasattr(a[0], "Get")]
        assert box_args, "fit_all should fit an explicit part bounding box"
        boxes.append(box_args[0][0].Get())
    assert boxes[1] == pytest.approx(boxes[0])
    assert boxes[2] == pytest.approx(boxes[0])
    (x0, y0, z0), (x1, y1, z1) = asm_model.bounds
    for got, want in zip(boxes[0], (x0, y0, z0, x1, y1, z1)):
        assert got == pytest.approx(want, abs=0.5)  # part bounds (+ OCCT tolerance), not 1.3x


def test_fit_all_ignores_hidden_parts_but_not_because_of_overlays(occ):
    recorded: list = []

    class Spy:
        def __init__(self, real):
            self._real = real

        def FitAll(self, *args):  # noqa: N802
            recorded.append(args)
            return self._real.FitAll(*args)

        def __getattr__(self, name):
            return getattr(self._real, name)

    occ.view = Spy(occ.view)
    occ.hide(["0/1", "0/2", "0/3/0"])  # only the red box stays
    recorded.clear()
    occ.fit_all()
    box = [a[0] for a in recorded if hasattr(a[0], "Get")][0].Get()
    assert box[3] < 60 and box[4] < 40  # just the 50 x 30 x 20 box, planes on


# ------------------------------------------------------------- toolbar / menu / settings
def _window(qtbot, tmp_path, backend_name) -> MainWindow:
    set_backend(backend_name)
    settings = QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings=settings)
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture
def window(qtbot, tmp_path, backend_name):
    return _window(qtbot, tmp_path, backend_name)


def checks(toolbar) -> dict[str, bool]:
    return {n: a.isChecked() for n, a in toolbar.overlay_actions.items()}


def saved_settings() -> dict:
    return json.loads(config.settings_path().read_text(encoding="utf-8"))


def test_toolbar_actions_and_object_names(window):
    tb = window.toolbar
    names = {
        "view_selector_action": tb.view_selector_action,
        "show_planes_action": tb.show_planes_action,
        "show_origin_action": tb.show_origin_action,
        "show_triad_action": tb.show_triad_action,
        "show_view_cube_action": tb.show_view_cube_action,
        "hide_all_items_action": tb.hide_all_items_action,
        "show_all_items_action": tb.show_all_items_action,
    }
    for object_name, action in names.items():
        assert action.objectName() == object_name
    assert tb.view_selector_action.isCheckable() and not tb.view_selector_action.isChecked()
    for name in OVERLAY_NAMES:
        assert tb.overlay_actions[name].isCheckable()
    assert not tb.hide_all_items_action.isCheckable() and not tb.show_all_items_action.isCheckable()
    assert tb.hide_show_menu.objectName() == "hide_show_menu"
    labels = [a.text() for a in tb.hide_show_menu.actions() if a.text()]
    assert labels == ["Planes", "Origin", "Axis Triad", "View Cube", "Hide All", "Show All"]


def test_hide_show_button_is_an_instant_popup_on_the_toolbar(window):
    tb = window.toolbar
    button = tb.hide_show_button
    assert isinstance(button, QToolButton) and button.objectName() == "hide_show_button"
    assert button.popupMode() == QToolButton.ToolButtonPopupMode.InstantPopup
    assert button.menu() is tb.hide_show_menu
    assert not button.icon().isNull()
    assert button.parent() is tb or tb.isAncestorOf(button)
    assert button.toolTip() == "Hide/Show Items"
    assert tb.widgetForAction(tb.view_selector_action) is not None
    assert not tb.view_selector_action.icon().isNull()


def test_view_menu_has_the_selector_and_the_hide_show_submenu(window):
    menu = window.view_menu
    assert window.toolbar.view_selector_action in menu.actions()
    submenus = [a.menu() for a in menu.actions() if a.menu() is not None]
    assert window.toolbar.hide_show_menu in submenus
    assert window.toolbar.hide_show_menu.title() == "Hide/Show Items"
    assert "View Selector" in window.toolbar.view_selector_action.text()


def test_initial_checks_mirror_the_viewport_defaults(window):
    assert window.viewport.overlays() == {"planes": True, "origin": False, "triad": True, "view_cube": False}
    assert checks(window.toolbar) == window.viewport.overlays()


@pytest.mark.parametrize("name", OVERLAY_NAMES)
def test_action_toggle_drives_the_viewport(window, name):
    action = window.toolbar.overlay_actions[name]
    want = not window.viewport.overlay_visible(name)
    action.trigger()
    assert action.isChecked() == want
    assert window.viewport.overlay_visible(name) == want
    action.trigger()
    assert window.viewport.overlay_visible(name) == (not want)


@pytest.mark.parametrize("name", OVERLAY_NAMES)
def test_viewport_change_updates_the_action_check(window, name):
    want = not window.viewport.overlay_visible(name)
    window.viewport.set_overlay_visible(name, want)
    assert window.toolbar.overlay_actions[name].isChecked() == want
    assert checks(window.toolbar) == window.viewport.overlays()


def test_programmatic_sync_does_not_echo_back(window):
    got = signals(window.viewport)
    window.viewport.set_overlay_visible("origin", True)
    assert len(got) == 1  # the checkbox sync must not toggle the viewport again


def test_hide_all_and_show_all_actions(window):
    tb, vp = window.toolbar, window.viewport
    tb.hide_all_items_action.trigger()
    assert vp.overlays() == dict.fromkeys(OVERLAY_NAMES, False)
    assert checks(tb) == dict.fromkeys(OVERLAY_NAMES, False)
    tb.show_all_items_action.trigger()
    assert vp.overlays() == dict.fromkeys(OVERLAY_NAMES, True)
    assert checks(tb) == dict.fromkeys(OVERLAY_NAMES, True)


def test_hide_all_emits_one_signal_and_one_save(window, monkeypatch):
    saves = []
    real_save = window.context.save
    monkeypatch.setattr(window.context, "save", lambda: saves.append(1) or real_save())
    got = signals(window.viewport)
    window.toolbar.hide_all_items_action.trigger()
    assert len(got) == 1
    assert len(saves) == 1


def test_toggling_saves_settings_immediately(window):
    window.toolbar.show_origin_action.trigger()
    data = saved_settings()
    assert data["show_origin"] is True
    assert data["show_planes"] is True and data["show_triad"] is True and data["show_view_cube"] is False
    assert window.context.settings.show_origin is True
    window.toolbar.show_planes_action.trigger()
    assert saved_settings()["show_planes"] is False


def test_hide_all_persists_every_flag(window):
    window.toolbar.hide_all_items_action.trigger()
    data = saved_settings()
    assert [data[f] for f in OVERLAY_SETTINGS.values()] == [False] * 4


def test_new_window_restores_the_saved_flags(qtbot, tmp_path, backend_name):
    first = _window(qtbot, tmp_path, backend_name)
    first.toolbar.show_planes_action.trigger()  # planes off
    first.toolbar.show_view_cube_action.trigger()  # cube on
    first.toolbar.show_origin_action.trigger()  # origin on
    first.toolbar.show_triad_action.trigger()  # triad off
    expected = {"planes": False, "origin": True, "triad": False, "view_cube": True}
    assert first.viewport.overlays() == expected
    first.close()
    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    second = _window(qtbot, tmp2, backend_name)  # a fresh window reads settings.json again
    assert second.viewport.overlays() == expected
    assert checks(second.toolbar) == expected
    assert second.context.settings.show_origin is True


def test_defaults_when_the_settings_file_has_no_overlay_keys(qtbot, tmp_path, backend_name):
    config.settings_path().parent.mkdir(parents=True, exist_ok=True)
    config.settings_path().write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    window = _window(qtbot, tmp_path, backend_name)
    assert window.viewport.overlays() == dict(DEFAULT_OVERLAYS)


def test_non_boolean_settings_values_fall_back_or_coerce_cleanly(qtbot, tmp_path, backend_name):
    config.settings_path().parent.mkdir(parents=True, exist_ok=True)
    config.settings_path().write_text(
        json.dumps({"show_planes": "no", "show_origin": "yes", "show_triad": [1], "show_view_cube": 1}),
        encoding="utf-8",
    )
    window = _window(qtbot, tmp_path, backend_name)
    flags = window.viewport.overlays()
    assert flags["planes"] is False and flags["origin"] is True
    assert flags["triad"] is True  # not recognisably boolean: default
    assert flags["view_cube"] is True
    assert all(isinstance(v, bool) for v in flags.values())


def test_settings_changed_reapplies_to_viewport_and_actions(window):
    new = config.Settings(**{**window.context.settings.__dict__})
    new.show_planes, new.show_origin, new.show_triad, new.show_view_cube = False, True, False, True
    window.context.apply_settings(new)  # what the Settings dialog does
    assert window.viewport.overlays() == {"planes": False, "origin": True, "triad": False, "view_cube": True}
    assert checks(window.toolbar) == window.viewport.overlays()


def test_settings_changed_signal_alone_reapplies(window):
    window.context.settings.show_origin = True
    window.context.settings.show_planes = False
    window.context.settings_changed.emit(window.context.settings)
    assert window.viewport.overlay_visible("origin") is True
    assert window.viewport.overlay_visible("planes") is False
    assert window.toolbar.show_origin_action.isChecked() is True
    assert window.toolbar.show_planes_action.isChecked() is False


def test_overlay_toggle_does_not_disturb_the_loaded_model(qtbot, tmp_path, backend_name, fixtures_dir):
    window = _window(qtbot, tmp_path, backend_name)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "asm_demo.step")
    window.viewport.select(["0/0"])
    window.viewport.hide(["0/1"])
    window.toolbar.hide_all_items_action.trigger()
    window.toolbar.show_all_items_action.trigger()
    assert window.viewport.selected() == ["0/0"] and window.viewport.hidden() == {"0/1"}
    assert window.tree_panel.hidden() == {"0/1"}


def test_standalone_toolbar_binds_without_a_context(qtbot, backend_name):
    set_backend(backend_name)
    vp = Viewport()
    qtbot.addWidget(vp)
    tb = ViewToolbar()
    qtbot.addWidget(tb)
    assert checks(tb) == dict(DEFAULT_OVERLAYS)  # defaults before binding
    tb.bind_overlays(vp)  # no context: nothing is saved, nothing crashes
    tb.show_planes_action.trigger()
    assert vp.overlay_visible("planes") is False
    vp.set_overlay_visible("view_cube", True)
    assert tb.show_view_cube_action.isChecked()
    tb.bind_overlays(Viewport())  # only the first call binds
    tb.show_origin_action.trigger()
    assert vp.overlay_visible("origin") is True


def test_icons_exist_and_refresh_after_theme_change(window):
    from pdm_viewer.ui import theme

    for icon_name in ("hide_show_items", "view_selector"):
        assert not theme.icon(icon_name).isNull()
    window.toolbar.refresh_icons()
    assert not window.toolbar.hide_show_button.icon().isNull()
    assert not window.toolbar.view_selector_action.icon().isNull()
