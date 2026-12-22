"""Print service interface (plan section 4.2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pdm_viewer.model.entry import FileEntry


@dataclass(frozen=True)
class SendResult:
    """Outcome of a successful ``send``.

    ``reused``: the slicer was already running with its single-instance option on,
    so the file was forwarded to the open window.
    ``brought_to_front``: Windows accepted the request to raise that window.
    ``show_single_instance_hint``: the slicer was running with single instance
    off (a second window opened) and the user has not dismissed the hint; the UI
    should show ``pdm_viewer.ui.hints.show_bambu_single_instance_hint``.
    """

    reused: bool = False
    brought_to_front: bool = False
    show_single_instance_hint: bool = False


@runtime_checkable
class PrintService(Protocol):
    """Sends a part to a printer / slicer.

    ``send`` may return a :class:`SendResult` or ``None`` (older adapters and
    test fakes); callers must accept both.
    """

    def send(self, entry: FileEntry) -> SendResult | None: ...
