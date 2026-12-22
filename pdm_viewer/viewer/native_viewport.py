"""Native-HWND viewport backend (the v0.1 implementation; fallback for ``--viewport native``).

OpenCascade renders straight into the widget's own native window
(``WA_NativeWindow`` + ``WA_PaintOnScreen``) through a ``WNT_Window``. The view is
created on the first ``showEvent``, and only on a platform with real window
handles ("windows"). Every resize of the native GL window is expensive on some
drivers (about 600 ms per step on the AMD 780M), which is why the default is now
the ``QOpenGLWidget`` backend in ``gl_viewport.py``.

``QWidget.grab()`` does not capture this widget (the pixels belong to OpenGL), so
``main.py --window-screenshot`` composites ``screenshot()`` into the grab.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

from pdm_viewer.viewer.viewport_base import NATIVE_PLATFORMS, ViewportBase, hwnd_capsule


class NativeViewport(ViewportBase, QWidget):
    """OpenCascade view in a native child window. Public API: :class:`ViewportBase`."""

    backend = "native"

    def __init__(self, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self._native = QGuiApplication.platformName() in NATIVE_PLATFORMS
        if self._native:
            # Qt must not paint this widget. OpenGL owns the native window.
            self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
            self.setAttribute(Qt.WidgetAttribute.WA_PaintOnScreen)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self._init_state()

    # ------------------------------------------------------------------ setup
    def _init_occt(self) -> None:
        from OCP.WNT import WNT_Window

        display, driver = self._make_driver()
        view = self._create_scene(display, driver)
        self._window = WNT_Window(hwnd_capsule(self.winId()))  # NOT WNT_Window(int(...))
        view.SetWindow(self._window)
        if not self._window.IsMapped():
            self._window.Map()
        self._finish_init(view)

    # ------------------------------------------------------------ backend hooks
    def _redraw(self) -> None:
        if self.view is not None:
            self.view.Redraw()

    def _redraw_immediate(self) -> None:
        if self.view is not None:
            self.view.RedrawImmediate()

    def _sync_size(self, force: bool = False) -> None:
        """Tell OCCT about the native window size (and camera aspect) if it changed.

        The HWND can still have its initial size when the view is bound in the first
        showEvent and no later resizeEvent arrives, which leaves a stale camera aspect.
        """
        size = self._window.Size() if self._window is not None else None
        if force or size != self._known_size:
            self._known_size = size
            self.view.MustBeResized()

    def _dump(self, path: Path) -> bool:
        self.view.Redraw()
        return bool(self.view.Dump(str(path)))

    # ------------------------------------------------------------ Qt plumbing
    def paintEngine(self):  # noqa: N802 - Qt API
        return None if self._native else super().paintEngine()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._native and self.view is None:
            self._init_occt()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self.view is not None:
            self._sync_size()
            self.view.Redraw()
        elif not self._native:
            super().paintEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self.view is not None:
            self._sync_size(force=True)
            self.view.Redraw()
