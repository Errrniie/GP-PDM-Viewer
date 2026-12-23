"""The viewer's calls to the add-in's pipe (``GoosePdm.Addin.<USERNAME>``, Phase 9).

Everything here blocks (pipes, waiting for SolidWorks): call it from a worker thread only.

The Edit flow never fails at once because SolidWorks is running: a SolidWorks that is still closing
or still starting is waited for (one 5-minute deadline), and it is launched only when none runs.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pdm_viewer import win32_util
from pdm_viewer.cad_editor.solidworks import SLDWORKS_PROCESS, EditorNotConfigured
from pdm_viewer.link import protocol
from pdm_viewer.link.client import PipeError, PipeMissing, PipeTimeout, pipe_exists, send_request

log = logging.getLogger(__name__)

WAIT_FOR_ADDIN_SECONDS = 300
POLL_INTERVAL_SECONDS = 1.0
WAIT_WHILE_BUSY_SECONDS = 300
"""Several parts: how long one part waits for the add-in to finish the part before it."""

ADDIN_NOT_LOADED = (
    "SolidWorks is running but the Goose PDM add-in did not answer within {seconds} s. "
    "Check it is loaded in Tools > Add-ins, then try again."
)
ADDIN_TIMEOUT = "SolidWorks did not load the Goose PDM add-in within {seconds} s."


class AddinError(Exception):
    """The add-in link failed; ``str(exc)`` is the text to show as is."""


class AddinNotLoaded(AddinError):
    """SolidWorks ran the whole wait (never launched by us) but the add-in's pipe never appeared."""


class AddinTimeout(AddinError):
    """We started SolidWorks but the add-in's pipe did not appear in time."""


class AddinRejected(AddinError):
    """The add-in answered ``ok: false``; the message is its ``error`` text, unchanged."""


class AddinBusy(AddinRejected):
    """The add-in refused because it still works on an earlier request; the same request works later."""


class AddinNoReply(AddinError):
    """The add-in did not answer in time (SolidWorks is busy opening a document)."""


class AddinWaitCancelled(AddinError):
    """The caller cancelled the wait (window closing); nothing to show."""


Sender = Callable[..., dict[str, Any]]


def is_busy_text(text: str) -> bool:
    """True for the refusals that only mean "not now".

    ``SolidWorks is busy with another Get Latest. Try again when it finishes.``,
    ``Another vault action is running. Try again when it has finished.``
    """
    return "try again when it" in text.lower()


def history_version(version: int | None, latest_version: int | None, file_id: str = "") -> int | None:
    """The ``version`` to send with ``open``: only a version OLDER than the latest, else None.

    The add-in opens a read-only history copy when ``version`` is present and the editable working
    file (Get Latest) when it is not. So the latest version is never sent. When ``latest_version``
    is unknown, ``version`` is sent only if ``file_id`` has the ``pn@v`` form (an explicitly chosen
    older version).
    """
    if version is None:
        return None
    if latest_version is not None:
        return version if version < latest_version else None
    return version if "@" in (file_id or "") else None


class AddinLink:
    """Requests to the add-in: :meth:`status`, :meth:`focus`, :meth:`open`.

    ``send`` is ``send_request`` (replaceable); ``allow_foreground`` is called before ``open`` and
    ``focus`` so the add-in may bring SolidWorks to the front.
    """

    def __init__(
        self,
        pipe_name: str | None = None,
        *,
        send: Sender = send_request,
        allow_foreground: Callable[[], object] = win32_util.allow_set_foreground_window,
    ) -> None:
        self.pipe_name = pipe_name or protocol.addin_pipe_name()
        self._send = send
        self._allow_foreground = allow_foreground

    def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            reply = self._send(self.pipe_name, request)
        except PipeMissing:
            raise
        except PipeTimeout:
            raise AddinNoReply("The Goose PDM add-in did not answer in time.") from None
        except PipeError as exc:
            raise AddinError(f"Could not talk to the Goose PDM add-in: {exc}") from exc
        if not reply.get("ok"):
            text = str(reply.get("error") or "The add-in refused the request")
            raise (AddinBusy if is_busy_text(text) else AddinRejected)(text)
        return reply

    def status(self) -> dict[str, Any]:
        """``{"pdm_mode": bool, "connected": bool, "active_part": str | None}`` (raises on failure)."""
        reply = self._call(protocol.make_request("status"))
        return {
            "pdm_mode": bool(reply.get("pdm_mode")),
            "connected": bool(reply.get("connected")),
            "active_part": reply.get("active_part"),
        }

    def focus(self) -> None:
        self._allow_foreground()
        self._call(protocol.make_request("focus"))

    def open(self, part_number: str, version: int | None = None) -> None:
        """Ask the add-in to get the part and open it. Returns once the request was accepted."""
        self._allow_foreground()
        self._call(protocol.make_request("open", part_number=part_number, version=version))


def open_in_solidworks(
    part_number: str,
    version: int | None,
    *,
    solidworks_exe: str,
    process_probe: Callable[[str], Sequence[int]] | None = None,
    launcher: Callable[[list[str]], Any] | None = None,
    on_progress: Callable[[int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    link: AddinLink | None = None,
    wait_seconds: float = WAIT_FOR_ADDIN_SECONDS,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    pipe_probe: Callable[[str], bool] = pipe_exists,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """The Edit flow for a vault part (worker thread). Returns the status text on success.

    Add-in pipe present: send ``open``. Pipe missing: wait up to ``wait_seconds`` (one deadline for
    the whole flow), polling once a second (``on_progress(seconds_left)`` before each wait, stopping
    with :class:`AddinWaitCancelled` once ``cancelled()``) and send ``open`` as soon as the pipe
    exists. SolidWorks not running: start it first (:class:`EditorNotConfigured` when the path is
    empty or missing). SolidWorks running (still starting, or still closing): do not start a second
    one; wait, and if every ``SLDWORKS.exe`` has gone while waiting (it finished closing), start it
    then, once. A failed process probe counts as "not running". At the deadline:
    :class:`AddinNotLoaded` when SolidWorks ran throughout and we never started it, else
    :class:`AddinTimeout`. An ``ok: false`` reply raises :class:`AddinRejected` with its text unchanged.
    """
    link = link or AddinLink()
    is_cancelled = cancelled or (lambda: False)
    probe = process_probe or win32_util.find_process_ids
    done_text = f"Opening {part_number} in SolidWorks…"

    def present() -> bool:
        return bool(pipe_probe(link.pipe_name))

    def send_open() -> str:
        link.open(part_number, version)
        return done_text

    def solidworks_running() -> bool:
        try:
            return bool(list(probe(SLDWORKS_PROCESS)))
        except Exception:  # noqa: BLE001 - a failed probe means "not running"
            log.exception("SolidWorks process probe failed")
            return False

    def launch() -> None:
        exe = (solidworks_exe or "").strip()
        if not exe or not Path(exe).is_file():
            raise EditorNotConfigured(
                "SolidWorks executable not found" + (f" at {exe}" if exe else "") + ". Set the SolidWorks path in Settings."
            )
        if is_cancelled():
            raise AddinWaitCancelled("cancelled")
        (launcher or subprocess.Popen)([exe])

    if present():
        try:
            return send_open()
        except PipeMissing:
            pass  # it went away between the probe and the request: handle like a missing pipe

    launched = False
    if solidworks_running():
        log.info("SolidWorks is running but the add-in pipe is missing: waiting up to %g s", wait_seconds)
    else:
        launch()
        launched = True

    deadline = time.monotonic() + wait_seconds
    while True:
        if is_cancelled():
            raise AddinWaitCancelled("cancelled")
        if present():
            try:
                return send_open()
            except PipeMissing:
                pass  # gone again; keep waiting
        if not launched and not solidworks_running():
            log.info("SolidWorks finished closing while waiting: launching it now")
            launch()
            launched = True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            seconds = f"{wait_seconds:g}"
            if not launched:
                raise AddinNotLoaded(ADDIN_NOT_LOADED.format(seconds=seconds))
            raise AddinTimeout(ADDIN_TIMEOUT.format(seconds=seconds))
        if on_progress is not None:
            on_progress(max(int(remaining + 0.999), 1))
        sleep(min(poll_interval, remaining))


@dataclass
class OpenManyResult:
    """Outcome of :func:`open_many_in_solidworks`: the keys that were accepted, and ``(key, why)`` for the rest."""

    opened: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def open_many_in_solidworks(
    parts: Sequence[tuple[str, int | None]],
    *,
    on_part: Callable[[int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    busy_seconds: float = WAIT_WHILE_BUSY_SECONDS,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    **options: Any,
) -> OpenManyResult:
    """:func:`open_in_solidworks` for several ``(part key, version or None)``, one after the other (worker thread).

    The add-in works on one part at a time and refuses the next one meanwhile, so a "busy" refusal
    (or no reply, while SolidWorks opens a document) is repeated for up to ``busy_seconds`` per part.
    ``on_part(index, key)`` runs before each part. Any other refusal concerns that part only: it is
    recorded and the next part follows. When SolidWorks or the add-in never appeared, the remaining
    parts are not tried. :class:`EditorNotConfigured` and :class:`AddinWaitCancelled` are raised.
    """
    is_cancelled = cancelled or (lambda: False)
    result = OpenManyResult()
    for index, (key, version) in enumerate(parts):
        if on_part is not None:
            on_part(index, key)
        deadline = time.monotonic() + busy_seconds
        while True:
            if is_cancelled():
                raise AddinWaitCancelled("cancelled")
            try:
                open_in_solidworks(
                    key, version, cancelled=cancelled, poll_interval=poll_interval, sleep=sleep, **options
                )
                result.opened.append(key)
                break
            except (AddinBusy, AddinNoReply) as exc:
                if time.monotonic() >= deadline:
                    result.failed.append((key, str(exc)))
                    break
                sleep(poll_interval)
            except (AddinNotLoaded, AddinTimeout) as exc:
                result.failed.extend((other, str(exc)) for other, _version in parts[index:])
                return result
            except AddinWaitCancelled:
                raise
            except AddinError as exc:
                result.failed.append((key, str(exc)))
                break
    return result
