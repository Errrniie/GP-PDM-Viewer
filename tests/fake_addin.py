"""A fake Goose PDM add-in for the Phase 9 tests: a QLocalServer on its own thread.

It answers ``open`` / ``status`` / ``focus`` on a pipe with a random name (never the real
``GoosePdm.*`` names: the user may have the real viewer or SolidWorks running). Because it has its
own event loop, tests may call the blocking client from the GUI thread or from a worker thread.
"""

from __future__ import annotations

import json
import threading
import uuid
from typing import Any, Callable

import shiboken6
from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

REAL_PREFIX = "GoosePdm."


def random_pipe_name(kind: str = "Addin") -> str:
    """``GoosePdmTest.<kind>.<random>``: unique per call, never a real pipe name."""
    name = f"GoosePdmTest.{kind}.{uuid.uuid4().hex}"
    assert not name.startswith(REAL_PREFIX)
    return name


class _Handler(QObject):
    def __init__(self, owner: "FakeAddin") -> None:
        super().__init__()
        self._owner = owner

    def on_connection(self) -> None:
        self._owner.on_connection()


Reply = "dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]"


class FakeAddin(QThread):
    """``replies``: request type -> dict merged into ``{"v": 1, "id": ..., "ok": True}`` (or a callable
    taking the request). ``requests`` records every request received, in order."""

    def __init__(self, name: str | None = None) -> None:
        super().__init__()
        self.name = name or random_pipe_name()
        self.requests: list[dict[str, Any]] = []
        self.replies: dict[str, Any] = {
            "open": {},
            "status": {"pdm_mode": True, "connected": True, "active_part": None},
            "focus": {},
        }
        self.silent = False  # read the request but never answer (read-timeout tests)
        self.listening = False
        self._ready = threading.Event()
        self._server: QLocalServer | None = None
        self._holders: list[QObject] = []

    # -------------------------------------------------------------- lifecycle
    def start_listening(self) -> None:
        self.start()
        assert self._ready.wait(10), "fake add-in did not start"
        assert self.listening, "fake add-in could not listen"

    def stop(self) -> None:
        self.quit()
        self.wait(5000)

    def run(self) -> None:  # runs on the fake's thread
        # The server and its handler are created here, so their slots run on this thread (a slot on
        # the QThread object itself would run on the GUI thread, which may be blocked in the client).
        server = QLocalServer()
        self._server = server
        handler = _Handler(self)
        self.listening = server.listen(self.name)
        server.newConnection.connect(handler.on_connection)
        self._ready.set()
        self.exec()
        server.close()
        self._server = None

    # --------------------------------------------------------------- requests
    def on_connection(self) -> None:
        server = self._server
        assert server is not None
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            buffer = bytearray()

            def on_ready(sock: QLocalSocket = socket, buf: bytearray = buffer) -> None:
                buf += bytes(sock.readAll())
                if b"\n" not in buf:
                    return
                line = bytes(buf).split(b"\n", 1)[0]
                buf.clear()
                self._answer(sock, line)

            socket.readyRead.connect(on_ready)
            socket.disconnected.connect(socket.deleteLater)

    def _answer(self, socket: QLocalSocket, line: bytes) -> None:
        try:
            request = json.loads(line.decode("utf-8"))
        except ValueError:
            request = {}
        self.requests.append(request)
        if self.silent:
            return
        reply: dict[str, Any] = {"v": 1, "id": request.get("id", ""), "ok": True}
        rule = self.replies.get(str(request.get("type")))
        if rule is None:
            reply.update(ok=False, error=f"Unknown request type: {request.get('type')}")
        else:
            reply.update(rule(request) if callable(rule) else rule)
        socket.write(json.dumps(reply).encode("utf-8") + b"\n")
        socket.flush()

        def close_later() -> None:
            if shiboken6.isValid(socket):  # the client may have hung up (and the socket been deleted) already
                socket.disconnectFromServer()

        QTimer.singleShot(50, close_later)

    def types(self) -> list[str]:
        return [str(r.get("type")) for r in self.requests]
