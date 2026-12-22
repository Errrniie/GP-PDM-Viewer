r"""On-disk tessellation cache for ``load_step``.

Pure Python + OCP; no Qt. See ``docs/CACHE.md``.

Layout::

    <cache_dir>/<key[:2]>/<key>/manifest.json
    <cache_dir>/<key[:2]>/<key>/product_<i>.brep     one per DISTINCT product
    <cache_dir>/.tmp/                                  in-progress writes

The key is a SHA-256 over (SHA-256 of the STEP bytes, file size, loader mesh
parameters, cache format version), so any change to the file, the meshing
parameters or the format gives a new key. The ``.brep`` files are written with
``BinTools`` (format VERSION_4) *with triangles*, so a hit needs no re-meshing:
each distinct product is read once and every leaf instance is that shape
``Moved`` to its absolute location, exactly as the loader shares one mesh
between instances.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from OCP.BinTools import BinTools, BinTools_FormatVersion
from OCP.gp import gp_Trsf, gp_Vec
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS_Shape

from pdm_viewer.model.assembly import AssemblyNode
from pdm_viewer.model.loader import LoadedModel, mesh_parameters

_log = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
TMP_DIR_NAME = ".tmp"
BINTOOLS_VERSION = BinTools_FormatVersion.BinTools_FormatVersion_VERSION_4
HASH_CHUNK = 1024 * 1024
STALE_TMP_SECONDS = 3600.0

_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_SHARD_RE = re.compile(r"^[0-9a-f]{2}$")
_IDENTITY12 = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0)


class CacheError(Exception):
    """A cache entry is missing, incomplete or corrupt."""


def file_sha256(path: Path) -> str:
    """SHA-256 of a file's bytes, streamed in 1 MiB chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _location_from12(values: list[float]) -> TopLoc_Location:
    vals = tuple(float(v) for v in values)
    if len(vals) != 12:
        raise CacheError("location must have 12 values")
    if vals == _IDENTITY12:
        return TopLoc_Location()
    trsf = gp_Trsf()
    if (vals[0], vals[1], vals[2], vals[4], vals[5], vals[6], vals[8], vals[9], vals[10]) == (
            1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
        trsf.SetTranslation(gp_Vec(vals[3], vals[7], vals[11]))  # keeps gp_Translation form
    else:
        trsf.SetValues(*vals)
    return TopLoc_Location(trsf)


def _transform_from12(values: list[float]):
    v = [float(x) for x in values]
    return (tuple(v[0:4]), tuple(v[4:8]), tuple(v[8:12]), (0.0, 0.0, 0.0, 1.0))


def _node_to_json(node: AssemblyNode) -> dict[str, Any]:
    return {
        "name": node.name,
        "instance_name": node.instance_name,
        "node_id": node.node_id,
        "is_assembly": bool(node.is_assembly),
        "children": [_node_to_json(c) for c in node.children],
    }


def _write_shape(shape: TopoDS_Shape, path: Path) -> int:
    """Write with triangulation (no normals) through a Python stream; returns byte count.

    The stream overload avoids handing non-ASCII Windows paths to OCCT.
    """
    buf = io.BytesIO()
    BinTools.Write_s(shape, buf, True, False, BINTOOLS_VERSION)
    data = buf.getvalue()
    if not data:
        raise CacheError("BinTools wrote no data")
    path.write_bytes(data)
    return len(data)


def _read_shape(path: Path, expected_bytes: int | None) -> TopoDS_Shape:
    data = path.read_bytes()
    if expected_bytes is not None and len(data) != expected_bytes:
        raise CacheError(f"{path.name}: size {len(data)} != {expected_bytes}")
    shape = TopoDS_Shape()
    BinTools.Read_s(shape, io.BytesIO(data))
    if shape.IsNull():
        raise CacheError(f"{path.name}: empty shape")
    return shape


class TessellationCache:
    """Disk cache of meshed STEP models, keyed by file content.

    ``max_bytes``: when set, ``put`` prunes the cache to this size afterwards.
    Safe for concurrent readers and a single writer: entries are written to a
    temporary directory and renamed into place.
    """

    def __init__(self, cache_dir: Path, *, version: int = 1, max_bytes: int | None = None) -> None:
        self.cache_dir = Path(cache_dir)
        self.version = int(version)
        self.max_bytes = max_bytes

    # ------------------------------------------------------------------ keys
    def cache_key(self, path: Path) -> str:
        """Key of the file at ``path`` (hash streamed from disk)."""
        path = Path(path)
        return self._key(file_sha256(path), path.stat().st_size)

    def key_from_bytes(self, data: bytes) -> str:
        """Key of in-memory file content; equals ``cache_key`` of a file with these bytes."""
        return self._key(hashlib.sha256(data).hexdigest(), len(data))

    def _key(self, sha: str, size: int) -> str:
        payload = {
            "file_sha256": sha,
            "size": size,
            "mesh": mesh_parameters(),
            "format_version": self.version,
            "bintools": int(BINTOOLS_VERSION.value),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def entry_dir(self, key: str) -> Path:
        if not _KEY_RE.match(key):
            raise ValueError(f"not a cache key: {key!r}")
        return self.cache_dir / key[:2] / key

    def contains(self, key: str) -> bool:
        return (self.entry_dir(key) / MANIFEST_NAME).is_file()

    def _entries(self) -> Iterator[Path]:
        if not self.cache_dir.is_dir():
            return
        for shard in self.cache_dir.iterdir():
            if not (shard.is_dir() and _SHARD_RE.match(shard.name)):
                continue
            for entry in shard.iterdir():
                if entry.is_dir() and _KEY_RE.match(entry.name) and entry.name[:2] == shard.name:
                    yield entry

    # ------------------------------------------------------------------ read
    def get(self, key: str, source: Path | None = None) -> LoadedModel | None:
        """Rebuild the cached model, or None on a miss.

        Any problem with an entry (bad JSON, wrong version, missing or truncated
        .brep, OCCT read error) deletes the entry and returns None.
        ``source`` overrides the stored source path (the same bytes may live at
        another path).
        """
        if not isinstance(key, str) or not _KEY_RE.match(key):
            return None
        entry = self.entry_dir(key)
        manifest_path = entry / MANIFEST_NAME
        if not manifest_path.is_file():
            if entry.exists():  # half-written / damaged entry without a manifest
                self._remove(entry)
            return None
        try:
            try:
                model = self._rebuild(key, entry, manifest_path, source)
            except FileNotFoundError as exc:  # a listed file is gone: the entry is incomplete
                raise CacheError(str(exc)) from exc
        except OSError as exc:
            # Possibly transient (antivirus or another process holding a file):
            # treat as a miss but keep the entry.
            _log.warning("Could not read tessellation cache entry %s: %s", key, exc)
            return None
        except Exception as exc:  # noqa: BLE001 - JSON/structure/version/OCCT errors = corrupt
            _log.warning("Discarding corrupt tessellation cache entry %s: %s", key, exc)
            self._remove(entry)
            return None
        try:
            os.utime(manifest_path, None)  # LRU: mark as recently used
        except OSError:
            pass
        return model

    def _rebuild(self, key: str, entry: Path, manifest_path: Path, source: Path | None) -> LoadedModel:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise CacheError("manifest is not an object")
        if manifest.get("format_version") != self.version:
            raise CacheError(f"format version {manifest.get('format_version')!r} != {self.version}")
        if manifest.get("key") != key:
            raise CacheError("manifest key mismatch")

        products: list[TopoDS_Shape] = []
        for item in manifest["products"]:
            products.append(_read_shape(entry / item["file"], item.get("bytes")))

        loc12: dict[str, list[float]] = manifest["locations"]
        locations = {nid: _location_from12(vals) for nid, vals in loc12.items()}
        leaf_products = {nid: int(i) for nid, i in manifest["leaf_products"].items()}
        colors_json = manifest["colors"]

        shapes: dict[str, TopoDS_Shape] = {}

        def build(data: dict[str, Any]) -> AssemblyNode:
            nid = data["node_id"]
            node = AssemblyNode(
                name=data["name"],
                instance_name=data["instance_name"],
                node_id=nid,
                transform=_transform_from12(loc12[nid]),
                is_assembly=bool(data["is_assembly"]),
            )
            if nid in leaf_products:
                proto = products[leaf_products[nid]]
                loc = locations[nid]
                placed = proto.Moved(loc) if not loc.IsIdentity() else proto
                shapes[nid] = placed
                node.shape_ref = placed
            node.children = [build(c) for c in data["children"]]
            return node

        root = build(manifest["tree"])
        if set(shapes) != set(leaf_products) or not shapes:
            raise CacheError("leaf/product mapping does not match the tree")
        colors = {nid: (tuple(float(x) for x in colors_json[nid]) if colors_json.get(nid) is not None else None)
                  for nid in shapes}
        (b0, b1) = manifest["bounds"]
        return LoadedModel(
            root=root,
            shapes=shapes,
            colors=colors,  # type: ignore[arg-type]
            source=Path(source) if source is not None else Path(manifest["source"]),
            bounds=(tuple(float(x) for x in b0), tuple(float(x) for x in b1)),  # type: ignore[arg-type]
            part_count=int(manifest["part_count"]),
            triangle_count=int(manifest["triangle_count"]),
            locations=locations,
            products=products,
            leaf_products=leaf_products,
            from_cache=True,
            cache_key=key,
        )

    # ------------------------------------------------------------------ write
    def put(self, key: str, model: LoadedModel, products: list[TopoDS_Shape] | None = None,
            leaf_products: dict[str, int] | None = None) -> Path:
        """Store ``model``; returns the entry directory.

        ``products`` (distinct unplaced meshed shapes) and ``leaf_products``
        (leaf node_id -> product index) default to the model's own fields.
        If the entry already exists it is left as is.
        """
        products = list(model.products if products is None else products)
        leaf_products = dict(model.leaf_products if leaf_products is None else leaf_products)
        if not products:
            raise ValueError("model has no distinct product shapes to cache")
        if set(leaf_products) != set(model.shapes):
            raise ValueError("leaf_products must map every leaf of the model")
        if any(not 0 <= i < len(products) for i in leaf_products.values()):
            raise ValueError("leaf_products index out of range")

        final = self.entry_dir(key)
        if (final / MANIFEST_NAME).is_file():
            return final

        tmp_root = self.cache_dir / TMP_DIR_NAME
        tmp_root.mkdir(parents=True, exist_ok=True)
        tmp = tmp_root / f"{key}-{uuid.uuid4().hex}"
        tmp.mkdir()
        try:
            product_items = []
            for i, shape in enumerate(products):
                name = f"product_{i}.brep"
                product_items.append({"file": name, "bytes": _write_shape(shape, tmp / name)})
            source = Path(model.source)
            try:
                st = source.stat()
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                size, mtime = None, None
            nodes = list(model.root.iter_nodes())
            manifest = {
                "format_version": self.version,
                "key": key,
                "source": str(source),
                "size": size,
                "mtime": mtime,
                "mesh_params": mesh_parameters(),
                "bintools_version": int(BINTOOLS_VERSION.value),
                "created": time.time(),
                "bounds": [list(model.bounds[0]), list(model.bounds[1])],
                "part_count": model.part_count,
                "triangle_count": model.triangle_count,
                "tree": _node_to_json(model.root),
                "locations": {n.node_id: [float(v) for row in n.transform[:3] for v in row] for n in nodes},
                "colors": {nid: (list(c) if c is not None else None) for nid, c in model.colors.items()},
                "products": product_items,
                "leaf_products": leaf_products,
            }
            # manifest last: an entry without one is never treated as valid
            (tmp / MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            final.parent.mkdir(parents=True, exist_ok=True)
            if final.exists():
                # Another writer got there first (or a manifest-less leftover that
                # get() will clean up). Never delete it here: keep it, drop ours.
                self._remove(tmp)
                return final
            try:
                os.rename(tmp, final)
            except OSError:
                if final.exists():  # another writer won the race
                    self._remove(tmp)
                    return final
                raise
        except BaseException:
            self._remove(tmp)
            raise
        if self.max_bytes is not None:
            try:
                self.prune(self.max_bytes, keep=key)
            except OSError:
                _log.exception("Tessellation cache prune failed")
        return final

    # ------------------------------------------------------------------ maintenance
    @staticmethod
    def _remove(path: Path) -> None:
        shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _dir_size(path: Path) -> int:
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total

    def remove(self, key: str) -> None:
        self._remove(self.entry_dir(key))

    def clear(self) -> None:
        """Delete every cache entry and temp dir. Other files in ``cache_dir`` are left alone."""
        for entry in list(self._entries()):
            self._remove(entry)
        if self.cache_dir.is_dir():
            for shard in self.cache_dir.iterdir():
                if shard.is_dir() and _SHARD_RE.match(shard.name):
                    try:
                        shard.rmdir()  # only if now empty
                    except OSError:
                        pass
        self._remove(self.cache_dir / TMP_DIR_NAME)

    def size_bytes(self) -> int:
        """Total bytes of all entries (temp dirs included)."""
        total = sum(self._dir_size(e) for e in self._entries())
        tmp = self.cache_dir / TMP_DIR_NAME
        if tmp.is_dir():
            total += self._dir_size(tmp)
        return total

    def prune(self, max_bytes: int, *, keep: str | None = None) -> list[str]:
        """Delete least-recently-used entries until the cache is <= ``max_bytes``.

        Recency is the manifest mtime (set on write and touched on every hit).
        ``keep`` is never removed. Stale temp dirs (> 1 h) are removed too.
        Returns the removed keys, oldest first.
        """
        tmp_root = self.cache_dir / TMP_DIR_NAME
        if tmp_root.is_dir():
            cutoff = time.time() - STALE_TMP_SECONDS
            for tmp in tmp_root.iterdir():
                try:
                    if tmp.stat().st_mtime < cutoff:
                        self._remove(tmp)
                except OSError:
                    pass
        entries = []
        for entry in self._entries():
            manifest = entry / MANIFEST_NAME
            try:
                used = manifest.stat().st_mtime
            except OSError:
                used = 0.0  # no manifest: incomplete, remove first
            entries.append((used, entry.name, entry, self._dir_size(entry)))
        total = sum(e[3] for e in entries)
        removed: list[str] = []
        for _used, key, entry, size in sorted(entries):
            if total <= max_bytes:
                break
            if key == keep:
                continue
            self._remove(entry)
            total -= size
            removed.append(key)
        return removed
