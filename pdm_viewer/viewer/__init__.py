"""3D viewer: OpenCascade view hosted in a Qt widget, plus section-plane state."""

from pdm_viewer.viewer.overlays import DEFAULT_OVERLAYS, OVERLAY_NAMES
from pdm_viewer.viewer.section import AXES, SectionState, axis_range
from pdm_viewer.viewer.viewport import (
    BACKENDS,
    DEFAULT_PART_COLOR,
    SELECTION_COLOR,
    STANDARD_VIEWS,
    Viewport,
    get_backend,
    set_backend,
)

__all__ = [
    "AXES",
    "BACKENDS",
    "DEFAULT_OVERLAYS",
    "DEFAULT_PART_COLOR",
    "OVERLAY_NAMES",
    "SELECTION_COLOR",
    "STANDARD_VIEWS",
    "SectionState",
    "Viewport",
    "axis_range",
    "get_backend",
    "set_backend",
]
