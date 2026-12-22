"""The updater with the SolidWorks add-in and session agent in the app folder, their setup, and the privacy check.

SolidWorks is played by this process: it loads the "add-in" DLL, which makes Windows hold the file the same way.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
from pathlib import Path

import pytest

from pdm_viewer.update import AGENT_EXE, MARKER, addin, apply, client, update_in_progress
from pdm_viewer.update.privacy import addresses_in, check_app
from tests.test_update import tree

DLL = Path(sys.base_prefix) / "python3.dll"  # small, and loads anywhere
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@pytest.fixture
def app(tmp_path) -> Path:
    return make(tmp_path / "app", b"")


@pytest.fixture
def stage(tmp_path) -> Path:
    return make(tmp_path / "updates" / "stage", b"")


def make(folder: Path, dll_tail: bytes, agent: bytes = b"agent 1") -> Path:
    files = {
        "PDMViewer.exe": b"viewer",
        "_internal/a.dll": b"library",
        "addin/GoosePdm.dll": DLL.read_bytes() + dll_tail,
        "addin/SolidWorks.Interop.sldworks.dll": b"interop",
        AGENT_EXE: agent,
    }
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


@pytest.fixture
def solidworks():
    """``open_with(app)`` loads the add-in; ``close()`` lets go of it."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.FreeLibrary.argtypes = [ctypes.c_void_p]
    loaded = []

    class SolidWorks:
        def open_with(self, app: Path) -> None:
            loaded.append(ctypes.WinDLL(str(app / "addin/GoosePdm.dll"))._handle)

        def close(self) -> None:
            while loaded:
                kernel32.FreeLibrary(loaded.pop())

    yield (sw := SolidWorks())
    sw.close()


@pytest.fixture
def run_updater(monkeypatch):
    def run(stage: Path, app: Path) -> int:
        monkeypatch.setattr(apply.sys, "executable", str(stage / "PDMViewer.exe"))
        return apply.main([str(app), "--no-start"])

    return run


# ------------------------------------------------------------- SolidWorks
def test_dll_only_update(app, tmp_path, run_updater):
    stage = make(tmp_path / "updates" / "new", b"new")
    assert apply.plan(stage, app) == (["addin/GoosePdm.dll"], [])
    assert run_updater(stage, app) == 0
    assert tree(app) == tree(stage)


def test_viewer_only_update_ignores_an_open_solidworks(app, stage, solidworks, run_updater):
    (stage / "_internal/a.dll").write_bytes(b"new library")
    solidworks.open_with(app)
    assert not client.solidworks_must_close(stage, app)
    assert run_updater(stage, app) == 0
    assert tree(app) == tree(stage)


def test_waits_for_solidworks_with_nothing_swapped(app, tmp_path, solidworks, run_updater):
    stage = make(tmp_path / "updates" / "new", b"new")
    (stage / "_internal/a.dll").write_bytes(b"new library")
    before = tree(app)
    solidworks.open_with(app)
    assert client.solidworks_must_close(stage, app)
    results = []
    updater = threading.Thread(target=lambda: results.append(run_updater(stage, app)))
    updater.start()
    updater.join(2)
    assert updater.is_alive()
    now = tree(app)
    assert now.pop(MARKER) == str(os.getpid()).encode()
    assert now == before  # not even the viewer's own files
    solidworks.close()
    updater.join(20)
    assert results == [0]
    assert tree(app) == tree(stage)


def test_gives_up_unchanged_when_solidworks_stays_open(app, tmp_path, solidworks, run_updater, monkeypatch):
    monkeypatch.setattr(apply, "CLOSE_WAIT_S", 0.5)
    before = tree(app)
    solidworks.open_with(app)
    assert run_updater(make(tmp_path / "updates" / "new", b"new"), app) == 1
    assert tree(app) == before


# ------------------------------------------------------------------ agent
@pytest.fixture
def agent(monkeypatch):
    """A running agent that exits when asked; ``log`` holds what happened to it."""

    class Agent:
        running, obeys, log = True, True, []

    fake = Agent()
    fake.log = []

    def request(kind):
        fake.log.append(kind)
        if fake.obeys:
            fake.running = False
        return {"ok": fake.obeys, "error": "busy"}

    def start(exe, *args):
        fake.log.append(f"start {exe.name}")
        fake.running = True

    monkeypatch.setattr(apply, "processes_under", lambda folder: [1] if fake.running and folder.name == "agent" else [])
    monkeypatch.setattr(apply, "_agent_request", request)
    monkeypatch.setattr(apply, "_start", start)
    return fake


def test_agent_is_stopped_and_started_again(app, tmp_path, agent, run_updater):
    stage = make(tmp_path / "updates" / "new", b"", agent=b"agent 2")
    assert run_updater(stage, app) == 0
    assert agent.log == ["quit", "start GoosePdm.Agent.exe"]
    assert (app / AGENT_EXE).read_bytes() == b"agent 2"


def test_agent_keeps_running_when_its_files_stay(app, tmp_path, agent, run_updater):
    assert run_updater(make(tmp_path / "updates" / "new", b"new"), app) == 0
    assert agent.log == []


def test_rollback_starts_the_old_agent_again(app, tmp_path, agent, run_updater, monkeypatch):
    before = tree(app)
    real = os.replace

    def failing(src, dst):
        if str(dst).endswith("GoosePdm.Agent.exe"):
            monkeypatch.setattr(apply.os, "replace", real)  # only once: the way back works
            raise OSError("disk trouble")
        real(src, dst)

    monkeypatch.setattr(apply.os, "replace", failing)
    assert run_updater(make(tmp_path / "updates" / "new", b"new", agent=b"agent 2"), app) == 1
    assert tree(app) == before
    assert agent.log == ["quit", "start GoosePdm.Agent.exe"]


def test_agent_that_stays_leaves_everything_unchanged(app, tmp_path, agent, run_updater, monkeypatch):
    monkeypatch.setattr(apply, "AGENT_WAIT_S", 0.7)
    agent.obeys, before = False, tree(app)
    assert run_updater(make(tmp_path / "updates" / "new", b"new", agent=b"agent 2"), app) == 1
    assert tree(app) == before
    assert set(agent.log) == {"quit"}


def test_agent_is_not_counted_as_an_open_viewer(app, agent, monkeypatch):
    monkeypatch.setattr(apply, "processes_under", lambda folder: [7] if folder.name == "agent" else [7, os.getpid()])
    assert not client.other_windows_running(app)
    monkeypatch.setattr(apply, "processes_under", lambda folder: [7] if folder.name == "agent" else [7, 8])
    assert client.other_windows_running(app)


def test_updater_inside_the_app_folder_does_not_wait_for_itself(app, monkeypatch):
    monkeypatch.setattr(apply, "processes_under", lambda folder: [] if folder.name == "agent" else [os.getpid()])
    assert apply.viewer_processes(app) == []


def test_marker_counts_only_while_its_updater_lives(app):
    assert not update_in_progress(app)
    marker = app / MARKER
    marker.write_text(str(os.getpid()))
    assert update_in_progress(app)
    os.utime(marker, (0, 0))
    assert not update_in_progress(app)
    marker.write_text("999999999")
    assert not update_in_progress(app)


# ------------------------------------------------------------ UI: waiting
def test_question_waits_for_solidworks_then_hands_over(app, tmp_path, qtbot, monkeypatch):
    from pdm_viewer.ui import update_controller as ui

    stage, open_now, started = tmp_path / "s", [True], []
    monkeypatch.setattr(ui, "SOLIDWORKS_POLL_MS", 20)
    monkeypatch.setattr(client, "app_dir", lambda: app)
    monkeypatch.setattr(client, "prepare", lambda *_a: stage)
    monkeypatch.setattr(client, "solidworks_must_close", lambda *_a: open_now[0])
    monkeypatch.setattr(client, "start_apply", lambda *a: started.append(a))
    worker = ui._Worker()
    flow = ui.UpdateFlow(None, worker.run, open_viewer=False)
    flow.install(client.Update("9.0.0", "", "", ()))
    qtbot.waitUntil(lambda: "close SolidWorks" in flow._dialog.labelText(), timeout=3000)
    qtbot.wait(100)
    assert not started
    open_now[0] = False
    with qtbot.waitSignal(flow.handed_over, timeout=3000):
        pass
    assert started == [(stage, app, False)]

    open_now[0] = True
    flow.install(client.Update("9.0.0", "", "", ()))
    qtbot.waitUntil(lambda: "close SolidWorks" in flow._dialog.labelText(), timeout=3000)
    with qtbot.waitSignal(flow.ended, timeout=3000):
        flow._dialog.canceled.emit()  # what the Cancel button and the window's X send
    assert len(started) == 1


def test_daily_check_is_silent_without_an_update(monkeypatch):
    from pdm_viewer.ui import update_controller as ui

    asked = []
    monkeypatch.setattr(client, "unavailable_reason", lambda: "")
    monkeypatch.setattr(client, "other_windows_running", lambda _app: False)
    monkeypatch.setattr(ui.UpdateFlow, "ask", lambda *_a: asked.append(1))
    monkeypatch.setattr(client, "check", lambda: None)
    assert ui.check_without_viewer() == 0

    def offline():
        raise client.UpdateError("offline")

    monkeypatch.setattr(client, "check", offline)
    assert ui.check_without_viewer() == 0
    assert not asked


# ------------------------------------------------------------------ setup
@pytest.fixture
def windows(app, tmp_path, monkeypatch):
    """Stands in for the registry, RegAsm and SolidWorks: nothing on this PC is touched."""

    class Windows:
        dll, startup, run_entry, solidworks, calls = None, None, "", False, []

    win = Windows()
    win.calls = []

    def regasm(option, dll):
        win.calls.append(option)
        win.dll = dll if option == "/codebase" else None

    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setattr(addin, "_regasm", regasm)
    monkeypatch.setattr(addin, "registered_dll", lambda: win.dll)
    monkeypatch.setattr(addin, "_set_current_user", lambda _k, _v, number: setattr(win, "startup", number))
    monkeypatch.setattr(addin, "_delete_current_user", lambda _k: setattr(win, "startup", None))
    monkeypatch.setattr(addin, "_read_run_entry", lambda: win.run_entry)
    monkeypatch.setattr(addin, "_delete_run_entry", lambda: setattr(win, "run_entry", ""))
    monkeypatch.setattr(addin.win32_util, "is_process_running", lambda _n: win.solidworks)
    monkeypatch.setattr(addin, "_make_folders", lambda _s: "")
    return win


def test_set_up_keeps_existing_settings(app, windows):
    path = addin.settings_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"ServerUrl": "http://x", "UseMockServer": False}).encode())
    assert "set up" in addin.set_up(app, lambda _t: True)
    assert windows.dll == app / "addin/GoosePdm.dll" and windows.startup == 1
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "ServerUrl": "http://x", "UseMockServer": False,
        "ViewerExePath": str(app / "PDMViewer.exe"), "AgentExePath": str(app / AGENT_EXE),
    }


def test_new_setup_leaves_practice_mode_to_the_add_in(app, windows):
    addin.set_up(app, lambda _t: True)
    assert set(json.loads(addin.settings_path().read_text())) == {"ViewerExePath", "AgentExePath"}


def test_another_registration_is_named_and_kept_on_no(app, windows, tmp_path):
    windows.dll = tmp_path / "repo/GoosePdm.dll"
    asked = []
    assert addin.set_up(app, lambda text: asked.append(text)) == ""
    assert str(windows.dll) in asked[0]
    assert windows.calls == [] and not addin.settings_path().exists()


def test_set_up_needs_solidworks_closed(app, windows):
    windows.solidworks = True
    with pytest.raises(addin.AddinSetupError, match="close SolidWorks"):
        addin.set_up(app, lambda _t: True)
    assert windows.calls == []


def test_unreadable_settings_stop_the_setup(app, windows):
    addin.settings_path().parent.mkdir(parents=True)
    addin.settings_path().write_text("{broken")
    with pytest.raises(addin.AddinSetupError, match="could not be read"):
        addin.set_up(app, lambda _t: True)
    assert windows.calls == [] and addin.settings_path().read_text() == "{broken"


def test_remove(app, windows, tmp_path):
    addin.set_up(app, lambda _t: True)
    windows.run_entry = f'"{app / AGENT_EXE}" --started-by login'
    addin.remove(app, lambda _t: True)
    assert (windows.dll, windows.startup, windows.run_entry) == (None, None, "")
    windows.dll = tmp_path / "repo/GoosePdm.dll"
    with pytest.raises(addin.AddinSetupError, match="not set up"):
        addin.remove(app, lambda _t: True)
    assert windows.dll


def test_unblock_removes_the_download_mark(app):
    mark = f"{app / 'addin/GoosePdm.dll'}:Zone.Identifier"
    Path(mark).write_text("[ZoneTransfer]\nZoneId=3\n")
    addin.unblock(app)
    assert not os.path.exists(mark)
    assert (app / "addin/GoosePdm.dll").read_bytes() == DLL.read_bytes()


def test_codebase_to_path():
    assert addin.codebase_to_path("file:///C:/My%20Apps/C#/GoosePdm.DLL") == Path(r"C:\My Apps\C#\GoosePdm.DLL")


# ---------------------------------------------------------------- privacy
def test_private_addresses_are_found():
    host = b"vault." + b"tail12ab.ts.net"
    assert addresses_in(b"https://" + host + b":8443")
    assert addresses_in(("x https://" + host.decode() + "/").encode("utf-16-le"))  # how .NET stores text
    assert addresses_in(b"ip 100.101.102.103") and addresses_in(b"tskey-" + b"auth-abc123")
    assert not addresses_in(b'EndsWith(".ts.net") 100.64.0.0/10 100.64.0.1 100.20.1.1 http://127.0.0.1:8000')


def test_env_files_are_found(tmp_path):
    for name in ("addin/.env", "agent/agent-settings.json", "addin/GoosePdm.pdb", "_internal/prod.env"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x")
    assert len(check_app(tmp_path)) == 4
