"""Edit in SolidWorks (plan section 5.3, plan v2 item 4). No Qt imports allowed here.

When ``reuse_running`` is on and SolidWorks is already running, the STEP file
is imported into that instance over COM (``ISldWorks.LoadFile4``) and its
window is brought to the front. Otherwise ``SLDWORKS.exe <file>`` is started
as before.

pywin32 is imported lazily inside functions, so this module imports (and the
"start a new SolidWorks" path works) on a machine without pywin32.

Threading: the COM work runs on a private daemon thread with
``CoInitialize``/``CoUninitialize`` and a timeout (15 s by default), so a
SolidWorks that is busy or shows a modal dialog cannot freeze the caller. See
:meth:`SolidWorksEditor.open_async`.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, InvalidStateError
from pathlib import Path
from typing import Any

from pdm_viewer import win32_util
from pdm_viewer.cad_editor.base import EditResult
from pdm_viewer.model.entry import FileEntry

log = logging.getLogger(__name__)

SLDWORKS_PROCESS = "SLDWORKS.exe"
SLDWORKS_PROGID = "SldWorks.Application"
DEFAULT_COM_TIMEOUT = 15.0
"""Seconds to wait for SolidWorks to answer before reporting a clear error."""
BATCH_COM_TIMEOUT = 120.0
"""The same for each file of :meth:`SolidWorksEditor.open_many`: the next file must wait for the import."""
START_TIMEOUT = 300.0
"""Seconds :meth:`SolidWorksEditor.open_many` waits for a SolidWorks it started before the second file."""

# HRESULTs as pywin32 reports them (signed 32-bit).
MK_E_UNAVAILABLE = -2147221021  # 0x800401E3: nothing registered in the Running Object Table
RPC_E_CALL_REJECTED = -2147418111  # 0x80010001: server busy (modal dialog open)
RPC_E_SERVERCALL_RETRYLATER = -2147417846  # 0x8001010A
BUSY_HRESULTS = frozenset({RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER})

Launcher = Callable[[list[str]], Any]
ProcessProbe = Callable[[str], Sequence[int]]
"""``probe("SLDWORKS.exe")`` -> process ids of running instances (empty when none)."""
ComConnector = Callable[[], Any]
"""Returns the running ``ISldWorks`` object; raises :class:`SolidWorksNotRunning` when there is none."""
WindowActivator = Callable[[int], bool]
"""``activator(hwnd)`` -> True when the window was brought to the front."""
OnDone = Callable[["EditResult | None", "BaseException | None"], None]


class EditorNotConfigured(RuntimeError):
    """The SolidWorks executable path is empty or does not exist."""


class SolidWorksNotRunning(Exception):
    """Raised by a COM connector when no running SolidWorks can be reached.

    Not an error for the user: the editor falls back to starting SLDWORKS.exe.
    """


class SolidWorksError(RuntimeError):
    """SolidWorks is running but the file could not be handed to it."""


class SolidWorksBusy(SolidWorksError):
    """SolidWorks rejected the COM call (usually because a dialog is open)."""


class SolidWorksTimeout(SolidWorksError):
    """SolidWorks did not answer within the timeout."""


class SolidWorksRequestPending(SolidWorksBusy):
    """A previous request to SolidWorks (possibly one that already timed out) is still running."""


REQUEST_PENDING_MESSAGE = "SolidWorks is still processing the previous request; try again when it responds."


class ComJobGuard:
    """Allows at most one in-flight SolidWorks request (process probe + COM job). Thread-safe.

    Held from :meth:`SolidWorksEditor.open_async` until the request's COM thread
    has really finished -- **not** merely until the caller got a timeout -- so a
    hung SolidWorks cannot collect one abandoned COM thread per click, and a slow
    ``LoadFile4`` that completes late cannot be followed by a second import of the
    same file. Share one guard between editor instances that talk to the same
    SolidWorks (``AppContext`` does, because it builds a new editor per call).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy = False

    @property
    def busy(self) -> bool:
        """True while a request holds the guard."""
        with self._lock:
            return self._busy

    def try_acquire(self) -> bool:
        """Take the guard; False (without blocking) when another request holds it."""
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def release(self) -> None:
        with self._lock:
            self._busy = False


class SolidWorksOpenFailed(SolidWorksError):
    """``LoadFile4`` returned no document. ``error_code`` is SolidWorks' swFileLoadError value."""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


def hresult_of(exc: BaseException) -> int | None:
    """The HRESULT of a ``pywintypes.com_error`` (or any exception with ``hresult``/``args[0]``), signed."""
    value = getattr(exc, "hresult", None)
    if value is None and exc.args and isinstance(exc.args[0], int):
        value = exc.args[0]
    if not isinstance(value, int):
        return None
    return value - (1 << 32) if value > 0x7FFFFFFF else value


def _is_busy(exc: BaseException) -> bool:
    if hresult_of(exc) in BUSY_HRESULTS:
        return True
    # DISP_E_EXCEPTION carries the real code in excepinfo[5] (scode).
    args = getattr(exc, "args", ())
    if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) >= 6 and isinstance(args[2][5], int):
        scode = args[2][5]
        scode = scode - (1 << 32) if scode > 0x7FFFFFFF else scode
        return scode in BUSY_HRESULTS
    return False


def default_com_connector() -> Any:
    """The running SolidWorks' ``ISldWorks`` through the Running Object Table, dynamic dispatch.

    Equivalent to ``win32com.client.GetActiveObject("SldWorks.Application")`` but
    always uses ``win32com.client.dynamic`` (never the makepy/gencache wrappers),
    so the frozen exe behaves like the venv. **Never starts SolidWorks**
    (``Dispatch`` would; it is deliberately not used).

    Raises :class:`SolidWorksNotRunning` when pywin32 is missing, the ProgID is
    not registered, or nothing is registered (``MK_E_UNAVAILABLE``). A busy
    server's ``com_error`` is re-raised unchanged. Must be called on a thread
    that called ``CoInitialize``.
    """
    try:
        import pythoncom
        import pywintypes
        from win32com.client import dynamic
    except ImportError as exc:
        raise SolidWorksNotRunning("pywin32 is not installed") from exc
    try:
        clsid = pywintypes.IID(SLDWORKS_PROGID)
    except pywintypes.com_error as exc:
        raise SolidWorksNotRunning(f"{SLDWORKS_PROGID} is not registered") from exc
    try:
        unknown = pythoncom.GetActiveObject(clsid)
    except pywintypes.com_error as exc:
        if _is_busy(exc):
            raise
        raise SolidWorksNotRunning(f"No running SolidWorks (HRESULT {hresult_of(exc)})") from exc
    return dynamic.Dispatch(unknown.QueryInterface(pythoncom.IID_IDispatch))


class _OutInt:
    """Stand-in for a by-reference int when pywin32 is unavailable (fake connectors in tests)."""

    def __init__(self) -> None:
        self.value = 0


def _out_int() -> Any:
    """``VARIANT(VT_BYREF | VT_I4, 0)``: the by-reference ``Errors`` argument of ``LoadFile4``."""
    try:
        import pythoncom
        from win32com.client import VARIANT
    except ImportError:
        return _OutInt()
    return VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)


def _nothing() -> Any:
    """VB ``Nothing`` for an object argument: ``VARIANT(VT_DISPATCH, None)`` (plain ``None`` without pywin32)."""
    try:
        import pythoncom
        from win32com.client import VARIANT
    except ImportError:
        return None
    return VARIANT(pythoncom.VT_DISPATCH, None)


def _com_initialize() -> Callable[[], None] | None:
    """``CoInitialize`` on this thread; returns the matching uninitialise call (None without pywin32)."""
    try:
        import pythoncom
    except ImportError:
        return None
    pythoncom.CoInitialize()
    return pythoncom.CoUninitialize


def _settle(future: Future, result: Any = None, error: BaseException | None = None) -> None:
    try:
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)
    except InvalidStateError:  # already timed out
        pass


class SolidWorksEditor:
    """Implements :class:`pdm_viewer.cad_editor.base.CadEditor` for SolidWorks.

    Args:
        exe_path: path to ``SLDWORKS.exe`` ("" = not configured).
        launcher: starts a process from an argv list (``subprocess.Popen``; tests inject a fake).
        reuse_running: hand the file to a running SolidWorks when there is one.
            **Defaults to False here** so a bare ``SolidWorksEditor(exe)`` keeps the
            v0.1 behaviour; the app passes ``settings.reuse_running_solidworks``
            (default True) through :class:`pdm_viewer.ui.app_context.AppContext`.
        com_connector: returns the running ``ISldWorks``; raises
            :class:`SolidWorksNotRunning` when unreachable (default :func:`default_com_connector`).
        process_probe: ``probe("SLDWORKS.exe")`` -> pids (default ``win32_util.find_process_ids``).
        bring_to_front: ``activator(hwnd) -> bool`` (default ``win32_util.bring_window_to_front``).
        timeout: seconds to wait for the COM work before :class:`SolidWorksTimeout`.
        com_guard: :class:`ComJobGuard` limiting this editor to one in-flight request
            (default: a new guard owned by this instance).

    Decision (reuse on): SolidWorks counts as running only when the process probe
    finds ``SLDWORKS.exe`` **and** the connector returns an object. If either says
    no, ``[exe, file]`` is launched. Once connected, failures are errors (no second
    instance is started): busy -> :class:`SolidWorksBusy`, no answer within
    ``timeout`` -> :class:`SolidWorksTimeout`, ``LoadFile4`` returned nothing ->
    :class:`SolidWorksOpenFailed`.

    One request at a time (reuse on): while a previous request still runs --
    including a COM job abandoned after a timeout -- a new ``open``/``open_async``
    starts no thread and fails at once with :class:`SolidWorksRequestPending`
    (a :class:`SolidWorksBusy`). With reuse off there is no COM work and no limit.
    """

    def __init__(
        self,
        exe_path: str | Path,
        launcher: Launcher = subprocess.Popen,
        *,
        reuse_running: bool = False,
        com_connector: ComConnector | None = None,
        process_probe: ProcessProbe | None = None,
        bring_to_front: WindowActivator | None = None,
        timeout: float = DEFAULT_COM_TIMEOUT,
        com_guard: ComJobGuard | None = None,
    ) -> None:
        self.exe_path: Path | None = Path(exe_path) if str(exe_path).strip() else None
        self._launcher = launcher
        self.reuse_running = bool(reuse_running)
        self._com_connector = com_connector
        self._process_probe = process_probe
        self._bring_to_front = bring_to_front
        self.timeout = float(timeout)
        self.com_guard = com_guard if com_guard is not None else ComJobGuard()

    # ------------------------------------------------------------ public API
    def is_configured(self) -> bool:
        """True when the executable path is set and points to an existing file."""
        return self.exe_path is not None and self.exe_path.is_file()

    def open(self, entry: FileEntry) -> EditResult:
        """Open ``entry`` and wait for the outcome (blocks up to ``timeout`` when SolidWorks is running).

        Raises ``FileNotFoundError``, :class:`EditorNotConfigured`, any launcher
        error, or a :class:`SolidWorksError`. UI code should use :meth:`open_async`.
        """
        return self.open_async(entry).result()

    def open_async(self, entry: FileEntry, on_done: OnDone | None = None) -> Future:
        """Start opening ``entry``; returns a ``concurrent.futures.Future[EditResult]``.

        - ``FileNotFoundError`` and :class:`EditorNotConfigured` are raised
          **synchronously** (cheap checks, nothing started).
        - Every other outcome arrives through the future: an :class:`EditResult`,
          or the exception (launcher ``OSError``, :class:`SolidWorksBusy`,
          :class:`SolidWorksTimeout`, :class:`SolidWorksOpenFailed`,
          :class:`SolidWorksRequestPending`, ...).
        - ``on_done(result, error)`` (optional) is called exactly once with
          ``(EditResult, None)`` or ``(None, exception)``.

        Threads: with ``reuse_running`` off the launch happens on the calling
        thread, the future is already done when this returns, and ``on_done``
        has already run on the calling thread. The same holds when a previous
        request still holds :attr:`com_guard`: no thread is started and the
        future is already failed with :class:`SolidWorksRequestPending`.
        Otherwise the work runs on a background thread and ``on_done`` runs on
        that **background thread** (also for a timeout) -- marshal to the GUI
        thread before touching widgets (``AppContext.open_in_editor`` does
        that). The future always completes within about ``timeout`` seconds;
        the guard is released only when the COM thread has actually finished.
        """
        path = self._checked_path(entry)
        future: Future = Future()
        future.set_running_or_notify_cancel()
        if on_done is not None:
            future.add_done_callback(lambda f: _deliver(f, on_done))
        if not self.reuse_running:
            self._launch_into(future, path)
            return future
        if not self.com_guard.try_acquire():
            _settle(future, error=SolidWorksRequestPending(REQUEST_PENDING_MESSAGE))
            return future
        try:
            threading.Thread(
                target=self._worker, args=(path, future), name="SolidWorksOpen", daemon=True
            ).start()
        except BaseException as exc:  # noqa: BLE001 - e.g. "can't start new thread"
            self.com_guard.release()
            _settle(future, error=SolidWorksError(f"Could not start the SolidWorks request: {exc}"))
        return future

    def open_many(
        self,
        entries: Sequence[FileEntry],
        *,
        on_file: Callable[[int, FileEntry], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        start_timeout: float = START_TIMEOUT,
        poll_interval: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> list[tuple[FileEntry, EditResult | None, BaseException | None]]:
        """Open several files one after the other in ONE SolidWorks (BLOCKS: worker thread only).

        The first file goes the usual way (:meth:`open`). When that started SolidWorks, the others
        wait until it answers over COM and are loaded into it, whatever ``reuse_running`` says: a
        SolidWorks per file is never wanted. ``on_file(index, entry)`` runs before each file.
        Returns ``(entry, result, error)`` per file, in order; after a timeout the rest is not tried.
        :class:`EditorNotConfigured` is raised (nothing was started). ``cancelled()`` ends it early.
        """
        is_cancelled = cancelled or (lambda: False)
        self.timeout = max(self.timeout, BATCH_COM_TIMEOUT)
        outcome: list[tuple[FileEntry, EditResult | None, BaseException | None]] = []
        started = False
        for index, entry in enumerate(entries):
            if is_cancelled():
                break
            if on_file is not None:
                on_file(index, entry)
            try:
                if started:
                    self._wait_until_ready(is_cancelled, start_timeout, poll_interval, sleep)
                    self.reuse_running = True
                    started = False
                result = self.open(entry)
                started = not result.reused
                outcome.append((entry, result, None))
            except EditorNotConfigured:
                raise
            except SolidWorksTimeout as exc:
                outcome.extend((other, None, exc) for other in entries[index:])
                break
            except Exception as exc:  # noqa: BLE001 - reported per file
                outcome.append((entry, None, exc))
        return outcome

    def _wait_until_ready(
        self, cancelled: Callable[[], bool], timeout: float, poll: float, sleep: Callable[[float], None]
    ) -> None:
        """Wait for the SolidWorks just started to finish starting (it registers itself for COM late)."""
        deadline = time.monotonic() + timeout
        connector = self._com_connector or default_com_connector
        uninitialize = _com_initialize()
        try:
            while not cancelled():
                sw = None
                try:
                    sw = connector()
                    if sw is not None and bool(getattr(sw, "StartupProcessCompleted", True)):
                        return
                except Exception as exc:  # noqa: BLE001 - not there yet, or busy starting
                    log.debug("SolidWorks not ready yet: %s", exc)
                finally:
                    sw = None  # drop the COM reference before CoUninitialize
                if time.monotonic() >= deadline:
                    raise SolidWorksTimeout(f"SolidWorks did not finish starting within {timeout:g} s.")
                sleep(poll)
            raise SolidWorksError("cancelled")
        finally:
            if uninitialize is not None:
                uninitialize()

    # -------------------------------------------------------------- internals
    def _checked_path(self, entry: FileEntry) -> str:
        if entry.path is None or not Path(entry.path).is_file():
            raise FileNotFoundError(f"File not found: {entry.path}")
        if not self.is_configured():
            raise EditorNotConfigured(
                "SolidWorks executable not found"
                + (f" at {self.exe_path}" if self.exe_path else "")
                + ". Set the SolidWorks path in Settings."
            )
        return str(entry.path)

    def _launch_into(self, future: Future, path: str) -> None:
        try:
            self._launcher([str(self.exe_path), path])
        except BaseException as exc:  # noqa: BLE001 - reported through the future
            _settle(future, error=exc)
        else:
            _settle(future, EditResult(reused=False))

    def _running_pids(self) -> list[int]:
        probe = self._process_probe or win32_util.find_process_ids
        try:
            return list(probe(SLDWORKS_PROCESS))
        except Exception:  # noqa: BLE001 - a failed probe means "not running"
            log.exception("SolidWorks process probe failed")
            return []

    def _worker(self, path: str, future: Future) -> None:
        """Runs on "SolidWorksOpen" holding ``com_guard``; releases it or hands it to the COM thread."""
        guard_owned = True
        try:
            if not self._running_pids():
                self.com_guard.release()  # released before the future settles (callbacks may retry)
                guard_owned = False
                self._launch_into(future, path)
                return
            guard_owned = False  # _run_com_job hands it to the COM thread (or releases it)
            self._run_com_job(path, future)
        except BaseException as exc:  # noqa: BLE001 - never leave the future pending
            _settle(future, error=SolidWorksError(f"SolidWorks request failed: {exc}"))
        finally:
            if guard_owned:
                self.com_guard.release()

    def _run_com_job(self, path: str, future: Future) -> None:
        abandoned = threading.Event()
        finished = threading.Event()
        outcome: dict[str, Any] = {}

        def com_job() -> None:
            uninitialize = None
            try:
                try:
                    uninitialize = _com_initialize()
                except BaseException as exc:  # noqa: BLE001
                    raise SolidWorksError(f"Could not initialise COM: {exc}") from None
                outcome["result"] = self._open_in_running(path, abandoned)
            except BaseException as exc:  # noqa: BLE001 - reported through the future
                outcome["error"] = exc
            finally:
                if uninitialize is not None:
                    try:
                        uninitialize()
                    except Exception:  # noqa: BLE001
                        log.exception("CoUninitialize failed")
                # Release only now -- after a timeout too -- so no second COM job can start
                # while this one (e.g. a slow LoadFile4) is still running. Release before
                # `finished` so a caller woken by the result can immediately open again.
                self.com_guard.release()
                finished.set()

        try:
            threading.Thread(target=com_job, name="SolidWorksCOM", daemon=True).start()
        except BaseException:
            self.com_guard.release()  # the thread never ran, so it cannot release
            raise
        if not finished.wait(self.timeout):
            abandoned.set()
            name = Path(path).name
            _settle(
                future,
                error=SolidWorksTimeout(
                    f"SolidWorks did not respond within {self.timeout:g} s while opening {name}. "
                    "It may be showing a dialog or still importing the file; check the SolidWorks window."
                ),
            )
            return
        if "error" in outcome:
            _settle(future, error=outcome["error"])
        elif outcome.get("result") is None:
            # The process exists but no instance is reachable over COM (starting up,
            # different elevation level, pywin32 missing): start one with the file.
            self._launch_into(future, path)
        else:
            _settle(future, outcome["result"])

    def _open_in_running(self, path: str, abandoned: threading.Event) -> EditResult | None:
        """Runs on the COM thread. None = not reachable over COM (caller launches instead)."""
        name = Path(path).name
        connector = self._com_connector or default_com_connector
        sw = doc = None
        try:
            try:
                sw = connector()
            except SolidWorksNotRunning as exc:
                log.info("SolidWorks not reachable over COM (%s); starting a new instance", exc)
                return None
            except Exception as exc:  # noqa: BLE001
                if _is_busy(exc):
                    raise SolidWorksBusy(_busy_message(name)) from None
                log.warning("Connecting to SolidWorks failed (%s); starting a new instance", exc)
                return None
            if sw is None:
                return None
            if abandoned.is_set():  # the caller already got a timeout error; do nothing more
                return None
            errors = _out_int()
            try:
                doc = sw.LoadFile4(path, "", _nothing(), errors)
            except Exception as exc:  # noqa: BLE001
                if _is_busy(exc):
                    raise SolidWorksBusy(_busy_message(name)) from None
                raise SolidWorksError(f"SolidWorks could not open {name}: {exc}") from None
            if doc is None:
                code = getattr(errors, "value", None)
                raise SolidWorksOpenFailed(
                    f"SolidWorks could not open {name}"
                    + (f" (swFileLoadError {code})" if code else "")
                    + ".",
                    error_code=code if isinstance(code, int) else None,
                )
            return EditResult(reused=True, brought_to_front=self._raise_window(sw))
        finally:
            # Drop COM references before CoUninitialize (tracebacks would keep them alive).
            sw = doc = None

    def _raise_window(self, sw: Any) -> bool:
        try:
            sw.Visible = True
        except Exception:  # noqa: BLE001
            log.warning("Could not make SolidWorks visible", exc_info=True)
        hwnd = 0
        try:
            # ISldWorks.Frame is a method; dynamic dispatch may hand back either the bound
            # method or (when it treats it as a property) the frame object itself.
            frame = frame_attr = sw.Frame
            if not hasattr(frame_attr, "GetHWnd"):
                frame = frame_attr()
            for method in ("GetHWndx64", "GetHWnd"):
                try:
                    hwnd = int(getattr(frame, method)())
                except Exception:  # noqa: BLE001 - older API without GetHWndx64
                    continue
                if hwnd:
                    break
            frame = frame_attr = None
        except Exception:  # noqa: BLE001
            log.warning("Could not get the SolidWorks window handle", exc_info=True)
            return False
        if not hwnd:
            return False
        activator = self._bring_to_front or win32_util.bring_window_to_front
        try:
            return bool(activator(hwnd))
        except Exception:  # noqa: BLE001
            log.warning("Could not bring SolidWorks to the front", exc_info=True)
            return False


def _busy_message(name: str) -> str:
    return (
        f"SolidWorks is busy and did not accept {name}. "
        "Close any open dialog in SolidWorks and try again."
    )


def _deliver(future: Future, on_done: OnDone) -> None:
    error = future.exception()
    on_done(None if error is not None else future.result(), error)
