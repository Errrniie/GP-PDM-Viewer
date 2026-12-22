"""SolidWorksEditor reuse-running behaviour (plan v2 item 4). Fully faked: no real Popen, no real COM."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pdm_viewer.cad_editor import (
    EditorNotConfigured,
    EditResult,
    SolidWorksBusy,
    SolidWorksEditor,
    SolidWorksError,
    SolidWorksNotRunning,
    SolidWorksOpenFailed,
    SolidWorksTimeout,
)
from pdm_viewer.cad_editor import solidworks as sw_mod
from pdm_viewer.model.entry import FileEntry

RPC_E_CALL_REJECTED = -2147418111


class FakeLauncher:
    def __init__(self, error: BaseException | None = None) -> None:
        self.calls: list[list[str]] = []
        self.error = error

    def __call__(self, argv: list[str]) -> None:
        self.calls.append(list(argv))
        if self.error is not None:
            raise self.error


class FakeComError(Exception):
    def __init__(self, hresult: int) -> None:
        super().__init__(hresult, "fake", None, None)
        self.hresult = hresult


class FakeFrame:
    def __init__(self, hwnd: int = 4242, x64: bool = True) -> None:
        self.hwnd = hwnd
        if x64:
            self.GetHWndx64 = lambda: self.hwnd
        else:
            self.GetHWnd = lambda: self.hwnd


class FakeSldWorks:
    def __init__(self, *, fail_code: int | None = None, raise_exc: BaseException | None = None,
                 delay: float = 0.0, release: threading.Event | None = None, frame=None) -> None:
        self.loaded: list[str] = []
        self.args: list[tuple] = []
        self.fail_code = fail_code
        self.raise_exc = raise_exc
        self.delay = delay
        self.release = release
        self.thread_ids: list[int] = []
        self.Visible = False
        self._frame = frame if frame is not None else FakeFrame()

    def Frame(self):  # noqa: N802 - COM name
        return self._frame

    def LoadFile4(self, path, cfg, import_data, errors):  # noqa: N802
        self.thread_ids.append(threading.get_ident())
        self.args.append((path, cfg))
        if self.release is not None:
            self.release.wait(10)
        if self.delay:
            time.sleep(self.delay)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.fail_code is not None:
            errors.value = self.fail_code
            return None
        self.loaded.append(path)
        return object()


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    p = tmp_path / "SLDWORKS.exe"
    p.write_bytes(b"")
    return p


@pytest.fixture
def entry(fixtures_dir: Path) -> FileEntry:
    return FileEntry(id="box.step", name="box", path=fixtures_dir / "box.step", kind="file")


def make(exe, *, launcher=None, sw=None, pids=(111,), reuse=True, connector=None, timeout=5.0, front=None):
    launcher = launcher if launcher is not None else FakeLauncher()
    fronted: list[int] = []

    def default_front(hwnd):
        fronted.append(hwnd)
        return True

    editor = SolidWorksEditor(
        exe,
        launcher,
        reuse_running=reuse,
        com_connector=connector if connector is not None else (lambda: sw),
        process_probe=lambda name: list(pids),
        bring_to_front=front or default_front,
        timeout=timeout,
    )
    return editor, launcher, fronted


def run_async(editor, entry):
    got: list = []
    done = threading.Event()

    def on_done(result, error):
        got.append((result, error))
        done.set()

    future = editor.open_async(entry, on_done)
    assert done.wait(5), "on_done never called"
    time.sleep(0.05)
    assert len(got) == 1, "on_done must be called exactly once"
    assert future.done()
    return future, got[0]


def test_running_uses_loadfile4_and_brings_to_front(exe, entry):
    sw = FakeSldWorks()
    editor, launcher, fronted = make(exe, sw=sw)
    result = editor.open(entry)
    assert result == EditResult(reused=True, brought_to_front=True)
    assert launcher.calls == []
    assert sw.loaded == [str(entry.path)]
    assert sw.args[0][1] == ""
    assert sw.Visible is True
    assert fronted == [4242]


def test_frame_with_only_gethwnd(exe, entry):
    sw = FakeSldWorks(frame=FakeFrame(777, x64=False))
    editor, _, fronted = make(exe, sw=sw)
    assert editor.open(entry).brought_to_front is True
    assert fronted == [777]


def test_front_refused_reports_false(exe, entry):
    sw = FakeSldWorks()
    editor, launcher, _ = make(exe, sw=sw, front=lambda h: False)
    assert editor.open(entry) == EditResult(reused=True, brought_to_front=False)
    assert launcher.calls == []


def test_front_raising_does_not_fail_open(exe, entry):
    def boom(h):
        raise RuntimeError("x")

    editor, launcher, _ = make(exe, sw=FakeSldWorks(), front=boom)
    assert editor.open(entry) == EditResult(reused=True, brought_to_front=False)
    assert launcher.calls == []


def test_no_process_launches_and_never_touches_connector(exe, entry):
    called = []

    def connector():
        called.append(1)
        return FakeSldWorks()

    editor, launcher, _ = make(exe, pids=(), connector=connector)
    result = editor.open(entry)
    assert result == EditResult(reused=False)
    assert launcher.calls == [[str(exe), str(entry.path)]]
    assert called == []


def test_process_but_connector_not_running_falls_back_to_popen(exe, entry):
    def connector():
        raise SolidWorksNotRunning("nope")

    editor, launcher, _ = make(exe, connector=connector)
    assert editor.open(entry) == EditResult(reused=False)
    assert launcher.calls == [[str(exe), str(entry.path)]]


def test_connector_returning_none_falls_back(exe, entry):
    editor, launcher, _ = make(exe, connector=lambda: None)
    assert editor.open(entry).reused is False
    assert len(launcher.calls) == 1


def test_generic_connect_error_falls_back(exe, entry):
    def connector():
        raise RuntimeError("weird")

    editor, launcher, _ = make(exe, connector=connector)
    assert editor.open(entry).reused is False
    assert len(launcher.calls) == 1


def test_loadfile4_none_is_open_failed_with_code(exe, entry):
    editor, launcher, _ = make(exe, sw=FakeSldWorks(fail_code=2))
    with pytest.raises(SolidWorksOpenFailed) as info:
        editor.open(entry)
    assert info.value.error_code == 2
    assert isinstance(info.value, SolidWorksError)
    assert launcher.calls == []


def test_busy_from_loadfile4_no_popen(exe, entry):
    editor, launcher, _ = make(exe, sw=FakeSldWorks(raise_exc=FakeComError(RPC_E_CALL_REJECTED)))
    with pytest.raises(SolidWorksBusy):
        editor.open(entry)
    assert launcher.calls == []


def test_busy_unsigned_hresult_and_retrylater(exe, entry):
    for code in (0x80010001, -2147417846):
        editor, launcher, _ = make(exe, sw=FakeSldWorks(raise_exc=FakeComError(code)))
        with pytest.raises(SolidWorksBusy):
            editor.open(entry)
        assert launcher.calls == []


def test_busy_from_connector_no_popen(exe, entry):
    def connector():
        raise FakeComError(RPC_E_CALL_REJECTED)

    editor, launcher, _ = make(exe, connector=connector)
    with pytest.raises(SolidWorksBusy):
        editor.open(entry)
    assert launcher.calls == []


def test_busy_via_excepinfo_scode(exe, entry):
    class Exc(Exception):
        pass

    exc = Exc(-2147352567, "Exception occurred.", (0, "SW", "busy", None, 0, RPC_E_CALL_REJECTED), None)
    editor, launcher, _ = make(exe, sw=FakeSldWorks(raise_exc=exc))
    with pytest.raises(SolidWorksBusy):
        editor.open(entry)
    assert launcher.calls == []


def test_other_com_error_is_solidworks_error(exe, entry):
    editor, launcher, _ = make(exe, sw=FakeSldWorks(raise_exc=FakeComError(-2147352567)))
    with pytest.raises(SolidWorksError) as info:
        editor.open(entry)
    assert not isinstance(info.value, SolidWorksBusy)
    assert launcher.calls == []


def test_timeout_and_async_returns_immediately(exe, entry):
    release = threading.Event()
    sw = FakeSldWorks(release=release)
    editor, launcher, _ = make(exe, sw=sw, timeout=0.3)
    got: list = []
    done = threading.Event()
    t0 = time.perf_counter()
    future = editor.open_async(entry, lambda r, e: (got.append((r, e)), done.set()))
    elapsed = time.perf_counter() - t0
    try:
        assert elapsed < 0.1
        assert not future.done()
        assert done.wait(3)
        total = time.perf_counter() - t0
        assert 0.25 <= total < 2.0
        assert got[0][0] is None and isinstance(got[0][1], SolidWorksTimeout)
        assert isinstance(future.exception(), SolidWorksTimeout)
        assert launcher.calls == []
    finally:
        release.set()
    time.sleep(0.2)
    assert len(got) == 1


def test_abandoned_job_finishing_late_does_not_launch_or_call_back_again(exe, entry):
    release = threading.Event()
    sw = FakeSldWorks(release=release)
    editor, launcher, fronted = make(exe, sw=sw, timeout=0.2)
    future, (result, error) = run_async(editor, entry)
    assert isinstance(error, SolidWorksTimeout)
    release.set()
    time.sleep(0.3)
    assert launcher.calls == []
    assert isinstance(future.exception(), SolidWorksTimeout)


def test_slow_connector_timeout_never_calls_loadfile4(exe, entry):
    release = threading.Event()
    sw = FakeSldWorks()

    def connector():
        release.wait(10)
        return sw

    editor, launcher, _ = make(exe, connector=connector, timeout=0.2)
    _, (result, error) = run_async(editor, entry)
    assert isinstance(error, SolidWorksTimeout)
    release.set()
    time.sleep(0.3)
    assert sw.loaded == [] and sw.args == []
    assert launcher.calls == []


def test_on_done_exactly_once_success_and_failure(exe, entry):
    for sw, expect_err in ((FakeSldWorks(), None), (FakeSldWorks(fail_code=3), SolidWorksOpenFailed)):
        editor, _, _ = make(exe, sw=sw)
        _, (result, error) = run_async(editor, entry)
        if expect_err is None:
            assert error is None and result.reused is True
        else:
            assert result is None and isinstance(error, expect_err)


def test_on_done_exactly_once_launch_paths(exe, entry):
    editor, launcher, _ = make(exe, pids=())
    _, (result, error) = run_async(editor, entry)
    assert error is None and result.reused is False

    editor, launcher, _ = make(exe, launcher=FakeLauncher(OSError("denied")), pids=())
    _, (result, error) = run_async(editor, entry)
    assert result is None and isinstance(error, OSError)


def test_reuse_off_always_popen_and_synchronous(exe, entry):
    called = []

    def connector():
        called.append(1)
        return FakeSldWorks()

    editor, launcher, _ = make(exe, reuse=False, connector=connector)
    caller = threading.get_ident()
    seen = []
    future = editor.open_async(entry, lambda r, e: seen.append((r, e, threading.get_ident())))
    assert future.done()
    assert seen == [(EditResult(reused=False), None, caller)]
    assert launcher.calls == [[str(exe), str(entry.path)]]
    assert called == []


def test_default_reuse_is_off(exe, entry):
    launcher = FakeLauncher()
    editor = SolidWorksEditor(exe, launcher, process_probe=lambda n: [1], com_connector=lambda: FakeSldWorks())
    assert editor.reuse_running is False
    editor.open(entry)
    assert len(launcher.calls) == 1


def test_com_work_runs_off_caller_thread(exe, entry):
    sw = FakeSldWorks()
    editor, _, _ = make(exe, sw=sw)
    editor.open(entry)
    assert sw.thread_ids and sw.thread_ids[0] != threading.get_ident()


def test_probe_runs_off_caller_thread(exe, entry):
    seen = []

    def probe(name):
        seen.append(threading.get_ident())
        return []

    launcher = FakeLauncher()
    editor = SolidWorksEditor(exe, launcher, reuse_running=True, process_probe=probe)
    editor.open(entry)
    assert seen and seen[0] != threading.get_ident()
    assert len(launcher.calls) == 1


def test_probe_raising_means_not_running(exe, entry):
    def probe(name):
        raise OSError("x")

    launcher = FakeLauncher()
    editor = SolidWorksEditor(exe, launcher, reuse_running=True, process_probe=probe,
                              com_connector=lambda: FakeSldWorks())
    assert editor.open(entry).reused is False
    assert len(launcher.calls) == 1


def test_launcher_oserror_via_future(exe, entry):
    editor, _, _ = make(exe, launcher=FakeLauncher(OSError("denied")), reuse=False)
    future = editor.open_async(entry)
    assert isinstance(future.exception(), OSError)
    with pytest.raises(OSError):
        editor.open(entry)


def test_missing_file_raises_synchronously(exe, tmp_path):
    editor, launcher, _ = make(exe, sw=FakeSldWorks())
    missing = FileEntry(id="x", name="x", path=tmp_path / "nope.step", kind="file")
    called = []
    with pytest.raises(FileNotFoundError):
        editor.open_async(missing, lambda r, e: called.append(1))
    with pytest.raises(FileNotFoundError):
        editor.open_async(FileEntry(id="x", name="x", path=None, kind="file"))
    time.sleep(0.1)
    assert called == [] and launcher.calls == []


@pytest.mark.parametrize("exe_value", ["", "C:/definitely/missing/SLDWORKS.exe"])
def test_unconfigured_raises_synchronously(exe_value, entry):
    launcher = FakeLauncher()
    editor = SolidWorksEditor(exe_value, launcher, reuse_running=True, process_probe=lambda n: [1],
                              com_connector=lambda: FakeSldWorks())
    called = []
    with pytest.raises(EditorNotConfigured):
        editor.open_async(entry, lambda r, e: called.append(1))
    time.sleep(0.1)
    assert called == [] and launcher.calls == []


def test_works_when_pywin32_blocked(exe, entry, monkeypatch):
    for name in ("pythoncom", "pywintypes", "win32com", "win32com.client", "win32com.client.dynamic"):
        monkeypatch.setitem(sys.modules, name, None)  # None => ImportError on import
    with pytest.raises(SolidWorksNotRunning):
        sw_mod.default_com_connector()
    # process "running" but no pywin32: default connector -> not running -> Popen
    launcher = FakeLauncher()
    editor = SolidWorksEditor(exe, launcher, reuse_running=True, process_probe=lambda n: [5])
    assert editor.open(entry) == EditResult(reused=False)
    assert launcher.calls == [[str(exe), str(entry.path)]]
    # a fake connector still works without pywin32 (plain out-int stand-in)
    sw = FakeSldWorks(fail_code=7)
    editor = SolidWorksEditor(exe, FakeLauncher(), reuse_running=True, process_probe=lambda n: [5],
                              com_connector=lambda: sw)
    with pytest.raises(SolidWorksOpenFailed) as info:
        editor.open(entry)
    assert info.value.error_code == 7
    ok = FakeSldWorks()
    editor = SolidWorksEditor(exe, FakeLauncher(), reuse_running=True, process_probe=lambda n: [5],
                              com_connector=lambda: ok, bring_to_front=lambda h: True)
    assert editor.open(entry).reused is True


def test_module_imports_with_pywin32_blocked_in_fresh_interpreter(project_root):
    code = (
        "import sys\n"
        "for n in ('pythoncom','pywintypes','win32com','win32com.client','win32com.client.dynamic'):\n"
        "    sys.modules[n] = None\n"
        "import pdm_viewer.cad_editor.solidworks as m\n"
        "try:\n"
        "    m.default_com_connector()\n"
        "except m.SolidWorksNotRunning:\n"
        "    print('OK')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=project_root, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "OK", out.stderr


def test_no_qt_in_modules(project_root):
    for rel in ("cad_editor/base.py", "cad_editor/solidworks.py", "cad_editor/__init__.py",
                "printing/base.py", "printing/bambu_studio.py", "printing/__init__.py", "win32_util.py"):
        text = (project_root / "pdm_viewer" / rel).read_text(encoding="utf-8")
        assert "PySide6" not in text and "PyQt" not in text, rel


def test_real_connector_when_solidworks_not_running_takes_not_running_path():
    from pdm_viewer import win32_util

    if win32_util.find_process_ids("SLDWORKS.exe"):
        pytest.skip("SolidWorks is running")
    try:
        import pythoncom
    except ImportError:
        pytest.skip("pywin32 missing")
    pythoncom.CoInitialize()
    try:
        with pytest.raises(SolidWorksNotRunning):
            sw_mod.default_com_connector()
    finally:
        pythoncom.CoUninitialize()
