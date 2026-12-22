"""Data model: file entries and assembly trees. No Qt imports allowed here.

``LoadedModel`` and ``load_step`` live in ``pdm_viewer.model.loader`` (which
imports OCP). They are exported lazily so importing ``pdm_viewer.model`` for
``FileEntry`` / ``AssemblyNode`` does not pull in OpenCascade.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pdm_viewer.model.assembly import AssemblyNode, IDENTITY_TRANSFORM, Transform
from pdm_viewer.model.entry import FileEntry, EntryKind, VaultInfo

if TYPE_CHECKING:
    from pdm_viewer.model.loader import LoadedModel, load_step, mesh_parameters

__all__ = [
    "AssemblyNode",
    "EntryKind",
    "FileEntry",
    "IDENTITY_TRANSFORM",
    "LoadedModel",
    "Transform",
    "VaultInfo",
    "load_step",
    "mesh_parameters",
]


def __getattr__(name: str) -> Any:
    if name in ("LoadedModel", "load_step", "mesh_parameters"):
        from pdm_viewer.model import loader

        return getattr(loader, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
