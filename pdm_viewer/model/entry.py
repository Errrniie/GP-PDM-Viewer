"""Repository file/folder entry."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

EntryKind = Literal["file", "folder"]


@dataclass(frozen=True)
class VaultInfo:
    """Vault facts about an entry that comes from the PDM API.

    ``version`` is the version the entry points at (None = the latest).
    ``details_loaded`` is False while only the list call has been made.
    ``part_number`` holds the part KEY (``GB4-MEC-0001``); the field keeps its old
    name, like the ``part_number`` field on the local-link pipes. ``version`` and
    ``latest_version`` are integers; show them with ``format_version`` (``0003``).
    """

    part_number: str
    project: str = ""
    subassembly: str = ""
    kind: str = "part"  # "part" | "assembly"
    description: str = ""
    version: int | None = None
    details_loaded: bool = False
    locked_by: str | None = None
    locked_at: str | None = None  # proposed field; None when absent
    latest_version: int | None = None  # None until the first push
    step_sha256: str | None = None  # of ``version`` (or of the latest when version is None)


@dataclass(frozen=True)
class FileEntry:
    """A file or folder exposed by a Repository.

    ``id`` is opaque and repository-specific. ``name`` is the display name
    without extension. ``path`` is a local path when one is known (the local
    folder adapter always sets it; an API adapter may leave it None until
    ``Repository.fetch`` is called).
    """

    id: str
    name: str
    path: Path | None
    kind: EntryKind
    size: int | None = None
    modified: float | None = None
    vault: VaultInfo | None = None
