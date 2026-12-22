"""The viewer's calls to the session agent's pipe (``GoosePdm.Agent.<USERNAME>``, Phase 10).

Spec: the "Agent pipe" section of the add-in repo's ``docs/local-link.md``. Everything here
blocks (pipe I/O, polling): call it from a worker thread only. The viewer never starts the agent;
a missing agent pipe is normal and silent (no heartbeat, no Reconnect button).
"""

from __future__ import annotations

import dataclasses
import logging
import math
import os
import time
from collections.abc import Callable
from typing import Any

from pdm_viewer.link import protocol
from pdm_viewer.link.client import PipeError, PipeMissing, PipeTimeout, pipe_exists, send_request

log = logging.getLogger(__name__)

APP_NAME = "viewer"
CONNECT_WAIT_SECONDS = 20.0
POLL_INTERVAL_SECONDS = 1.0
GOODBYE_CONNECT_TIMEOUT = 0.5
GOODBYE_READ_TIMEOUT = 1.0

AGENT_NOT_RUNNING = "The session agent is not running. Start it from SolidWorks (Goose PDM add-in) or from the Start menu."
AGENT_NO_ANSWER = "The session agent did not answer in time."
CONNECT_TIMEOUT_TEXT = "Tailscale did not connect within {seconds} s."

Sender = Callable[..., dict[str, Any]]


class AgentError(Exception):
    """The agent link failed; ``str(exc)`` is the readable text to show as is."""


@dataclasses.dataclass(frozen=True)
class AgentState:
    """What the agent reports in ``heartbeat`` and ``status`` replies."""

    connected: bool
    seconds_left: int | None = None
    backend: str = "Unknown"
    timer: str | None = None
    last_error: str | None = None

    @classmethod
    def from_reply(cls, reply: dict[str, Any]) -> AgentState:
        seconds = reply.get("seconds_left")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            seconds = None
        error = reply.get("last_error")
        timer = reply.get("timer")
        return cls(
            connected=bool(reply.get("connected")),
            seconds_left=None if seconds is None else max(int(seconds), 0),
            backend=str(reply.get("backend") or "Unknown"),
            timer=timer if isinstance(timer, str) else None,
            last_error=str(error) if error else None,
        )

    @property
    def text(self) -> str:
        """Status bar text: ``Tailscale: connected · auto-disconnect in about 7 min`` and so on."""
        if not self.connected:
            return "Tailscale: disconnected"
        if self.seconds_left is None:
            return "Tailscale: connected"
        minutes = max(math.ceil(self.seconds_left / 60), 1)
        return f"Tailscale: connected · auto-disconnect in about {minutes} min"


class AgentLink:
    """Requests to the agent: :meth:`heartbeat`, :meth:`status`, :meth:`goodbye`, :meth:`connect`.

    ``send`` is ``send_request`` and ``pipe_probe`` is ``pipe_exists`` (both replaceable);
    ``sleep`` is the pause between ``status`` polls.
    """

    def __init__(
        self,
        pipe_name: str | None = None,
        *,
        send: Sender = send_request,
        pipe_probe: Callable[[str], bool] = pipe_exists,
        pid: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pipe_name = pipe_name or protocol.agent_pipe_name()
        self._send = send
        self._probe = pipe_probe
        self._pid = pid if pid is not None else os.getpid()
        self._sleep = sleep

    def present(self) -> bool:
        """True when the agent's pipe exists (the agent is running)."""
        return bool(self._probe(self.pipe_name))

    def heartbeat(self) -> AgentState | None:
        """Send a heartbeat. None, silently, when the pipe is absent or the agent does not answer well."""
        if not self.present():
            return None
        try:
            reply = self._send(
                self.pipe_name, protocol.make_request("heartbeat", app=APP_NAME, pid=self._pid)
            )
        except PipeError:
            log.debug("Agent heartbeat failed", exc_info=True)
            return None
        if not reply.get("ok"):
            log.debug("Agent refused the heartbeat: %s", reply.get("error"))
            return None
        return AgentState.from_reply(reply)

    def status(self) -> AgentState:
        """The agent's state without counting as a heartbeat. Raises :class:`AgentError`."""
        reply = self._call(protocol.make_request("status"))
        return AgentState.from_reply(reply)

    def goodbye(self) -> None:
        """Tell the agent this program closed. Short timeouts; never raises."""
        try:
            if not self.present():
                return
            self._send(
                self.pipe_name,
                protocol.make_request("goodbye", app=APP_NAME, pid=self._pid),
                connect_timeout=GOODBYE_CONNECT_TIMEOUT,
                read_timeout=GOODBYE_READ_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - leaving must never fail
            log.debug("Agent goodbye failed", exc_info=True)

    def connect(
        self, wait_seconds: float = CONNECT_WAIT_SECONDS, poll_interval: float = POLL_INTERVAL_SECONDS
    ) -> AgentState:
        """``connect``, then poll ``status`` once a second until connected, a ``last_error`` or timeout.

        Returns the connected state. Raises :class:`AgentError` with the agent's ``error`` (the
        ``connect`` reply) or ``last_error`` (``status``) text, or a readable timeout text.
        The agent clears ``last_error`` when it accepts a ``connect``, so any ``last_error`` seen
        afterwards belongs to this attempt.
        """
        self._call(protocol.make_request("connect"))
        deadline = time.monotonic() + wait_seconds
        while True:
            state = self.status()
            if state.connected:
                return state
            if state.last_error:
                raise AgentError(state.last_error)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AgentError(CONNECT_TIMEOUT_TEXT.format(seconds=f"{wait_seconds:g}"))
            self._sleep(min(poll_interval, remaining))

    def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            reply = self._send(self.pipe_name, request)
        except PipeMissing:
            raise AgentError(AGENT_NOT_RUNNING) from None
        except PipeTimeout:
            raise AgentError(AGENT_NO_ANSWER) from None
        except PipeError as exc:
            raise AgentError(f"Could not talk to the session agent: {exc}") from exc
        if not reply.get("ok"):
            raise AgentError(str(reply.get("error") or "The session agent refused the request"))
        return reply
