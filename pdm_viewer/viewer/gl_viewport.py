"""GPU-composited viewport backend: OpenCascade rendered inside a ``QOpenGLWidget``.

This is OCCT's official Qt sample pattern (``OcctQtViewer``). Qt owns the window
surface and gives the widget an offscreen framebuffer; OCCT wraps Qt's current
OpenGL context and draws into that framebuffer. Resizing the widget (dragging a
dock edge) only resizes an FBO, which is cheap, instead of a native GL window
(about 600 ms per step on the AMD 780M; see docs/PLAN-v2.md item 7).

Rules this file follows:

* OCCT objects are created in ``initializeGL`` (context current) and only on a
  platform with real OpenGL ("windows"). Under ``offscreen`` Qt never calls
  ``initializeGL``, so the widget stays "not ready" exactly like the native one.
* OpenGL drawing happens only in ``paintGL``. ``_redraw()`` is ``update()``.
* Anything that touches OCCT presentations / picking / ``Dump`` outside a paint
  runs inside ``_gl()`` (``makeCurrent`` / ``doneCurrent``, re-entrant).
* When Qt destroys the GL context (widget destroyed, or reparented to another
  top-level window) every OCCT object is released while the context is still
  current; the next ``initializeGL`` rebuilds the scene from the Python state and
  restores the camera.
* Colour: driver options ``buffersNoSwap``, ``buffersOpaqueAlpha``,
  ``useSystemBuffer=False`` with sRGB rendering **on**. OCCT renders into our own
  target FBO with an sRGB colour texture (``_bind_default_framebuffer``) and
  ``_present`` copies the encoded bytes unchanged into Qt's RGBA8 FBO. Result:
  pixel-identical to the native viewport. (The C++ sample overrides
  ``OpenGl_FrameBuffer::BindBuffer`` instead, which Python cannot do; wrapping
  Qt's FBO directly gives a far too dark image, and ``sRGBDisable=True`` gives
  gamma-incorrect, visibly different colours and highlight hues.)

Top-level window resizes stay slow on the AMD driver with or without this widget
(the cost is Qt's window surface resize, not OCCT); see docs/CONVENTIONS.md section 6.2.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import sys
import weakref
from collections.abc import Iterator
from pathlib import Path

from PySide6.QtGui import QGuiApplication, QOffscreenSurface, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QWidget

from pdm_viewer.viewer.viewport_base import NATIVE_PLATFORMS, ViewportBase, hwnd_capsule

_log = logging.getLogger(__name__)

# OpenGL enums (not exposed by PySide6 as constants).
GL_COLOR_BUFFER_BIT = 0x00004000
GL_NEAREST = 0x2600
GL_SCISSOR_TEST = 0x0C11
GL_FRAMEBUFFER = 0x8D40
GL_DRAW_FRAMEBUFFER = 0x8CA9
GL_FRAMEBUFFER_SRGB = 0x8DB9
GL_RGBA8 = 0x8058
GL_SRGB8_ALPHA8 = 0x8C43
GL_DEPTH24_STENCIL8 = 0x88F0

PAINT_FULL = "full"
PAINT_IMMEDIATE = "immediate"


def _current_gl_hwnd() -> int:
    """HWND of the window/surface the current WGL context is bound to (0 if unknown)."""
    if sys.platform != "win32":  # pragma: no cover - Windows-only application
        return 0
    opengl32 = ctypes.WinDLL("opengl32")
    user32 = ctypes.WinDLL("user32")
    opengl32.wglGetCurrentDC.restype = ctypes.c_void_p
    user32.WindowFromDC.restype = ctypes.c_void_p
    user32.WindowFromDC.argtypes = [ctypes.c_void_p]
    return int(user32.WindowFromDC(opengl32.wglGetCurrentDC()) or 0)


def surface_format() -> QSurfaceFormat:
    """Format for the viewport's context: depth + stencil (section capping needs stencil)."""
    fmt = QSurfaceFormat()
    fmt.setDepthBufferSize(24)
    fmt.setStencilBufferSize(8)
    fmt.setSamples(0)  # OCCT does its own MSAA in its offscreen framebuffer
    return fmt


class GLViewport(ViewportBase, QOpenGLWidget):
    """OpenCascade view in a ``QOpenGLWidget``. Public API: :class:`ViewportBase`.

    Note: ``self.context`` is the OCCT ``AIS_InteractiveContext`` (public API);
    the Qt GL context is ``QOpenGLWidget.context(self)``.
    """

    backend = "gl"

    def __init__(self, parent: QWidget | None = None) -> None:
        QOpenGLWidget.__init__(self, parent)
        self._native = QGuiApplication.platformName() in NATIVE_PLATFORMS
        self.setFormat(surface_format())
        self._init_state()
        self._glctx = None  # OpenGl_Context wrapping Qt's context
        self._target_fbo = None  # OpenGl_FrameBuffer OCCT renders into (sRGB colour texture)
        self._gl_depth = 0  # > 0 while the Qt context is known to be current
        self._paint_kind: str | None = None
        self._qt_context = None  # QOpenGLContext the OCCT objects were created on
        self._cleanup_surface: QOffscreenSurface | None = None
        self._init_failed = False

    # ------------------------------------------------------------------ setup
    def initializeGL(self) -> None:  # noqa: N802 - Qt API
        if not self._native or self.view is not None:
            return
        self._gl_depth += 1
        try:
            self._init_occt()
        except Exception:
            _log.exception("OpenCascade could not be initialised in the OpenGL widget")
            self._init_failed = True
            self._release_occt()
        finally:
            self._gl_depth -= 1

    def _init_occt(self) -> None:
        from OCP.Aspect import Aspect_NeutralWindow
        from OCP.OpenGl import OpenGl_Context

        qt_ctx = QOpenGLWidget.context(self)
        hwnd = _current_gl_hwnd()
        display, driver = self._make_driver(
            buffersNoSwap=True,
            buffersOpaqueAlpha=True,
            useSystemBuffer=False,
            sRGBDisable=False,
        )
        view = self._create_scene(display, driver)
        glctx = OpenGl_Context()
        if not glctx.Init(False):  # wrap the context Qt made current for initializeGL
            raise RuntimeError("OpenGl_Context.Init() could not wrap the Qt OpenGL context")
        window = Aspect_NeutralWindow()
        window.SetVirtual(True)
        window.SetNativeHandle(hwnd_capsule(hwnd))
        window.SetSize(*self._device_size())
        view.SetWindow(window, glctx.RenderingContext())
        self._glctx = glctx
        self._window = window
        self._watch_context(qt_ctx)
        self._paint_kind = PAINT_FULL
        self._finish_init(view)

    def _watch_context(self, qt_ctx) -> None:
        """Release OCCT's GL objects when Qt is about to destroy ``qt_ctx``.

        Connected to a plain function (not a bound method) holding a weak
        reference: during widget destruction PySide has already invalidated the
        widget wrapper, so the handler makes the context current on its own
        offscreen surface instead of calling ``self.makeCurrent()``.
        """
        if qt_ctx is self._qt_context:
            return
        self._qt_context = qt_ctx
        surface = QOffscreenSurface()
        surface.setFormat(qt_ctx.format())
        surface.create()
        self._cleanup_surface = surface
        ref = weakref.ref(self)

        def on_about_to_be_destroyed() -> None:
            vp = ref()
            if vp is None or vp._qt_context is not qt_ctx:
                return
            vp._on_context_destroyed(qt_ctx, surface)

        qt_ctx.aboutToBeDestroyed.connect(on_about_to_be_destroyed)

    def _on_context_destroyed(self, qt_ctx, surface) -> None:
        made_current = False
        try:
            made_current = bool(qt_ctx.makeCurrent(surface))
        except Exception:  # pragma: no cover - defensive
            made_current = False
        self._gl_depth += 1
        try:
            self._release_occt()
        finally:
            self._gl_depth -= 1
            self._glctx = None
            self._qt_context = None
            if made_current:
                with contextlib.suppress(Exception):
                    qt_ctx.doneCurrent()
        self._cleanup_surface = None

    def _release_occt(self) -> None:
        """Release the target FBO and every OCCT object (context must be current)."""
        fbo, self._target_fbo = self._target_fbo, None
        if fbo is not None and self._driver is not None:
            glc = None
            with contextlib.suppress(Exception):
                glc = self._driver.GetSharedContext()
            if glc is not None:
                with contextlib.suppress(Exception):
                    fbo.Release(glc)
                with contextlib.suppress(Exception):
                    glc.SetDefaultFrameBuffer(None)
            del glc
        del fbo
        super()._release_occt()
        self._glctx = None

    def _device_size(self) -> tuple[int, int]:
        """Widget size in device pixels, rounded like Qt sizes its FBO (``QSize * qreal``)."""
        ratio = self.devicePixelRatioF()
        return max(1, int(self.width() * ratio + 0.5)), max(1, int(self.height() * ratio + 0.5))

    # ------------------------------------------------------------ backend hooks
    def _redraw(self) -> None:
        self._paint_kind = PAINT_FULL
        self.update()

    def _redraw_immediate(self) -> None:
        if self._paint_kind is None:
            self._paint_kind = PAINT_IMMEDIATE
        self.update()

    @contextlib.contextmanager
    def _gl(self) -> Iterator[None]:
        outer = self._gl_depth == 0 and self.view is not None and self.isValid()
        if outer:
            self.makeCurrent()
        self._gl_depth += 1
        try:
            yield
        finally:
            self._gl_depth -= 1
            if outer:
                self.doneCurrent()

    def _sync_size(self, force: bool = False) -> None:
        """Make the OCCT window match the widget's device size (camera aspect)."""
        if self.view is None or self._window is None:
            return
        size = self._device_size()
        if force or tuple(self._window.Size()) != size:
            with self._gl():
                self._window.SetSize(*size)
                self.view.MustBeResized()
            self._paint_kind = PAINT_FULL

    def _bind_default_framebuffer(self) -> bool:
        """Point OCCT's default framebuffer at our sRGB target FBO, sized like Qt's FBO.

        OCCT renders (with sRGB-correct shading) into ``_target_fbo``, which has an
        sRGB colour texture, so its final blit stores gamma-encoded values. ``_present``
        then copies those bytes unchanged into Qt's RGBA8 FBO. This replaces the C++
        sample's ``OpenGl_FrameBuffer::BindBuffer`` override, which Python cannot do.
        Must run with the context current (``paintGL`` or ``_gl()``).
        """
        from OCP.OpenGl import OpenGl_FrameBuffer

        glc = self._driver.GetSharedContext()
        size = self._device_size()
        fbo = self._target_fbo
        if fbo is None or (fbo.GetSizeX(), fbo.GetSizeY()) != size:
            if fbo is None:
                fbo = OpenGl_FrameBuffer()
            else:
                fbo.Release(glc)
            color = GL_SRGB8_ALPHA8 if glc.ToRenderSRGB() else GL_RGBA8
            if not fbo.Init(glc, size[0], size[1], color, GL_DEPTH24_STENCIL8, 0):
                self._target_fbo = None
                return False
            self._target_fbo = fbo
        if glc.DefaultFrameBuffer() is not fbo:
            glc.SetDefaultFrameBuffer(fbo)
        if tuple(self._window.Size()) != size:
            self._window.SetSize(*size)
            self.view.MustBeResized()
            self.view.Invalidate()
            self._paint_kind = PAINT_FULL
        return True

    def _present(self) -> None:
        """Copy the target FBO into Qt's FBO byte for byte (no sRGB conversion)."""
        fbo = self._target_fbo
        qt_fbo = self.defaultFramebufferObject()
        f = QOpenGLWidget.context(self).extraFunctions()
        fbo.BindReadBuffer(self._driver.GetSharedContext())
        f.glBindFramebuffer(GL_DRAW_FRAMEBUFFER, qt_fbo)
        f.glDisable(GL_FRAMEBUFFER_SRGB)
        f.glDisable(GL_SCISSOR_TEST)
        f.glColorMask(True, True, True, True)
        w, h = fbo.GetSizeX(), fbo.GetSizeY()
        f.glBlitFramebuffer(0, 0, w, h, 0, 0, w, h, GL_COLOR_BUFFER_BIT, GL_NEAREST)
        f.glBindFramebuffer(GL_FRAMEBUFFER, qt_fbo)

    def _dump(self, path: Path) -> bool:
        with self._gl():
            if not self._bind_default_framebuffer():
                return False
            ok = bool(self.view.Dump(str(path)))
        if not ok:  # fall back to Qt's framebuffer read-back
            image = self.grabFramebuffer()
            ok = not image.isNull() and image.save(str(path))
        return ok

    # ------------------------------------------------------------ Qt plumbing
    def paintGL(self) -> None:  # noqa: N802 - Qt API
        if self.view is None:
            self._paint_placeholder()
            return
        self._gl_depth += 1
        try:
            if not self._bind_default_framebuffer():
                if not self._init_failed:
                    _log.warning("OpenGl_FrameBuffer.Init failed; viewport not drawn")
                    self._init_failed = True
                return
            kind, self._paint_kind = self._paint_kind, None
            if kind == PAINT_IMMEDIATE:
                self.view.RedrawImmediate()
            else:
                self.view.Redraw()
            self._present()
        finally:
            self._gl_depth -= 1

    def _paint_placeholder(self) -> None:
        """Background colour while OCCT is not available (init failed / released)."""
        from pdm_viewer.viewer.viewport_base import BG_BOTTOM

        ctx = QOpenGLWidget.context(self)
        if ctx is None:
            return
        f = ctx.functions()
        f.glClearColor(BG_BOTTOM[0], BG_BOTTOM[1], BG_BOTTOM[2], 1.0)
        f.glClear(0x00004000)  # GL_COLOR_BUFFER_BIT
