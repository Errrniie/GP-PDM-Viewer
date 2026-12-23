r"""Print via Bambu Studio (plan section 5.4, plan v2 item 5). No Qt imports allowed here.

Bambu Studio has no automation API. With its Preferences option "single
instance" on, a second ``bambu-studio.exe <file>`` forwards the file to the open
window and exits (PrusaSlicer heritage). This module:

- detects a running ``bambu-studio.exe`` (process list),
- reads -- never writes -- ``single_instance`` from
  ``%APPDATA%\BambuStudio\BambuStudio.conf``,
- always launches ``[exe, file]`` (several parts: one launch, ``[exe, file, file, ...]``), then
  - running + single instance on: brings the Bambu window to the front;
  - running + single instance off: asks the UI (via :class:`SendResult`) to show
    a one-time hint unless the user dismissed it;
  - not running: nothing more.

``--single-instance`` is deliberately **not** passed: it is unknown whether
Bambu Studio 02.02 honours that PrusaSlicer flag (owner to test by hand).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pdm_viewer import win32_util
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing.base import SendResult

log = logging.getLogger(__name__)

BAMBU_PROCESS = "bambu-studio.exe"
SINGLE_INSTANCE_HINT = "Turn on 'single instance' in Bambu Studio Preferences so Print reuses the open window."

Launcher = Callable[[list[str]], Any]
ProcessProbe = Callable[[str], Sequence[int]]
"""``probe("bambu-studio.exe")`` -> process ids of running instances (empty when none)."""
ProcessWindowActivator = Callable[[Sequence[int]], bool]
"""``activator(pids)`` -> True when a main window of one of ``pids`` was brought to the front."""


class PrinterNotConfigured(RuntimeError):
    """The Bambu Studio executable path is empty or does not exist."""


def bambu_config_path() -> Path:
    r"""``%APPDATA%\BambuStudio\BambuStudio.conf`` (evaluated on each call)."""
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "BambuStudio" / "BambuStudio.conf"


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def read_single_instance(path: str | Path | None = None) -> bool:
    """Bambu Studio's ``app.single_instance`` preference; False when the file is missing or unreadable.

    The file is JSON followed by a ``# MD5 checksum ...`` line; lines starting
    with ``#`` are dropped before parsing. Read-only: the file is never written.
    """
    conf = Path(path) if path is not None else bambu_config_path()
    try:
        text = conf.read_text(encoding="utf-8", errors="replace")
        body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        data = json.loads(body)
    except (OSError, ValueError) as exc:
        log.info("Bambu Studio config %s not readable (%s); treating single instance as off", conf, exc)
        return False
    app = data.get("app") if isinstance(data, dict) else None
    return _truthy(app.get("single_instance")) if isinstance(app, dict) else False


class BambuStudioPrinter:
    """Implements :class:`pdm_viewer.printing.base.PrintService` by launching Bambu Studio.

    Args:
        exe_path: path to ``bambu-studio.exe`` ("" = not configured).
        launcher: starts a process from an argv list (``subprocess.Popen``; tests inject a fake).
        detect_running: look for a running Bambu Studio and report/handle reuse.
            **Defaults to False here** so a bare ``BambuStudioPrinter(exe)`` keeps the
            v0.1 behaviour; the app turns it on through ``AppContext``.
        process_probe: ``probe("bambu-studio.exe")`` -> pids (default ``win32_util.find_process_ids``).
        config_path: BambuStudio.conf to read (default :func:`bambu_config_path`).
        activate_window: ``activator(pids) -> bool`` (default ``win32_util.activate_process_window``).
        hint_dismissed: the user ticked "Don't show again" (``settings.bambu_hint_dismissed``).

    ``send`` is synchronous and quick (process snapshot, a small file read, the
    launch, a window enumeration).
    """

    def __init__(
        self,
        exe_path: str | Path,
        launcher: Launcher = subprocess.Popen,
        *,
        detect_running: bool = False,
        process_probe: ProcessProbe | None = None,
        config_path: str | Path | None = None,
        activate_window: ProcessWindowActivator | None = None,
        hint_dismissed: bool = False,
    ) -> None:
        self.exe_path: Path | None = Path(exe_path) if str(exe_path).strip() else None
        self._launcher = launcher
        self.detect_running = bool(detect_running)
        self._process_probe = process_probe
        self._config_path = config_path
        self._activate_window = activate_window
        self.hint_dismissed = bool(hint_dismissed)

    def is_configured(self) -> bool:
        """True when the executable path is set and points to an existing file."""
        return self.exe_path is not None and self.exe_path.is_file()

    def send(self, entry: FileEntry) -> SendResult:
        """Launch ``[exe, file]``; returns a :class:`SendResult` (see the module docstring).

        Raises ``FileNotFoundError`` (checked first), :class:`PrinterNotConfigured`,
        or the launcher's error.
        """
        return self.send_many([entry])

    def send_many(self, entries: Sequence[FileEntry]) -> SendResult:
        """Like :meth:`send` for several files: one launch with all of them, so they land on one plate."""
        for entry in entries:
            if entry.path is None or not Path(entry.path).is_file():
                raise FileNotFoundError(f"File not found: {entry.path}")
        if not self.is_configured():
            raise PrinterNotConfigured(
                "Bambu Studio executable not found"
                + (f" at {self.exe_path}" if self.exe_path else "")
                + ". Set the Bambu Studio path in Settings."
            )
        pids = self._running_pids() if self.detect_running else []
        single_instance = read_single_instance(self._config_path) if pids else False
        self._launcher([str(self.exe_path), *(str(entry.path) for entry in entries)])
        if not pids:
            return SendResult()
        if not single_instance:
            return SendResult(show_single_instance_hint=not self.hint_dismissed)
        activator = self._activate_window or win32_util.activate_process_window
        try:
            front = bool(activator(pids))
        except Exception:  # noqa: BLE001 - the file was sent; raising the window is cosmetic
            log.warning("Could not bring Bambu Studio to the front", exc_info=True)
            front = False
        return SendResult(reused=True, brought_to_front=front)

    def _running_pids(self) -> list[int]:
        probe = self._process_probe or win32_util.find_process_ids
        try:
            return list(probe(BAMBU_PROCESS))
        except Exception:  # noqa: BLE001 - a failed probe means "not running"
            log.exception("Bambu Studio process probe failed")
            return []
