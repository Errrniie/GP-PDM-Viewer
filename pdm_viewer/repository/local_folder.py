"""Repository over a local directory of STEP files (plan section 5.2).

IDs are POSIX-style paths relative to the root: ``""`` is the root itself,
``"parts/GB4-PRT-0002.step"`` is a file. No Qt imports allowed here.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path, PurePosixPath

from pdm_viewer.model.entry import FileEntry

log = logging.getLogger(__name__)

STEP_EXTENSIONS: frozenset[str] = frozenset({".step", ".stp"})

_INSTANCE_DASH = re.compile(r"^(.+)-\d+$")
_INSTANCE_OTHER = re.compile(r"^(.+)[_:]\d+$")


def is_step_file(name: str) -> bool:
    """True when ``name`` has a .step/.stp extension (case-insensitive)."""
    return os.path.splitext(name)[1].lower() in STEP_EXTENSIONS


class LocalFolderRepository:
    """Implements :class:`pdm_viewer.repository.base.Repository` over ``root``."""

    def __init__(self, root: str | Path) -> None:
        self._root: Path = Path(root).resolve()
        self._index: dict[str, Path] | None = None

    # ------------------------------------------------------------------ paths
    @property
    def root(self) -> Path:
        """Absolute, resolved root directory."""
        return self._root

    def _to_path(self, item_id: str | None) -> Path:
        """Map an id to an absolute path; raise ValueError if it escapes the root."""
        if not item_id:
            return self._root
        text = item_id.replace("\\", "/")
        pure = PurePosixPath(text)
        if pure.is_absolute() or ".." in pure.parts or re.match(r"^[A-Za-z]:", text):
            raise ValueError(f"Id escapes the repository root: {item_id!r}")
        path = (self._root / Path(*pure.parts)).resolve()
        if path != self._root and self._root not in path.parents:
            raise ValueError(f"Id escapes the repository root: {item_id!r}")
        return path

    def _inside_root(self, path: Path) -> bool:
        """True when ``path`` (after resolving symlinks) stays inside the root."""
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == self._root or self._root in resolved.parents

    def _to_id(self, path: Path) -> str:
        rel = path.relative_to(self._root)
        return "" if str(rel) == "." else rel.as_posix()

    def _entry(self, path: Path) -> FileEntry:
        st = path.stat()
        if path.is_dir():
            return FileEntry(
                id=self._to_id(path),
                name=path.name,
                path=path,
                kind="folder",
                size=None,
                modified=st.st_mtime,
            )
        return FileEntry(
            id=self._to_id(path),
            name=path.stem,
            path=path,
            kind="file",
            size=st.st_size,
            modified=st.st_mtime,
        )

    # ------------------------------------------------------------- Repository
    def exists(self, file_id: str) -> bool:
        """True if ``file_id`` names an existing file or folder inside the root."""
        try:
            return self._to_path(file_id).exists()
        except ValueError:
            return False

    def list(self, folder_id: str | None = None) -> list[FileEntry]:
        """Folders first, then STEP files; each group sorted case-insensitively."""
        folder = self._to_path(folder_id)
        if not folder.is_dir():
            label = repr(folder_id) if folder_id else f"{self._root} (root)"
            raise FileNotFoundError(f"No such folder in repository: {label}")
        folders: list[Path] = []
        files: list[Path] = []
        for child in folder.iterdir():
            try:
                if not self._inside_root(child):
                    log.debug("Skipping %s: resolves outside the repository root", child)
                    continue
                if child.is_dir():
                    folders.append(child)
                elif child.is_file() and is_step_file(child.name):
                    files.append(child)
            except OSError:
                continue
        folders.sort(key=lambda p: p.name.lower())
        files.sort(key=lambda p: p.name.lower())
        return [self._entry(p) for p in folders + files]

    def entry(self, file_id: str) -> FileEntry:
        """Return the FileEntry for an id (file or folder). FileNotFoundError if missing."""
        path = self._to_path(file_id)
        if not path.exists():
            raise FileNotFoundError(f"No such item in repository: {file_id!r}")
        return self._entry(path)

    def fetch(self, file_id: str) -> Path:
        """Return the absolute local path of a file (no copy)."""
        path = self._to_path(file_id)
        if not path.is_file():
            raise FileNotFoundError(f"No such file in repository: {file_id!r}")
        return path

    # ----------------------------------------------------------- part lookup
    def invalidate(self) -> None:
        """Drop the cached part index; it is rebuilt on the next resolve_part()."""
        self._index = None

    def _build_index(self) -> dict[str, Path]:
        candidates: dict[str, list[Path]] = {}
        for dirpath, dirnames, filenames in os.walk(self._root):
            dirnames.sort()
            for fname in sorted(filenames):
                if is_step_file(fname):
                    full = Path(dirpath) / fname
                    if not self._inside_root(full):
                        log.debug("Skipping %s: resolves outside the repository root", full)
                        continue
                    stem = os.path.splitext(fname)[0].lower()
                    candidates.setdefault(stem, []).append(Path(dirpath) / fname)
        index: dict[str, Path] = {}
        for stem, paths in candidates.items():
            paths.sort(key=lambda p: (len(p.relative_to(self._root).parts), p.as_posix().lower()))
            if len(paths) > 1:
                log.warning(
                    "Ambiguous part name %r: %d files match; using %s (others: %s)",
                    stem,
                    len(paths),
                    self._to_id(paths[0]),
                    ", ".join(self._to_id(p) for p in paths[1:]),
                )
            index[stem] = paths[0]
        return index

    def _lookup(self, key: str) -> Path | None:
        if self._index is None:
            self._index = self._build_index()
        return self._index.get(key.lower())

    def resolve_part(self, part_name: str) -> FileEntry | None:
        """Find the STEP file for a product/instance name, or None.

        Order: exact stem; strip trailing ``-<digits>``; strip trailing
        ``_<digits>`` or ``:<digits>``. Matching is case-insensitive.
        """
        name = (part_name or "").strip()
        if not name:
            return None
        keys = [name]
        m = _INSTANCE_DASH.match(name)
        if m:
            keys.append(m.group(1))
        m = _INSTANCE_OTHER.match(name)
        if m:
            keys.append(m.group(1))
        for key in keys:
            path = self._lookup(key)
            if path is not None and path.is_file():
                return self._entry(path)
        return None
