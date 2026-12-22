"""The viewer's pipe: ``GoosePdm.Viewer.<USERNAME>`` (Phase 9). Lives on the GUI thread.

The add-in sends ``show`` / ``pick`` / ``select``. Each request is answered first; the matching
signal is emitted afterwards (queued to the event loop), so the add-in never waits for slow work.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any

import shiboken6
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from pdm_viewer.link import protocol
from pdm_viewer.link.client import pipe_exists
from pdm_viewer.link.protocol import ProtocolError

log = logging.getLogger(__name__)

IDLE_TIMEOUT_MS = 5000
"""A connection that has not sent a complete line after this long is dropped."""


_ERROR_ALREADY_EXISTS = 183


def _acquire_name_lock(name: str) -> int | None:
    r"""Take the named mutex ``Local\<name>``; None when another process holds it (or on failure).

    Qt's ``QLocalServer.listen`` on Windows succeeds even when another process already listens on the
    same pipe name, so single-instance needs this (plus the ``pipe_exists`` check) to be reliable.
    """
    if sys.platform != "win32":
        return 0
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        handle = kernel32.CreateMutexW(None, 0, "Local\\" + name)
        if not handle:
            return 0  # cannot tell: do not block the start
        if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:  # noqa: BLE001
        log.exception("Name lock for %s failed", name)
        return 0


def _release_name_lock(handle: int) -> None:
    if handle and sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            log.exception("Releasing the name lock failed")


class _Connection(QObject):
    """One accepted socket: collects a line, answers once, closes."""

    def __init__(self, server: ViewerPipeServer, socket: QLocalSocket) -> None:
        super().__init__(socket)
        self._server = server
        self._socket = socket
        self._buffer = bytearray()
        self._done = False
        socket.readyRead.connect(self._on_ready_read)
        socket.disconnected.connect(self._on_disconnected)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timeout)
        self._timer.start(IDLE_TIMEOUT_MS)
        if socket.bytesAvailable():
            self._on_ready_read()

    def _on_ready_read(self) -> None:
        if self._done:
            return
        self._buffer += bytes(self._socket.readAll())
        newline = self._buffer.find(b"\n")
        if newline < 0:
            if len(self._buffer) > protocol.MAX_LINE_BYTES:
                self._reply(protocol.error_reply("", protocol.ERR_TOO_LONG))
            return
        if newline > protocol.MAX_LINE_BYTES:
            self._reply(protocol.error_reply("", protocol.ERR_TOO_LONG))
            return
        line = bytes(self._buffer[:newline])
        reply, action = self._server.handle_line(line)
        self._reply(reply, action)

    def _reply(self, reply: dict[str, Any], action: Any = None) -> None:
        self._done = True
        self._timer.stop()
        socket = self._socket
        socket.write(protocol.encode_line(reply))
        socket.flush()
        # Close once the bytes are out; the client reads one line, then sees the close.
        if socket.bytesToWrite() > 0:
            socket.bytesWritten.connect(self._close_when_written)
        else:
            socket.disconnectFromServer()
        if action is not None:
            QTimer.singleShot(0, action)  # after the reply: the slow work never delays it

    def _close_when_written(self) -> None:
        if self._socket.bytesToWrite() == 0:
            self._socket.disconnectFromServer()

    def _on_timeout(self) -> None:
        if not self._done:
            self._done = True
            self._socket.abort()

    def _on_disconnected(self) -> None:
        self._socket.deleteLater()


class ViewerPipeServer(QObject):
    """Signals (emitted after the reply was written):

    ``show_requested()``; ``pick_requested(project)`` (``""`` when no project was given);
    ``select_requested(part_number, version)`` (``version`` is an ``int`` or ``None``).
    """

    show_requested = Signal()
    pick_requested = Signal(str)
    select_requested = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_new_connection)
        self._name = ""
        self._lock_handle = 0

    @property
    def name(self) -> str:
        return self._name

    def listen(self, name: str | None = None) -> bool:
        """Start listening on ``name`` (default: this user's viewer pipe).

        False when the name is taken (another instance owns it) or cannot be created.
        """
        name = name or protocol.viewer_pipe_name()
        if pipe_exists(name):
            log.info("Viewer pipe %s is already served by another instance", name)
            return False
        handle = _acquire_name_lock(name)
        if handle is None:
            log.info("Viewer pipe %s is being started by another instance", name)
            return False
        if not self._server.listen(name):
            log.info("Viewer pipe %s not available: %s", name, self._server.errorString())
            _release_name_lock(handle)
            return False
        self._lock_handle = handle
        self._name = name
        return True

    def close(self) -> None:
        if shiboken6.isValid(self._server):
            self._server.close()
        _release_name_lock(self._lock_handle)
        self._lock_handle = 0

    def is_listening(self) -> bool:
        return shiboken6.isValid(self._server) and self._server.isListening()

    # ------------------------------------------------------------ requests
    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is not None:
                _Connection(self, socket)

    def handle_line(self, line: bytes) -> tuple[dict[str, Any], Any]:
        """``(reply, action)`` for one request line; ``action`` (or None) runs after the reply."""
        try:
            request = protocol.decode_request(line)
        except ProtocolError as exc:
            return protocol.error_reply(exc.request_id, exc.error), None
        request_id = request["id"]
        kind = request["type"]
        if kind == "show":
            return protocol.ok_reply(request_id), self.show_requested.emit
        if kind == "pick":
            project = request.get("project")
            if project is not None and not isinstance(project, str):
                return protocol.error_reply(request_id, protocol.ERR_BAD_REQUEST), None
            code = (project or "").strip()
            return protocol.ok_reply(request_id), lambda: self.pick_requested.emit(code)
        if kind == "select":
            number = protocol.normalize_part_number(request.get("part_number"))
            if number is None:
                shown = request.get("part_number")
                return protocol.error_reply(request_id, f"Not a part number: {'' if shown is None else shown}"), None
            version = None
            if request.get("version") is not None:
                try:
                    version = protocol.parse_version(request["version"])
                except ValueError:
                    return protocol.error_reply(request_id, f"Not a version: {request['version']}"), None
            return protocol.ok_reply(request_id), lambda: self.select_requested.emit(number, version)
        return protocol.error_reply(request_id, f"Unknown request type: {kind}"), None
