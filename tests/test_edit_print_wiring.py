"""Edit / Print wiring in MainWindow with fake launchers only (no real Popen, no COM)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

from pdm_viewer.config import Settings
from pdm_viewer.ui import hints
from pdm_viewer.ui import main_window as mw
from pdm_viewer.ui.app_context import AppContext
from pdm_viewer.ui.main_window import MainWindow

FIXTURES = Path(__file__).parent / "fixtures"


class FakeSw:
    """A fake SolidWorks COM application."""

    def __init__(self, release: threading.Event | None = None, fail: bool = False) -> None:
        self.loaded: list[str] = []
        self.Visible = False
        self.release = release
        self.fail = fail

    def Frame(self):  # noqa: N802
        class _Frame:
            GetHWndx64 = staticmethod(lambda: 1)  # noqa: N815

        return _Frame()

    def LoadFile4(self, path, cfg, data, errors):  # noqa: N802
        if self.release is not None:
            self.release.wait(10)
        if self.fail:
            errors.value = 7
            return None
        self.loaded.append(path)
        return object()


class Rig:
    def __init__(self, tmp_path: Path, qtbot, boxes: list[str]) -> None:
        self.tmp = tmp_path
        self.qtbot = qtbot
        self.boxes = boxes
        self.bin = tmp_path / "bin"
        self.bin.mkdir(exist_ok=True)
        self.sw_exe = self.bin / "SLDWORKS.exe"
        self.bambu_exe = self.bin / "bambu-studio.exe"
        self.sw_exe.write_bytes(b"")
        self.bambu_exe.write_bytes(b"")

    def window(
        self,
        *,
        reuse: bool,
        pids=(),
        sw: FakeSw | None = None,
        bambu_pids=(),
        bambu_conf: Path | None = None,
        solidworks_exe: str | None = None,
        dismissed: bool = False,
        track: bool = True,
        parent_context: bool = True,
    ):
        launches: list[list[str]] = []
        settings = Settings(
            repository_root=str(FIXTURES),
            solidworks_exe=str(self.sw_exe) if solidworks_exe is None else solidworks_exe,
            bambu_studio_exe=str(self.bambu_exe),
            cache_dir=str(self.tmp / "cache"),
            reuse_running_solidworks=reuse,
            bambu_hint_dismissed=dismissed,
        )

        def probe(name: str):
            return list(pids) if name.lower().startswith("sldworks") else list(bambu_pids)

        context = AppContext(
            settings,
            persist=False,
            launcher=launches.append,
            process_probe=probe,
            com_connector=(lambda: sw) if sw is not None else (lambda: None),
            bambu_config_path=bambu_conf,
            bring_window_to_front=lambda h: True,
            activate_process_window=lambda p: True,
        )
        qsettings = QSettings(str(self.tmp / "qt.ini"), QSettings.Format.IniFormat)
        win = MainWindow(settings=qsettings, context=context)
        if track:
            self.qtbot.addWidget(win)
        win.show()
        assert win.file_browser.select_entry("box.step")
        return win, launches, context

    def wait_status(self, win: MainWindow, text: str, timeout: int = 10000) -> None:
        self.qtbot.waitUntil(lambda: text in win.status_label.text(), timeout=timeout)


@pytest.fixture
def rig(qtbot, tmp_path, monkeypatch):
    boxes: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args, **kwargs: boxes.append(str(args[2])))
    # No real modal box may ever open.
    monkeypatch.setattr(QMessageBox, "exec", lambda self, *a, **k: 0)
    return Rig(tmp_path, qtbot, boxes)


@pytest.fixture
def bambu_conf(tmp_path) -> Path:
    path = tmp_path / "BambuStudio.conf"
    path.write_text('{"app": {"single_instance": false}}', encoding="utf-8")
    return path


# ------------------------------------------------------------------ Edit
def test_reuse_off_is_synchronous(rig):
    win, launches, _ = rig.window(reuse=False)
    win.edit_action.trigger()
    assert len(launches) == 1 and launches[0][0] == str(rig.sw_exe)
    assert launches[0][1].endswith("box.step")
    assert win.status_label.text() == "Opened box in SolidWorks"  # no "Opening…" step, no waiting
    assert rig.boxes == []


def test_reuse_on_not_running_launches(rig):
    win, launches, _ = rig.window(reuse=True, pids=())
    win.edit_action.trigger()
    rig.wait_status(win, "Opened box in SolidWorks")
    assert len(launches) == 1 and launches[0][1].endswith("box.step")
    assert "(running instance)" not in win.status_label.text()
    assert rig.boxes == []


def test_reuse_on_shows_opening_first(rig):
    win, launches, _ = rig.window(reuse=True, pids=())
    win.edit_action.trigger()
    # Either the worker was fast and already reported, or the interim text is "Opening…".
    text = win.status_label.text()
    assert text.startswith("Opening box") or text.startswith("Opened box.step")
    rig.wait_status(win, "Opened box in SolidWorks")


def test_reuse_on_running_uses_loadfile4(rig):
    sw = FakeSw()
    win, launches, _ = rig.window(reuse=True, pids=(111,), sw=sw)
    win.edit_action.trigger()
    rig.wait_status(win, "(running instance)")
    assert len(sw.loaded) == 1 and sw.loaded[0].endswith("box.step")
    assert launches == []
    assert win.status_label.text() == "Opened box in SolidWorks (running instance)"
    assert rig.boxes == []


def test_loadfile4_failure_shows_error_and_box(rig):
    win, launches, _ = rig.window(reuse=True, pids=(111,), sw=FakeSw(fail=True))
    win.edit_action.trigger()
    rig.wait_status(win, "Error: Could not edit box")
    assert launches == []
    assert len(rig.boxes) == 1 and rig.boxes[0].startswith("Could not edit box")


def test_loadfile4_failure_without_dialogs_has_no_box(rig):
    win, _, _ = rig.window(reuse=True, pids=(111,), sw=FakeSw(fail=True))
    win.show_error_dialogs = False
    win.edit_action.trigger()
    rig.wait_status(win, "Error: Could not edit box")
    assert rig.boxes == []


def test_unconfigured_exe_offers_open_settings(rig, monkeypatch):
    asked: list[str] = []
    opened: list[bool] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: asked.append(msg) or True)
    monkeypatch.setattr(MainWindow, "open_settings", lambda self: opened.append(True))
    win, launches, _ = rig.window(reuse=True, solidworks_exe="")
    win.edit_action.trigger()
    assert len(asked) == 1 and asked[0] == win.status_label.text()
    assert opened == [True]
    assert launches == [] and rig.boxes == []


def test_unconfigured_exe_declined_does_not_open_settings(rig, monkeypatch):
    opened: list[bool] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: False)
    monkeypatch.setattr(MainWindow, "open_settings", lambda self: opened.append(True))
    win, _, _ = rig.window(reuse=False, solidworks_exe="")
    win.edit_action.trigger()
    assert opened == []
    assert win.status_label.text()


def test_unconfigured_exe_without_dialogs_only_sets_status(rig, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: asked.append(msg) or True)
    win, _, _ = rig.window(reuse=False, solidworks_exe="")
    win.show_error_dialogs = False
    win.edit_action.trigger()
    assert asked == [] and win.status_label.text()


def test_second_edit_while_first_in_flight(rig):
    release = threading.Event()
    sw = FakeSw(release=release)
    win, launches, _ = rig.window(reuse=True, pids=(111,), sw=sw)
    try:
        win.edit_action.trigger()
        assert win.status_label.text().startswith("Opening box")
        win.edit_action.trigger()  # SolidWorksRequestPending is reported at once
        text = win.status_label.text()
        assert text.startswith("Error: Could not edit box"), text
        assert "still processing" in text
        assert not text.startswith("Opening")
        assert len(rig.boxes) == 1
    finally:
        release.set()
    rig.wait_status(win, "Opened box in SolidWorks (running instance)")  # the first edit still reports
    assert len(sw.loaded) == 1 and launches == []
    assert len(rig.boxes) == 1


def test_edit_after_in_flight_finished_works_again(rig):
    sw = FakeSw()
    win, _, _ = rig.window(reuse=True, pids=(111,), sw=sw)
    win.edit_action.trigger()
    rig.wait_status(win, "(running instance)")
    win.status_label.setText("idle")
    win.edit_action.trigger()
    rig.wait_status(win, "(running instance)")
    assert len(sw.loaded) == 2


def test_edit_finishing_after_window_closed(rig):
    release = threading.Event()
    sw = FakeSw(release=release)
    win, _, _ = rig.window(reuse=True, pids=(111,), sw=sw)
    win.edit_action.trigger()
    before = win.status_label.text()
    win.close()
    release.set()
    rig.qtbot.waitUntil(lambda: bool(sw.loaded), timeout=10000)
    for _ in range(30):
        QApplication.processEvents()
        rig.qtbot.wait(10)
    assert win.status_label.text() == before  # the late result is ignored
    assert rig.boxes == []


def test_failing_edit_finishing_after_window_closed_shows_no_box(rig):
    release = threading.Event()
    sw = FakeSw(release=release, fail=True)
    win, _, _ = rig.window(reuse=True, pids=(111,), sw=sw)
    win.edit_action.trigger()
    win.close()
    release.set()
    rig.qtbot.waitUntil(lambda: win._edits_reported >= 1, timeout=10000)
    assert rig.boxes == []


def test_edit_finishing_after_window_deleted(rig):
    release = threading.Event()
    sw = FakeSw(release=release)
    win, _, context = rig.window(reuse=True, pids=(111,), sw=sw, track=False)
    context.setParent(None)  # the context outlives the window
    win.edit_action.trigger()
    win.close()
    win.deleteLater()
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(win)
    release.set()
    rig.qtbot.waitUntil(lambda: bool(sw.loaded), timeout=10000)
    for _ in range(30):
        QApplication.processEvents()
        rig.qtbot.wait(10)
    assert rig.boxes == []
    context.deleteLater()


# ------------------------------------------------------------------ Print
@pytest.fixture
def hint_runs(monkeypatch):
    """Route the hint through the real function with a fake box runner; returns the run log."""
    runs: list[object] = []
    real = hints.show_bambu_single_instance_hint

    def wrapper(parent, context, **kwargs):
        return real(parent, context, run=lambda box: runs.append(box))

    monkeypatch.setattr(mw, "show_bambu_single_instance_hint", wrapper)
    return runs


def test_print_running_single_instance_off_shows_hint_once(rig, bambu_conf, hint_runs):
    win, launches, context = rig.window(reuse=False, bambu_pids=(222,), bambu_conf=bambu_conf)
    win.print_action.trigger()
    assert win.status_label.text() == "Opened box in Bambu Studio"
    assert len(hint_runs) == 1
    assert context.bambu_hint_shown_this_session
    win.print_action.trigger()
    assert len(hint_runs) == 1  # once per run
    assert len(launches) == 2


def test_print_hint_not_shown_when_dialogs_off(rig, bambu_conf, hint_runs):
    win, _, _ = rig.window(reuse=False, bambu_pids=(222,), bambu_conf=bambu_conf)
    win.show_error_dialogs = False
    win.print_action.trigger()
    assert hint_runs == []
    assert win.status_label.text() == "Opened box in Bambu Studio"


def test_print_hint_not_shown_when_bambu_not_running(rig, bambu_conf, hint_runs):
    win, launches, _ = rig.window(reuse=False, bambu_pids=(), bambu_conf=bambu_conf)
    win.print_action.trigger()
    assert hint_runs == [] and len(launches) == 1
    assert win.status_label.text() == "Opened box in Bambu Studio"


def test_print_hint_not_shown_when_dismissed(rig, bambu_conf, hint_runs):
    win, launches, _ = rig.window(reuse=False, bambu_pids=(222,), bambu_conf=bambu_conf, dismissed=True)
    win.print_action.trigger()
    assert hint_runs == [] and len(launches) == 1


def test_print_hint_not_shown_when_single_instance_on(rig, tmp_path, hint_runs):
    conf = tmp_path / "on.conf"
    conf.write_text('{"app": {"single_instance": true}}', encoding="utf-8")
    win, _, _ = rig.window(reuse=False, bambu_pids=(222,), bambu_conf=conf)
    win.print_action.trigger()
    assert hint_runs == []


def test_print_dont_show_again_is_remembered(rig, bambu_conf, monkeypatch):
    real = hints.show_bambu_single_instance_hint
    shown: list[int] = []

    def wrapper(parent, context, **kwargs):
        def run(box):
            shown.append(1)
            box.checkBox().setChecked(True)

        return real(parent, context, run=run)

    monkeypatch.setattr(mw, "show_bambu_single_instance_hint", wrapper)
    win, _, context = rig.window(reuse=False, bambu_pids=(222,), bambu_conf=bambu_conf)
    win.print_action.trigger()
    assert shown == [1]
    assert context.settings.bambu_hint_dismissed is True


def test_print_unconfigured_offers_settings(rig, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: asked.append(msg) or False)
    win, launches, context = rig.window(reuse=False)
    context.settings.bambu_studio_exe = ""
    win.print_action.trigger()
    assert len(asked) == 1 and launches == []


# ------------------------------------------------------------------ targets unaffected
def test_action_target_is_browser_selection(rig):
    win, _, _ = rig.window(reuse=False)
    target = win.action_target()
    assert target is not None and target.name == "box"
    assert win.edit_action.isEnabled() and win.print_action.isEnabled()
    assert "box" in win.edit_action.toolTip() and "box" in win.print_action.toolTip()


def test_action_target_follows_selected_part(rig, qtbot):
    win, launches, _ = rig.window(reuse=False)
    with qtbot.waitSignal(win.model_loaded, timeout=30000):
        win.open_file(FIXTURES / "asm_demo.step")
    win._on_part_clicked(["0/0"])
    win.viewport.select(["0/0"])
    target = win.action_target()
    assert target is not None
    # Print, not Edit: a file named like a vault part (GB4-MEC_x.step) goes to the add-in on Edit.
    win.print_action.trigger()
    assert len(launches) == 1
    assert launches[0][-1] == str(target.path)


def test_action_target_unchanged_by_edit(rig):
    win, _, _ = rig.window(reuse=False)
    before = win.action_target()
    win.edit_action.trigger()
    assert win.action_target() == before


# ------------------------------------------------------------------ Phase 8: vault entries
def _vault_window(rig, qtbot):
    from tests.test_vault_browser import FakeRepo

    repo = FakeRepo(parts=2)
    launches: list[list[str]] = []
    settings = Settings(
        solidworks_exe=str(rig.sw_exe),
        bambu_studio_exe=str(rig.bambu_exe),
        cache_dir=str(rig.tmp / "cache"),
        repository_source="server",
        server_url="http://fake:1",
        reuse_running_solidworks=False,
    )
    context = AppContext(
        settings,
        persist=False,
        launcher=launches.append,
        process_probe=lambda name: [],
        bambu_config_path=None,
        api_repository_factory=lambda url, vault, proposed: repo,
    )
    win = MainWindow(settings=QSettings(str(rig.tmp / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(win)
    win.show()
    panel = win.vault_browser
    qtbot.waitUntil(lambda: panel.tree_model.rowCount() == 1, timeout=5000)
    panel.select_folder("GB4/Pan base")
    qtbot.waitUntil(lambda: panel.parts_model.rowCount() == 1, timeout=5000)
    panel.parts_view.setCurrentIndex(panel.parts_model.index(0, 0))
    return win, launches, repo


def test_edit_of_a_vault_entry_goes_to_the_addin_not_to_solidworks(rig, qtbot):
    from pdm_viewer.link.addin import AddinLink

    win, launches, repo = _vault_window(rig, qtbot)
    sent: list[dict] = []
    win.context._addin_link = AddinLink(
        "GoosePdm.Addin.never", send=lambda pipe, req, **kw: sent.append(req) or {"ok": True},
        allow_foreground=lambda: None,
    )
    win.context._link_options = {"pipe_probe": lambda name: True}
    assert win.action_target().vault is not None
    win.edit_action.trigger()
    rig.wait_status(win, "Opening GB4-MEC-0001 in SolidWorks…")
    qtbot.waitUntil(lambda: len(sent) == 1, timeout=5000)
    assert sent[0]["type"] == "open" and sent[0]["part_number"] == "GB4-MEC-0001"
    assert launches == [] and "GB4-MEC-0001" not in repo.fetch_calls  # no STEP import, no print download
    assert rig.boxes == []


def test_print_of_a_vault_entry_fetches_then_sends_the_cached_path(rig, qtbot):
    win, launches, repo = _vault_window(rig, qtbot)
    win.print_action.trigger()
    assert win.status_label.text().startswith("Downloading GB4-MEC-0001") or launches
    rig.wait_status(win, "Opened GB4-MEC-0001_part in Bambu Studio")
    assert "GB4-MEC-0001" in repo.fetch_calls  # the bare key = latest (thumbnails use pn@2)
    assert len(launches) == 1 and launches[0][0] == str(rig.bambu_exe)
    assert launches[0][-1] == str(FIXTURES / "box.step")


def test_print_of_a_vault_entry_reports_fetch_errors(rig, qtbot):
    from pdm_viewer.repository.vault_api import Unreachable

    win, launches, repo = _vault_window(rig, qtbot)

    def boom(file_id):
        raise Unreachable()

    repo.fetch = boom
    win.print_action.trigger()
    rig.wait_status(win, "Server unreachable")
    assert launches == [] and rig.boxes and "Server unreachable" in rig.boxes[0]
