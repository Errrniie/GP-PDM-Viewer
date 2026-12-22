"""Backend-independent part of the 3D viewport.

:class:`ViewportBase` is a plain-Python mixin that holds everything the two
viewport backends share: the scene (one ``AIS_Shape`` per leaf), the selection
list, the hidden set, the section plane, the camera helpers, the mouse/keyboard
state machine and the public signals. The backends add the window / OpenGL
plumbing:

* :class:`pdm_viewer.viewer.gl_viewport.GLViewport` (``QOpenGLWidget``; default)
* :class:`pdm_viewer.viewer.native_viewport.NativeViewport` (native HWND)

A backend class is ``class X(ViewportBase, <QWidget subclass>)`` and implements
the hooks in the "backend hooks" section below. Use the facade
``pdm_viewer.viewer.Viewport`` to construct one.

Rendering contract: shared code never calls ``V3d_View.Redraw`` directly. It
calls ``_redraw()`` (full frame) or ``_redraw_immediate()`` (hover layer only);
the GL backend turns those into ``update()`` so OpenGL only runs in ``paintGL``.
Shared code that touches OCCT presentations or picking runs inside
``with self._gl():`` so the GL backend can make its context current. The view is
created with ``SetImmediateUpdate(False)``: camera calls (``Rotation``, ``Pan``,
``SetProj`` ...) never draw by themselves.

Under the offscreen/minimal Qt platforms used by tests no backend creates the
OCCT view: ``is_ready`` stays False, ``display_model`` just stores the model and
camera methods are no-ops. Selection, visibility, section and the mouse drag
state are tracked in Python in every case.
"""

from __future__ import annotations

import contextlib
import ctypes
import math
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QPoint, Qt, Signal
from PySide6.QtGui import QContextMenuEvent, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
)

from pdm_viewer.viewer.overlays import DEFAULT_OVERLAYS, OVERLAY_NAMES, Overlays
from pdm_viewer.viewer.section import SectionState, plane_point_normal

if TYPE_CHECKING:
    from OCP.AIS import AIS_Shape

    from pdm_viewer.model.loader import LoadedModel

ctypes.pythonapi.PyCapsule_New.restype = ctypes.py_object
ctypes.pythonapi.PyCapsule_New.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]

DEFAULT_PART_COLOR: tuple[float, float, float] = (0.72, 0.74, 0.76)
SELECTION_COLOR: tuple[float, float, float] = (1.0, 0.6, 0.1)  # orange-amber
HOVER_COLOR: tuple[float, float, float] = (0.70, 0.85, 1.0)  # light blue-white
CAPPING_COLOR: tuple[float, float, float] = (0.80, 0.80, 0.80)  # fallback cap colour
BG_TOP: tuple[float, float, float] = (0.36, 0.42, 0.52)
BG_BOTTOM: tuple[float, float, float] = (0.11, 0.13, 0.17)
CLICK_TOLERANCE_PX = 4
ARROW_ROTATE_DEG = 15.0
ARROW_PAN_PX = 40
WHEEL_ZOOM_PX_PER_NOTCH = 15  # 120 angle units = one notch
FIT_MARGIN = 0.05
SHADED_MODE = 1  # AIS_Shaded
MSAA_SAMPLES = 4

STANDARD_VIEWS: tuple[str, ...] = ("front", "back", "top", "bottom", "left", "right", "isometric")
# Platforms on which Qt gives us a real window/OpenGL context that OCCT can render into.
NATIVE_PLATFORMS = ("windows",)

# Drag modes of the mouse state machine (``Viewport.drag_mode``).
DRAG_NONE = ""
DRAG_ROTATE = "rotate"
DRAG_PAN = "pan"
DRAG_ZOOM = "zoom"


def hwnd_capsule(win_id: int) -> object:
    """Wrap a native window handle in the PyCapsule that OCP's window classes expect."""
    return ctypes.pythonapi.PyCapsule_New(int(win_id), None, None)


def _orientation(name: str):
    from OCP.V3d import V3d_TypeOfOrientation as O

    # Z-up convention (as in SolidWorks "Front" = looking along +Y onto XZ).
    table = {
        "front": O.V3d_Yneg,
        "back": O.V3d_Ypos,
        "top": O.V3d_Zpos,
        "bottom": O.V3d_Zneg,
        "left": O.V3d_Xneg,
        "right": O.V3d_Xpos,
        "isometric": O.V3d_XposYnegZpos,
    }
    return table[name]


def _srgb(c: tuple[float, float, float]):
    from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor

    return Quantity_Color(c[0], c[1], c[2], Quantity_TypeOfColor.Quantity_TOC_sRGB)


def drag_mode_for(button: Qt.MouseButton, modifiers: Qt.KeyboardModifier) -> str:
    """Mouse map (SolidWorks style): which drag a button press starts.

    Middle = rotate, Ctrl+middle = pan, Shift+middle = zoom, right = pan.
    Left (selection) and every other button start no drag.
    """
    if button == Qt.MouseButton.RightButton:
        return DRAG_PAN
    if button == Qt.MouseButton.MiddleButton:
        if modifiers & Qt.KeyboardModifier.ControlModifier:
            return DRAG_PAN
        if modifiers & Qt.KeyboardModifier.ShiftModifier:
            return DRAG_ZOOM
        return DRAG_ROTATE
    return DRAG_NONE


class ViewportBase:
    """Shared viewport logic. See docs/CONVENTIONS.md "Viewer API" and section 8.

    Mixed into a QWidget subclass by each backend; never instantiated alone.
    """

    #: "gl" or "native"; set by the backend classes.
    backend: str = ""

    view_changed = Signal()
    part_clicked = Signal(str)  # node_id, or "" when clicking empty space
    part_hovered = Signal(str)  # node_id, or "" when nothing is under the cursor
    selection_changed = Signal(list)  # list[str] of selected leaf node_ids
    visibility_changed = Signal(set)  # set[str] of hidden leaf node_ids
    section_changed = Signal(object)  # SectionState | None
    overlays_changed = Signal(dict)  # {overlay name: shown}; see OVERLAY_NAMES
    view_selector_changed = Signal(bool)  # Space-bar view selector shown / hidden

    def _init_state(self) -> None:
        """Python-side state. Backends call this from ``__init__`` after the Qt base."""
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(200, 150)

        self.model: LoadedModel | None = None
        self._ais: dict[str, AIS_Shape] = {}
        self._perspective = False
        self._hovered = ""
        self._selected: list[str] = []
        self._hidden: set[str] = set()
        self._section: SectionState | None = None
        self._clip_plane = None  # Graphic3d_ClipPlane while attached to the view
        self._saved_camera = None  # Graphic3d_Camera kept across a GL re-initialisation

        # OCCT objects (kept as attributes so they are not garbage-collected).
        self._display = None
        self._driver = None
        self._window = None
        self.viewer = None
        self.view = None
        self.context = None

        self._press_pos: QPoint | None = None
        self._press_button = Qt.MouseButton.NoButton
        self._last_pos = QPoint()
        self._drag_mode = DRAG_NONE
        self._known_size: tuple[int, int] | None = None

        # Overlays (planes, origin, triad, corner cube) and the Space-bar view selector.
        self._overlay_flags: dict[str, bool] = dict(DEFAULT_OVERLAYS)
        self._overlays = Overlays()
        self._selector_visible = False
        self._selector = None  # AIS_ViewCube around the model while shown
        self._animation = None  # view_selector.CameraAnimation while the camera moves
        self._selector_camera = None  # Graphic3d_Camera from before the selector opened
        self._hover_key: object = None

    # ------------------------------------------------------------ backend hooks
    def _redraw(self) -> None:
        """Request a full redraw (GL: ``update()``; native: ``V3d_View.Redraw``)."""
        raise NotImplementedError

    def _redraw_immediate(self) -> None:
        """Request a redraw of the immediate (hover highlight) layer only."""
        self._redraw()

    @contextlib.contextmanager
    def _gl(self) -> Iterator[None]:
        """Context in which OCCT may touch OpenGL outside a paint (GL: ``makeCurrent``)."""
        yield

    def _sync_size(self, force: bool = False) -> None:
        """Tell OCCT about the current window size (camera aspect) if it changed."""
        raise NotImplementedError

    def _dump(self, path: Path) -> bool:
        """Write the view to ``path`` (called only when ready, parent folder exists)."""
        raise NotImplementedError

    # ------------------------------------------------------------------ setup
    @property
    def is_ready(self) -> bool:
        """True once the OCCT V3d view exists and is bound to a window."""
        return self.view is not None

    @property
    def drag_mode(self) -> str:
        """Current mouse drag: "" (none), "rotate", "pan" or "zoom". Tracked offscreen too."""
        return self._drag_mode

    @staticmethod
    def _make_driver(**options):
        """``OpenGl_GraphicDriver`` with the given ``ChangeOptions()`` fields set."""
        from OCP.Aspect import Aspect_DisplayConnection
        from OCP.OpenGl import OpenGl_GraphicDriver

        display = Aspect_DisplayConnection()
        driver = OpenGl_GraphicDriver(display, False)
        opts = driver.ChangeOptions()  # NOT Options(): it raises ("non-copyable")
        for key, value in options.items():
            setattr(opts, key, value)
        return display, driver

    def _create_scene(self, display, driver):
        """Viewer, interactive context and an (unbound) view. Returns the view."""
        from OCP.AIS import AIS_InteractiveContext
        from OCP.V3d import V3d_Viewer

        self._display = display
        self._driver = driver
        self.viewer = V3d_Viewer(driver)
        self.viewer.SetDefaultLights()
        self.viewer.SetLightOn()
        view = self.viewer.CreateView()
        self.context = AIS_InteractiveContext(self.viewer)

        drawer = self.context.DefaultDrawer()
        # Use the triangulation computed by the loader; do not re-mesh per part.
        drawer.SetAutoTriangulation(False)
        drawer.SetFaceBoundaryDraw(True)
        drawer.FaceBoundaryAspect().SetColor(_srgb((0.08, 0.08, 0.08)))
        self._configure_highlight_styles()
        return view

    def _finish_init(self, view) -> None:
        """Configure a view already bound to its window, then rebuild the scene from Python state."""
        from OCP.Aspect import Aspect_GradientFillMethod

        # Camera calls must never draw on their own: drawing goes through _redraw().
        view.SetImmediateUpdate(False)
        view.SetBgGradientColors(
            _srgb(BG_TOP), _srgb(BG_BOTTOM), Aspect_GradientFillMethod.Aspect_GradientFillMethod_Vertical, False
        )
        try:
            view.ChangeRenderingParams().NbMsaaSamples = MSAA_SAMPLES
        except Exception:  # pragma: no cover - depends on driver/binding
            pass
        self.view = view
        self._apply_projection()
        saved, self._saved_camera = self._saved_camera, None
        if saved is not None:
            view.Camera().Copy(saved)
            self._apply_projection()
        else:
            view.SetProj(_orientation("isometric"))
        self._sync_size(force=True)
        if self.model is not None:
            self._show_model(self.model)
            self._apply_visibility()
            self._apply_selection()
        self._apply_section()
        self._rebuild_overlays()
        if self._selector_visible:
            self._apply_selector()
        if self.model is not None and saved is None:
            self.fit_all()
        else:
            self._redraw()

    def _configure_highlight_styles(self) -> None:
        """Selection = shaded orange-amber; hover = shaded light blue-white.

        ``SetDisplayMode(1)`` makes the highlight a shaded presentation so whole
        faces light up, not just the wireframe/boundary edges.
        """
        from OCP.Prs3d import Prs3d_TypeOfHighlight as H

        styles = (
            (H.Prs3d_TypeOfHighlight_Selected, SELECTION_COLOR),
            (H.Prs3d_TypeOfHighlight_LocalSelected, SELECTION_COLOR),
            (H.Prs3d_TypeOfHighlight_Dynamic, HOVER_COLOR),
            (H.Prs3d_TypeOfHighlight_LocalDynamic, HOVER_COLOR),
        )
        for kind, color in styles:
            style = self.context.HighlightStyle(kind)
            style.SetColor(_srgb(color))
            style.SetDisplayMode(SHADED_MODE)
            style.SetTransparency(0.0)

    def _release_occt(self) -> None:
        """Drop every OCCT object (GL backend: called with the GL context current).

        The Python state (model, selection, hidden set, section, camera) is kept
        so a later initialisation rebuilds the same scene.
        """
        view, context = self.view, self.context
        if view is not None:
            try:
                from OCP.Graphic3d import Graphic3d_Camera

                camera = Graphic3d_Camera()
                camera.Copy(view.Camera())
                self._saved_camera = camera
            except Exception:  # pragma: no cover - defensive
                self._saved_camera = None
        self.view = None  # not ready from here on
        self._stop_animation()
        self._overlays.forget()
        self._selector = None
        self._hover_key = None
        if context is not None:
            with contextlib.suppress(Exception):
                context.RemoveAll(False)
        if view is not None:
            with contextlib.suppress(Exception):
                if self._clip_plane is not None:
                    view.RemoveClipPlane(self._clip_plane)
            with contextlib.suppress(Exception):
                view.Remove()
        self._ais.clear()
        self._clip_plane = None
        self._hovered = ""
        self._known_size = None
        self.context = None
        del context, view
        self.viewer = None
        self._window = None
        self._driver = None
        self._display = None

    def _px(self, pos) -> tuple[int, int]:
        """Qt logical position -> OCCT device pixels."""
        ratio = self.devicePixelRatioF()
        return int(round(pos.x() * ratio)), int(round(pos.y() * ratio))

    # ---------------------------------------------------------------- display
    def display_model(self, model: LoadedModel) -> None:
        """Show every leaf of ``model`` as one shaded AIS_Shape (replaces the scene).

        Selection and hidden state are reset; the section plane is kept.
        """
        self.clear()
        self.model = model
        if not self.is_ready:
            return
        self._show_model(model)
        self._rebuild_overlays()
        self._redraw()

    def _show_model(self, model: LoadedModel) -> None:
        from OCP.AIS import AIS_Shape

        material = self._part_material()
        with self._gl():
            for node_id, shape in model.shapes.items():
                ais = AIS_Shape(shape)
                rgb = model.colors.get(node_id) or DEFAULT_PART_COLOR
                ais.SetMaterial(material)
                ais.SetColor(_srgb(rgb))
                ais.SetDisplayMode(SHADED_MODE)
                self.context.Display(ais, SHADED_MODE, 0, False)
                self._ais[node_id] = ais

    @staticmethod
    def _part_material():
        """Matte plastic: the default material blows flat faces out to white under the headlight."""
        from OCP.Graphic3d import Graphic3d_MaterialAspect, Graphic3d_NameOfMaterial
        from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor

        material = Graphic3d_MaterialAspect(Graphic3d_NameOfMaterial.Graphic3d_NameOfMaterial_Plastified)
        material.SetSpecularColor(Quantity_Color(0.12, 0.12, 0.12, Quantity_TypeOfColor.Quantity_TOC_RGB))
        material.SetShininess(0.35)
        return material

    def clear(self) -> None:
        """Remove everything from the scene and forget the model (selection and hidden reset)."""
        had_selection = bool(self._selected)
        had_hidden = bool(self._hidden)
        self._selector_camera = None
        self._set_selector_state(False)
        self.model = None
        self._hovered = ""
        self._selected = []
        self._hidden = set()
        if self.is_ready:
            self._stop_animation()
            with self._gl():
                self.context.RemoveAll(False)
                self._overlays.forget()
                self._selector = None
                self._hover_key = None
            self._ais.clear()
            self._rebuild_overlays()  # model-independent items: corner cube, triad
            self._redraw()
        self._ais.clear()
        if had_selection:
            self.selection_changed.emit([])
        if had_hidden:
            self.visibility_changed.emit(set())

    def node_id_for(self, interactive) -> str:
        """node_id of an AIS object displayed by this viewport, or ""."""
        if interactive is None:
            return ""
        for node_id, ais in self._ais.items():
            if ais is interactive or ais == interactive:
                return node_id
        # pybind11 may hand back a new wrapper for the same C++ object: compare shapes.
        shape_of = getattr(interactive, "Shape", None)
        if shape_of is not None:
            try:
                shape = shape_of()
            except Exception:
                return ""
            for node_id, ais in self._ais.items():
                if ais.Shape().IsEqual(shape):
                    return node_id
        return ""

    def _leaf_ids(self) -> list[str]:
        return list(self.model.shapes) if self.model is not None else []

    def _known(self, node_ids: Iterable[str]) -> list[str]:
        """De-duplicated ids in order; restricted to model leaves when a model is shown."""
        seen: set[str] = set()
        out: list[str] = []
        leaves = set(self.model.shapes) if self.model is not None else None
        for node_id in node_ids:
            node_id = str(node_id)
            if node_id in seen or (leaves is not None and node_id not in leaves):
                continue
            seen.add(node_id)
            out.append(node_id)
        return out

    # -------------------------------------------------------------- selection
    def selected(self) -> list[str]:
        """Selected leaf node_ids, in selection order."""
        return list(self._selected)

    def select(self, node_ids: Iterable[str], *, exclusive: bool = True) -> None:
        """Select leaf ``node_ids`` (replace when ``exclusive``, else add).

        Hidden parts may be selected; they stay hidden. Emits selection_changed
        when the selection changes. If ids were given but none of them is a known
        leaf, the selection is left unchanged. An empty ``node_ids`` with
        ``exclusive=True`` clears the selection (same as ``clear_selection``).
        """
        requested = [str(i) for i in node_ids]
        ids = self._known(requested)
        if requested and not ids:
            return
        if exclusive:
            new = ids
        else:
            new = list(self._selected) + [i for i in ids if i not in self._selected]
        self._set_selection(new)

    def clear_selection(self) -> None:
        self._set_selection([])

    def toggle_selected(self, node_id: str) -> None:
        """Add ``node_id`` to the selection, or remove it if already selected."""
        if node_id in self._selected:
            self._set_selection([i for i in self._selected if i != node_id])
        else:
            self.select([node_id], exclusive=False)

    def _set_selection(self, ids: list[str]) -> None:
        if ids == self._selected:
            return
        self._selected = list(ids)
        if self.is_ready:
            self._apply_selection()
            self._redraw()
        self.selection_changed.emit(list(self._selected))

    def _apply_selection(self) -> None:
        """Mirror ``_selected`` into the AIS context (visible parts only). Does not draw."""
        with self._gl():
            self.context.ClearSelected(False)
            for node_id in self._selected:
                ais = self._ais.get(node_id)
                if ais is not None and node_id not in self._hidden:
                    self.context.AddOrRemoveSelected(ais, False)

    # ------------------------------------------------------------- visibility
    def hidden(self) -> set[str]:
        """Hidden leaf node_ids."""
        return set(self._hidden)

    def set_visible(self, node_ids: Iterable[str], visible: bool) -> None:
        ids = set(self._known(node_ids))
        new = (self._hidden - ids) if visible else (self._hidden | ids)
        self._set_hidden(new)

    def hide(self, node_ids: Iterable[str] | None = None) -> None:  # type: ignore[override]
        """Hide the given parts. ``hide()`` without arguments is QWidget.hide()."""
        if node_ids is None:
            super().hide()
            return
        self.set_visible(node_ids, False)

    def show(self, node_ids: Iterable[str] | None = None) -> None:  # type: ignore[override]
        """Show the given parts. ``show()`` without arguments is QWidget.show()."""
        if node_ids is None:
            super().show()
            return
        self.set_visible(node_ids, True)

    def isolate(self, node_ids: Iterable[str]) -> None:
        """Show only ``node_ids``; hide every other leaf. No-op if no id is a known leaf."""
        keep = set(self._known(node_ids))
        if not keep:
            return
        self._set_hidden(set(self._leaf_ids()) - keep)

    def show_all(self) -> None:
        self._set_hidden(set())

    def _set_hidden(self, hidden: set[str]) -> None:
        if hidden == self._hidden:
            return
        self._hidden = set(hidden)
        if self.is_ready:
            self._apply_visibility()
            self._apply_selection()
            self._redraw()
        self.visibility_changed.emit(set(self._hidden))

    def _apply_visibility(self) -> None:
        """Erase hidden parts (kept in the context for a fast re-display), display the rest."""
        with self._gl():
            for node_id, ais in self._ais.items():
                shown = self.context.IsDisplayed(ais)
                if node_id in self._hidden:
                    if shown:
                        self.context.Erase(ais, False)
                elif not shown:
                    self.context.Display(ais, SHADED_MODE, -1 if self._selector_visible else 0, False)

    # ---------------------------------------------------------------- section
    def section(self) -> SectionState | None:
        return self._section

    def set_section(self, state: SectionState | None) -> None:
        """Apply a section plane (``None`` or ``enabled=False`` removes the cut)."""
        if state == self._section:
            return
        self._section = state
        if self.is_ready:
            self._apply_section()
            self._redraw()
        self.section_changed.emit(state)

    def _apply_section(self) -> None:
        state = self._section
        with self._gl():
            if state is None or not state.enabled:
                if self._clip_plane is not None:
                    self.view.RemoveClipPlane(self._clip_plane)
                    self._clip_plane = None
                return
            from OCP.gp import gp_Dir, gp_Pln, gp_Pnt
            from OCP.Graphic3d import Graphic3d_ClipPlane

            (px, py, pz), (nx, ny, nz) = plane_point_normal(state)
            pln = gp_Pln(gp_Pnt(px, py, pz), gp_Dir(nx, ny, nz))
            if self._clip_plane is None:
                plane = Graphic3d_ClipPlane(pln)
                plane.SetCappingHatchOff()
                plane.SetCappingMaterial(self._capping_material())
                plane.SetCappingColor(_srgb(CAPPING_COLOR))
                # Caps take each part's own material/colour where OCCT supports it.
                plane.SetUseObjectMaterial(True)
                self.view.AddClipPlane(plane)
                self._clip_plane = plane
            else:
                self._clip_plane.SetEquation(pln)
            self._clip_plane.SetCapping(bool(state.capping))
            self._clip_plane.SetOn(True)

    @staticmethod
    def _capping_material():
        from OCP.Graphic3d import Graphic3d_MaterialAspect, Graphic3d_NameOfMaterial

        material = Graphic3d_MaterialAspect(Graphic3d_NameOfMaterial.Graphic3d_NameOfMaterial_Plastified)
        material.SetColor(_srgb(CAPPING_COLOR))
        return material

    # ----------------------------------------------------------------- camera
    def _bounding_box(self, node_ids: Iterable[str]):
        from OCP.Bnd import Bnd_Box
        from OCP.BRepBndLib import BRepBndLib

        box = Bnd_Box()
        if self.model is None:
            return box
        for node_id in node_ids:
            shape = self.model.shapes.get(node_id)
            if shape is not None:
                BRepBndLib.Add_s(shape, box, True)
        return box

    def _fit_box(self, box) -> None:
        self._stop_animation()
        self._sync_size(force=True)
        if box.IsVoid():
            self.view.FitAll(FIT_MARGIN, False)
        else:
            self.view.FitAll(box, FIT_MARGIN, False)
        self.view.ZFitAll()
        self._redraw()
        self.view_changed.emit()

    def fit_all(self) -> None:
        """Fit the visible parts (hidden parts are ignored)."""
        if not self.is_ready:
            return
        visible = [i for i in self._leaf_ids() if i not in self._hidden]
        self._fit_box(self._bounding_box(visible))

    def zoom_to(self, node_ids: Iterable[str]) -> None:
        """Fit the view to the given parts (fit all when none are known)."""
        if not self.is_ready:
            return
        ids = self._known(node_ids)
        if not ids:
            self.fit_all()
            return
        self._fit_box(self._bounding_box(ids))

    def set_standard_view(self, name: str) -> None:
        """front, back, top, bottom, left, right or isometric (then fit all)."""
        key = name.lower()
        if key not in STANDARD_VIEWS:
            raise ValueError(f"Unknown view {name!r}; expected one of {STANDARD_VIEWS}")
        self.hide_view_selector(restore_camera=False)
        if not self.is_ready:
            return
        self._stop_animation()
        self.view.SetProj(_orientation(key))
        self.fit_all()

    @property
    def perspective(self) -> bool:
        return self._perspective

    def set_projection(self, perspective: bool) -> None:
        self._perspective = bool(perspective)
        if not self.is_ready:
            return
        self._apply_projection()
        self._redraw()
        self.view_changed.emit()

    def _apply_projection(self) -> None:
        from OCP.Graphic3d import Graphic3d_Camera

        proj = Graphic3d_Camera.Projection_e.Projection_Perspective if self._perspective else (
            Graphic3d_Camera.Projection_e.Projection_Orthographic
        )
        self.view.Camera().SetProjectionType(proj)

    def screenshot(self, path: Path) -> bool:
        """Render the view into an image file (format from the extension). Returns success."""
        if not self.is_ready:
            return False
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            ok = self._dump(path)
        except Exception:
            return False
        return bool(ok) and path.is_file() and path.stat().st_size > 0

    def rotate_by(self, ax_deg: float, ay_deg: float) -> None:
        """Rotate the camera about the screen X / Y axes by the given angles."""
        if not self.is_ready:
            return
        self._stop_animation()
        self.view.Rotate(math.radians(ax_deg), math.radians(ay_deg), 0.0, True)
        self._redraw()
        self.view_changed.emit()

    def pan_by(self, dx_px: int, dy_px: int) -> None:
        if not self.is_ready:
            return
        self._stop_animation()
        self.view.Pan(int(dx_px), int(dy_px), 1.0, True)
        self._redraw()
        self.view_changed.emit()

    # --------------------------------------------------------------- overlays
    def overlays(self) -> dict[str, bool]:
        """Shown state of every overlay item: ``planes``, ``origin``, ``triad``, ``view_cube``."""
        return dict(self._overlay_flags)

    def overlay_visible(self, name: str) -> bool:
        if name not in OVERLAY_NAMES:
            raise ValueError(f"Unknown overlay {name!r}; expected one of {OVERLAY_NAMES}")
        return self._overlay_flags[name]

    def set_overlay_visible(self, name: str, visible: bool) -> None:
        """Show or hide one overlay item. Emits ``overlays_changed`` when something changed."""
        if name not in OVERLAY_NAMES:
            raise ValueError(f"Unknown overlay {name!r}; expected one of {OVERLAY_NAMES}")
        self.set_overlays({name: visible})

    def set_overlays(self, flags: dict[str, bool]) -> None:
        """Set several overlay items at once (unknown names raise ``ValueError``); one signal."""
        unknown = [n for n in flags if n not in OVERLAY_NAMES]
        if unknown:
            raise ValueError(f"Unknown overlay {unknown[0]!r}; expected one of {OVERLAY_NAMES}")
        new = dict(self._overlay_flags)
        new.update({n: bool(v) for n, v in flags.items()})
        if new == self._overlay_flags:
            return
        self._overlay_flags = new
        if self.is_ready:
            self._overlays.pixel_ratio = self.devicePixelRatioF()
            with self._gl():
                self._overlays.apply(self.context, self.view, self._overlay_flags)
            self._redraw()
        self.overlays_changed.emit(dict(self._overlay_flags))

    def _rebuild_overlays(self) -> None:
        """Recreate the model-dependent overlays and apply the flags (does not draw)."""
        if not self.is_ready:
            return
        bounds = getattr(self.model, "bounds", None) if self.model is not None else None
        self._overlays.pixel_ratio = self.devicePixelRatioF()
        with self._gl():
            self._overlays.rebuild(self.context, bounds)
            self._overlays.apply(self.context, self.view, self._overlay_flags)

    def _cubes_shown(self) -> bool:
        return self._selector is not None or (
            self._overlay_flags.get("view_cube", False) and self._overlays.corner_cube is not None
        )

    def _detected_cube_orientation(self):
        """Orientation of the detected view-cube part (selector or corner cube), else None."""
        from pdm_viewer.viewer.view_selector import owner_orientation

        try:
            owner = self.context.DetectedOwner()
        except Exception:
            return None
        return owner_orientation(owner)

    # ---------------------------------------------------------- view selector
    def view_selector_visible(self) -> bool:
        """True while the Space-bar view selector (cube around the model) is shown."""
        return self._selector_visible

    def show_view_selector(self) -> bool:
        """Show the view selector around the model. Returns False (no-op) without a model.

        The cube always encloses the model; if it does not fit the view, the camera
        animates out (non-blocking) until it does. The camera from before is kept so
        Esc / Space again can return to it.
        """
        if self.model is None:
            return False
        if self._selector_visible:
            return True
        if self.is_ready:
            from OCP.Graphic3d import Graphic3d_Camera

            self._stop_animation()
            saved = Graphic3d_Camera()
            saved.Copy(self.view.Camera())
            self._selector_camera = saved
        self._set_selector_state(True)
        if self.is_ready and self._selector is not None:
            target = self._camera_fitting_selector()
            if target is not None:
                self._animate_to(target)
        return True

    def hide_view_selector(self, *, restore_camera: bool = True) -> None:
        """Hide the selector.

        By default (Esc, Space again, the toolbar button) the camera animates back to
        where it was when the selector opened. ``restore_camera=False`` keeps the
        current camera (a view was picked, or another command moves the camera).
        """
        saved, self._selector_camera = self._selector_camera, None
        if not self._selector_visible:
            return
        self._set_selector_state(False)
        if restore_camera and saved is not None and self.is_ready:
            self._animate_to(saved)

    def toggle_view_selector(self) -> bool:
        """Space: show the selector, or hide it and return to the previous camera. Returns the new state."""
        if self._selector_visible:
            self.hide_view_selector()
        else:
            self.show_view_selector()
        return self._selector_visible

    def _set_selector_state(self, visible: bool) -> None:
        if visible == self._selector_visible:
            return
        self._selector_visible = visible
        if self.is_ready:
            self._apply_selector()
            self._redraw()
        self.view_selector_changed.emit(visible)

    def _apply_selector(self) -> None:
        """Mirror ``_selector_visible`` into OCCT: cube on/off; parts unpickable while it is on."""
        with self._gl():
            if self._selector_visible and self.model is not None:
                from pdm_viewer.viewer.view_selector import make_selector_cube

                bounds = getattr(self.model, "bounds", None)
                if self._selector is None and bounds is not None:
                    self._selector = make_selector_cube(bounds)
                    self.context.Display(self._selector, 0, 0, False)
                for node_id, ais in self._ais.items():
                    if self.context.IsDisplayed(ais):
                        self.context.Deactivate(ais)
            else:
                if self._selector is not None:
                    # Drop the cube's hover highlight (immediate layer) before removing it.
                    self.context.ClearDetected(False)
                    self.context.Remove(self._selector, False)
                    self._selector = None
                for node_id, ais in self._ais.items():
                    if node_id not in self._hidden and self.context.IsDisplayed(ais):
                        self.context.Activate(ais, 0, False)
            self._hover_key = None

    def _selector_box_corners(self) -> list[tuple[float, float, float]]:
        """The 8 corners of the selector cube (including its facet extension), world units."""
        from pdm_viewer.viewer.view_selector import selector_geometry

        (cx, cy, cz), side = selector_geometry(self.model.bounds)
        half = side / 2.0
        if self._selector is not None:
            try:
                half += float(self._selector.BoxFacetExtension())
            except Exception:
                pass
        return [
            (cx + sx * half, cy + sy * half, cz + sz * half)
            for sx in (-1, 1)
            for sy in (-1, 1)
            for sz in (-1, 1)
        ]

    def _camera_fitting_selector(self):
        """A camera (same direction) in which the whole selector cube is visible with a margin,
        or None when the current camera already shows all of it."""
        from OCP.Bnd import Bnd_Box
        from OCP.Graphic3d import Graphic3d_Camera

        from pdm_viewer.viewer.view_selector import SELECTOR_FIT_MARGIN

        view = self.view
        self._sync_size(force=True)
        corners = self._selector_box_corners()
        try:
            width, height = (int(v) for v in self._window.Size())
            margin_x, margin_y = width * SELECTOR_FIT_MARGIN / 2, height * SELECTOR_FIT_MARGIN / 2
            inside = True
            for x, y, z in corners:
                px, py = view.Convert(float(x), float(y), float(z))
                if not (margin_x <= px <= width - margin_x and margin_y <= py <= height - margin_y):
                    inside = False
                    break
            if inside:
                return None
        except Exception:
            pass  # no usable window size: fit anyway
        box = Bnd_Box()
        for x, y, z in corners:
            box.Update(x, y, z)
        start = Graphic3d_Camera()
        start.Copy(view.Camera())
        view.FitAll(box, SELECTOR_FIT_MARGIN, False)
        view.ZFitAll()
        end = Graphic3d_Camera()
        end.Copy(view.Camera())
        view.Camera().Copy(start)
        return end

    def apply_selector_view(self, view: str, *, animate: bool = True) -> None:
        """What a click on the selector does: hide it, go to ``view`` (animated) and fit.

        ``view`` is a standard view name (``"top"``, ``"isometric"`` ...) or a
        ``V3d_TypeOfOrientation`` member name (``"V3d_XposYnegZpos"`` for a corner,
        ``"V3d_XposYneg"`` for an edge). Unknown names raise ``ValueError``.
        """
        from pdm_viewer.viewer.view_selector import orientation

        key = view.lower()
        if key in STANDARD_VIEWS:
            target = _orientation(key)
        else:
            try:
                target = orientation(view)
            except AttributeError:
                raise ValueError(f"Unknown view {view!r}") from None
        self.hide_view_selector(restore_camera=False)
        if self.is_ready:
            self._go_to_orientation(target, animate=animate)

    def _click_view_cube(self, pos: QPoint) -> bool:
        """Handle a left click on the selector or the corner cube. True if it was one."""
        if not self.is_ready or not self._cubes_shown():
            return False
        x, y = self._px(pos)
        with self._gl():
            self.context.MoveTo(x, y, self.view, False)
            target = self._detected_cube_orientation() if self.context.HasDetected() else None
        if target is None:
            return False
        self.hide_view_selector(restore_camera=False)
        self._go_to_orientation(target, animate=True)
        return True

    def _go_to_orientation(self, target, *, animate: bool) -> None:
        """Camera to ``target`` orientation fitted to the visible parts, animated with a timer."""
        from OCP.Graphic3d import Graphic3d_Camera

        self._stop_animation()
        view = self.view
        start = Graphic3d_Camera()
        start.Copy(view.Camera())
        self._sync_size(force=True)
        view.SetProj(target)
        visible = [i for i in self._leaf_ids() if i not in self._hidden]
        box = self._bounding_box(visible)
        if box.IsVoid():
            view.FitAll(FIT_MARGIN, False)
        else:
            view.FitAll(box, FIT_MARGIN, False)
        view.ZFitAll()
        end = Graphic3d_Camera()
        end.Copy(view.Camera())
        view.Camera().Copy(start)
        self._animate_to(end, animate=animate)

    def _animate_to(self, end_camera, *, animate: bool = True) -> None:
        """Move the camera to ``end_camera``: a QTimer-driven animation (one ``_redraw()`` per
        tick, never a blocking loop), or a jump when ``animate`` is False. Emits ``view_changed``
        at the end."""
        self._stop_animation()
        view = self.view
        if view is None:
            return
        if not animate:
            view.Camera().Copy(end_camera)
            self._redraw()
            self.view_changed.emit()
            return
        from pdm_viewer.viewer.view_selector import CameraAnimation

        def done() -> None:
            self._animation = None
            self.view_changed.emit()

        self._animation = CameraAnimation(self, view, end_camera, self._redraw, done)
        self._animation.start()

    def _stop_animation(self) -> None:
        """Finish a running camera animation at its end camera."""
        animation, self._animation = self._animation, None
        if animation is not None and not animation.finished:
            if self.view is not None:
                animation.finish()
            else:
                animation._timer.stop()
                animation.finished = True

    @property
    def is_animating(self) -> bool:
        return self._animation is not None

    # --------------------------------------------------------------- focus/keys
    @staticmethod
    def keeps_space_key(widget) -> bool:
        """True for widgets that use Space or the arrow keys themselves: text fields, spin
        boxes, item views (the tree), sliders (the section slider) and buttons.

        Hovering the view never takes keyboard focus from these.
        """
        if widget is None:
            return False
        if isinstance(widget, QComboBox):
            return widget.isEditable()
        return isinstance(
            widget,
            (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QAbstractItemView, QAbstractSlider, QAbstractButton),
        )

    def enterEvent(self, event) -> None:  # noqa: N802
        """Hovering the view gives it keyboard focus (Space, F, arrows) unless the focused
        widget uses those keys itself (see :meth:`keeps_space_key`)."""
        window = self.window()
        if window is not None and window.isActiveWindow() and not self.hasFocus():
            if not self.keeps_space_key(QApplication.focusWidget()):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
        super().enterEvent(event)

    def event(self, event) -> bool:  # noqa: D401 - Qt API
        # Space always belongs to the view while it has focus, and Esc while the selector is
        # shown (otherwise the window's Esc = Clear Selection shortcut would take it).
        if event.type() == QEvent.Type.ShortcutOverride:
            key = event.key()
            if key == Qt.Key.Key_Space or (key == Qt.Key.Key_Escape and self._selector_visible):
                event.accept()
                return True
        return super().event(event)

    # ------------------------------------------------------------------ mouse
    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.setFocus()
        if self._drag_mode != DRAG_NONE and event.buttons() & self._press_button and event.button() != self._press_button:
            # A drag is running: other buttons are ignored (no new drag, no click on release);
            # the drag ends only when its own button is released.
            return
        pos = event.position().toPoint()
        self._press_pos = pos
        self._last_pos = pos
        self._press_button = event.button()
        self._drag_mode = drag_mode_for(event.button(), event.modifiers())
        if self._drag_mode != DRAG_NONE and self.is_ready:
            self._stop_animation()
        if self._drag_mode == DRAG_ROTATE and self.is_ready:
            x, y = self._px(pos)
            self.view.StartRotation(x, y)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        if not self.is_ready:
            self._last_pos = pos
            return
        x, y = self._px(pos)
        lx, ly = self._px(self._last_pos)
        if self._drag_mode == DRAG_ROTATE:
            self.view.Rotation(x, y)
            self._redraw()
            self.view_changed.emit()
        elif self._drag_mode == DRAG_PAN:
            if (x, y) != (lx, ly):
                self.view.Pan(x - lx, ly - y, 1.0, True)
                self._redraw()
                self.view_changed.emit()
        elif self._drag_mode == DRAG_ZOOM:
            self.view.Zoom(lx, ly, x, y)
            self._redraw()
            self.view_changed.emit()
        elif event.buttons() == Qt.MouseButton.NoButton:
            self._hover_at(x, y)
        self._last_pos = pos

    def _hover_at(self, x: int, y: int) -> None:
        """Dynamic highlight of the part under device pixel (x, y); emits part_hovered."""
        with self._gl():
            self.context.MoveTo(x, y, self.view, False)
            detected = self.context.HasDetected()
            hovered = self.node_id_for(self.context.DetectedInteractive()) if detected else ""
            cube_part = self._detected_cube_orientation() if detected and self._cubes_shown() else None
        key = (hovered, cube_part)
        if key != self._hover_key:
            self._hover_key = key
            self._redraw_immediate()
        if hovered != self._hovered:
            self._hovered = hovered
            self.part_hovered.emit(hovered)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        button = event.button()
        was_click = (
            self._press_pos is not None
            and button == self._press_button
            and (pos - self._press_pos).manhattanLength() <= CLICK_TOLERANCE_PX
        )
        if button == self._press_button or event.buttons() == Qt.MouseButton.NoButton:
            self._drag_mode = DRAG_NONE
            self._press_pos = None
            self._press_button = Qt.MouseButton.NoButton
        if not self.is_ready:
            return
        if button == Qt.MouseButton.LeftButton and was_click:
            if self._click_view_cube(pos):
                return
            toggle = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if self._selector_visible:
                # A click outside the selector closes it and still does the normal click. The
                # pick uses the (zoomed-out) view the user clicked in; then the camera returns.
                saved = self._selector_camera
                self.hide_view_selector(restore_camera=False)
                self.select_at(pos, toggle=toggle)
                if saved is not None:
                    self._animate_to(saved)
                return
            self.select_at(pos, toggle=toggle)
        # A right click without movement does nothing (reserved for a context menu).

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        """Right button = pan; no context menu yet. Accept so no parent shows one."""
        event.accept()

    def pick(self, pos: QPoint) -> str:
        """node_id of the visible part under widget position ``pos``, or ""."""
        if not self.is_ready:
            return ""
        x, y = self._px(pos)
        with self._gl():
            self.context.MoveTo(x, y, self.view, False)
            if self.context.HasDetected():
                return self.node_id_for(self.context.DetectedInteractive())
        return ""

    def select_at(self, pos: QPoint, toggle: bool = False) -> str:
        """Click-select at widget position ``pos``. Returns the node_id under it or "".

        Plain click: select that part exclusively (empty space clears the
        selection). ``toggle`` (Ctrl+click): add/remove the part, keep the rest.
        Emits part_clicked, and selection_changed if the selection changed.
        """
        if not self.is_ready:
            return ""
        node_id = self.pick(pos)
        if toggle:
            if node_id:
                self.toggle_selected(node_id)
        elif node_id:
            self.select([node_id])
        else:
            self.clear_selection()
        self._apply_selection()  # SelectDetected is not used: keep the context in sync with _selected
        self._redraw()
        self.part_clicked.emit(node_id)
        return node_id

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.MiddleButton:
            self.fit_all()
        else:
            super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        if not self.is_ready:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        self._stop_animation()
        x, y = self._px(event.position().toPoint())
        step = int(delta / 120 * WHEEL_ZOOM_PX_PER_NOTCH * self.devicePixelRatioF())
        try:
            self.view.StartZoomAtPoint(x, y)
            self.view.ZoomAtPoint(x, y, x + step, y + step)
        except Exception:
            self.view.Zoom(0, 0, step, step)
        self._redraw()
        self.view_changed.emit()

    # --------------------------------------------------------------- keyboard
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key = event.key()
        ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        arrows = {
            Qt.Key.Key_Left: (-1, 0),
            Qt.Key.Key_Right: (1, 0),
            Qt.Key.Key_Up: (0, 1),
            Qt.Key.Key_Down: (0, -1),
        }
        if key == Qt.Key.Key_Space and not ctrl:
            if not event.isAutoRepeat():
                self.toggle_view_selector()
        elif key == Qt.Key.Key_Escape and self._selector_visible:
            self.hide_view_selector()
        elif key == Qt.Key.Key_F and not ctrl:
            self.fit_all()
        elif key in arrows:
            dx, dy = arrows[key]
            if ctrl:
                self.pan_by(dx * ARROW_PAN_PX, dy * ARROW_PAN_PX)
            else:
                # Left/Right spin about the screen vertical axis, Up/Down about the horizontal.
                self.rotate_by(-dy * ARROW_ROTATE_DEG, dx * ARROW_ROTATE_DEG)
        else:
            super().keyPressEvent(event)
