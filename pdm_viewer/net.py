"""HTTPS for the vault and the updater, and readable connection errors. No Qt imports.

Python on its own trusts only the root certificates that are already installed in Windows. Windows
installs most roots the first time one of its own checks needs them, so on a new PC a good server could
look untrusted to this app and to nothing else. ``truststore`` hands the check to Windows.
"""

from __future__ import annotations

import http.client
import logging
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

try:
    import truststore
except ImportError:  # a source checkout whose .venv is older than this dependency
    truststore = None

log = logging.getLogger(__name__)


def tls_context() -> ssl.SSLContext:
    """A client context that checks the certificate and the host name, with Windows' own check."""
    if truststore is None:
        log.warning("truststore is not installed: only root certificates already in Windows are trusted")
        context = ssl.create_default_context()
    else:
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.set_alpn_protocols(["http/1.1"])
    return context


class HTTPSHandler(urllib.request.HTTPSHandler):
    """urllib's HTTPS with :func:`tls_context`.

    Each connection gets its own context: truststore holds a lock on the context during the handshake, so
    with a shared one a stalled connection would block every other request.
    """

    def __init__(self) -> None:
        super().__init__(context=tls_context())

    def https_open(self, req):
        return self.do_open(http.client.HTTPSConnection, req, context=tls_context())


def connection_problem(exc: BaseException) -> str:
    """Why a connection failed, for the user (no final full stop). ``exc`` may be a ``URLError``."""
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        if not isinstance(exc.reason, BaseException):
            return str(exc.reason)
        exc = exc.reason
    if isinstance(exc, ssl.SSLCertVerificationError):
        detail = (getattr(exc, "verify_message", "") or str(exc)).strip().rstrip(".")
        return f"the server's security certificate was refused ({detail})"
    if isinstance(exc, ssl.SSLError):
        detail = (exc.reason or str(exc)).replace("_", " ").lower()
        return f"no secure connection ({detail}). Check that the address is the server's full address"
    if isinstance(exc, socket.gaierror):
        return "the server name was not found. Check the address and that Tailscale is connected"
    if isinstance(exc, TimeoutError):
        return "no answer in time. Check that Tailscale is connected"
    if isinstance(exc, ConnectionRefusedError):
        return "the connection was refused. Check the port in the address and that the server is running"
    if isinstance(exc, PermissionError):
        return "the connection was blocked on this PC, usually by a firewall or antivirus"
    if isinstance(exc, ConnectionError):
        return "the connection was cut off"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror.strip().rstrip(".")
    return str(exc) or type(exc).__name__


# ---------------------------------------------------------------- diagnosis
def diagnose(url: str, timeout: float = 5.0) -> list[str]:
    """Try each step of a connection to ``url`` on its own; one line per step, for the log. Never raises.

    It sends no request. The certificate is read without trusting it, only to name its issuer: an antivirus
    that opens secure connections shows up there.
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        return [f"address: {exc}"]
    lines = [f"certificate check: {'Windows' if truststore else 'Python (truststore is missing)'}"]
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        return [*lines, f"name {host}: {exc!r}"]
    addresses = list(dict.fromkeys(info[4][0] for info in found))
    lines.append(f"name {host}: {', '.join(addresses)}")
    for address in addresses:
        started = time.monotonic()
        try:
            with socket.create_connection((address, port), timeout) as sock:
                lines.append(f"{address} port {port}: connected in {_ms(started)}")
                if parts.scheme == "https":
                    lines += _diagnose_tls(sock, host)
        except OSError as exc:
            lines.append(f"{address} port {port}: {exc!r} after {_ms(started)}")
    return lines


def _ms(started: float) -> str:
    return f"{(time.monotonic() - started) * 1000:.0f} ms"


def _diagnose_tls(sock: socket.socket, host: str) -> list[str]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # nothing is sent over this connection
    try:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            names = [_certificate_names(der) for der in tls.get_unverified_chain() or ()]
            return [f"  secure connection: {tls.version()}", *(f"  certificate: {name}" for name in names)]
    except (OSError, ValueError) as exc:
        return [f"  secure connection: {exc!r}"]


def _certificate_names(der: bytes) -> str:
    """The readable names in a certificate (issuer, then subject), without a certificate parser."""
    # Common name (2.5.4.3) or organization (2.5.4.10), a string type, the length, then the text.
    found = re.finditer(rb"\x55\x04[\x03\x0a][\x0c\x13]([\x01-\x7f])", der, re.S)
    return " / ".join(der[m.end():m.end() + m[1][0]].decode("utf-8", "replace") for m in found) or "no names"
