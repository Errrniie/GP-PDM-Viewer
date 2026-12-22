"""Phase 9: the SolidWorks <-> viewer link (viewer side).

Offscreen. Every pipe has a random name (``GoosePdmTest.*``); the real ``GoosePdm.*`` pipes of a
running viewer or SolidWorks are never used. Settings and caches are scratch (see conftest).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QMessageBox

from pdm_viewer import main as app_main
from pdm_viewer.cad_editor import EditorNotConfigured
from pdm_viewer.config import Settings
from pdm_viewer.link import protocol
from pdm_viewer.link.addin import (
    ADDIN_NOT_LOADED,
    ADDIN_TIMEOUT,
    WAIT_FOR_ADDIN_SECONDS,
    AddinLink,
    AddinNotLoaded,
    AddinRejected,
    AddinTimeout,
    AddinWaitCancelled,
    open_in_solidworks,
)
from pdm_viewer.link.client import PipeError, PipeMissing, PipeTimeout, pipe_exists, send_request
from pdm_viewer.link.server import ViewerPipeServer
from pdm_viewer.model.entry import FileEntry, VaultInfo
from pdm_viewer.ui.app_context import AppContext
from pdm_viewer.ui.main_window import MainWindow
from pdm_viewer.ui.vault_browser import ENTRY_ROLE
from tests.fake_addin import FakeAddin, random_pipe_name

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
VENV_PYTHON = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
PN = "GB4-MEC-0001"


@pytest.fixture(autouse=True)
def _no_boxes(monkeypatch):
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: 0)
    monkeypatch.setattr(QMessageBox, "exec", lambda self, *a, **k: 0)


@pytest.fixture
def pool():
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        yield executor


@pytest.fixture
def addin():
    fake = FakeAddin()
    fake.start_listening()
    yield fake
    fake.stop()


def call(qtbot, pool, name, request, **kwargs):
    """``send_request`` on a worker thread while the GUI event loop keeps running."""
    future = pool.submit(send_request, name, request, **kwargs)
    qtbot.waitUntil(future.done, timeout=15000)
    return future.result()


def raw_exchange(name: str, payload: bytes) -> bytes:
    """Write ``payload`` as is and return what the peer sends back (worker thread only)."""
    socket = QLocalSocket()
    socket.connectToServer(name)
    assert socket.waitForConnected(2000)
    socket.write(payload)
    buffer = bytearray()
    deadline = time.monotonic() + 5
    while b"\n" not in buffer and time.monotonic() < deadline:
        if socket.waitForReadyRead(10):
            buffer += bytes(socket.readAll())
        else:
            time.sleep(0.003)
    socket.abort()
    return bytes(buffer)


# ------------------------------------------------------------------ protocol
def test_pipe_names_use_the_user_name_as_is():
    assert protocol.viewer_pipe_name("Ann Lee") == "GoosePdm.Viewer.Ann Lee"
    assert protocol.addin_pipe_name("Ann") == "GoosePdm.Addin.Ann"


def test_user_name_override_for_tests(monkeypatch):
    monkeypatch.setenv(protocol.USER_ENV_VAR, "RandomUser")
    assert protocol.viewer_pipe_name() == "GoosePdm.Viewer.RandomUser"
    monkeypatch.delenv(protocol.USER_ENV_VAR)
    monkeypatch.setenv("USERNAME", "WinUser")
    assert protocol.addin_pipe_name() == "GoosePdm.Addin.WinUser"


def test_part_number_field_holds_a_key_and_the_case_is_kept():
    # On the wire the field is still called part_number, but it holds a part key.
    assert protocol.normalize_part_number("GB4-MEC-0001") == "GB4-MEC-0001"
    assert protocol.normalize_part_number(" AB1-ASM-12345 ") == "AB1-ASM-12345"  # trimmed
    for bad in ("gb4-mec-0001", "GB4-mec-0001", "GB4-MEC-001", "GB4-MEC-0001_x", "GB4-MEC_Tilt-bracket",
                "GB4MEC-0001", "GB4-MEC-", "", None, 7):
        assert protocol.normalize_part_number(bad) is None


def test_versions_are_integers_from_one():
    assert protocol.parse_version(3) == 3
    for bad in (0, -1, "2", 1.5, True, None):
        with pytest.raises(ValueError, match="Not a version"):
            protocol.parse_version(bad)


def test_decode_request_errors_and_ids():
    ok = protocol.decode_request(b'{"v":1,"id":"a","type":"show","extra":1}')
    assert ok["type"] == "show" and ok["id"] == "a" and ok["extra"] == 1
    for line, error, rid in (
        (b"{not json", "Bad request", ""),
        (b"[1]", "Bad request", ""),
        (b'{"v":2,"id":"x","type":"show"}', "Unsupported version", "x"),
        (b'{"id":"y","type":"show"}', "Unsupported version", "y"),
        (b'{"v":1,"id":"z"}', "Bad request", "z"),
        (b"x" * (protocol.MAX_LINE_BYTES + 1), "Request too long", ""),
    ):
        with pytest.raises(protocol.ProtocolError) as exc:
            protocol.decode_request(line)
        assert exc.value.error == error and exc.value.request_id == rid


def test_encode_is_one_utf8_line_without_bom():
    data = protocol.encode_line({"v": 1, "text": "Opening…"})
    assert data.endswith(b"\n") and data.count(b"\n") == 1 and not data.startswith(b"\xef\xbb\xbf")
    assert json.loads(data.decode("utf-8"))["text"] == "Opening…"


# ------------------------------------------------------------------ server
@pytest.fixture
def viewer_pipe(qtbot):
    server = ViewerPipeServer()
    name = random_pipe_name("Viewer")
    assert server.listen(name)
    yield server, name
    server.close()


def test_show_pick_select_reply_ok_and_emit_after_the_reply(qtbot, pool, viewer_pipe):
    server, name = viewer_pipe
    with qtbot.waitSignal(server.show_requested, timeout=5000):
        reply = call(qtbot, pool, name, protocol.make_request("show", "r1"))
    assert reply == {"v": 1, "id": "r1", "ok": True}
    with qtbot.waitSignal(server.pick_requested, timeout=5000) as pick:
        reply = call(qtbot, pool, name, protocol.make_request("pick", "r2", project="GB4"))
    assert reply["ok"] is True and pick.args == ["GB4"]
    with qtbot.waitSignal(server.pick_requested, timeout=5000) as pick:
        call(qtbot, pool, name, protocol.make_request("pick"))
    assert pick.args == [""]
    with qtbot.waitSignal(server.select_requested, timeout=5000) as select:
        reply = call(qtbot, pool, name, protocol.make_request("select", part_number="GB4-MEC-0002", version=3))
    assert reply["ok"] is True and select.args == ["GB4-MEC-0002", 3]
    with qtbot.waitSignal(server.select_requested, timeout=5000) as select:
        call(qtbot, pool, name, protocol.make_request("select", part_number=PN))
    assert select.args == [PN, None]


def test_the_reply_comes_before_the_slow_work(qtbot, pool, viewer_pipe):
    server, name = viewer_pipe
    events: list[str] = []
    server.select_requested.connect(lambda *_: events.append("signal"))
    future = pool.submit(send_request, name, protocol.make_request("select", part_number=PN))
    future.add_done_callback(lambda _f: events.append("reply"))
    qtbot.waitUntil(lambda: len(events) == 2, timeout=10000)
    assert future.result()["ok"] is True
    assert set(events) == {"signal", "reply"}


@pytest.mark.parametrize(
    "request_fields, error",
    [
        ({"type": "select", "part_number": "nope"}, "Not a part number: nope"),
        ({"type": "select"}, "Not a part number: "),
        ({"type": "select", "part_number": PN, "version": 0}, "Not a version: 0"),
        ({"type": "select", "part_number": PN, "version": "2"}, "Not a version: 2"),
        ({"type": "launch"}, "Unknown request type: launch"),
        ({"type": "pick", "project": 5}, "Bad request"),
    ],
)
def test_server_error_replies(qtbot, pool, viewer_pipe, request_fields, error):
    server, name = viewer_pipe
    fired: list[object] = []
    for signal in (server.show_requested, server.pick_requested, server.select_requested):
        signal.connect(lambda *a: fired.append(a))
    reply = call(qtbot, pool, name, {"v": 1, "id": "e1", **request_fields})
    assert reply == {"v": 1, "id": "e1", "ok": False, "error": error}
    qtbot.wait(100)
    assert fired == []  # a refused request has no effect


def test_server_raw_garbage_unsupported_version_and_too_long(qtbot, pool, viewer_pipe):
    _server, name = viewer_pipe

    def exchange(payload: bytes) -> dict:
        future = pool.submit(raw_exchange, name, payload)
        qtbot.waitUntil(future.done, timeout=15000)
        return json.loads(future.result())

    assert exchange(b"this is not json\n") == {"v": 1, "id": "", "ok": False, "error": "Bad request"}
    assert exchange(b'{"v":9,"id":"q","type":"show"}\n')["error"] == "Unsupported version"
    long_line = b'{"v":1,"id":"l","type":"show","pad":"' + b"a" * 70000 + b'"}\n'
    assert exchange(long_line)["error"] == "Request too long"


def test_listen_is_false_when_another_server_owns_the_name(viewer_pipe):
    _server, name = viewer_pipe
    other = ViewerPipeServer()
    assert other.listen(name) is False
    assert pipe_exists(name)


# ------------------------------------------------------------------ client
def test_missing_pipe_raises_pipe_missing():
    name = random_pipe_name()
    assert not pipe_exists(name)
    with pytest.raises(PipeMissing):
        send_request(name, protocol.make_request("status"), connect_timeout=0.5)


def test_client_gets_replies_and_ok_false_is_returned_not_raised(addin):
    addin.replies["open"] = {"ok": False, "error": "SolidWorks is busy with another Get Latest. Try again when it finishes."}
    assert pipe_exists(addin.name)
    status = send_request(addin.name, protocol.make_request("status", "s1"))
    assert status["ok"] is True and status["connected"] is True and status["id"] == "s1"
    reply = send_request(addin.name, protocol.make_request("open", part_number=PN))
    assert reply["ok"] is False and reply["error"].startswith("SolidWorks is busy")


def test_silent_peer_times_out(addin):
    addin.silent = True
    started = time.monotonic()
    with pytest.raises(PipeTimeout):
        send_request(addin.name, protocol.make_request("status"), read_timeout=0.4)
    assert time.monotonic() - started < 3


def test_oversized_request_is_refused_before_connecting():
    with pytest.raises(PipeError, match="too long"):
        send_request(random_pipe_name(), {"type": "x", "pad": "a" * 70000})


# ------------------------------------------------------------------ add-in link
def test_addin_link_status_focus_open(addin):
    link = AddinLink(addin.name, allow_foreground=lambda: calls.append("asfw"))
    calls: list[str] = []
    addin.replies["status"] = {"pdm_mode": True, "connected": False, "active_part": PN}
    assert link.status() == {"pdm_mode": True, "connected": False, "active_part": PN}
    link.focus()
    link.open(PN, 4)
    link.open(PN)
    assert addin.types() == ["status", "focus", "open", "open"]
    assert addin.requests[2]["part_number"] == PN and addin.requests[2]["version"] == 4
    assert "version" not in addin.requests[3] and all(r["v"] == 1 and r["id"] for r in addin.requests)
    assert calls == ["asfw", "asfw", "asfw"]  # before focus and each open, not before status


def test_ok_false_text_is_raised_unchanged(addin):
    text = "Workspace is not set. Open Settings in the add-in."
    addin.replies["open"] = {"ok": False, "error": text}
    with pytest.raises(AddinRejected) as exc:
        AddinLink(addin.name, allow_foreground=lambda: None).open(PN)
    assert str(exc.value) == text


def test_open_flow_pipe_present_sends_open_without_touching_solidworks(addin):
    started: list[object] = []
    result = open_in_solidworks(
        PN, 2, solidworks_exe="", process_probe=lambda n: pytest.fail("not probed"),
        launcher=started.append, link=AddinLink(addin.name, allow_foreground=lambda: None),
    )
    assert result == f"Opening {PN} in SolidWorks…" and started == []
    assert addin.requests[0]["part_number"] == PN and addin.requests[0]["version"] == 2


def _sw_exe(tmp_path) -> Path:
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    return exe


def test_default_wait_is_five_minutes():
    assert WAIT_FOR_ADDIN_SECONDS == 300
    assert ADDIN_TIMEOUT.format(seconds=300) == "SolidWorks did not load the Goose PDM add-in within 300 s."


def test_open_flow_waits_for_a_closing_solidworks_then_launches_once_and_opens(tmp_path):
    exe = _sw_exe(tmp_path)
    fake = FakeAddin()
    launched: list[list[str]] = []
    probes: list[int] = []
    sleeps: list[float] = []

    def probe(name: str) -> list[int]:
        probes.append(1)
        return [123] if len(probes) <= 3 else []  # SolidWorks finishes closing after a few polls

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if launched and len(launched) == 1 and not fake.listening:
            fake.start_listening()  # the add-in loads once we started SolidWorks again
        time.sleep(0.01)

    try:
        result = open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=probe, launcher=launched.append,
            link=AddinLink(fake.name, allow_foreground=lambda: None), wait_seconds=30, poll_interval=1.0, sleep=sleep,
        )
        assert result == f"Opening {PN} in SolidWorks…"
        assert launched == [[str(exe)]] and fake.types() == ["open"]
    finally:
        fake.stop()


def test_open_flow_waits_for_a_starting_solidworks_without_launching(tmp_path):
    exe = _sw_exe(tmp_path)
    fake = FakeAddin()
    launched: list[list[str]] = []
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 3:
            fake.start_listening()  # SolidWorks finished starting; the add-in created its pipe
        time.sleep(0.01)

    try:
        result = open_in_solidworks(
            PN, 3, solidworks_exe=str(exe), process_probe=lambda n: [123], launcher=launched.append,
            link=AddinLink(fake.name, allow_foreground=lambda: None), wait_seconds=30, poll_interval=1.0, sleep=sleep,
        )
        assert result == f"Opening {PN} in SolidWorks…"
        assert launched == [] and len(sleeps) == 3 and fake.types() == ["open"]
        assert fake.requests[0]["version"] == 3
    finally:
        fake.stop()


def test_open_flow_solidworks_running_the_whole_wait_is_add_in_not_loaded(tmp_path):
    exe = _sw_exe(tmp_path)
    launched: list[list[str]] = []
    with pytest.raises(AddinNotLoaded) as exc:
        open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=lambda n: [123], launcher=launched.append,
            link=AddinLink(random_pipe_name(), allow_foreground=lambda: None),
            wait_seconds=0.3, poll_interval=0.05, sleep=lambda s: time.sleep(0.01),
        )
    assert str(exc.value) == (
        "SolidWorks is running but the Goose PDM add-in did not answer within 0.3 s. "
        "Check it is loaded in Tools > Add-ins, then try again."
    )
    assert ADDIN_NOT_LOADED.format(seconds=300).endswith("within 300 s. Check it is loaded in Tools > Add-ins, then try again.")
    assert launched == []


def test_open_flow_a_failed_process_probe_counts_as_not_running(tmp_path):
    exe = _sw_exe(tmp_path)
    launched: list[list[str]] = []

    def probe(name: str) -> list[int]:
        raise OSError("no snapshot")

    with pytest.raises(AddinTimeout):
        open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=probe, launcher=launched.append,
            link=AddinLink(random_pipe_name(), allow_foreground=lambda: None),
            wait_seconds=0.2, poll_interval=0.05, sleep=lambda s: time.sleep(0.01),
        )
    assert launched == [[str(exe)]]  # launched once, not again on later polls


@pytest.mark.parametrize("path", ["", "missing.exe"])
def test_open_flow_not_running_without_a_solidworks_path(tmp_path, path):
    started: list[object] = []
    with pytest.raises(EditorNotConfigured):
        open_in_solidworks(
            PN, None, solidworks_exe=str(tmp_path / path) if path else "", process_probe=lambda n: [],
            launcher=started.append, link=AddinLink(random_pipe_name(), allow_foreground=lambda: None),
        )
    assert started == []


def test_open_flow_launches_solidworks_polls_then_opens(tmp_path):
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    fake = FakeAddin()
    launched: list[list[str]] = []
    progress: list[int] = []
    sleeps: list[float] = []
    try:
        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 3:
                fake.start_listening()  # the add-in loads three polls after SolidWorks was started
            time.sleep(0.01)

        result = open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=lambda n: [], launcher=launched.append,
            on_progress=progress.append, link=AddinLink(fake.name, allow_foreground=lambda: None),
            wait_seconds=30, poll_interval=1.0, sleep=sleep,
        )
        assert result == f"Opening {PN} in SolidWorks…"
        assert launched == [[str(exe)]] and len(sleeps) == 3 and len(progress) == 3
        assert progress == sorted(progress, reverse=True) and 28 <= progress[0] <= 30
        assert fake.types() == ["open"]
    finally:
        fake.stop()


def test_open_flow_gives_up_with_the_timeout_text(tmp_path):
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    started = time.monotonic()
    launched: list[list[str]] = []
    with pytest.raises(AddinTimeout) as exc:
        open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=lambda n: [], launcher=launched.append,
            link=AddinLink(random_pipe_name(), allow_foreground=lambda: None), wait_seconds=0.3, poll_interval=0.05,
        )
    assert str(exc.value) == "SolidWorks did not load the Goose PDM add-in within 0.3 s."
    assert launched == [[str(exe)]]
    assert time.monotonic() - started < 5


def test_open_flow_stops_when_cancelled(tmp_path):
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    polls: list[int] = []
    with pytest.raises(AddinWaitCancelled):
        open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=lambda n: [], launcher=lambda cmd: None,
            link=AddinLink(random_pipe_name(), allow_foreground=lambda: None),
            on_progress=polls.append, cancelled=lambda: len(polls) >= 2, wait_seconds=60, poll_interval=0.01,
        )
    assert len(polls) == 2


def test_open_flow_stops_when_cancelled_while_waiting_for_a_running_solidworks(tmp_path):
    exe = _sw_exe(tmp_path)
    launched: list[list[str]] = []
    polls: list[int] = []
    with pytest.raises(AddinWaitCancelled):
        open_in_solidworks(
            PN, None, solidworks_exe=str(exe), process_probe=lambda n: [123], launcher=launched.append,
            link=AddinLink(random_pipe_name(), allow_foreground=lambda: None),
            on_progress=polls.append, cancelled=lambda: len(polls) >= 2, wait_seconds=60, poll_interval=0.01,
        )
    assert len(polls) == 2 and launched == []


# ------------------------------------------------------------------ CLI
def test_cli_pick_part_and_version_parsing():
    args = app_main._parse_args(["--pick", "--project", "GB4"])
    assert args.pick and args.project == "GB4" and not args.part
    assert app_main.link_request(args)["type"] == "pick" and app_main.link_request(args)["project"] == "GB4"
    args = app_main._parse_args(["--part", "GB4-MEC-0002", "--version", "3"])
    assert args.part == "GB4-MEC-0002" and args.version == 3
    request = app_main.link_request(args)
    assert request["type"] == "select" and request["part_number"] == "GB4-MEC-0002" and request["version"] == 3
    request = app_main.link_request(app_main._parse_args(["--pick"]))
    assert request["type"] == "pick" and "project" not in request
    request = app_main.link_request(app_main._parse_args([]))
    assert request["type"] == "show" and request["v"] == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["--project", "GB4"],
        ["--version", "3"],
        ["--part", "GB4-MEC-0002", "--version", "0"],
        ["--part", "GB4-MEC-0002", "--version", "x"],
        ["--part", "nonsense"],
        ["--pick", "--part", "GB4-MEC-0002"],
        ["--pick", "--version", "2"],
    ],
)
def test_cli_rejects_bad_combinations(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        app_main._parse_args(argv)
    assert exc.value.code == 2


def test_automated_runs_never_forward_or_listen(addin):
    smoke = app_main._parse_args(["--smoke"])
    shot = app_main._parse_args(["--screenshot", "x.png"])
    assert app_main.is_automated(smoke) and app_main.is_automated(shot)
    assert not app_main.is_automated(app_main._parse_args([]))
    assert app_main.forward_to_running_viewer(smoke, addin.name) is False
    assert app_main.forward_to_running_viewer(app_main._parse_args(["x.step"]), addin.name) is False
    assert addin.requests == []


def test_forward_returns_true_only_when_the_running_viewer_accepts(addin, monkeypatch):
    monkeypatch.setattr("pdm_viewer.win32_util.allow_set_foreground_window", lambda: True)
    addin.replies["pick"] = {}
    addin.replies["show"] = {"ok": False, "error": "nope"}
    pick = app_main._parse_args(["--pick", "--project", "GB4"])
    assert app_main.forward_to_running_viewer(pick, addin.name) is True
    assert addin.requests[0]["type"] == "pick" and addin.requests[0]["project"] == "GB4"
    assert app_main.forward_to_running_viewer(app_main._parse_args([]), addin.name) is False  # refused: start normally
    assert app_main.forward_to_running_viewer(pick, random_pipe_name("Viewer")) is False  # nobody listens


def test_smoke_main_does_not_listen_on_the_viewer_pipe(tmp_path):
    # A subprocess: running main() in the pytest process would leave Qt's event loops in a quit state.
    code = os.linesep.join([
        "from pdm_viewer.link.server import ViewerPipeServer",
        "def forbidden(self, *a, **k):",
        "    raise AssertionError('a --smoke run must not listen')",
        "ViewerPipeServer.listen = forbidden",
        "import pdm_viewer.main as m",
        "raise SystemExit(m.main(['--smoke']))",
    ])
    python = VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PDM_VIEWER_CONFIG=str(tmp_path / "settings.json"))
    env[protocol.USER_ENV_VAR] = "T" + os.urandom(6).hex()
    result = subprocess.run([str(python), "-c", code], cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


# ------------------------------------------------------------------ single instance (two processes)
def _run_second_instance(qtbot, *args: str, user: str) -> subprocess.Popen:
    python = VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env[protocol.USER_ENV_VAR] = user
    return subprocess.Popen(
        [str(python), "-m", "pdm_viewer.main", *args], cwd=PROJECT_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


@pytest.mark.parametrize(
    "argv, signal_name, expected",
    [
        (["--pick", "--project", "GB4"], "pick_requested", ["GB4"]),
        (["--part", "GB4-MEC-0002", "--version", "3"], "select_requested", ["GB4-MEC-0002", 3]),
        (["--part", "GB4-MEC-0002"], "select_requested", ["GB4-MEC-0002", None]),
        ([], "show_requested", []),
    ],
)
def test_second_instance_forwards_and_exits_zero(qtbot, argv, signal_name, expected):
    user = "T" + os.urandom(6).hex()
    server = ViewerPipeServer()
    assert server.listen(protocol.viewer_pipe_name(user))
    try:
        with qtbot.waitSignal(getattr(server, signal_name), timeout=60000) as blocker:
            proc = _run_second_instance(qtbot, *argv, user=user)
        assert blocker.args == expected
        qtbot.waitUntil(lambda: proc.poll() is not None, timeout=60000)
        out, err = proc.communicate()
        assert proc.returncode == 0, err
    finally:
        server.close()
        if proc.poll() is None:
            proc.kill()


# ------------------------------------------------------------------ MainWindow: edit routing, pick, select
class Rig:
    def __init__(self, qtbot, tmp_path, addin: FakeAddin | None, **link_options) -> None:
        self.qtbot = qtbot
        self.tmp = tmp_path
        self.sw_exe = tmp_path / "SLDWORKS.exe"
        self.sw_exe.write_bytes(b"")
        self.launches: list[list[str]] = []
        self.pids: list[int] = []
        self.addin = addin
        self.link_options = link_options

    def window(self, settings: Settings | None = None, *, addin_pipe: str | None = None, **context_kwargs):
        settings = settings or Settings(
            repository_root=str(FIXTURES), cache_dir=str(self.tmp / "cache"), solidworks_exe=str(self.sw_exe),
            bambu_studio_exe="", reuse_running_solidworks=False,
        )
        pipe = addin_pipe or (self.addin.name if self.addin is not None else random_pipe_name())
        context = AppContext(
            settings, persist=False, launcher=self.launches.append, process_probe=lambda n: list(self.pids),
            addin_link=AddinLink(pipe, allow_foreground=lambda: None), link_options=self.link_options,
            **context_kwargs,
        )
        win = MainWindow(
            settings=QSettings(str(self.tmp / "qt.ini"), QSettings.Format.IniFormat), context=context
        )
        win.show_error_dialogs = False
        self.qtbot.addWidget(win)
        win.show()
        return win, context

    def status(self, win, text: str, timeout: int = 15000) -> None:
        self.qtbot.waitUntil(lambda: text in win.status_label.text(), timeout=timeout)


@pytest.fixture
def rig(qtbot, tmp_path, addin):
    return Rig(qtbot, tmp_path, addin)


def vault_entry(version=None, latest=None) -> FileEntry:
    return FileEntry(
        id=PN if version is None else f"{PN}@{version}", name=f"{PN}_part", path=None, kind="file",
        vault=VaultInfo(part_number=PN, project="GB4", subassembly="Pan base", version=version,
                        latest_version=latest, details_loaded=True),
    )


def local_entry(name: str, tmp_path: Path) -> FileEntry:
    path = tmp_path / name
    path.write_bytes(b"")
    return FileEntry(id=name, name=path.stem, path=path, kind="file")


def test_edit_routing_decides_by_vault_entry_or_vault_name_in_the_file_name(tmp_path):
    part = MainWindow.vault_part_of
    assert part(vault_entry()) == (PN, None)
    assert part(vault_entry(version=3)) == (PN, 3)  # explicit key@version id, latest unknown
    # a part file name: the key, no version
    assert part(local_entry("GB4-MEC-0002_Bracket.step", tmp_path)) == ("GB4-MEC-0002", None)
    assert part(local_entry("GB4-MEC-0002_Bracket.SLDPRT", tmp_path)) == ("GB4-MEC-0002", None)
    assert part(local_entry("GB4-ASM-0001_top.step", tmp_path)) == ("GB4-ASM-0001", None)
    # a copy of an older version (_history, cached STEP): the key and that version
    assert part(local_entry("GB4-MEC-0002_Bracket@v3.sldprt", tmp_path)) == ("GB4-MEC-0002", 3)
    assert part(local_entry("box.step", tmp_path)) is None
    assert part(local_entry("gb4-mec-0002_bracket.step", tmp_path)) is None  # lower-case: not a vault name
    assert part(local_entry("GB4-MEC-0002_Bracket@v0.step", tmp_path)) is None  # version 0 does not exist
    assert part(local_entry("GB4-MEC-0002.step", tmp_path)) is None  # no name: not a vault file
    assert part(local_entry("GB4-PRT-0001.step", tmp_path)) is None
    assert part(local_entry("My GB4-MEC-0002_Bracket sketch.step", tmp_path)) is None  # the strict rule


def test_history_version_only_for_older_versions():
    from pdm_viewer.link.addin import history_version

    assert history_version(3, 3, f"{PN}@3") is None  # the latest: editable working file
    assert history_version(None, 3, PN) is None
    assert history_version(2, 3, f"{PN}@2") == 2
    assert history_version(2, None, f"{PN}@2") == 2  # latest unknown, explicit pn@v
    assert history_version(2, None, PN) is None


def test_edit_routing_sends_a_version_only_for_an_older_one():
    part = MainWindow.vault_part_of
    assert part(vault_entry(latest=3)) == (PN, None)  # the latest part row
    assert part(vault_entry(version=3, latest=3)) == (PN, None)
    assert part(vault_entry(version=2, latest=3)) == (PN, 2)


def test_edit_on_latest_row_sends_open_without_a_version_and_on_older_with_it(qtbot, rig):
    win, _ = rig.window()
    rig.link_options.update(pipe_probe=lambda name: True)
    win.edit_via_addin(*MainWindow.vault_part_of(vault_entry(latest=3)))
    qtbot.waitUntil(lambda: rig.addin.types() == ["open"] and not win._link_busy, timeout=15000)
    assert "version" not in rig.addin.requests[0]
    win.edit_via_addin(*MainWindow.vault_part_of(vault_entry(version=2, latest=3)))
    qtbot.waitUntil(lambda: rig.addin.types() == ["open", "open"], timeout=15000)
    assert rig.addin.requests[1]["version"] == 2


def test_edit_of_a_vault_entry_sends_open_never_launches_or_imports(qtbot, rig):
    win, _ = rig.window()
    win.edit_via_addin(*MainWindow.vault_part_of(vault_entry(version=2, latest=3)))
    assert win.status_label.text() == f"Opening {PN} in SolidWorks…"
    qtbot.waitUntil(lambda: rig.addin.types() == ["open"], timeout=15000)
    assert rig.addin.requests[0]["version"] == 2 and rig.launches == []
    qtbot.waitUntil(lambda: not win._link_busy, timeout=5000)


def test_ctrl_e_on_local_vault_named_file_goes_to_the_addin_and_plain_files_keep_the_old_path(qtbot, rig, tmp_path):
    import shutil

    root = tmp_path / "repo"
    root.mkdir()
    shutil.copy(FIXTURES / "box.step", root / "box.step")
    shutil.copy(FIXTURES / "box.step", root / "GB4-MEC-0003_Box.step")  # a part file name
    rig.link_options.update(pipe_probe=lambda name: True)
    win, context = rig.window(Settings(
        repository_root=str(root), cache_dir=str(tmp_path / "cache"), solidworks_exe=str(rig.sw_exe),
        bambu_studio_exe="", reuse_running_solidworks=False))
    assert win.file_browser.select_entry("GB4-MEC-0003_Box.step")
    win.edit_action.trigger()
    qtbot.waitUntil(lambda: rig.addin.types() == ["open"], timeout=15000)
    # key in part_number; no version (a local file's latest is unknown, so no older version is sent)
    assert rig.addin.requests[0]["part_number"] == "GB4-MEC-0003" and "version" not in rig.addin.requests[0]
    assert rig.launches == []
    qtbot.waitUntil(lambda: not win._link_busy, timeout=5000)
    assert win.file_browser.select_entry("box.step")
    win.edit_action.trigger()  # not a part number: today's SolidWorksEditor path (fake launcher)
    assert len(rig.launches) == 1 and rig.launches[0][1].endswith("box.step")
    assert rig.addin.types() == ["open"]


def test_edit_shows_ok_false_text_as_is(qtbot, rig):
    text = "SolidWorks is busy with another Get Latest. Try again when it finishes."
    rig.addin.replies["open"] = {"ok": False, "error": text}
    rig.link_options.update(pipe_probe=lambda name: True)
    win, _ = rig.window()
    win.edit_via_addin(PN)
    qtbot.waitUntil(lambda: win.status_label.text() == text, timeout=15000)
    qtbot.waitUntil(lambda: not win._link_busy, timeout=5000)


def test_edit_with_solidworks_running_but_no_addin(qtbot, tmp_path):
    rig = Rig(qtbot, tmp_path, None, pipe_probe=lambda name: False, wait_seconds=0.3, poll_interval=0.05)
    rig.pids = [4242]
    win, _ = rig.window()
    win.edit_via_addin(PN)
    qtbot.waitUntil(lambda: win.status_label.text() == ADDIN_NOT_LOADED.format(seconds="0.3"), timeout=15000)
    assert rig.launches == []


def test_edit_launches_solidworks_and_shows_the_countdown(qtbot, tmp_path):
    fake = FakeAddin()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 4:
            fake.start_listening()
        time.sleep(0.15)

    rig = Rig(qtbot, tmp_path, fake, wait_seconds=60, poll_interval=1.0, sleep=sleep)
    try:
        win, _ = rig.window()
        seen: list[str] = []
        win.edit_via_addin(PN)
        qtbot.waitUntil(lambda: (seen.append(win.status_label.text()) or True) and fake.types() == ["open"], timeout=30000)
        assert rig.launches == [[str(rig.sw_exe)]]
        assert any(text.startswith("Waiting for SolidWorks… ") and text.endswith(" s") for text in seen)
        qtbot.waitUntil(lambda: win.status_label.text() == f"Opening {PN} in SolidWorks…" and not win._link_busy, timeout=5000)
    finally:
        fake.stop()


def test_edit_without_a_solidworks_path_offers_settings(qtbot, tmp_path, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: asked.append(msg) or False)
    rig = Rig(qtbot, tmp_path, None, pipe_probe=lambda name: False)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"), solidworks_exe="")
    win, _ = rig.window(settings)
    win.show_error_dialogs = True
    win.edit_via_addin(PN)
    qtbot.waitUntil(lambda: len(asked) == 1, timeout=15000)
    assert "SolidWorks executable not found" in asked[0]


def test_closing_the_window_during_the_wait_cancels_it_and_never_blocks(qtbot, tmp_path):
    progress: list[int] = []

    def sleep(seconds: float) -> None:
        progress.append(1)
        time.sleep(0.05)

    rig = Rig(qtbot, tmp_path, None, wait_seconds=600, poll_interval=1.0, pipe_probe=lambda name: False, sleep=sleep)
    win, context = rig.window()
    win.edit_via_addin(PN)
    qtbot.waitUntil(lambda: len(progress) >= 3, timeout=15000)
    started = time.monotonic()
    win.close()
    assert time.monotonic() - started < 5
    assert win._link_cancel.is_set()
    seen = len(progress)
    qtbot.wait(500)
    assert len(progress) <= seen + 2  # the worker saw the cancel and left its loop


def test_only_one_addin_request_at_a_time(qtbot, rig):
    rig.addin.silent = True
    win, _ = rig.window()
    assert win.edit_via_addin(PN) is True
    assert win.edit_via_addin(PN) is False
    assert win.status_label.text() == "Already waiting for SolidWorks…"
    qtbot.waitUntil(lambda: not win._link_busy, timeout=20000)


def test_pick_mode_banner_buttons_and_open(qtbot, tmp_path, addin, seeded_server):
    rig = Rig(qtbot, tmp_path, addin, pipe_probe=lambda name: True)
    settings = Settings(
        repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"), solidworks_exe=str(rig.sw_exe),
        server_url=seeded_server["url"], repository_source="folder",
    )
    win, context = rig.window(settings)
    nums = seeded_server["keys"]
    assert not context.is_server and not win.vault_browser.is_pick_mode()
    win.enter_pick_mode("GB4")  # the add-in's `pick`: session switches to the vault, never saved
    assert context.is_server and context.settings.repository_source == "folder"
    panel = win.vault_browser
    assert panel.is_pick_mode() and not panel.pick_banner.isHidden()
    assert panel.pick_label.text() == "Choose a part or assembly, then press Open in SolidWorks"
    assert panel.pick_open_button.text() == "Open in SolidWorks" and panel.pick_cancel_button.text() == "Cancel"
    assert not panel.pick_open_button.isEnabled()  # nothing selected yet
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=15000)
    qtbot.waitUntil(lambda: len(panel.part_rows()) == 6, timeout=15000)  # project GB4 selected
    assert panel.select_entry(nums["base"])
    qtbot.waitUntil(panel.pick_open_button.isEnabled, timeout=5000)
    qtbot.waitUntil(lambda: panel.versions_model.rowCount() == 2, timeout=15000)

    # A selected version row is the one sent.
    panel.versions_view.setCurrentIndex(panel.versions_model.index(1, 0))  # newest first: row 1 = v1
    assert panel.selected_version() == 1
    qtbot.mouseClick(panel.pick_open_button, qtbot_left())
    qtbot.waitUntil(lambda: addin.types() == ["open"], timeout=15000)
    assert addin.requests[0]["part_number"] == nums["base"] and addin.requests[0]["version"] == 1  # 0001 < latest 0002
    qtbot.waitUntil(lambda: not panel.is_pick_mode(), timeout=15000)  # accepted: pick mode ends
    assert win.status_label.text() == f"Opening {nums['base']} in SolidWorks…"

    # The latest version row selected sends no version (the editable working file).
    win.enter_pick_mode("")
    assert panel.select_entry(nums["base"])
    qtbot.waitUntil(lambda: panel.versions_model.rowCount() == 2, timeout=15000)
    panel.versions_view.setCurrentIndex(panel.versions_model.index(0, 0))
    assert panel.selected_version() == 2
    qtbot.waitUntil(panel.pick_open_button.isEnabled, timeout=5000)
    qtbot.mouseClick(panel.pick_open_button, qtbot_left())
    qtbot.waitUntil(lambda: addin.types() == ["open", "open"], timeout=15000)
    assert addin.requests[1]["part_number"] == nums["base"] and "version" not in addin.requests[1]
    qtbot.waitUntil(lambda: not panel.is_pick_mode(), timeout=15000)

    # Pick again, Cancel leaves pick mode and sends nothing; no version row selected = latest.
    win.enter_pick_mode("")
    assert panel.is_pick_mode()
    qtbot.mouseClick(panel.pick_cancel_button, qtbot_left())
    assert not panel.is_pick_mode() and panel.pick_banner.isHidden()
    win.enter_pick_mode("")
    assert panel.select_entry(nums["pin"])
    qtbot.waitUntil(panel.pick_open_button.isEnabled, timeout=5000)
    assert panel.selected_version() is None
    qtbot.mouseClick(panel.pick_open_button, qtbot_left())
    qtbot.waitUntil(lambda: addin.types() == ["open", "open", "open"], timeout=15000)
    assert addin.requests[2]["part_number"] == nums["pin"] and "version" not in addin.requests[2]


def qtbot_left():
    from PySide6.QtCore import Qt

    return Qt.MouseButton.LeftButton


def test_pick_mode_failed_open_keeps_pick_mode_and_shows_the_text(qtbot, tmp_path, addin, seeded_server):
    text = "No workspace is set. Open Settings in the add-in."
    addin.replies["open"] = {"ok": False, "error": text}
    rig = Rig(qtbot, tmp_path, addin, pipe_probe=lambda name: True)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"),
                        server_url=seeded_server["url"], solidworks_exe=str(rig.sw_exe))
    win, _ = rig.window(settings)
    win.enter_pick_mode("GB4")
    panel = win.vault_browser
    qtbot.waitUntil(lambda: len(panel.part_rows()) == 6, timeout=15000)
    assert panel.select_entry(seeded_server["keys"]["base"])
    qtbot.waitUntil(panel.pick_open_button.isEnabled, timeout=5000)
    panel.pick_open_button.click()
    qtbot.waitUntil(lambda: win.status_label.text() == text, timeout=15000)
    assert panel.is_pick_mode()
    qtbot.waitUntil(panel.pick_open_button.isEnabled, timeout=5000)  # can try again


def test_pick_without_a_valid_server_url_shows_a_message(qtbot, tmp_path):
    rig = Rig(qtbot, tmp_path, None)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"), server_url="not a url")
    win, context = rig.window(settings)
    win.enter_pick_mode("GB4")
    assert not context.is_server and not win.vault_browser.is_pick_mode()
    assert "server URL" in win.status_label.text() or "URL" in win.status_label.text()
    win.select_part(PN)
    assert not context.is_server


def test_select_part_switches_to_the_vault_selects_the_row_and_opens_the_step(qtbot, tmp_path, seeded_server):
    rig = Rig(qtbot, tmp_path, None)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"),
                        server_url=seeded_server["url"], solidworks_exe=str(rig.sw_exe))
    win, context = rig.window(settings)
    nums = seeded_server["keys"]
    assert not context.is_server
    with qtbot.waitSignal(win.model_loaded, timeout=120000):
        win.select_part(nums["pin"])
    panel = win.vault_browser
    assert context.is_server and win.files_dock.windowTitle() == "Vault"
    assert panel.current_entry() is not None and panel.current_entry().vault.part_number == nums["pin"]
    assert win.current_vault_entry.vault.part_number == nums["pin"] and win.current_vault_entry.vault.version is None
    # The folder is the part's project/subassembly.
    assert panel.tree.currentIndex().data(ENTRY_ROLE).id == "GB4/Pan base"

    # A version: the base plate has two; pn@1 is loaded and its entry says so.
    with qtbot.waitSignal(win.model_loaded, timeout=120000):
        win.select_part(nums["base"], 1)
    assert win.current_vault_entry.id == f"{nums['base']}@1" and win.current_vault_entry.vault.version == 1
    assert panel.current_entry().vault.part_number == nums["base"]


def test_select_unknown_part_shows_a_banner_message(qtbot, tmp_path, seeded_server):
    rig = Rig(qtbot, tmp_path, None)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"), repository_source="server",
                        server_url=seeded_server["url"], solidworks_exe=str(rig.sw_exe))
    win, context = rig.window(settings)
    # Let the tree load and the connection check finish first: either one clears or reloads the banner.
    qtbot.waitUntil(lambda: win.vault_browser.tree_model.rowCount() == 1
                    and context.connection is not None, timeout=30000)
    win.select_part("GB4-MEC-9999")
    qtbot.waitUntil(lambda: "GB4-MEC-9999" in win.vault_browser.error_text(), timeout=30000)
    assert "Not found on the server" in win.status_label.text()
    assert win.current_vault_entry is None


def test_pipe_requests_drive_the_window_end_to_end(qtbot, tmp_path, seeded_server, pool):
    rig = Rig(qtbot, tmp_path, None)
    settings = Settings(repository_root=str(FIXTURES), cache_dir=str(tmp_path / "cache"),
                        server_url=seeded_server["url"], solidworks_exe=str(rig.sw_exe))
    win, context = rig.window(settings)
    server = ViewerPipeServer(win)
    name = random_pipe_name("Viewer")
    assert server.listen(name)
    server.show_requested.connect(win.bring_to_front)
    server.pick_requested.connect(win.enter_pick_mode)
    server.select_requested.connect(win.select_part)
    assert call(qtbot, pool, name, protocol.make_request("show"))["ok"]
    assert call(qtbot, pool, name, protocol.make_request("pick", project="GB4"))["ok"]
    qtbot.waitUntil(win.vault_browser.is_pick_mode, timeout=15000)
    assert context.is_server
    nums = seeded_server["keys"]
    with qtbot.waitSignal(win.model_loaded, timeout=120000):
        assert call(qtbot, pool, name, protocol.make_request("select", part_number=nums["plate"]))["ok"]
    assert win.current_vault_entry.vault.part_number == nums["plate"]
    server.close()
