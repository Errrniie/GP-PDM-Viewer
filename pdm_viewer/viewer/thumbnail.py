"""Software-rendered part thumbnails.

``render_thumbnail`` draws a ``LoadedModel`` with QPainter on a transparent
``QImage`` (no OpenGL, no V3d view, no widget), so it works off the GUI thread
and under ``QT_QPA_PLATFORM=offscreen``. The view is the viewer's isometric
standard view (``V3d_XposYnegZpos``: camera at +X, -Y, +Z looking at the origin,
Z up); triangles are sorted back to front and shaded flat (Lambert) from the
part colour.

``ThumbnailCache`` stores PNGs by STEP sha256; ``make_thumbnail`` ties it
together (load, render, store). Meshes come from ``load_step``: the loader meshes
every product and the tessellation cache stores triangulations, so no extra
meshing is needed on either path.
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from OCP.BRep import BRep_Tool
from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QPolygonF

from pdm_viewer.model.loader import LoadedModel, load_step
from pdm_viewer.viewer.viewport_base import DEFAULT_PART_COLOR

if TYPE_CHECKING:
    from pdm_viewer.cache.tessellation_cache import TessellationCache

_log = logging.getLogger(__name__)

MAX_TRIANGLES = 200_000
MARGIN = 0.08  # fraction of the image kept free on each side
SHADE_LEVELS = 32
AMBIENT = 0.35

# Camera basis for V3d_XposYnegZpos (Z up): view direction f = (-1, 1, -1)/sqrt3.
_S2, _S3, _S6 = math.sqrt(2.0), math.sqrt(3.0), math.sqrt(6.0)
_RIGHT = (1 / _S2, 1 / _S2, 0.0)  # screen right
_UP = (-1 / _S6, 1 / _S6, 2 / _S6)  # screen up
_TOCAM = (1 / _S3, -1 / _S3, 1 / _S3)  # towards the camera (depth: larger = nearer)
_LIGHT = (-0.35, 0.55, 0.76)  # view space (x right, y up, z towards viewer)
_LL = math.sqrt(sum(c * c for c in _LIGHT))
_LIGHT = tuple(c / _LL for c in _LIGHT)

def _collect(model: LoadedModel, cap: int) -> tuple[list[tuple], list[tuple[float, float, float]]]:
    """Return (triangles, leaf_colours).

    Each triangle is ``(depth, x0, y0, x1, y1, x2, y2, level, leaf_index)`` in
    unscaled view coordinates. Triangles are decimated deterministically (every
    ``step``-th triangle) when the model has more than ``cap``.
    """
    leaves = list(model.shapes.items())
    colours = [model.colors.get(nid) or DEFAULT_PART_COLOR for nid, _ in leaves]

    # First pass: count, to pick the decimation step.
    faces: list[tuple[int, object, object, object]] = []  # (leaf, tri, loc, face)
    total = 0
    for li, (_nid, shape) in enumerate(leaves):
        explorer = TopExp_Explorer(shape, TopAbs_FACE)
        while explorer.More():
            face = TopoDS.Face_s(explorer.Current())
            loc = TopLoc_Location()
            tri = BRep_Tool.Triangulation_s(face, loc)
            if tri is not None and tri.NbTriangles() > 0:
                faces.append((li, tri, loc, face))
                total += tri.NbTriangles()
            explorer.Next()

    step = max(1, math.ceil(total / cap)) if cap > 0 else 1
    rx, ry, rz = _RIGHT
    ux, uy, uz = _UP
    cx, cy, cz = _TOCAM
    lx, ly, lz = _LIGHT
    out: list[tuple] = []
    counter = 0
    for li, tri, loc, face in faces:
        trsf = loc.Transformation()
        identity = loc.IsIdentity()
        negative = (not identity) and trsf.IsNegative()
        reversed_face = face.Orientation() == TopAbs_REVERSED
        flip = reversed_face != negative
        if identity:
            pts = [(p.X(), p.Y(), p.Z()) for p in (tri.Node(i) for i in range(1, tri.NbNodes() + 1))]
        else:
            pts = [(p.X(), p.Y(), p.Z()) for p in
                   (tri.Node(i).Transformed(trsf) for i in range(1, tri.NbNodes() + 1))]
        # Project once per node: (screen x, screen y, depth)
        proj = [(x * rx + y * ry + z * rz, x * ux + y * uy + z * uz, x * cx + y * cy + z * cz)
                for x, y, z in pts]
        for t in range(1, tri.NbTriangles() + 1):
            counter += 1
            if step > 1 and counter % step:
                continue
            a, b, c = tri.Triangle(t).Get()
            if flip:
                b, c = c, b
            p0, p1, p2 = pts[a - 1], pts[b - 1], pts[c - 1]
            e1 = (p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2])
            e2 = (p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2])
            nx = e1[1] * e2[2] - e1[2] * e2[1]
            ny = e1[2] * e2[0] - e1[0] * e2[2]
            nz = e1[0] * e2[1] - e1[1] * e2[0]
            ln = math.sqrt(nx * nx + ny * ny + nz * nz)
            if ln <= 0.0:
                continue
            nx, ny, nz = nx / ln, ny / ln, nz / ln
            # normal in view space; two-sided so open shells still shade
            vx = nx * rx + ny * ry + nz * rz
            vy = nx * ux + ny * uy + nz * uz
            vz = nx * cx + ny * cy + nz * cz
            if vz < 0.0:
                vx, vy, vz = -vx, -vy, -vz
            lam = max(0.0, vx * lx + vy * ly + vz * lz)
            level = int(round((AMBIENT + (1.0 - AMBIENT) * lam) * (SHADE_LEVELS - 1)))
            q0, q1, q2 = proj[a - 1], proj[b - 1], proj[c - 1]
            out.append(((q0[2] + q1[2] + q2[2]) / 3.0, q0[0], q0[1], q1[0], q1[1], q2[0], q2[1], level, li))
    return out, colours


def render_thumbnail(model: LoadedModel, size: int = 256) -> QImage:
    """Render ``model`` isometrically (Z up) into a transparent ``size`` x ``size`` image."""
    size = max(8, int(size))
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    tris, colours = _collect(model, MAX_TRIANGLES)
    if not tris:
        return image

    xs = [v for t in tris for v in (t[1], t[3], t[5])]
    ys = [v for t in tris for v in (t[2], t[4], t[6])]
    xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
    span = max(xmax - xmin, ymax - ymin) or 1.0
    scale = size * (1.0 - 2.0 * MARGIN) / span
    ox = size / 2.0 - (xmin + xmax) / 2.0 * scale
    oy = size / 2.0 + (ymin + ymax) / 2.0 * scale  # screen y points down

    tris.sort(key=lambda t: t[0])  # far (small depth) first

    # Brush/pen per (leaf, level), built lazily.
    styles: dict[tuple[int, int], tuple[QBrush, QPen]] = {}

    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        poly = QPolygonF([QPointF(), QPointF(), QPointF()])
        last = None
        for _d, x0, y0, x1, y1, x2, y2, level, li in tris:
            key = (li, level)
            if key != last:
                style = styles.get(key)
                if style is None:
                    k = level / (SHADE_LEVELS - 1)
                    r, g, b = colours[li]
                    col = QColor.fromRgbF(min(1.0, r * k), min(1.0, g * k), min(1.0, b * k))
                    pen = QPen(col)
                    pen.setWidthF(0.6)  # hides hairline seams between neighbours
                    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                    style = (QBrush(col), pen)
                    styles[key] = style
                painter.setBrush(style[0])
                painter.setPen(style[1])
                last = key
            poly[0] = QPointF(ox + x0 * scale, oy - y0 * scale)
            poly[1] = QPointF(ox + x1 * scale, oy - y1 * scale)
            poly[2] = QPointF(ox + x2 * scale, oy - y2 * scale)
            painter.drawPolygon(poly)
    finally:
        painter.end()
    return image


class ThumbnailCache:
    """PNG thumbnails by STEP sha256: ``<root>/<sha[:2]>/<sha>.png``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path_for(self, sha: str) -> Path:
        sha = sha.lower()
        return self.root / sha[:2] / f"{sha}.png"

    def get(self, sha: str) -> Path | None:
        path = self.path_for(sha)
        return path if path.is_file() else None

    def put(self, sha: str, image: QImage) -> Path:
        path = self.path_for(sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            if not image.save(str(tmp), "PNG"):
                raise OSError(f"Could not write thumbnail {path}")
            os.replace(tmp, path)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        return path


def make_thumbnail(step_path: Path, sha: str, thumbs: ThumbnailCache,
                   tess_cache: TessellationCache | None = None, size: int = 256) -> Path:
    """Return the cached thumbnail for ``sha``, rendering it from ``step_path`` if needed."""
    cached = thumbs.get(sha)
    if cached is not None:
        return cached
    model = load_step(Path(step_path), cache=tess_cache)
    return thumbs.put(sha, render_thumbnail(model, size))
