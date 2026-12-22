"""Section view state and plane math (no Qt, no OCP at import time).

The viewport turns a :class:`SectionState` into a single view-level
``Graphic3d_ClipPlane`` (see ``Viewport.set_section``).
"""

from __future__ import annotations

from dataclasses import dataclass

AXES: tuple[str, ...] = ("X", "Y", "Z")
_AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2}

Bounds = tuple[tuple[float, float, float], tuple[float, float, float]]
Vec3 = tuple[float, float, float]


@dataclass(frozen=True)
class SectionState:
    """One section (clip) plane perpendicular to a world axis.

    ``axis``: "X", "Y" or "Z" (lowercase is accepted and upper-cased).
    ``position``: plane coordinate along that axis in model units. ``flipped=False`` keeps the material on the low side of the
    plane (coordinate <= position) and cuts away the high side; ``flipped=True``
    keeps the high side. ``enabled=False`` means "no clipping" (the state is
    remembered but nothing is cut). ``capping`` fills the cut faces.
    """

    axis: str = "X"
    position: float = 0.0
    flipped: bool = False
    enabled: bool = True
    capping: bool = True

    def __post_init__(self) -> None:
        axis = self.axis.upper() if isinstance(self.axis, str) else self.axis
        if axis not in _AXIS_INDEX:
            raise ValueError(f"axis must be one of {AXES}, got {self.axis!r}")
        object.__setattr__(self, "axis", axis)  # frozen: normalise "x" -> "X"


def axis_index(axis: str) -> int:
    """0, 1 or 2 for "X", "Y", "Z" (ValueError otherwise)."""
    try:
        return _AXIS_INDEX[axis.upper()]
    except (KeyError, AttributeError):
        raise ValueError(f"axis must be one of {AXES}, got {axis!r}") from None


def axis_range(bounds: Bounds | None, axis: str) -> tuple[float, float]:
    """(min, max) of ``bounds`` along ``axis``; (0, 0) when bounds is None."""
    if bounds is None:
        return (0.0, 0.0)
    i = axis_index(axis)
    lo, hi = float(bounds[0][i]), float(bounds[1][i])
    return (min(lo, hi), max(lo, hi))


def plane_point_normal(state: SectionState) -> tuple[Vec3, Vec3]:
    """Point on the plane and the plane normal for ``state``.

    OCCT's Graphic3d_ClipPlane keeps the half-space the normal points into
    (A*x + B*y + C*z + D >= 0) and clips the other side. To keep the low side
    when not flipped, the normal is the negative axis direction.
    """
    i = axis_index(state.axis)
    point = [0.0, 0.0, 0.0]
    point[i] = float(state.position)
    normal = [0.0, 0.0, 0.0]
    normal[i] = 1.0 if state.flipped else -1.0
    return (point[0], point[1], point[2]), (normal[0], normal[1], normal[2])
