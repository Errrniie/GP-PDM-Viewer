"""CAD editor interface (plan section 4.2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pdm_viewer.model.entry import FileEntry


@dataclass(frozen=True)
class EditResult:
    """Outcome of a successful "open for editing".

    ``reused``: the file was handed to an editor instance that was already
    running (False: a new editor process was started).
    ``brought_to_front``: Windows accepted the request to raise the editor
    window (only meaningful when ``reused``; a new process raises itself).
    """

    reused: bool = False
    brought_to_front: bool = False


@runtime_checkable
class CadEditor(Protocol):
    """Opens a file in an external CAD editor.

    ``open`` may return an :class:`EditResult` or ``None`` (older adapters and
    test fakes); callers must accept both.
    """

    def open(self, entry: FileEntry) -> EditResult | None: ...
