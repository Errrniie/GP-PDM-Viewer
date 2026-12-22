"""3D viewport facade: ``Viewport(parent)`` builds the selected backend.

Two backends share one public API (:class:`~pdm_viewer.viewer.viewport_base.ViewportBase`,
documented in docs/CONVENTIONS.md "Viewer API"):

* ``"gl"`` (default): :class:`~pdm_viewer.viewer.gl_viewport.GLViewport`, OpenCascade
  rendered inside a ``QOpenGLWidget``. Cheap to resize; ``QWidget.grab()`` works.
* ``"native"``: :class:`~pdm_viewer.viewer.native_viewport.NativeViewport`, the v0.1
  native-HWND view. Fallback for machines where the GL widget misbehaves.

Selection order (first match wins): :func:`set_backend` (``main.py`` calls it for
``--viewport`` or the ``viewport_backend`` setting), then the environment variable
``PDM_VIEWER_VIEWPORT``, then ``"gl"``. The choice is read each time a viewport is
constructed, so it must be made before the main window is built.

``Viewport`` is a class only for ``isinstance`` / ``issubclass`` / signal
introspection: ``Viewport(...)`` returns a ``GLViewport`` or ``NativeViewport``,
and both count as instances of ``Viewport``.
"""

from __future__ import annotations

import logging
import os

from pdm_viewer.viewer.viewport_base import (
    ARROW_PAN_PX,
    ARROW_ROTATE_DEG,
    BG_BOTTOM,
    BG_TOP,
    CAPPING_COLOR,
    CLICK_TOLERANCE_PX,
    DEFAULT_PART_COLOR,
    DRAG_NONE,
    DRAG_PAN,
    DRAG_ROTATE,
    DRAG_ZOOM,
    FIT_MARGIN,
    HOVER_COLOR,
    NATIVE_PLATFORMS,
    SELECTION_COLOR,
    SHADED_MODE,
    STANDARD_VIEWS,
    WHEEL_ZOOM_PX_PER_NOTCH,
    ViewportBase,
    drag_mode_for,
    hwnd_capsule,
)

_log = logging.getLogger(__name__)

BACKENDS: tuple[str, ...] = ("gl", "native")
DEFAULT_BACKEND = "gl"
BACKEND_ENV_VAR = "PDM_VIEWER_VIEWPORT"

_selected_backend: str | None = None


def _normalise(name: object) -> str | None:
    key = str(name).strip().lower() if name is not None else ""
    return key if key in BACKENDS else None


def set_backend(name: str | None) -> str | None:
    """Select the backend for viewports constructed from now on.

    ``name`` is ``"gl"`` or ``"native"`` (case-insensitive); ``None`` forgets the
    choice (the environment variable / default apply again). Other values raise
    ``ValueError``. Returns the previous explicit selection (or ``None``) so a
    caller can restore it.
    """
    global _selected_backend
    previous = _selected_backend
    if name is None:
        _selected_backend = None
        return previous
    key = _normalise(name)
    if key is None:
        raise ValueError(f"Unknown viewport backend {name!r}; expected one of {BACKENDS}")
    _selected_backend = key
    return previous


def get_backend() -> str:
    """The backend ``Viewport(...)`` will construct: ``"gl"`` or ``"native"``."""
    if _selected_backend is not None:
        return _selected_backend
    env = os.environ.get(BACKEND_ENV_VAR)
    if env:
        key = _normalise(env)
        if key is not None:
            return key
        _log.warning("Ignoring %s=%r; expected one of %s", BACKEND_ENV_VAR, env, BACKENDS)
    return DEFAULT_BACKEND


def backend_class(name: str | None = None) -> type:
    """The widget class for backend ``name`` (default: :func:`get_backend`)."""
    key = get_backend() if name is None else _normalise(name)
    if key == "native":
        from pdm_viewer.viewer.native_viewport import NativeViewport

        return NativeViewport
    if key == "gl":
        from pdm_viewer.viewer.gl_viewport import GLViewport

        return GLViewport
    raise ValueError(f"Unknown viewport backend {name!r}; expected one of {BACKENDS}")


class _ViewportMeta(type):
    """``Viewport(...)`` constructs the selected backend; both backends are ``Viewport``s."""

    def __call__(cls, *args, **kwargs):
        return backend_class()(*args, **kwargs)

    def __instancecheck__(cls, instance) -> bool:
        return isinstance(instance, ViewportBase)

    def __subclasscheck__(cls, subclass) -> bool:
        return isinstance(subclass, type) and issubclass(subclass, ViewportBase)


class Viewport(ViewportBase, metaclass=_ViewportMeta):
    """OpenCascade 3D view widget (``QWidget``). See the module docstring.

    ``Viewport(parent=None)`` returns an instance of the selected backend class.
    """


__all__ = [
    "ARROW_PAN_PX",
    "ARROW_ROTATE_DEG",
    "BACKENDS",
    "BACKEND_ENV_VAR",
    "BG_BOTTOM",
    "BG_TOP",
    "CAPPING_COLOR",
    "CLICK_TOLERANCE_PX",
    "DEFAULT_BACKEND",
    "DEFAULT_PART_COLOR",
    "DRAG_NONE",
    "DRAG_PAN",
    "DRAG_ROTATE",
    "DRAG_ZOOM",
    "FIT_MARGIN",
    "HOVER_COLOR",
    "NATIVE_PLATFORMS",
    "SELECTION_COLOR",
    "SHADED_MODE",
    "STANDARD_VIEWS",
    "WHEEL_ZOOM_PX_PER_NOTCH",
    "Viewport",
    "ViewportBase",
    "backend_class",
    "drag_mode_for",
    "get_backend",
    "hwnd_capsule",
    "set_backend",
]
