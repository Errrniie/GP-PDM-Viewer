"""HTTPS certificate checks and readable connection errors (pdm_viewer.net). Only 127.0.0.1 is contacted."""

from __future__ import annotations

import http.client
import io
import logging
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import truststore

from pdm_viewer import logfile, net
from pdm_viewer.repository.vault_api import ApiRepository, NotFoundOnServer, ServerError, Unreachable
from pdm_viewer.ui.app_context import ConnectionState, log_connection, probe_connection
from pdm_viewer.update import client
from tests.server_support import closed_port_url


def _openssl() -> str | None:
    git = shutil.which("git")
    found = [shutil.which("openssl")]
    if git:
        found += [str(p) for root in Path(git).parents[:3] for p in root.glob("*/bin/openssl.exe")]
    return next((p for p in found if p), None)


@pytest.fixture(scope="module")
def untrusted_server(tmp_path_factory):
    """An HTTPS server on 127.0.0.1 with a self-signed certificate; yields ``(url, requests seen)``."""
    openssl = _openssl()
    if openssl is None:
        pytest.skip("openssl not found")
    folder = tmp_path_factory.mktemp("tls")
    (folder / "o.cnf").write_text("[req]\ndistinguished_name=dn\n[dn]\n")
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-config", "o.cnf",
         "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", "k.pem", "-out", "c.pem"],
        cwd=folder, check=True, capture_output=True, timeout=60,
    )
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass

    class Server(HTTPServer):
        def handle_error(self, request, client_address):
            pass  # refused handshakes are the point

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "c.pem", folder / "k.pem")
    server = Server(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()


def test_windows_checks_the_certificate_and_the_host_name():
    context = net.tls_context()
    assert isinstance(context, truststore.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_without_truststore_certificates_are_still_checked(monkeypatch):
    monkeypatch.setattr(net, "truststore", None)
    context = net.tls_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


def test_vault_and_updater_use_it():
    for opener in (ApiRepository("https://x", "unused")._transport._opener,
                   urllib.request.build_opener(client._SafeRedirects, net.HTTPSHandler())):
        handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
        assert [type(h) for h in handlers] == [net.HTTPSHandler]


def test_untrusted_certificate_is_refused_with_the_reason(untrusted_server, tmp_path):
    url, seen = untrusted_server
    state = probe_connection(ApiRepository(url, tmp_path))
    assert not state.connected and seen == []  # refused before anything was sent
    assert state.text.startswith("Server unreachable: the server's security certificate was refused (")
    assert state.short_text == "Server unreachable"


def test_updater_refuses_an_untrusted_certificate(untrusted_server, monkeypatch):
    url, seen = untrusted_server
    monkeypatch.setenv(client.URL_ENV_VAR, f"{url}/manifest.json")
    with pytest.raises(client.UpdateError, match="Could not check for updates"):
        client.check("0.0.1")
    assert seen == []


@pytest.mark.parametrize("error, text", [
    (socket.gaierror(11001, "getaddrinfo failed"), "server name was not found"),
    (TimeoutError("timed out"), "no answer in time"),
    (ConnectionRefusedError(10061, "refused"), "refused"),
    (PermissionError(10013, "forbidden"), "firewall or antivirus"),
    (ConnectionResetError(10054, "reset"), "cut off"),
    (http.client.RemoteDisconnected("closed"), "cut off"),
    (OSError(10051, "A socket operation was attempted to an unreachable network."), "unreachable network"),
    (http.client.BadStatusLine("x"), "x"),
])
def test_connection_problem(error, text):
    for exc in (error, urllib.error.URLError(error)):
        assert text in net.connection_problem(exc)
        assert not net.connection_problem(exc).endswith(".")


def test_connection_problem_never_empty():
    assert net.connection_problem(urllib.error.URLError("dns")) == "dns"
    assert net.connection_problem(OSError()) == "OSError"


def test_https_address_of_a_plain_http_server_says_so(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        state = probe_connection(ApiRepository(f"https://127.0.0.1:{server.server_port}", tmp_path))
    finally:
        server.shutdown()
        server.server_close()
    assert "no secure connection" in state.text or "cut off" in state.text


class _Transport:
    def __init__(self, answer):
        self.answer = answer

    def get_json(self, path, params=None, timeout=0):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.parametrize("answer", [{"hello": 1}, [], NotFoundOnServer("/health"), ServerError(400), ServerError(200)])
def test_wrong_kind_of_server(tmp_path, answer):
    """No port in the address, http:// to an https port, some other web page."""
    repo = ApiRepository("http://x", tmp_path, transport=_Transport(answer))
    with pytest.raises(Unreachable, match="not as a vault server.*port"):
        repo.check_health()
    assert repo.health() is False


def test_failing_vault_server_keeps_its_status(tmp_path):
    state = probe_connection(ApiRepository("http://x", tmp_path, transport=_Transport(ServerError(502))))
    assert state.text == state.short_text == "Server error 502"


# ---------------------------------------------------------------- diagnosis and log file
def test_diagnose_names_every_step(untrusted_server):
    url, seen = untrusted_server
    text = "\n".join(net.diagnose(url))
    assert "certificate check: Windows" in text and "name 127.0.0.1: 127.0.0.1" in text
    assert "connected in" in text and "secure connection: TLS" in text
    assert "certificate: 127.0.0.1" in text  # who issued it
    assert seen == []  # no request was sent


def test_diagnose_never_raises():
    assert "ConnectionRefusedError" in net.diagnose(closed_port_url())[-1]
    assert "gaierror" in net.diagnose("https://nope.invalid:8443")[-1]
    for url in ("", "https://[bad", "https://x:99999", "http://" + "a" * 300):
        assert net.diagnose(url)


@pytest.fixture
def app_log(tmp_path, monkeypatch):
    """The log file switched on for one test, then everything it changed put back."""
    monkeypatch.setenv("PDM_VIEWER_CONFIG", str(tmp_path / "settings.json"))
    monkeypatch.setattr(sys, "excepthook", lambda *args: None)
    monkeypatch.setattr(threading, "excepthook", lambda *args: None)
    root, own = logging.getLogger(), logging.getLogger("pdm_viewer")
    handlers, level = list(root.handlers), own.level
    assert logfile.start()
    yield logfile.log_path()
    for handler in [h for h in root.handlers if h not in handlers]:
        root.removeHandler(handler)
        handler.close()
    own.setLevel(level)


def test_log_says_why_a_connection_failed(app_log, tmp_path):
    url = closed_port_url()
    log_connection(url, probe_connection(ApiRepository(url, tmp_path)))
    for thread in threading.enumerate():
        if thread.name == "pdm-diagnose":
            thread.join(20)
    text = app_log.read_text(encoding="utf-8")
    assert app_log.parent == tmp_path and "PDM Viewer" in text
    assert f"GET {url}/health failed" in text and "Server unreachable: the connection was refused" in text
    assert "Diagnosis: name 127.0.0.1" in text


def test_log_of_a_good_connection_and_an_unhandled_error(app_log):
    log_connection("http://x", ConnectionState(True, name="Dev User", login="dev@local", role="engineer"))
    try:
        raise ValueError("boom")
    except ValueError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    text = app_log.read_text(encoding="utf-8")
    assert "connected to http://x as engineer" in text and "dev@local" not in text and "Diagnosis" not in text
    assert "Unhandled error" in text and "ValueError: boom" in text


def test_log_that_cannot_be_written_does_not_stop_the_app(tmp_path, monkeypatch):
    (tmp_path / "log.txt").mkdir()
    monkeypatch.setenv("PDM_VIEWER_CONFIG", str(tmp_path / "settings.json"))
    assert logfile.start() is False


@pytest.mark.parametrize("errors, tries, good", [
    ([urllib.error.URLError(TimeoutError("handshake timed out"))], 2, True),  # the app was busy starting
    ([TimeoutError("timed out")] * 2, 2, False),
    ([ConnectionRefusedError(10061, "refused")], 1, False),
])
def test_only_a_timeout_is_tried_again(tmp_path, errors, tries, good):
    repo, left, calls = ApiRepository("http://x", tmp_path), list(errors), []

    class Answer(io.BytesIO):
        status = 200

    def fake(request, timeout=None):
        calls.append(request.full_url)
        if left:
            raise left.pop(0)
        return Answer(b'{"ok": true}')

    repo._transport._opener.open = fake
    assert repo.health() is good and len(calls) == tries
