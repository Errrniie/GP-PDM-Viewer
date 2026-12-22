"""STEP loader: assembly tree, placed shapes, colors, meshing."""

from __future__ import annotations

from pathlib import Path

import pytest
from OCP.Bnd import Bnd_Box
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepGProp import BRepGProp
from OCP.GProp import GProp_GProps

from pdm_viewer.model import LoadedModel, load_step


def _center(shape) -> tuple[float, float, float]:
    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box, False)
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return ((xmin + xmax) / 2, (ymin + ymax) / 2, (zmin + zmax) / 2)


def _dominant(rgb) -> int:
    assert rgb is not None
    return max(range(3), key=lambda i: rgb[i])


@pytest.fixture(scope="module")
def asm() -> LoadedModel:
    return load_step(Path(__file__).resolve().parent / "fixtures" / "asm_demo.step")


def _by_instance(model: LoadedModel, instance: str):
    nodes = [n for n in model.root.iter_nodes() if n.instance_name == instance]
    assert len(nodes) == 1, instance
    return nodes[0]


def test_root(asm):
    assert asm.root.name == "GB4-ASM-0001"
    assert asm.root.is_assembly
    assert len(asm.root.children) == 4


def test_instance_names(asm):
    names = {n.instance_name for n in asm.root.iter_nodes()}
    assert {"GB4-PRT-0001-1", "GB4-PRT-0002-1", "GB4-PRT-0002-2", "GB4-SUB-0001-1", "GB4-PRT-0003-1"} <= names


def test_node_ids_unique(asm):
    ids = [n.node_id for n in asm.root.iter_nodes()]
    assert len(ids) == len(set(ids))


def test_repeated_parts_are_located(asm):
    a = _by_instance(asm, "GB4-PRT-0002-1")
    b = _by_instance(asm, "GB4-PRT-0002-2")
    ca, cb = _center(asm.shapes[a.node_id]), _center(asm.shapes[b.node_id])
    assert ca != pytest.approx(cb)
    assert sorted([ca[0], cb[0]]) == pytest.approx([70.0, 100.0], abs=1e-3)
    assert sorted([a.transform[0][3], b.transform[0][3]]) == pytest.approx([70.0, 100.0])


def test_sub_assembly(asm):
    sub = _by_instance(asm, "GB4-SUB-0001-1")
    assert sub.is_assembly
    assert [c.name for c in sub.children] == ["GB4-PRT-0003"]
    leaf = sub.children[0]
    # absolute transform: sub-assembly is at y=60, the plate at its origin
    assert leaf.transform[1][3] == pytest.approx(60.0)
    assert _center(asm.shapes[leaf.node_id])[1] == pytest.approx(70.0, abs=1e-3)


def test_shapes_are_leaves(asm):
    assert len(asm.shapes) == 4
    leaves = {n.node_id for n in asm.root.iter_nodes() if not n.is_assembly}
    assert set(asm.shapes) == leaves
    assert asm.part_count == 4


def test_colors(asm):
    def color(instance):
        return asm.colors[_by_instance(asm, instance).node_id]

    assert _dominant(color("GB4-PRT-0001-1")) == 0  # red
    assert _dominant(color("GB4-PRT-0002-1")) == 2  # blue
    assert _dominant(color("GB4-PRT-0002-2")) == 2
    assert _dominant(color("GB4-PRT-0003-1")) == 1  # green


def test_mesh_and_bounds(asm):
    assert asm.triangle_count > 0
    (xmin, ymin, zmin), (xmax, ymax, zmax) = asm.bounds
    assert xmin == pytest.approx(0.0, abs=1e-3)
    assert xmax == pytest.approx(108.0, abs=1e-3)
    assert ymax == pytest.approx(80.0, abs=1e-3)
    assert zmax == pytest.approx(40.0, abs=1e-3)


def test_box_single_leaf(fixtures_dir):
    model = load_step(fixtures_dir / "box.step")
    assert model.root.name == "GB4-PRT-0001"
    assert not model.root.is_assembly
    assert model.root.children == []
    assert list(model.shapes) == [model.root.node_id]
    assert model.part_count == 1
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(model.shapes[model.root.node_id], props)
    assert props.Mass() == pytest.approx(30000.0, rel=1e-6)


def test_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_step(tmp_path / "nope.step")


def test_not_a_step_file(tmp_path):
    bad = tmp_path / "bad.step"
    bad.write_text("this is not a STEP file\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bad.step"):
        load_step(bad)


def test_progress_callback(fixtures_dir):
    calls: list[tuple[int, str]] = []
    load_step(fixtures_dir / "asm_demo.step", lambda v, t: calls.append((v, t)))
    assert len(calls) >= 3
    values = [v for v, _ in calls]
    assert values == sorted(values)
    assert values[0] < values[-1] == 100
    assert all(isinstance(t, str) and t for _, t in calls)


def test_products_and_instancing(asm):
    # 3 distinct products (box, cylinder, plate) for 4 leaves; the two cylinders share one
    assert len(asm.products) == 3
    assert set(asm.leaf_products) == set(asm.shapes)
    a = _by_instance(asm, "GB4-PRT-0002-1")
    b = _by_instance(asm, "GB4-PRT-0002-2")
    assert asm.leaf_products[a.node_id] == asm.leaf_products[b.node_id]
    proto = asm.products[asm.leaf_products[a.node_id]]
    assert asm.shapes[a.node_id].TShape() == proto.TShape()  # same mesh, different location


def test_no_cache_defaults(asm):
    assert asm.from_cache is False
    assert asm.cache_key is None


def test_load_with_cache(tmp_path, fixtures_dir):
    from pdm_viewer.cache import TessellationCache

    cache = TessellationCache(tmp_path / "cache")
    cold = load_step(fixtures_dir / "asm_demo.step", cache=cache)
    warm = load_step(fixtures_dir / "asm_demo.step", cache=cache)
    assert (cold.from_cache, warm.from_cache) == (False, True)
    assert warm.cache_key == cold.cache_key
    assert warm.triangle_count == cold.triangle_count
    assert warm.bounds == cold.bounds


def test_mesh_parameters():
    from pdm_viewer.model import mesh_parameters

    params = mesh_parameters()
    assert params["angular_deflection"] > 0
    assert params["relative_linear_deflection"] > 0
