"""Wire format of the SolidWorks <-> viewer pipes (Phase 9). No Qt, no I/O.

One connection per request; a message is one JSON object on one line (UTF-8, no BOM, ending
with ``\n``, at most 64 KiB). See docs/PHASE9.md "Shared protocol".
"""

from __future__ import annotations

import getpass
import json
import os
import re
import uuid
from typing import Any

from pdm_viewer.repository.vault_api import PART_KEY_RE

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 64 * 1024
USER_ENV_VAR = "PDM_VIEWER_LINK_USER"
"""Tests only: replaces the Windows user name in the pipe names (never set it in normal use)."""

ADDIN_PIPE_PREFIX = "GoosePdm.Addin."
VIEWER_PIPE_PREFIX = "GoosePdm.Viewer."
AGENT_PIPE_PREFIX = "GoosePdm.Agent."

# ``part_number`` on the wire holds a part KEY (docs/VERSION-NAMING.md): ``GB4-MEC-0001``, as the
# server issued it (case-sensitive: it is never upper-cased).
PART_NUMBER_RE = re.compile(PART_KEY_RE)

# Error texts shared with the add-in.
ERR_BAD_REQUEST = "Bad request"
ERR_UNSUPPORTED_VERSION = "Unsupported version"
ERR_TOO_LONG = "Request too long"


def user_name() -> str:
    """The Windows user name used in the pipe names, as is (no case change)."""
    return os.environ.get(USER_ENV_VAR) or os.environ.get("USERNAME") or getpass.getuser()


def viewer_pipe_name(user: str | None = None) -> str:
    return VIEWER_PIPE_PREFIX + (user if user is not None else user_name())


def addin_pipe_name(user: str | None = None) -> str:
    return ADDIN_PIPE_PREFIX + (user if user is not None else user_name())


def agent_pipe_name(user: str | None = None) -> str:
    return AGENT_PIPE_PREFIX + (user if user is not None else user_name())


def new_request_id() -> str:
    return uuid.uuid4().hex


def encode_line(message: dict[str, Any]) -> bytes:
    """``message`` as one UTF-8 JSON line ending with a newline."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"


def make_request(type_: str, request_id: str | None = None, **fields: Any) -> dict[str, Any]:
    """``{"v": 1, "id": ..., "type": ..., **fields}``; ``None`` valued fields are left out."""
    request: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "id": request_id if request_id is not None else new_request_id(),
        "type": type_,
    }
    request.update({k: v for k, v in fields.items() if v is not None})
    return request


def ok_reply(request_id: str = "", **fields: Any) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "id": request_id, "ok": True, **fields}


def error_reply(request_id: str, error: str) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "id": request_id, "ok": False, "error": error}


def normalize_part_number(value: Any) -> str | None:
    """The part key (trimmed, case kept), or None when ``value`` is not one."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if PART_NUMBER_RE.fullmatch(text) else None


def parse_version(value: Any) -> int:
    """An integer >= 1 (a JSON integer, not a bool); raises ``ValueError`` otherwise."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"Not a version: {value}")
    return value


class ProtocolError(Exception):
    """A request that must be answered with ``ok: false`` and ``error``."""

    def __init__(self, error: str, request_id: str = "") -> None:
        super().__init__(error)
        self.error = error
        self.request_id = request_id


def decode_request(line: bytes | str) -> dict[str, Any]:
    """Parse and check one request line. Raises :class:`ProtocolError` (with the id when known).

    Checks, in order: size, JSON object (``"Bad request"``), ``v == 1`` (``"Unsupported version"``),
    and that ``type`` is a string (``"Bad request"``). Unknown fields are kept and ignored.
    """
    raw = line.encode("utf-8") if isinstance(line, str) else line
    if len(raw) > MAX_LINE_BYTES:
        raise ProtocolError(ERR_TOO_LONG)
    try:
        data = json.loads(raw.decode("utf-8-sig").strip())
    except (ValueError, UnicodeDecodeError):
        raise ProtocolError(ERR_BAD_REQUEST) from None
    if not isinstance(data, dict):
        raise ProtocolError(ERR_BAD_REQUEST)
    raw_id = data.get("id")
    request_id = raw_id if isinstance(raw_id, str) else ""
    if data.get("v") != PROTOCOL_VERSION or isinstance(data.get("v"), bool):
        raise ProtocolError(ERR_UNSUPPORTED_VERSION, request_id)
    if not isinstance(data.get("type"), str):
        raise ProtocolError(ERR_BAD_REQUEST, request_id)
    data["id"] = request_id
    return data


def decode_reply(line: bytes | str) -> dict[str, Any]:
    """Parse a reply line; raises ``ValueError`` when it is not a JSON object with a boolean ``ok``."""
    raw = line.encode("utf-8") if isinstance(line, str) else line
    data = json.loads(raw.decode("utf-8-sig").strip())
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        raise ValueError("Not a reply")
    return data
