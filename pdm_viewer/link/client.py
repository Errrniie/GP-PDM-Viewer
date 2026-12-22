"""Blocking client for the link pipes (Phase 9): one request, one reply, then close.

Uses ``QLocalSocket``'s blocking API, so it may run on a worker thread (never on the GUI thread:
a slow or silent peer would freeze the window).
"""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from typing import Any

from PySide6.QtNetwork import QLocalSocket

from pdm_viewer.link import protocol

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 5.0
WAIT_SLICE_MS = 10
WAIT_SLEEP_S = 0.003
_ERROR_FILE_NOT_FOUND = 2


class PipeError(OSError):
    """The pipe conversation failed (not a timeout, not a missing pipe)."""


class PipeMissing(PipeError):
    """Nobody listens on the pipe (the other program is not running)."""


class PipeTimeout(PipeError):
    """Connect or read timed out."""


def pipe_exists(name: str) -> bool:
    r"""True when the pipe ``\\.\pipe\<name>`` exists (a listener is running).

    Uses ``WaitNamedPipe`` with the shortest wait, which neither connects nor consumes an instance.
    """
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        kernel32.WaitNamedPipeW.restype = ctypes.c_int
        if kernel32.WaitNamedPipeW("\\\\.\\pipe\\" + name, 1):
            return True
        return ctypes.get_last_error() != _ERROR_FILE_NOT_FOUND  # busy (timeout) still means it exists
    except Exception:  # noqa: BLE001
        log.exception("Pipe probe for %s failed", name)
        return False


def send_request(
    pipe_name: str,
    request: dict[str, Any],
    connect_timeout: float = CONNECT_TIMEOUT,
    read_timeout: float = READ_TIMEOUT,
) -> dict[str, Any]:
    """Send ``request`` (``v`` and ``id`` are filled in when missing) and return the reply dict.

    Raises :class:`PipeMissing` (nobody listens), :class:`PipeTimeout`, :class:`PipeError`
    (anything else, including an unreadable reply). A reply with ``ok: false`` is returned, not raised.
    """
    message = dict(request)
    message.setdefault("v", protocol.PROTOCOL_VERSION)
    message.setdefault("id", protocol.new_request_id())
    payload = protocol.encode_line(message)
    if len(payload) > protocol.MAX_LINE_BYTES:
        raise PipeError(protocol.ERR_TOO_LONG)

    socket = QLocalSocket()
    try:
        socket.connectToServer(pipe_name)
        if not socket.waitForConnected(int(connect_timeout * 1000)):
            error = socket.error()
            if error == QLocalSocket.LocalSocketError.SocketTimeoutError:
                raise PipeTimeout(f"Timed out connecting to {pipe_name}")
            if error in (
                QLocalSocket.LocalSocketError.ServerNotFoundError,
                QLocalSocket.LocalSocketError.ConnectionRefusedError,
            ):
                raise PipeMissing(f"Nobody listens on {pipe_name}")
            raise PipeError(f"Cannot connect to {pipe_name}: {socket.errorString()}")
        socket.write(payload)
        # No waitForBytesWritten: on Windows it returns False once the write is under way; the read
        # loop below (waitForReadyRead) drives the pending write to completion.
        buffer = bytearray()
        deadline = time.monotonic() + read_timeout
        while b"\n" not in buffer:
            if len(buffer) > protocol.MAX_LINE_BYTES:
                raise PipeError("Reply too long")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PipeTimeout(f"No reply from {pipe_name} within {read_timeout:g} s")
            if socket.bytesAvailable() == 0:
                # Short slices with a sleep between: a PySide blocking wait keeps the GIL, and a peer
                # in this same process (tests, a fake add-in) could otherwise not run to answer.
                if not socket.waitForReadyRead(max(min(int(remaining * 1000), WAIT_SLICE_MS), 1)):
                    if socket.state() == QLocalSocket.LocalSocketState.UnconnectedState and socket.bytesAvailable() == 0:
                        if buffer:
                            break  # closed right after an unterminated line
                        raise PipeError(f"{pipe_name} closed the connection without a reply")
                    time.sleep(WAIT_SLEEP_S)
                    continue
            buffer += bytes(socket.readAll())
        line = bytes(buffer).split(b"\n", 1)[0]
        try:
            return protocol.decode_reply(line)
        except ValueError as exc:
            raise PipeError(f"Unreadable reply from {pipe_name}") from exc
    finally:
        if socket.state() != QLocalSocket.LocalSocketState.UnconnectedState:
            socket.abort()
