"""Repository interface (plan section 4.2)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from pdm_viewer.model.entry import FileEntry


@runtime_checkable
class Repository(Protocol):
    """Source of files. ``fetch`` always returns a local path."""

    def list(self, folder_id: str | None) -> list[FileEntry]: ...

    def fetch(self, file_id: str) -> Path: ...  # returns a local path

    def resolve_part(self, part_name: str) -> FileEntry | None: ...
