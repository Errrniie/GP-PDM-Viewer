"""STEP loader: reads a STEP file through XCAF into an AssemblyNode tree.

No Qt imports here. ``load_step`` is safe to call from a worker thread; the
returned TopoDS shapes can be handed to the GUI thread afterwards.
"""

from __future__ import annotations

import io
import logging
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Tool
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.IFSelect import IFSelect_RetDone
from OCP.Quantity import Quantity_Color, Quantity_TypeOfColor
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_LabelSequence, TDF_Tool
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS, TopoDS_Shape
from OCP.XCAFApp import XCAFApp_Application
from OCP.XCAFDoc import XCAFDoc_ColorTool, XCAFDoc_ColorType, XCAFDoc_DocumentTool, XCAFDoc_ShapeTool

from pdm_viewer.model.assembly import AssemblyNode, Transform

if TYPE_CHECKING:
    from pdm_viewer.cache.tessellation_cache import TessellationCache

ProgressCallback = Callable[[int, str], None]
Color = tuple[float, float, float]
Bounds = tuple[tuple[float, float, float], tuple[float, float, float]]

STEP_SUFFIXES = (".step", ".stp")
ANGULAR_DEFLECTION = 0.5  # radians
RELATIVE_LINEAR_DEFLECTION = 0.001  # fraction of the model bounding-box diagonal
MIN_LINEAR_DEFLECTION = 1e-4  # mm

_log = logging.getLogger(__name__)

# Serialises OCCT STEP reading/meshing (and tessellation-cache reads/writes) between
# threads: a background thumbnail render and the main LoadWorker must never run
# OCCT STEP code concurrently. Re-entrant so nested loads on one thread are fine.
OCC_LOCK = threading.RLock()


def mesh_parameters() -> dict[str, float]:
    """Meshing parameters that affect the tessellation (part of the cache key)."""
    return {
        "angular_deflection": ANGULAR_DEFLECTION,
        "relative_linear_deflection": RELATIVE_LINEAR_DEFLECTION,
        "min_linear_deflection": MIN_LINEAR_DEFLECTION,
    }


@dataclass
class LoadedModel:
    """Result of ``load_step``.

    ``root``: assembly tree. ``AssemblyNode.transform`` is the ABSOLUTE
    (cumulative, world) placement of the node, row-major 4x4.
    ``shapes``: leaf node_id -> TopoDS_Shape already placed at its absolute location.
    ``colors``: leaf node_id -> sRGB (r, g, b) in 0..1, or None if the file has no color.
    ``locations``: node_id -> absolute TopLoc_Location (every node, incl. assemblies).
    ``bounds``: ((xmin, ymin, zmin), (xmax, ymax, zmax)) of all leaf shapes.
    ``part_count``: number of leaf instances. ``triangle_count``: total displayed
    triangles (summed over instances; each distinct product is meshed once).
    ``products``: the distinct, UNPLACED, meshed product shapes (each leaf shape is
    ``products[leaf_products[node_id]].Moved(locations[node_id])``).
    ``leaf_products``: leaf node_id -> index into ``products``.
    ``from_cache``: True when the model was rebuilt from the tessellation cache.
    ``cache_key``: the cache key of the source file, or None when no cache was used.
    """

    root: AssemblyNode
    shapes: dict[str, TopoDS_Shape]
    colors: dict[str, Color | None]
    source: Path
    bounds: Bounds
    part_count: int
    triangle_count: int
    locations: dict[str, TopLoc_Location] = field(default_factory=dict)
    products: list[TopoDS_Shape] = field(default_factory=list)
    leaf_products: dict[str, int] = field(default_factory=dict)
    from_cache: bool = False
    cache_key: str | None = None

    def leaf_nodes(self) -> list[AssemblyNode]:
        return [n for n in self.root.iter_nodes() if n.node_id in self.shapes]

    def node(self, node_id: str) -> AssemblyNode | None:
        for n in self.root.iter_nodes():
            if n.node_id == node_id:
                return n
        return None


def _label_name(label: TDF_Label) -> str:
    attr = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
        return attr.Get().ToExtString()
    return ""


def _components(label: TDF_Label) -> list[TDF_Label]:
    seq = TDF_LabelSequence()
    XCAFDoc_ShapeTool.GetComponents_s(label, seq, False)
    return [seq.Value(i) for i in range(1, seq.Length() + 1)]


def _referred(label: TDF_Label) -> TDF_Label:
    """Referred product label of a component (or the label itself if not a reference)."""
    ref = TDF_Label()
    if XCAFDoc_ShapeTool.GetReferredShape_s(label, ref):
        return ref
    return label


def _trsf_matrix(loc: TopLoc_Location) -> Transform:
    t = loc.Transformation()
    rows = tuple(tuple(float(t.Value(r, c)) for c in range(1, 5)) for r in range(1, 4))
    return (*rows, (0.0, 0.0, 0.0, 1.0))  # type: ignore[return-value]


def _label_key(label: TDF_Label) -> str:
    entry = TCollection_AsciiString()
    TDF_Tool.Entry_s(label, entry)
    return entry.ToCString()


def _color_of(color_tool: XCAFDoc_ColorTool, labels: list[TDF_Label], shape: TopoDS_Shape) -> Color | None:
    types = (XCAFDoc_ColorType.XCAFDoc_ColorSurf, XCAFDoc_ColorType.XCAFDoc_ColorGen)
    col = Quantity_Color()
    for label in labels:
        for ctype in types:
            if XCAFDoc_ColorTool.GetColor_s(label, ctype, col):
                return _rgb(col)
    for ctype in types:
        if color_tool.GetColor(shape, ctype, col):
            return _rgb(col)
    return None


def _rgb(col: Quantity_Color) -> Color:
    r, g, b = col.Values(Quantity_TypeOfColor.Quantity_TOC_sRGB)
    return (float(r), float(g), float(b))


def _triangles(shape: TopoDS_Shape) -> int:
    count = 0
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    loc = TopLoc_Location()
    while explorer.More():
        tri = BRep_Tool.Triangulation_s(TopoDS.Face_s(explorer.Current()), loc)
        if tri is not None:
            count += tri.NbTriangles()
        explorer.Next()
    return count


def load_step(path: Path, progress: ProgressCallback | None = None,
              cache: TessellationCache | None = None, *, use_cache: bool = True) -> LoadedModel:
    """Read a STEP part or assembly, build the tree, place and mesh the shapes.

    With a ``cache`` (and ``use_cache``), the file is hashed first; on a hit the
    model is rebuilt from the cached, already-meshed geometry (``from_cache``
    True). On a miss the file is read normally and then stored in the cache;
    cache errors are logged and never raised.

    Raises FileNotFoundError if ``path`` does not exist and ValueError if it is
    not a readable STEP file or contains no shapes.
    """
    path = Path(path)

    def report(value: int, text: str) -> None:
        if progress is not None:
            progress(value, text)

    if not path.is_file():
        raise FileNotFoundError(f"STEP file not found: {path}")

    key: str | None = None
    data: bytes | None = None
    if cache is not None and use_cache:
        report(1, "Checking cache")
        # Read the bytes once: the key is hashed from exactly the bytes the STEP
        # reader parses, so a file changing mid-load can never be cached under a
        # stale key.
        data = path.read_bytes()
        try:
            key = cache.key_from_bytes(data)
            with OCC_LOCK:
                cached = cache.get(key, source=path)
        except Exception:  # noqa: BLE001 - the cache must never break loading
            _log.exception("Tessellation cache lookup failed for %s", path)
            key, cached = None, None
        if cached is not None:
            report(10, "Checking cache")
            report(60, "Loading cached geometry")
            report(100, "Done")
            return cached

    with OCC_LOCK:
        model = _load_from_step(path, report, data)
        if key is not None and cache is not None:
            report(97, "Saving to cache")
            model.cache_key = key
            try:
                cache.put(key, model)
            except Exception:  # noqa: BLE001
                _log.exception("Could not write tessellation cache entry for %s", path)
    report(100, "Done")
    return model


def _load_from_step(path: Path, report: ProgressCallback, data: bytes | None = None) -> LoadedModel:
    """Uncached load: read, transfer, build the tree, mesh each distinct product once.

    With ``data`` (the file's bytes) the reader parses those bytes from a stream
    instead of reopening ``path``.
    """
    report(5, f"Reading {path.name}")
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    XCAFApp_Application.GetApplication_s().InitDocument(doc)
    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetColorMode(True)
    if data is not None:
        status = reader.ReadStream(path.name, io.BytesIO(data))
    else:
        status = reader.ReadFile(str(path))
    if status != IFSelect_RetDone:
        raise ValueError(f"{path.name} is not a readable STEP file.")

    report(30, "Transferring geometry")
    if not reader.Transfer(doc):
        raise ValueError(f"{path.name}: STEP transfer failed (no geometry could be read).")

    report(50, "Building assembly tree")
    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
    free = TDF_LabelSequence()
    shape_tool.GetFreeShapes(free)
    free_labels = [free.Value(i) for i in range(1, free.Length() + 1)]
    if not free_labels:
        raise ValueError(f"{path.name} contains no shapes.")

    shapes: dict[str, TopoDS_Shape] = {}
    colors: dict[str, Color | None] = {}
    locations: dict[str, TopLoc_Location] = {}
    # product label entry -> prototype shape (unlocated); used to mesh each product once
    prototypes: dict[str, TopoDS_Shape] = {}
    leaf_product: dict[str, str] = {}  # leaf node_id -> product key

    def build(product: TDF_Label, instance_label: TDF_Label | None, node_id: str,
              parent_loc: TopLoc_Location, name_counts: dict[str, int]) -> AssemblyNode:
        name = _label_name(product) or f"Part-{product.Tag()}"
        if instance_label is not None:
            loc = parent_loc.Multiplied(XCAFDoc_ShapeTool.GetLocation_s(instance_label))
            n = name_counts.get(name, 0) + 1
            name_counts[name] = n
            instance_name = _label_name(instance_label) or f"{name}-{n}"
        else:
            loc = parent_loc
            instance_name = name
        locations[node_id] = loc
        comps = _components(product)
        is_assembly = bool(XCAFDoc_ShapeTool.IsAssembly_s(product)) or bool(comps)
        node = AssemblyNode(
            name=name,
            instance_name=instance_name,
            node_id=node_id,
            transform=_trsf_matrix(loc),
            is_assembly=is_assembly,
        )
        if is_assembly:
            counts: dict[str, int] = {}
            for i, comp in enumerate(comps):
                node.children.append(build(_referred(comp), comp, f"{node_id}/{i}", loc, counts))
        else:
            key = _label_key(product)
            proto = prototypes.get(key)
            if proto is None:
                proto = XCAFDoc_ShapeTool.GetShape_s(product)
                prototypes[key] = proto
            placed = proto.Moved(loc) if not loc.IsIdentity() else proto
            shapes[node_id] = placed
            leaf_product[node_id] = key
            node.shape_ref = placed
            color_labels = [lbl for lbl in (instance_label, product) if lbl is not None]
            colors[node_id] = _color_of(color_tool, color_labels, placed)
        return node

    identity = TopLoc_Location()
    if len(free_labels) == 1:
        root = build(free_labels[0], None, "0", identity, {})
    else:
        root = AssemblyNode(name=path.stem, instance_name=path.stem, node_id="0", is_assembly=True)
        locations["0"] = identity
        counts: dict[str, int] = {}
        for i, label in enumerate(free_labels):
            child = build(label, None, f"0/{i}", identity, counts)
            root.children.append(child)

    if not shapes:
        raise ValueError(f"{path.name} contains no part geometry.")

    box = Bnd_Box()
    for shape in shapes.values():
        BRepBndLib.Add_s(shape, box, False)
    if box.IsVoid():
        raise ValueError(f"{path.name} contains no part geometry.")
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    diag = math.dist((xmin, ymin, zmin), (xmax, ymax, zmax)) or 1.0
    deflection = max(diag * RELATIVE_LINEAR_DEFLECTION, MIN_LINEAR_DEFLECTION)

    unique = list(prototypes.items())
    tri_per_product: dict[str, int] = {}
    for i, (key, proto) in enumerate(unique):
        report(60 + int(35 * i / max(len(unique), 1)), f"Meshing part {i + 1} of {len(unique)}")
        BRepMesh_IncrementalMesh(proto, deflection, False, ANGULAR_DEFLECTION, False)
        tri_per_product[key] = _triangles(proto)
    triangle_count = sum(tri_per_product[leaf_product[nid]] for nid in shapes)
    product_index = {key: i for i, (key, _) in enumerate(unique)}

    return LoadedModel(
        root=root,
        shapes=shapes,
        colors=colors,
        source=path,
        bounds=((xmin, ymin, zmin), (xmax, ymax, zmax)),
        part_count=len(shapes),
        triangle_count=triangle_count,
        locations=locations,
        products=[proto for _, proto in unique],
        leaf_products={nid: product_index[leaf_product[nid]] for nid in shapes},
    )
