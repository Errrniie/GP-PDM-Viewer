"""Tessellation cache: keys, round trip through load_step, corruption, pruning."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest
from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Tool
from OCP.BRepBndLib import BRepBndLib
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS

from pdm_viewer.cache import TessellationCache, default_cache, default_cache_dir
from pdm_viewer.cache.tessellation_cache import MANIFEST_NAME
from pdm_viewer.model import load_step


def _center(shape) -> tuple[float, float, float]:
    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box, False)
    xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
    return ((xmin + xmax) / 2, (ymin + ymax) / 2, (zmin + zmax) / 2)


def _tree(model):
    return [(n.node_id, n.name, n.instance_name, n.is_assembly) for n in model.root.iter_nodes()]


@pytest.fixture
def asm_copy(tmp_path, fixtures_dir) -> Path:
    dst = tmp_path / "src" / "asm_demo.step"
    dst.parent.mkdir()
    shutil.copyfile(fixtures_dir / "asm_demo.step", dst)
    return dst


@pytest.fixture
def cache(tmp_path) -> TessellationCache:
    return TessellationCache(tmp_path / "cache")


def test_key_is_stable_and_content_based(cache, asm_copy, fixtures_dir, tmp_path):
    key = cache.cache_key(asm_copy)
    assert len(key) == 64
    assert cache.cache_key(asm_copy) == key
    # same bytes at another path -> same key
    assert cache.cache_key(fixtures_dir / "asm_demo.step") == key
    # different format version -> different key
    assert TessellationCache(tmp_path / "cache", version=2).cache_key(asm_copy) != key


def test_miss_then_hit_round_trip(cache, asm_copy):
    calls: list[tuple[int, str]] = []
    cold = load_step(asm_copy, lambda v, t: calls.append((v, t)), cache=cache)
    assert cold.from_cache is False
    assert cold.cache_key == cache.cache_key(asm_copy)
    values = [v for v, _ in calls]
    assert values == sorted(values) and values[-1] == 100

    entry = cache.entry_dir(cold.cache_key)
    assert (entry / MANIFEST_NAME).is_file()
    breps = sorted(entry.glob("product_*.brep"))
    assert len(breps) == 3  # 3 distinct products for 4 leaves
    assert cold.part_count == 4 and len(cold.products) == 3

    calls.clear()
    warm = load_step(asm_copy, lambda v, t: calls.append((v, t)), cache=cache)
    assert warm.from_cache is True
    assert warm.cache_key == cold.cache_key
    assert [v for v, _ in calls] == [1, 10, 60, 100]
    assert warm.source == asm_copy

    assert _tree(warm) == _tree(cold)
    assert warm.part_count == cold.part_count
    assert warm.triangle_count == cold.triangle_count
    assert warm.colors == cold.colors
    assert set(warm.shapes) == set(cold.shapes)
    assert set(warm.locations) == set(cold.locations)
    assert warm.bounds == cold.bounds
    for a, b in zip(cold.root.iter_nodes(), warm.root.iter_nodes()):
        assert a.transform == b.transform
    for nid, shape in cold.shapes.items():
        assert _center(warm.shapes[nid]) == pytest.approx(_center(shape), abs=1e-6)
        assert warm.root is not None and warm.node(nid).shape_ref is warm.shapes[nid]
    # instances share one product (one mesh)
    assert warm.leaf_products == cold.leaf_products
    assert len(warm.products) == 3


def test_hit_has_triangulation_without_meshing(cache, asm_copy, monkeypatch):
    load_step(asm_copy, cache=cache)

    import pdm_viewer.model.loader as loader_mod

    def boom(*_a, **_k):
        raise AssertionError("BRepMesh must not run on a cache hit")

    monkeypatch.setattr(loader_mod, "BRepMesh_IncrementalMesh", boom)
    warm = load_step(asm_copy, cache=cache)
    assert warm.from_cache
    for nid, shape in warm.shapes.items():
        explorer = TopExp_Explorer(shape, TopAbs_FACE)
        assert explorer.More(), nid
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(TopoDS.Face_s(explorer.Current()), loc)
        assert tri is not None and tri.NbTriangles() > 0, nid


def test_use_cache_false_bypasses(cache, asm_copy):
    model = load_step(asm_copy, cache=cache, use_cache=False)
    assert model.from_cache is False and model.cache_key is None
    assert cache.size_bytes() == 0


def test_modified_file_is_a_miss(cache, asm_copy):
    first = load_step(asm_copy, cache=cache)
    with open(asm_copy, "ab") as fh:
        fh.write(b"/* touched */\n")
    key2 = cache.cache_key(asm_copy)
    assert key2 != first.cache_key
    assert cache.get(key2) is None
    second = load_step(asm_copy, cache=cache)
    assert second.from_cache is False
    assert second.cache_key == key2


def test_corrupt_manifest_is_discarded(cache, asm_copy):
    model = load_step(asm_copy, cache=cache)
    entry = cache.entry_dir(model.cache_key)
    (entry / MANIFEST_NAME).write_text("{ not json", encoding="utf-8")
    assert cache.get(model.cache_key) is None
    assert not entry.exists()
    # the loader falls back to a normal load and re-populates the cache
    again = load_step(asm_copy, cache=cache)
    assert again.from_cache is False
    assert (entry / MANIFEST_NAME).is_file()


def test_wrong_version_is_discarded(cache, asm_copy):
    model = load_step(asm_copy, cache=cache)
    entry = cache.entry_dir(model.cache_key)
    manifest = json.loads((entry / MANIFEST_NAME).read_text(encoding="utf-8"))
    manifest["format_version"] = 999
    (entry / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    assert cache.get(model.cache_key) is None
    assert not entry.exists()


def test_missing_brep_is_discarded(cache, asm_copy):
    model = load_step(asm_copy, cache=cache)
    entry = cache.entry_dir(model.cache_key)
    (entry / "product_1.brep").unlink()
    assert cache.get(model.cache_key) is None
    assert not entry.exists()


def test_truncated_brep_is_discarded(cache, asm_copy):
    model = load_step(asm_copy, cache=cache)
    entry = cache.entry_dir(model.cache_key)
    brep = entry / "product_0.brep"
    brep.write_bytes(brep.read_bytes()[:100])
    assert cache.get(model.cache_key) is None
    assert not entry.exists()


def test_cache_write_failure_is_not_raised(asm_copy, tmp_path, caplog):
    class Broken(TessellationCache):
        def put(self, *a, **k):
            raise OSError("disk full")

    model = load_step(asm_copy, cache=Broken(tmp_path / "c"))
    assert model.part_count == 4 and model.from_cache is False
    assert "tessellation cache" in caplog.text


def _make_entries(cache: TessellationCache, fixtures_dir: Path, tmp_path: Path) -> list[str]:
    keys = []
    for i in range(3):
        src = tmp_path / f"part{i}.step"
        data = (fixtures_dir / "asm_demo.step").read_bytes() + f"/* variant {i} */\n".encode()
        src.write_bytes(data)
        keys.append(load_step(src, cache=cache).cache_key)
    return keys


def test_prune_removes_oldest(cache, fixtures_dir, tmp_path):
    keys = _make_entries(cache, fixtures_dir, tmp_path)
    assert len(set(keys)) == 3
    now = time.time()
    for age, key in zip((300, 200, 100), keys):  # keys[0] is the oldest
        os.utime(cache.entry_dir(key) / MANIFEST_NAME, (now - age, now - age))
    total = cache.size_bytes()
    per_entry = total // 3
    removed = cache.prune(total - per_entry // 2)
    assert removed == [keys[0]]
    assert not cache.contains(keys[0])
    assert cache.contains(keys[1]) and cache.contains(keys[2])
    assert cache.size_bytes() <= total - per_entry // 2


def test_hit_refreshes_lru(cache, fixtures_dir, tmp_path):
    keys = _make_entries(cache, fixtures_dir, tmp_path)
    now = time.time()
    for age, key in zip((300, 200, 100), keys):
        os.utime(cache.entry_dir(key) / MANIFEST_NAME, (now - age, now - age))
    assert cache.get(keys[0]) is not None  # touch the oldest
    removed = cache.prune(cache.size_bytes() - 1)
    assert removed == [keys[1]]


def test_clear_and_size(cache, fixtures_dir, tmp_path):
    _make_entries(cache, fixtures_dir, tmp_path)
    keep = cache.cache_dir / "unrelated.txt"
    keep.write_text("x", encoding="utf-8")
    assert cache.size_bytes() > 0
    cache.clear()
    assert cache.size_bytes() == 0
    assert keep.is_file()  # clear only deletes cache entries


def test_file_changing_mid_load_is_not_cached_under_stale_key(cache, asm_copy, fixtures_dir, monkeypatch):
    """D1: the key and the parsed geometry come from the same bytes."""
    original_key = cache.cache_key(asm_copy)
    replacement = (fixtures_dir / "box.step").read_bytes()
    real_get = cache.get

    def get_then_change_file(key, source=None):
        result = real_get(key, source)
        asm_copy.write_bytes(replacement)  # file changes after hashing, before parsing
        return result

    monkeypatch.setattr(cache, "get", get_then_change_file)
    model = load_step(asm_copy, cache=cache)
    monkeypatch.undo()

    # The parsed model matches the hashed bytes (the assembly), not the new file.
    assert model.cache_key == original_key
    assert model.part_count == 4
    stored = cache.get(original_key)
    assert stored is not None and stored.part_count == 4
    # Nothing was written under the new content's key; loading it now is a miss.
    new_key = cache.cache_key(asm_copy)
    assert new_key != original_key
    assert not cache.contains(new_key)
    reloaded = load_step(asm_copy, cache=cache)
    assert reloaded.from_cache is False and reloaded.part_count == 1


def test_get_bad_key_returns_none(cache):
    assert cache.get("not-a-key") is None
    assert cache.get("A" * 64) is None
    assert cache.get("") is None


def test_put_keeps_entry_that_appeared_meanwhile(cache, asm_copy):
    """O2: an existing entry directory at rename time is kept, ours is discarded."""
    model = load_step(asm_copy, cache=cache, use_cache=False)
    key = cache.cache_key(asm_copy)
    final = cache.entry_dir(key)
    final.mkdir(parents=True)
    marker = final / "other_writer.txt"
    marker.write_text("x", encoding="utf-8")
    assert cache.put(key, model, model.products, model.leaf_products) == final
    assert marker.is_file()
    assert not any((cache.cache_dir / ".tmp").iterdir())


def test_transient_read_error_keeps_entry(cache, asm_copy, monkeypatch):
    """O3: an OSError (e.g. file locked) is a miss but does not delete the entry."""
    import pdm_viewer.cache.tessellation_cache as tc

    key = load_step(asm_copy, cache=cache).cache_key

    def locked(*_a, **_k):
        raise PermissionError("locked by another process")

    monkeypatch.setattr(tc, "_read_shape", locked)
    assert cache.get(key) is None
    assert cache.contains(key)
    monkeypatch.undo()
    assert cache.get(key) is not None


def test_put_skips_existing(cache, asm_copy):
    model = load_step(asm_copy, cache=cache)
    entry = cache.entry_dir(model.cache_key)
    before = (entry / MANIFEST_NAME).stat().st_mtime_ns
    assert cache.put(model.cache_key, model) == entry
    assert (entry / MANIFEST_NAME).stat().st_mtime_ns == before
    assert not any((cache.cache_dir / ".tmp").iterdir())


def test_single_part_round_trip(cache, fixtures_dir):
    cold = load_step(fixtures_dir / "box.step", cache=cache)
    warm = load_step(fixtures_dir / "box.step", cache=cache)
    assert warm.from_cache and _tree(warm) == _tree(cold)
    assert warm.root.children == [] and list(warm.shapes) == [warm.root.node_id]
    assert warm.triangle_count == cold.triangle_count


def test_default_cache_uses_settings(tmp_path, monkeypatch):
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps({"cache_dir": str(tmp_path / "mycache")}), encoding="utf-8")
    monkeypatch.setenv("PDM_VIEWER_CONFIG", str(cfg))
    assert default_cache_dir() == tmp_path / "mycache" / "tessellation"
    cache = default_cache()
    assert cache.cache_dir == tmp_path / "mycache" / "tessellation"
    assert cache.max_bytes and cache.max_bytes > 0


def test_timing_report(cache, asm_copy, capsys):
    """Not an assertion on speed (the fixture is tiny); prints cold vs warm for the record."""
    t0 = time.perf_counter()
    load_step(asm_copy, cache=cache)
    t1 = time.perf_counter()
    warm = load_step(asm_copy, cache=cache)
    t2 = time.perf_counter()
    assert warm.from_cache
    with capsys.disabled():
        print(f"\nasm_demo: cold {1000 * (t1 - t0):.1f} ms, warm {1000 * (t2 - t1):.1f} ms")
