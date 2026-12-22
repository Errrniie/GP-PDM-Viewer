"""Background STEP loading.

``LoadWorker`` is a QObject moved to its own QThread; it runs ``load_step``
off the GUI thread. The resulting LoadedModel (with its TopoDS shapes) is handed
to the GUI thread exactly once through the queued ``finished`` signal and is only
displayed there.

Usage::

    worker = LoadWorker(path, cache=tessellation_cache)   # cache is optional
    worker.progress.connect(...); worker.finished.connect(...); worker.failed.connect(...)
    worker.start()          # keep a reference to ``worker`` until done

Shutdown: ``cancel()`` asks the load to stop at its next progress report (the
loader reports between reading, transferring, building the tree and meshing each
product, so a single OCCT read or transfer still runs to its end). A cancelled
load emits neither ``finished`` nor ``failed``, only ``done``. ``wait(None)``
waits without a time limit.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from pdm_viewer.model.loader import load_step

log = logging.getLogger(__name__)


class LoadCancelled(Exception):
    """Raised from the progress callback to stop a load after ``LoadWorker.cancel()``."""


class LoadWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(object)  # LoadedModel
    failed = Signal(str)
    done = Signal()  # emitted after finished/failed, in any case

    def __init__(self, path: Path, cache: Any = None) -> None:
        """``cache``: a ``TessellationCache`` (or None for an uncached load), see docs/CACHE.md."""
        super().__init__()
        self.path = Path(path)
        self.cache = cache
        self.error: str | None = None
        self.cancelled = False
        self._cancel = threading.Event()
        self._thread = QThread()
        self._thread.setObjectName(f"LoadWorker:{self.path.name}")
        self.moveToThread(self._thread)
        self._thread.started.connect(self._run)
        # Direct: quit() is thread-safe and must not depend on the GUI event loop.
        # (Queued, it never ran while the GUI thread was blocked in wait() during
        # window close, so the wait timed out and the running QThread was destroyed
        # at interpreter exit -> process exit code 127.)
        self.done.connect(self._thread.quit, Qt.ConnectionType.DirectConnection)

    @property
    def thread_handle(self) -> QThread:
        return self._thread

    def start(self) -> None:
        self._thread.start()

    def is_running(self) -> bool:
        return self._thread.isRunning()

    def wait(self, msecs: int | None = 60000) -> bool:
        """Wait for the thread to end; ``None`` = no time limit. True when it ended."""
        if msecs is None:
            return self._thread.wait()
        return self._thread.wait(msecs)

    def cancel(self) -> None:
        """Stop at the next progress report (thread-safe; results are then not emitted)."""
        self._cancel.set()

    def is_cancel_requested(self) -> bool:
        return self._cancel.is_set()

    @Slot()
    def _run(self) -> None:  # executes in the worker thread
        try:
            if self._cancel.is_set():
                raise LoadCancelled()
            model = load_step(self.path, self._report, cache=self.cache)
        except LoadCancelled:
            self.cancelled = True
            log.debug("Load of %s cancelled", self.path)
            self.done.emit()
            return
        except (FileNotFoundError, ValueError) as exc:
            self.error = str(exc)
        except Exception as exc:  # noqa: BLE001 - surface any kernel error to the UI
            self.error = f"Could not load {self.path.name}: {type(exc).__name__}: {exc}"
        else:
            self.finished.emit(model)
            self.done.emit()
            return
        self.failed.emit(self.error)
        self.done.emit()

    def _report(self, value: int, text: str) -> None:
        if self._cancel.is_set():
            raise LoadCancelled()
        self.progress.emit(int(value), str(text))
