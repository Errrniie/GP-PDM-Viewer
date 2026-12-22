"""Assembly tree data classes, built by ``pdm_viewer.model.loader.load_step``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

Transform = tuple[
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
]

IDENTITY_TRANSFORM: Transform = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


@dataclass
class AssemblyNode:
    """One node of an assembly tree.

    ``name`` is the product (part/assembly) name, e.g. "GB4-PRT-0002".
    ``instance_name`` names this occurrence, e.g. "GB4-PRT-0002-2".
    ``transform`` is the ABSOLUTE (cumulative, world) placement of this node,
    row-major 4x4 (the loader multiplies all parent placements in).
    ``shape_ref`` is the placed TopoDS_Shape for leaves (None for assemblies);
    the model never inspects it.
    ``node_id`` is the index path from the root (e.g. "0", "0/3", "0/3/0"),
    unique within one tree.
    """

    name: str
    instance_name: str
    node_id: str
    children: list[AssemblyNode] = field(default_factory=list)
    transform: Transform = IDENTITY_TRANSFORM
    is_assembly: bool = False
    shape_ref: Any = None

    def iter_nodes(self):
        """Depth-first iteration over this node and all descendants."""
        yield self
        for child in self.children:
            yield from child.iter_nodes()
