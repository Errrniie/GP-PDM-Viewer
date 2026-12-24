"""PyInstaller entry script for PDMViewer.exe / PDMViewer-debug.exe (see pdm_viewer.spec)."""

import sys

if len(sys.argv) > 2 and sys.argv[1] == "--apply-update":  # the update helper: no window, no Qt
    from pdm_viewer.update.apply import main as apply_main

    raise SystemExit(apply_main(sys.argv[2:]))

if getattr(sys, "frozen", False):
    from pathlib import Path

    from pdm_viewer.update import update_in_progress

    if update_in_progress(Path(sys.executable).resolve().parent):  # starting now would hold files being replaced
        if len(sys.argv) == 1:
            import ctypes

            text = "PDM Viewer is being updated. It opens by itself in a moment."
            ctypes.windll.user32.MessageBoxW(None, text, "PDM Viewer update", 0x40 | 0x10000)
        raise SystemExit(0)

if sys.argv[1:2] == ["--check-updates"]:  # once a day, from the session agent: silent unless there is an update
    from pdm_viewer.ui.update_controller import check_without_viewer

    raise SystemExit(check_without_viewer())

from pdm_viewer import logfile
from pdm_viewer.main import main

logfile.start()
raise SystemExit(main())
