"""CAD editor adapters (open a file for editing). No Qt imports allowed here."""

from pdm_viewer.cad_editor.base import CadEditor, EditResult
from pdm_viewer.cad_editor.solidworks import (
    REQUEST_PENDING_MESSAGE,
    ComJobGuard,
    EditorNotConfigured,
    SolidWorksBusy,
    SolidWorksEditor,
    SolidWorksError,
    SolidWorksNotRunning,
    SolidWorksOpenFailed,
    SolidWorksRequestPending,
    SolidWorksTimeout,
)

__all__ = [
    "REQUEST_PENDING_MESSAGE",
    "ComJobGuard",
    "CadEditor",
    "EditResult",
    "EditorNotConfigured",
    "SolidWorksBusy",
    "SolidWorksEditor",
    "SolidWorksError",
    "SolidWorksNotRunning",
    "SolidWorksOpenFailed",
    "SolidWorksRequestPending",
    "SolidWorksTimeout",
]
