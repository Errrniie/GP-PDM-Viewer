"""Programmatic monochrome line-art icon set (24 x 24 SVG).

The icons are drawn here as SVG text and written to ``pdm_viewer/ui/icons/``
(tracked in git, shipped with the exe). They use a single ink colour
(``INK``); :func:`pdm_viewer.ui.theme.icon` recolours them for the active
theme at load time, so one file serves both themes. Faces filled with
``fill-opacity`` keep their translucency after recolouring.

Regenerate after editing::

    .venv\\Scripts\\python.exe -m pdm_viewer.ui.icon_set
"""

from __future__ import annotations

import math
from pathlib import Path

ICON_DIR = Path(__file__).resolve().parent / "icons"
INK = "#000000"
SIZE = 24

# Isometric cube used by the view icons: top vertex, upper-left/right, centre, bottom.
_T, _L, _R, _C = (12, 2.5), (3.5, 7.25), (20.5, 7.25), (12, 12)
_BL, _BR, _B = (3.5, 16.75), (20.5, 16.75), (12, 21.5)


def _pts(*points: tuple[float, float]) -> str:
    return " ".join(f"{x:g},{y:g}" for x, y in points)


_TOP_FACE = _pts(_T, _R, _C, _L)
_LEFT_FACE = _pts(_L, _C, _B, _BL)  # "front"
_RIGHT_FACE = _pts(_C, _R, _BR, _B)
_CUBE = (
    f'<polygon points="{_pts(_T, _R, _BR, _B, _BL, _L)}"/>'
    f'<polyline points="{_pts(_L, _C, _R)}"/><line x1="12" y1="12" x2="12" y2="21.5"/>'
)


def _face(points: str, opacity: float = 0.55) -> str:
    return f'<polygon points="{points}" fill="{INK}" fill-opacity="{opacity}" stroke="none"/>'


def _gear() -> str:
    teeth = []
    for i in range(8):
        a = math.radians(i * 45)
        x1, y1 = 12 + 6.6 * math.cos(a), 12 + 6.6 * math.sin(a)
        x2, y2 = 12 + 9.4 * math.cos(a), 12 + 9.4 * math.sin(a)
        teeth.append(f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" stroke-width="2.6"/>')
    return '<circle cx="12" cy="12" r="6.4"/><circle cx="12" cy="12" r="2.4"/>' + "".join(teeth)


def _panel(side: str, filled: bool) -> str:
    """VS Code style side-panel toggle: a window outline with a divider one third in from
    ``side``; that third is filled solid when the panel is open (``filled``)."""
    outline = '<rect x="2.5" y="4" width="19" height="16" rx="2.5"/>'
    if side == "left":
        divider = '<line x1="9" y1="4" x2="9" y2="20"/>'
        fill = f'<path d="M5 4H9V20H5A2.5 2.5 0 0 1 2.5 17.5V6.5A2.5 2.5 0 0 1 5 4Z" fill="{INK}" stroke="none"/>'
    else:
        divider = '<line x1="15" y1="4" x2="15" y2="20"/>'
        fill = f'<path d="M19 4H15V20H19A2.5 2.5 0 0 0 21.5 17.5V6.5A2.5 2.5 0 0 0 19 4Z" fill="{INK}" stroke="none"/>'
    return (fill if filled else "") + outline + divider


def _section() -> str:
    """The view cube cut in half: the kept half with a hatched cut face, the removed half dashed.

    It must not look like the side-panel toggles (``_panel``), which are split rectangles."""
    c1, c2, c3, c4 = (7.75, 9.625), (16.25, 4.875), (16.25, 14.375), (7.75, 19.125)  # the cut face
    return (
        f'<polyline points="{_pts(c2, _R, _BR, _B, c4)}" stroke-width="1.2" stroke-dasharray="1.6 2"/>'
        f'<polygon points="{_pts(_L, _T, c2, c1)}"/><polygon points="{_pts(_L, c1, c4, _BL)}"/>'
        '<line x1="7.75" y1="16" x2="13" y2="6.7" stroke-width="1.5"/>'
        '<line x1="10.5" y1="17.6" x2="16.25" y2="8.2" stroke-width="1.5"/>'
        f'<polygon points="{_pts(c1, c2, c3, c4)}"/>'
    )


_EYE = '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>'

ICONS: dict[str, str] = {
    "open": '<path d="M3 19V5h6l2 2h8v3"/><path d="M3 19l3.2-8.5H22L18.8 19z"/>',
    "folder": '<path d="M3 5.5h6l2 2.2h10V19H3z"/>',
    "file": '<path d="M6 2.5h8.5L19 7v14.5H6z"/><path d="M14 2.5V7.5h5"/>'
    '<line x1="9" y1="12.5" x2="16" y2="12.5"/><line x1="9" y1="16" x2="16" y2="16"/>',
    "fit": '<path d="M3.5 8.5v-5h5M15.5 3.5h5v5M20.5 15.5v5h-5M8.5 20.5h-5v-5"/>'
    '<rect x="8.5" y="8.5" width="7" height="7"/>',
    "zoom_selection": '<circle cx="10.5" cy="10.5" r="6.5"/><line x1="15.3" y1="15.3" x2="21" y2="21" stroke-width="2.2"/>'
    '<rect x="8" y="8" width="5" height="5" fill="#000000" fill-opacity="0.55"/>',
    "front": _face(_LEFT_FACE) + _CUBE,
    "top": _face(_TOP_FACE) + _CUBE,
    "right": _face(_RIGHT_FACE) + _CUBE,
    "iso": _face(_TOP_FACE, 0.2) + _face(_LEFT_FACE, 0.45) + _face(_RIGHT_FACE, 0.7) + _CUBE,
    "perspective": '<path d="M2.5 4.5l19 3v9l-19 3z"/><line x1="9" y1="5.5" x2="9" y2="18.5"/>'
    '<line x1="15" y1="6.5" x2="15" y2="17.5"/><line x1="2.5" y1="12" x2="21.5" y2="12"/>',
    "section": _section(),
    "hide": _EYE + '<line x1="3.5" y1="3.5" x2="20.5" y2="20.5" stroke-width="2"/>',
    "show": _EYE,
    "isolate": '<rect x="8.5" y="8.5" width="7" height="7" fill="#000000" fill-opacity="0.65"/>'
    '<rect x="2.5" y="2.5" width="19" height="19" rx="2" stroke-dasharray="2.5 2.5"/>',
    "edit": '<path d="M4 20l1.2-4.6L16 4.6l3.4 3.4L8.6 18.8z"/><line x1="13.8" y1="6.8" x2="17.2" y2="10.2"/>'
    '<line x1="12" y1="21" x2="21" y2="21"/>',
    "print": '<rect x="3" y="2.5" width="18" height="19" rx="1.5"/><path d="M9.5 6h5v3l-2.5 2.5L9.5 9z"/>'
    '<line x1="6" y1="18.5" x2="18" y2="18.5"/><rect x="9" y="14.5" width="6" height="4" fill="#000000" fill-opacity="0.55"/>',
    "settings": _gear(),
    "part": _face(_TOP_FACE, 0.35) + _CUBE,
    "assembly": '<polygon points="2.5,9 8,6 13.5,9 13.5,15 8,18 2.5,15"/><polyline points="2.5,9 8,12 13.5,9"/>'
    '<line x1="8" y1="12" x2="8" y2="18"/>'
    '<polygon points="10.5,9 16,6 21.5,9 21.5,15 16,18 10.5,15" fill="#000000" fill-opacity="0.35"/>'
    '<polyline points="10.5,9 16,12 21.5,9"/><line x1="16" y1="12" x2="16" y2="18"/>',
    "open_part": '<path d="M14 3.5h6.5V10"/><line x1="20.5" y1="3.5" x2="11" y2="13"/>'
    '<path d="M18 14v6.5H3.5V6H10"/>',
    "refresh": '<path d="M20 12a8 8 0 1 1-2.35-5.65"/><path d="M20.5 3.5v5h-5"/>',
    "expand": '<rect x="3.5" y="3.5" width="17" height="17" rx="2"/><line x1="12" y1="7.5" x2="12" y2="16.5"/>'
    '<line x1="7.5" y1="12" x2="16.5" y2="12"/>',
    "collapse": '<rect x="3.5" y="3.5" width="17" height="17" rx="2"/><line x1="7.5" y1="12" x2="16.5" y2="12"/>',
    "clear_cache": '<path d="M4 6.5h16"/><path d="M9.5 6.5V4h5v2.5"/><path d="M6 6.5l1 14h10l1-14"/>'
    '<line x1="10" y1="10" x2="10" y2="17"/><line x1="14" y1="10" x2="14" y2="17"/>',
    "layout": '<rect x="3" y="4" width="18" height="16" rx="1.5"/><line x1="9" y1="4" x2="9" y2="20"/>'
    '<line x1="9" y1="10" x2="21" y2="10"/>',
    # Hide/Show Items drop-down (SolidWorks: an eye with a drop-down arrow).
    "hide_show_items": '<path d="M1.5 10.5s3.3-6 9-6 9 6 9 6-3.3 6-9 6-9-6-9-6z"/><circle cx="10.5" cy="10.5" r="2.7"/>'
    '<polygon points="15,18 23,18 19,22.5" fill="#000000" stroke="none"/>',
    # Space-bar view selector: a translucent cube inside dashed corner brackets.
    "view_selector": _face(_TOP_FACE, 0.3) + _CUBE.replace("<polygon", '<polygon stroke-dasharray="2.2 1.6"', 1),
    "panel-left-on": _panel("left", True),
    "panel-left-off": _panel("left", False),
    "panel-right-on": _panel("right", True),
    "panel-right-off": _panel("right", False),
}
"""name -> SVG body (drawn on a 24 x 24 canvas with the default stroke style)."""

ICON_NAMES: tuple[str, ...] = tuple(ICONS)


def svg_text(name: str) -> str:
    """Full SVG document for icon ``name`` (KeyError if unknown)."""
    body = ICONS[name]
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{SIZE}" height="{SIZE}" viewBox="0 0 {SIZE} {SIZE}" '
        f'fill="none" stroke="{INK}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
        f"{body}</svg>\n"
    )


def write_icons(directory: Path = ICON_DIR) -> list[Path]:
    """Write every icon as ``<directory>/<name>.svg``; returns the written paths."""
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name in ICONS:
        path = directory / f"{name}.svg"
        text = svg_text(name)
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
        written.append(path)
    return written


if __name__ == "__main__":
    for p in write_icons():
        print(p)
