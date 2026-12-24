"""The packaged app's log file, for finding out what goes wrong on someone else's PC. No Qt imports.

``%LOCALAPPDATA%\\PDMViewer\\log.txt`` (*Help > Open Log*). It stays on the PC; nothing is sent anywhere. It names
the vault server, so it is no more public than the settings file is.
"""

from __future__ import annotations

import logging
import os
import platform
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from pdm_viewer import __version__
from pdm_viewer.config import APP_DIR_NAME, CONFIG_ENV_VAR, is_frozen

log = logging.getLogger(__name__)

MAX_BYTES = 1_000_000
"""Then the file becomes ``log.txt.1`` and a new one starts."""


def log_path() -> Path:
    """Next to the settings file when ``PDM_VIEWER_CONFIG`` replaces it (tests, the publish smoke test)."""
    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return Path(override).with_name("log.txt")
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / APP_DIR_NAME / "log.txt"


def start() -> bool:
    """Write the app's log messages and unhandled errors to :func:`log_path`. Never stops the app from starting."""
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=1, encoding="utf-8")
    except OSError:
        return False
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger("pdm_viewer").setLevel(logging.INFO)
    _log_unhandled_errors()
    log.info("PDM Viewer %s started (%s, %s)", __version__, "packaged" if is_frozen() else "source",
             platform.platform())
    return True


def _log_unhandled_errors() -> None:
    previous, previous_thread = sys.excepthook, threading.excepthook

    def on_error(kind, value, trace) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            log.error("Unhandled error", exc_info=(kind, value, trace))
        previous(kind, value, trace)

    def on_thread_error(args) -> None:
        if args.exc_type is not SystemExit and args.exc_value is not None:
            log.error("Unhandled error in a thread", exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        previous_thread(args)

    sys.excepthook, threading.excepthook = on_error, on_thread_error
