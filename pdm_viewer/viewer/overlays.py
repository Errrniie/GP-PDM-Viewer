"""Scene overlays: reference planes, origin triad, corner view cube (PLAN-v2 item 2).

Overlays are OCCT objects that decorate the scene but are not parts:

* never pickable (displayed with selection mode -1 and ``Deactivate``d), except the
  corner view cube, whose faces/edges/corners are meant to be clicked;
* never clipped by the section plane (an empty, global-overriding clip plane list);
* not in the viewport's selection / visibility / fit bookkeeping (they are not in
  ``Viewport._ais``).

:class:`Overlays` is owned by the viewport and only touches OCCT inside the
viewport's ``_gl()`` scope; it never draws (the caller requests a redraw).
The visible/hidden flags themselves live in the viewport (``Viewport.overlays()``)
so they are tracked offscreen as well.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Names of the toggleable overlay items (also the keys of Viewport.overlays()).
OVERLAY_PLANES = "planes"
OVERLAY_ORIGIN = "origin"
OVERLAY_TRIAD = "triad"
OVERLAY_VIEW_CUBE = "view_cube"
OVERLAY_NAMES: tuple[str, ...] = (OVERLAY_PLANES, OVERLAY_ORIGIN, OVERLAY_TRIAD, OVERLAY_VIEW_CUBE)
DEFAULT_OVERLAYS: dict[str, bool] = {
    OVERLAY_PLANES: True,
    OVERLAY_ORIGIN: False,
    OVERLAY_TRIAD: True,
    OVERLAY_VIEW_CUBE: False,
}

PLANE_SCALE = 1.3  # plane size relative to the model's bounding box (in-plane axes)
PLANE_TRANSPARENCY = 0.88
PLANE_MIN_FRACTION = 0.25  # a flat model still gets planes this fraction of its diagonal
PLANE_LABEL_HEIGHT = 13.0  # pixels
ORIGIN_SIZE_FRACTION = 0.12  # origin triad axis length relative to the model diagonal
CORNER_CUBE_SIZE = 70.0  # logical pixels (scaled by the device pixel ratio)


@dataclass(frozen=True)
class PlaneSpec:
    """One reference plane: name, the two in-plane axes (0=X, 1=Y, 2=Z) and its tint."""

    name: str
    axes: tuple[int, int]
    normal_axis: int
    color: tuple[float, float, float]


# Z-up, SolidWorks naming: Front = XZ, Top = XY, Right = YZ. Tints as requested
# (Front blue, Top green, Right red).
PLANES: tuple[PlaneSpec, ...] = (
    PlaneSpec("Front", (0, 2), 1, (0.30, 0.55, 1.00)),
    PlaneSpec("Top", (0, 1), 2, (0.35, 0.85, 0.40)),
    PlaneSpec("Right", (1, 2), 0, (1.00, 0.40, 0.35)),
)


def plane_rectangles(bounds) -> list[tuple[PlaneSpec, tuple[float, float, float], tuple[float, float, float]]]:
    """``(spec, corner_min, corner_max)`` for each plane, from model ``bounds``.

    Pure function (no OCP) so it is testable offscreen: each rectangle is centred
    on the model, ``PLANE_SCALE`` times the box on its two in-plane axes (at least
    ``PLANE_MIN_FRACTION`` of the diagonal), and lies in the plane through the
    model centre perpendicular to ``normal_axis`` (min == max on that axis).
    """
    (x0, y0, z0), (x1, y1, z1) = bounds
    lo, hi = (x0, y0, z0), (x1, y1, z1)
    centre = [(a + b) / 2.0 for a, b in zip(lo, hi)]
    extent = [b - a for a, b in zip(lo, hi)]
    diagonal = math.sqrt(sum(e * e for e in extent)) or 1.0
    out = []
    for spec in PLANES:
        cmin = list(centre)
        cmax = list(centre)
        for axis in spec.axes:
            half = max(extent[axis], PLANE_MIN_FRACTION * diagonal) * PLANE_SCALE / 2.0
            cmin[axis] = centre[axis] - half
            cmax[axis] = centre[axis] + half
        out.append((spec, tuple(cmin), tuple(cmax)))
    return out


def _quantity(rgb):
    from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor

    return Quantity_Color(rgb[0], rgb[1], rgb[2], Quantity_TypeOfColor.Quantity_TOC_sRGB)


def unclipped():
    """Clip-plane list that overrides the view's planes with none (section never cuts it)."""
    from OCP.Graphic3d import Graphic3d_SequenceOfHClipPlane

    planes = Graphic3d_SequenceOfHClipPlane()
    planes.SetOverrideGlobal(True)
    return planes


class Overlays:
    """OCCT objects for planes, origin triad and corner view cube of one viewport."""

    def __init__(self) -> None:
        self.planes: list = []  # AIS_Shape per plane
        self.labels: list = []  # AIS_TextLabel per plane
        self.origin = None  # AIS_Trihedron
        self.corner_cube = None  # AIS_ViewCube with corner transform persistence
        self._bounds = None
        self.pixel_ratio = 1.0  # device pixels per logical pixel (set by the viewport)
        self._corner_cube_ratio = None

    # ---------------------------------------------------------------- build
    def rebuild(self, context, bounds) -> None:
        """(Re)create the model-dependent overlays for ``bounds`` (None = no model).

        Objects are created but not displayed; :meth:`apply` shows them.
        """
        self.remove_model_overlays(context)
        self._bounds = bounds
        if bounds is None:
            return
        for spec, cmin, cmax in plane_rectangles(bounds):
            self.planes.append(self._make_plane(spec, cmin, cmax))
            self.labels.append(self._make_label(spec, cmin, cmax))
        self.origin = self._make_origin(bounds)

    @staticmethod
    def _make_plane(spec: PlaneSpec, cmin, cmax):
        from OCP.AIS import AIS_Shape
        from OCP.Aspect import Aspect_TypeOfLine
        from OCP.BRepBuilderAPI import BRepBuilderAPI_MakePolygon, BRepBuilderAPI_MakeFace
        from OCP.BRepMesh import BRepMesh_IncrementalMesh
        from OCP.gp import gp_Pnt
        from OCP.Prs3d import Prs3d_LineAspect

        a, b = spec.axes

        def point(u: float, v: float) -> gp_Pnt:
            p = list(cmin)
            p[a], p[b] = u, v
            return gp_Pnt(*p)

        u0, u1, v0, v1 = cmin[a], cmax[a], cmin[b], cmax[b]
        wire = BRepBuilderAPI_MakePolygon(point(u0, v0), point(u1, v0), point(u1, v1), point(u0, v1), True).Wire()
        face = BRepBuilderAPI_MakeFace(wire, True).Face()
        BRepMesh_IncrementalMesh(face, max(u1 - u0, v1 - v0), False, 0.5, False)  # auto-triangulation is off
        ais = AIS_Shape(face)
        drawer = ais.Attributes()
        ais.SetColor(_quantity(spec.color))
        ais.SetTransparency(PLANE_TRANSPARENCY)
        # Unlit: a constant faint tint from every angle (lit, a plane seen face-on under the
        # headlight turns into a bright white veil over the whole view).
        from OCP.Graphic3d import Graphic3d_TypeOfShadingModel

        drawer.ShadingAspect().Aspect().SetShadingModel(Graphic3d_TypeOfShadingModel.Graphic3d_TypeOfShadingModel_Unlit)
        drawer.SetFaceBoundaryDraw(True)
        drawer.SetFaceBoundaryAspect(Prs3d_LineAspect(_quantity(spec.color), Aspect_TypeOfLine.Aspect_TOL_SOLID, 1.0))
        ais.SetDisplayMode(1)
        # Push the plane fill slightly back so a part face lying in the plane wins the depth
        # test instead of z-fighting with it (e.g. a box top at the model's mid height).
        from OCP.Aspect import Aspect_PolygonOffsetMode

        ais.SetPolygonOffsets(int(Aspect_PolygonOffsetMode.Aspect_POM_Fill.value), 2.0, 4.0)
        ais.SetClipPlanes(unclipped())
        ais.SetAutoHilight(False)
        return ais

    @staticmethod
    def _make_label(spec: PlaneSpec, cmin, cmax):
        from OCP.AIS import AIS_TextLabel
        from OCP.gp import gp_Pnt
        from OCP.TCollection import TCollection_ExtendedString

        a, b = spec.axes
        corner = list(cmin)
        corner[a], corner[b] = cmax[a], cmax[b]  # the far (+,+) corner of the plane
        label = AIS_TextLabel()
        label.SetText(TCollection_ExtendedString(spec.name))
        label.SetPosition(gp_Pnt(*corner))
        label.SetColor(_quantity(tuple(min(1.0, c * 0.6 + 0.4) for c in spec.color)))
        label.SetHeight(PLANE_LABEL_HEIGHT)
        label.SetClipPlanes(unclipped())
        return label

    @staticmethod
    def _make_origin(bounds):
        from OCP.AIS import AIS_Trihedron
        from OCP.Geom import Geom_Axis2Placement
        from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
        from OCP.Prs3d import Prs3d_DatumParts

        (x0, y0, z0), (x1, y1, z1) = bounds
        diagonal = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2) or 1.0
        triad = AIS_Trihedron(Geom_Axis2Placement(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1), gp_Dir(1, 0, 0))))
        triad.SetSize(diagonal * ORIGIN_SIZE_FRACTION)
        colors = (
            (Prs3d_DatumParts.Prs3d_DatumParts_XAxis, (0.95, 0.25, 0.25)),
            (Prs3d_DatumParts.Prs3d_DatumParts_YAxis, (0.30, 0.85, 0.30)),
            (Prs3d_DatumParts.Prs3d_DatumParts_ZAxis, (0.30, 0.50, 1.00)),
        )
        from OCP.Graphic3d import Graphic3d_ZLayerId_Topmost
        from OCP.Prs3d import Prs3d_DatumMode

        triad.SetDatumDisplayMode(Prs3d_DatumMode.Prs3d_DM_Shaded)
        arrows = {
            Prs3d_DatumParts.Prs3d_DatumParts_XAxis: Prs3d_DatumParts.Prs3d_DatumParts_XArrow,
            Prs3d_DatumParts.Prs3d_DatumParts_YAxis: Prs3d_DatumParts.Prs3d_DatumParts_YArrow,
            Prs3d_DatumParts.Prs3d_DatumParts_ZAxis: Prs3d_DatumParts.Prs3d_DatumParts_ZArrow,
        }
        for part, rgb in colors:
            triad.SetDatumPartColor(part, _quantity(rgb))
            triad.SetDatumPartColor(arrows[part], _quantity(rgb))
        triad.SetDatumPartColor(Prs3d_DatumParts.Prs3d_DatumParts_Origin, _quantity((0.95, 0.95, 0.95)))
        triad.SetTextColor(_quantity((0.95, 0.95, 0.95)))
        # The model origin is often inside or behind a part: draw the triad on top.
        triad.SetZLayer(Graphic3d_ZLayerId_Topmost)
        triad.SetClipPlanes(unclipped())
        triad.SetAutoHilight(False)
        return triad

    def ensure_corner_cube(self, context=None):
        """The corner view cube (independent of the model), sized for ``pixel_ratio``.

        Rebuilt when the device pixel ratio changed (window moved to another screen);
        the old one is removed from ``context`` first.
        """
        if self.corner_cube is not None and self._corner_cube_ratio != self.pixel_ratio:
            if context is not None and context.IsDisplayed(self.corner_cube):
                context.Remove(self.corner_cube, False)
            self.corner_cube = None
        if self.corner_cube is None:
            from pdm_viewer.viewer.view_selector import make_corner_cube

            self.corner_cube = make_corner_cube(CORNER_CUBE_SIZE, self.pixel_ratio)
            self.corner_cube.SetClipPlanes(unclipped())
            self._corner_cube_ratio = self.pixel_ratio
        return self.corner_cube

    # -------------------------------------------------------------- display
    def apply(self, context, view, flags: dict[str, bool]) -> None:
        """Display / erase every overlay according to ``flags`` (does not redraw)."""
        planes = flags.get(OVERLAY_PLANES, False)
        for obj in (*self.planes, *self.labels):
            _set_shown(context, obj, planes, selectable=False)
        if self.origin is not None:
            _set_shown(context, self.origin, flags.get(OVERLAY_ORIGIN, False), selectable=False)
        if flags.get(OVERLAY_VIEW_CUBE, False):
            _set_shown(context, self.ensure_corner_cube(context), True, selectable=True)
        elif self.corner_cube is not None:
            _set_shown(context, self.corner_cube, False, selectable=True)
        set_corner_triad(view, flags.get(OVERLAY_TRIAD, False))

    def remove_model_overlays(self, context) -> None:
        for obj in (*self.planes, *self.labels, self.origin):
            if obj is not None and context is not None:
                context.Remove(obj, False)
        self.planes = []
        self.labels = []
        self.origin = None

    def forget(self) -> None:
        """Drop every OCCT reference (the context was cleared or released)."""
        self.planes = []
        self.labels = []
        self.origin = None
        self.corner_cube = None

    def objects(self) -> list:
        """Every overlay object that currently exists (for tests / diagnostics)."""
        out = [*self.planes, *self.labels]
        if self.origin is not None:
            out.append(self.origin)
        if self.corner_cube is not None:
            out.append(self.corner_cube)
        return out


def _set_shown(context, obj, shown: bool, *, selectable: bool) -> None:
    displayed = context.IsDisplayed(obj)
    if shown and not displayed:
        mode = obj.DisplayMode() if obj.HasDisplayMode() else 0
        context.Display(obj, mode, 0 if selectable else -1, False)
        if not selectable:
            context.Deactivate(obj)
    elif not shown and displayed:
        context.Erase(obj, False)


def set_corner_triad(view, shown: bool) -> None:
    """The small axis triad in the lower-left corner of the view."""
    from OCP.Aspect import Aspect_TypeOfTriedronPosition
    from OCP.Quantity import Quantity_Color, Quantity_NOC_WHITE
    from OCP.V3d import V3d_TypeOfVisualization

    if shown:
        view.TriedronDisplay(
            Aspect_TypeOfTriedronPosition.Aspect_TOTP_LEFT_LOWER,
            Quantity_Color(Quantity_NOC_WHITE),
            0.08,
            V3d_TypeOfVisualization.V3d_ZBUFFER,
        )
    else:
        view.TriedronErase()
