"""Space-bar view selector (SolidWorks style) and the corner view cube (PLAN-v2 item 2).

The selector is an ``AIS_ViewCube`` drawn *around the model*: no transform
persistence, a local translation to the model centre, side ~0.9 x the bounding-box
diagonal (never smaller than the largest extent), translucent, with FRONT/BACK/
TOP/BOTTOM/LEFT/RIGHT labels and selectable edges and corners. Clicking one of its
26 parts picks the matching view; the viewport animates the camera there with
:class:`CameraAnimation` (driven by a QTimer, one ``update()`` per tick, so the GL
backend never runs a blocking redraw loop).

The corner view cube (optional "Hide/Show Items" entry) is a plain ``AIS_ViewCube``
in the upper-right corner; clicks on it are handled the same way.

Nothing here draws or makes a GL context current: the viewport calls these helpers
inside its ``_gl()`` scope and requests redraws itself.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QObject, QTimer

SELECTOR_SIZE_FACTOR = 0.9  # cube side relative to the model's bounding-box diagonal
SELECTOR_MIN_EXTENT_FACTOR = 1.1  # ... but at least this times the largest extent
SELECTOR_TRANSPARENCY = 0.6
SELECTOR_BOX_COLOR = (0.82, 0.86, 0.92)
SELECTOR_TEXT_COLOR = (0.08, 0.10, 0.14)
SELECTOR_FIT_MARGIN = 0.12  # when the selector opens, the camera backs out until the cube fits with this margin
CORNER_CUBE_FONT_FACTOR = 0.22  # corner cube label height relative to its size (AIS default ~0.16)
ANIMATION_MS = 350
ANIMATION_TICK_MS = 15

# Face labels, Z-up (front looks along +Y). Orientation names are V3d_TypeOfOrientation members.
SIDE_LABELS: dict[str, str] = {
    "V3d_Yneg": "FRONT",
    "V3d_Ypos": "BACK",
    "V3d_Zpos": "TOP",
    "V3d_Zneg": "BOTTOM",
    "V3d_Xneg": "LEFT",
    "V3d_Xpos": "RIGHT",
}
# Standard view name for each face orientation (FRONT face -> "front", ...).
FACE_VIEWS: dict[str, str] = {
    "V3d_Yneg": "front",
    "V3d_Ypos": "back",
    "V3d_Zpos": "top",
    "V3d_Zneg": "bottom",
    "V3d_Xneg": "left",
    "V3d_Xpos": "right",
}


def selector_geometry(bounds, max_side: float | None = None) -> tuple[tuple[float, float, float], float]:
    """``(centre, side)`` of the selector cube for model ``bounds`` (pure, no OCP).

    The cube always encloses the model; the viewport moves the camera out instead
    of shrinking it (``SELECTOR_FIT_MARGIN``). ``max_side`` is an optional cap for
    other callers; the viewport does not pass one.
    """
    (x0, y0, z0), (x1, y1, z1) = bounds
    extent = (x1 - x0, y1 - y0, z1 - z0)
    centre = ((x0 + x1) / 2.0, (y0 + y1) / 2.0, (z0 + z1) / 2.0)
    diagonal = math.sqrt(sum(e * e for e in extent)) or 1.0
    side = max(diagonal * SELECTOR_SIZE_FACTOR, max(extent) * SELECTOR_MIN_EXTENT_FACTOR)
    if max_side is not None and max_side > 0:
        side = min(side, max_side)
    return centre, side


def orientation(name: str):
    """``V3d_TypeOfOrientation`` member from its name (e.g. ``"V3d_XposYnegZpos"``)."""
    from OCP.V3d import V3d_TypeOfOrientation

    return getattr(V3d_TypeOfOrientation, name)


def orientation_name(value) -> str:
    return getattr(value, "name", str(value).split(".")[-1])


def _quantity(rgb):
    from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor

    return Quantity_Color(rgb[0], rgb[1], rgb[2], Quantity_TypeOfColor.Quantity_TOC_sRGB)


def _style_cube(cube) -> None:
    from OCP.TCollection import TCollection_AsciiString

    for side, label in SIDE_LABELS.items():
        cube.SetBoxSideLabel(orientation(side), TCollection_AsciiString(label))
    cube.SetBoxColor(_quantity(SELECTOR_BOX_COLOR))
    cube.SetTextColor(_quantity(SELECTOR_TEXT_COLOR))
    cube.SetDrawEdges(True)
    cube.SetDrawVertices(True)
    cube.SetYup(False)


def make_selector_cube(bounds, max_side: float | None = None):
    """The translucent cube placed around the model (see :func:`selector_geometry`)."""
    from OCP.AIS import AIS_ViewCube
    from OCP.gp import gp_Trsf, gp_Vec

    from pdm_viewer.viewer.overlays import unclipped

    centre, side = selector_geometry(bounds, max_side)
    cube = AIS_ViewCube()
    cube.SetTransformPersistence(None)  # world space, not the corner
    _style_cube(cube)
    cube.SetDrawAxes(False)
    cube.SetSize(side, True)
    cube.SetBoxTransparency(SELECTOR_TRANSPARENCY)
    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(*centre))
    cube.SetLocalTransformation(trsf)
    cube.SetClipPlanes(unclipped())
    return cube


def make_corner_cube(size_px: float, pixel_ratio: float = 1.0):
    """A small view cube in the upper-right corner (transform persistence in pixels).

    ``size_px`` is in logical pixels; OCCT works in device pixels, so size, offset and
    label height are multiplied by ``pixel_ratio`` (2.0 on this machine's display).
    """
    from OCP.AIS import AIS_ViewCube
    from OCP.Aspect import Aspect_TypeOfTriedronPosition
    from OCP.Graphic3d import Graphic3d_TransformPers, Graphic3d_TransModeFlags, Graphic3d_Vec2i

    cube = AIS_ViewCube()
    _style_cube(cube)
    cube.SetDrawAxes(False)
    size = size_px * max(1.0, float(pixel_ratio))
    cube.SetSize(size, True)
    cube.SetFontHeight(size * CORNER_CUBE_FONT_FACTOR)
    cube.SetBoxTransparency(0.15)
    offset = int(size * 1.1)
    cube.SetTransformPersistence(
        Graphic3d_TransformPers(
            Graphic3d_TransModeFlags.Graphic3d_TMF_TriedronPers,
            Aspect_TypeOfTriedronPosition.Aspect_TOTP_RIGHT_UPPER,
            Graphic3d_Vec2i(offset, offset),
        )
    )
    return cube


def owner_orientation(owner):
    """The view orientation of a detected view-cube part, or None for anything else."""
    if owner is None:
        return None
    main = getattr(owner, "MainOrientation", None)
    if main is None:
        try:
            from OCP.AIS import AIS_ViewCubeOwner

            owner = AIS_ViewCubeOwner.DownCast(owner)  # type: ignore[attr-defined]
            main = owner.MainOrientation
        except Exception:
            return None
    try:
        return main()
    except Exception:
        return None


class CameraAnimation(QObject):
    """Animates a ``V3d_View`` camera from its current state to ``end`` without blocking.

    Each tick interpolates the camera (``AIS_AnimationCamera``) and calls
    ``on_frame()`` (the viewport's ``_redraw``); ``on_done()`` runs once at the end.
    """

    def __init__(self, parent: QObject, view, end_camera, on_frame, on_done, duration_ms: int = ANIMATION_MS) -> None:
        super().__init__(parent)
        from OCP.AIS import AIS_AnimationCamera
        from OCP.Graphic3d import Graphic3d_Camera
        from OCP.TCollection import TCollection_AsciiString

        self._view = view
        self._end = end_camera
        self._on_frame = on_frame
        self._on_done = on_done
        start = Graphic3d_Camera()
        start.Copy(view.Camera())
        self._anim = AIS_AnimationCamera(TCollection_AsciiString("view_selector"), view)
        self._anim.SetCameraStart(start)
        self._anim.SetCameraEnd(end_camera)
        self._anim.SetOwnDuration(max(0.001, duration_ms / 1000.0))
        self._timer = QTimer(self)
        self._timer.setInterval(ANIMATION_TICK_MS)
        self._timer.timeout.connect(self._tick)
        self.finished = False

    def start(self) -> None:
        self._anim.StartTimer(0.0, 1.0, True, False)
        self._on_frame()
        self._timer.start()

    def _tick(self) -> None:
        try:
            self._anim.UpdateTimer()
            done = self._anim.IsStopped()
        except Exception:
            done = True
        self._on_frame()
        if done:
            self.finish()

    def finish(self) -> None:
        """Jump to the end camera and stop (safe to call more than once)."""
        if self.finished:
            return
        self.finished = True
        self._timer.stop()
        try:
            self._anim.Stop()
        except Exception:
            pass
        self._view.Camera().Copy(self._end)
        self._on_frame()
        self._on_done()
