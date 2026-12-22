r"""Self-update of the packaged app (docs/UPDATES.md).

``client``  finds and downloads a new version (runs in the app). No Qt.
``apply``   swaps the files in; runs from the downloaded copy after the app has closed. No Qt.
``package`` builds the release files (used by tools/publish.py).
``addin``   registers the shipped SolidWorks add-in with Windows, once (Help menu).

A released app folder may also hold the Goose PDM SolidWorks add-in and session agent::

    PDMViewer\PDMViewer.exe
    PDMViewer\addin\GoosePdm.dll        loaded by SolidWorks
    PDMViewer\agent\GoosePdm.Agent.exe  runs in the tray, one per Windows user
"""

from pathlib import Path

APP_EXE = "PDMViewer.exe"
MANIFEST_NAME = "manifest.json"
MANIFEST_FORMAT = 1
ADDIN_DIR = "addin"
ADDIN_DLL = "addin/GoosePdm.dll"
AGENT_DIR = "agent"
AGENT_EXE = "agent/GoosePdm.Agent.exe"
MARKER = "update-in-progress"
"""In the app folder while files are being replaced; holds the updater's process id. The viewer
(packaging/entry.py) and the agent (AppUpdate.cs) do not start while that process is alive."""
MARKER_MAX_AGE_S = 30 * 60
FILE_LIST = "_internal/app-files.json"
"""Inside every packaged app: the files that version shipped, so an update knows which ones to remove."""


def update_in_progress(app: Path) -> bool:
    """True while a live updater replaces files in ``app``. A marker left by a crash does not count."""
    import time

    from pdm_viewer.update.apply import process_is_alive

    marker = app / MARKER
    try:
        if time.time() - marker.stat().st_mtime > MARKER_MAX_AGE_S:
            return False
        return process_is_alive(int(marker.read_text(encoding="ascii")))
    except (OSError, ValueError):
        return False
