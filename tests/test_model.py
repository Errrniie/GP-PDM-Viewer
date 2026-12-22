"""Model data classes."""

import dataclasses
from pathlib import Path

import pytest

from pdm_viewer.model import IDENTITY_TRANSFORM, AssemblyNode, FileEntry


def test_file_entry_is_frozen():
    entry = FileEntry(id="a", name="GB4-PRT-0001", path=Path("x.step"), kind="file")
    assert entry.size is None and entry.modified is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.name = "other"  # type: ignore[misc]


def test_assembly_node_defaults_and_iteration():
    leaf = AssemblyNode(name="GB4-PRT-0001", instance_name="GB4-PRT-0001-1", node_id="0:1")
    root = AssemblyNode(
        name="GB4-ASM-0001",
        instance_name="GB4-ASM-0001",
        node_id="0",
        children=[leaf],
        is_assembly=True,
    )
    assert leaf.transform == IDENTITY_TRANSFORM
    assert leaf.children == [] and leaf.shape_ref is None
    assert [n.node_id for n in root.iter_nodes()] == ["0", "0:1"]
