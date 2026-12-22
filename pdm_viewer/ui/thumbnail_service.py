"""Background thumbnail rendering for the vault browser.

One worker thread takes requests newest first (the rows the user is looking at now are
the ones requested last), skips hashes it already has queued, fetches the STEP through the
caller's provider, renders it with :func:`pdm_viewer.viewer.thumbnail.make_thumbnail` and
reports on the GUI thread through ``thumbnail_ready`` / ``failed``.

Shutdown: :meth:`stop` makes the thread exit after the item it is working on (a STEP
download or an OCCT load cannot be interrupted); :meth:`shutdown` also waits a bounded time.
The thread is a daemon, so a very long download never keeps the process alive.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from pdm_viewer.viewer.thumbnail import ThumbnailCache, make_thumbnail

log = logging.getLogger(__name__)

StepProvider = Callable[[], Path]
"""Returns the local STEP path for a request (may download; runs on the service thread)."""


class ThumbnailService(QObject):
    """Signals (always delivered on the GUI thread):

    * ``thumbnail_ready(sha, path)``: the PNG for ``sha`` exists at ``path``.
    * ``failed(sha, message)``: no thumbnail could be made (``message`` is readable text).
    """

    thumbnail_ready = Signal(str, object)
    failed = Signal(str, str)
    _ready = Signal(str, object)  # from the worker thread
    _failed = Signal(str, str)  # from the worker thread

    def __init__(self, thumbs: ThumbnailCache, tess_cache=None, size: int = 256, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thumbs = thumbs
        self._tess_cache = tess_cache
        self._size = size
        self._cond = threading.Condition()
        self._queue: OrderedDict[str, StepProvider] = OrderedDict()  # oldest first; popped from the end
        self._current: str | None = None
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._ready.connect(self._relay_ready)
        self._failed.connect(self._relay_failed)

    @property
    def thumbs(self) -> ThumbnailCache:
        return self._thumbs

    def cached(self, sha: str) -> Path | None:
        """The finished thumbnail for ``sha`` if it is on disk (a cheap file check)."""
        return self._thumbs.get(sha)

    def request(self, sha: str, provider: StepProvider) -> None:
        """Queue ``sha`` (newest first). A queued hash moves to the front; one in progress is kept."""
        if not sha:
            return
        with self._cond:
            if self._stopping:
                return
            if sha == self._current:
                return
            self._queue.pop(sha, None)
            self._queue[sha] = provider
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="pdm-thumbnails", daemon=True)
                self._thread.start()
            self._cond.notify()

    def pending(self) -> int:
        """Queued requests plus the one being worked on."""
        with self._cond:
            return len(self._queue) + (1 if self._current is not None else 0)

    def is_idle(self) -> bool:
        return self.pending() == 0

    def stop(self) -> None:
        """Drop the queue and let the thread end after its current item (does not wait)."""
        with self._cond:
            self._stopping = True
            self._queue.clear()
            self._cond.notify_all()

    def shutdown(self, timeout_ms: int = 3000) -> bool:
        """:meth:`stop`, then wait up to ``timeout_ms`` for the thread. True when it has ended."""
        self.stop()
        thread = self._thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout_ms / 1000.0)
        return not thread.is_alive()

    # ------------------------------------------------------------- worker thread
    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stopping:
                    self._cond.wait()
                if self._stopping:
                    return
                sha, provider = self._queue.popitem(last=True)
                self._current = sha
            try:
                existing = self._thumbs.get(sha)
                path = existing if existing is not None else self._render(sha, provider)
            except Exception as exc:  # noqa: BLE001 - one bad part must not stop the thread
                message = getattr(exc, "message", None) or str(exc) or type(exc).__name__
                log.info("Thumbnail %s failed: %s", sha, message)
                self._emit(self._failed, sha, message)
            else:
                self._emit(self._ready, sha, path)
            finally:
                with self._cond:
                    self._current = None

    def _render(self, sha: str, provider: StepProvider) -> Path:
        step = provider()
        return make_thumbnail(step, sha, self._thumbs, self._tess_cache, self._size)

    def _emit(self, signal, *args) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:  # the service was deleted while the thread worked
            log.debug("ThumbnailService gone before a result was delivered")

    @Slot(str, object)
    def _relay_ready(self, sha: str, path: object) -> None:
        self.thumbnail_ready.emit(sha, path)

    @Slot(str, str)
    def _relay_failed(self, sha: str, message: str) -> None:
        self.failed.emit(sha, message)
