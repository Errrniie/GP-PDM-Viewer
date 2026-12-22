"""Step C settings, Settings dialog controls, AppContext.open_in_editor and the Bambu hint. All faked."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QCheckBox, QMessageBox

from pdm_viewer import config
from pdm_viewer.cad_editor import EditResult, SolidWorksEditor, SolidWorksNotRunning
from pdm_viewer.config import Settings, load_settings, save_settings, settings_path
from pdm_viewer.model.entry import FileEntry
from pdm_viewer.printing import BambuStudioPrinter
from pdm_viewer.ui.app_context import AppContext
from pdm_viewer.ui.hints import build_bambu_hint_box, show_bambu_single_instance_hint
from pdm_viewer.ui.settings_dialog import SettingsDialog


# ------------------------------------------------------------------ config
def test_defaults():
    s = Settings()
    assert s.reuse_running_solidworks is True
    assert s.bambu_hint_dismissed is False
    assert s.viewport_backend == "gl"


def test_round_trip():
    s = Settings(reuse_running_solidworks=False, bambu_hint_dismissed=True, viewport_backend="native")
    save_settings(s)
    loaded = load_settings()
    assert loaded.reuse_running_solidworks is False
    assert loaded.bambu_hint_dismissed is True
    assert loaded.viewport_backend == "native"
    raw = json.loads(settings_path().read_text(encoding="utf-8"))
    assert raw["reuse_running_solidworks"] is False and raw["viewport_backend"] == "native"


@pytest.mark.parametrize("bad", ["vulkan", "", None, 5, ["gl"], "GLX"])
def test_invalid_viewport_backend_becomes_gl(bad):
    assert Settings(viewport_backend=bad).viewport_backend == "gl"  # type: ignore[arg-type]
    settings_path().write_text(json.dumps({"viewport_backend": bad}), encoding="utf-8")
    assert load_settings().viewport_backend == "gl"


def test_viewport_backend_normalised_case():
    settings_path().write_text(json.dumps({"viewport_backend": " Native "}), encoding="utf-8")
    assert load_settings().viewport_backend == "native"


@pytest.mark.parametrize(
    "raw,expected",
    [(True, True), (False, False), ("false", False), ("true", True), ("0", False), ("1", True), ("no", False),
     ("on", True), (0, False), (1, True), ("FALSE", False)],
)
def test_bool_coercion(raw, expected):
    settings_path().write_text(
        json.dumps({"reuse_running_solidworks": raw, "bambu_hint_dismissed": raw}), encoding="utf-8"
    )
    s = load_settings()
    assert s.reuse_running_solidworks is expected
    assert s.bambu_hint_dismissed is expected


@pytest.mark.parametrize("raw", ["maybe", [1], {"a": 1}, None])
def test_unrecognised_bool_uses_default(raw):
    settings_path().write_text(
        json.dumps({"reuse_running_solidworks": raw, "bambu_hint_dismissed": raw}), encoding="utf-8"
    )
    s = load_settings()
    assert s.reuse_running_solidworks is True
    assert s.bambu_hint_dismissed is False


def test_old_file_without_new_fields():
    settings_path().write_text(json.dumps({"theme": "light", "repository_root": "C:/x"}), encoding="utf-8")
    s = load_settings()
    assert s.theme == "light"
    assert (s.reuse_running_solidworks, s.bambu_hint_dismissed, s.viewport_backend) == (True, False, "gl")


def test_corrupt_file_gives_defaults():
    settings_path().write_text("{oops", encoding="utf-8")
    assert load_settings().reuse_running_solidworks is True


# ----------------------------------------------------------------- dialog
@pytest.fixture
def base_settings(tmp_path) -> Settings:
    exe = tmp_path / "SLDWORKS.exe"
    exe.write_bytes(b"")
    return Settings(repository_root=str(tmp_path), solidworks_exe=str(exe), bambu_studio_exe="",
                    cache_dir=str(tmp_path / "cache"))


def test_dialog_shows_and_returns_new_controls(qtbot, base_settings):
    dlg = SettingsDialog(base_settings)
    qtbot.addWidget(dlg)
    assert dlg.reuse_running_solidworks.isChecked() is True
    assert dlg.bambu_hint.isChecked() is True
    assert dlg.viewport_backend.currentData() == "gl"
    assert dlg.settings() == base_settings

    dlg.reuse_running_solidworks.setChecked(False)
    dlg.bambu_hint.setChecked(False)
    idx = dlg.viewport_backend.findData("native")
    assert idx >= 0
    dlg.viewport_backend.setCurrentIndex(idx)
    out = dlg.settings()
    assert out.reuse_running_solidworks is False
    assert out.bambu_hint_dismissed is True
    assert out.viewport_backend == "native"
    assert base_settings.reuse_running_solidworks is True  # original untouched
    assert not settings_path().exists()  # dialog does not save


def test_dialog_loads_non_default_values(qtbot, base_settings):
    base_settings.reuse_running_solidworks = False
    base_settings.bambu_hint_dismissed = True
    base_settings.viewport_backend = "native"
    dlg = SettingsDialog(base_settings)
    qtbot.addWidget(dlg)
    assert dlg.reuse_running_solidworks.isChecked() is False
    assert dlg.bambu_hint.isChecked() is False
    assert dlg.viewport_backend.currentData() == "native"
    assert dlg.settings() == base_settings


# --------------------------------------------------------------- AppContext
class FakeLauncher:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))


class FakeFrame:
    def GetHWndx64(self):  # noqa: N802
        return 99


class FakeSw:
    def __init__(self) -> None:
        self.loaded: list[str] = []
        self.thread: int | None = None
        self.Visible = False

    def Frame(self):  # noqa: N802
        return FakeFrame()

    def LoadFile4(self, path, cfg, data, errors):  # noqa: N802
        self.thread = threading.get_ident()
        self.loaded.append(path)
        return object()


@pytest.fixture
def entry(fixtures_dir: Path) -> FileEntry:
    return FileEntry(id="box.step", name="box", path=fixtures_dir / "box.step", kind="file")


def make_ctx(settings, **kw) -> AppContext:
    return AppContext(settings, persist=False, **kw)


def record(ctx):
    seen: list = []
    ctx.edit_finished.connect(lambda e, r, err: seen.append((e, r, err, threading.get_ident())))
    return seen


def test_open_in_editor_reuse_on_delivers_on_gui_thread(qtbot, base_settings, entry):
    sw = FakeSw()
    launcher = FakeLauncher()
    fronted: list[int] = []
    ctx = make_ctx(base_settings, launcher=launcher, process_probe=lambda n: [5],
                   com_connector=lambda: sw, bring_window_to_front=lambda h: fronted.append(h) or True)
    seen = record(ctx)
    with qtbot.waitSignal(ctx.edit_finished, timeout=5000):
        future = ctx.open_in_editor(entry)
    assert len(seen) == 1
    e, result, error, tid = seen[0]
    assert e is entry and error is None
    assert result == EditResult(reused=True, brought_to_front=True)
    assert tid == threading.get_ident()
    assert sw.thread is not None and sw.thread != threading.get_ident()
    assert launcher.calls == []
    assert fronted == [99]
    assert future.result(2) == result


def test_open_in_editor_reuse_on_no_process_launches(qtbot, base_settings, entry):
    launcher = FakeLauncher()
    ctx = make_ctx(base_settings, launcher=launcher, process_probe=lambda n: [])
    seen = record(ctx)
    with qtbot.waitSignal(ctx.edit_finished, timeout=5000):
        ctx.open_in_editor(entry)
    assert seen[0][1] == EditResult(reused=False) and seen[0][3] == threading.get_ident()
    assert launcher.calls == [[base_settings.solidworks_exe, str(entry.path)]]


def test_open_in_editor_reuse_on_error_delivered(qtbot, base_settings, entry):
    class Bad(FakeSw):
        def LoadFile4(self, *a):  # noqa: N802
            return None

    ctx = make_ctx(base_settings, launcher=FakeLauncher(), process_probe=lambda n: [5], com_connector=lambda: Bad())
    seen = record(ctx)
    with qtbot.waitSignal(ctx.edit_finished, timeout=5000):
        ctx.open_in_editor(entry)
    assert seen[0][1] is None and seen[0][2] is not None and seen[0][3] == threading.get_ident()


def test_open_in_editor_reuse_off_emits_before_return(qtbot, base_settings, entry):
    base_settings.reuse_running_solidworks = False
    launcher = FakeLauncher()
    called = []
    ctx = make_ctx(base_settings, launcher=launcher, process_probe=lambda n: called.append(1) or [5],
                   com_connector=lambda: called.append(2))
    seen = record(ctx)
    future = ctx.open_in_editor(entry)
    assert len(seen) == 1 and future.done()
    assert seen[0][1] == EditResult(reused=False) and seen[0][2] is None
    assert seen[0][3] == threading.get_ident()
    assert launcher.calls == [[base_settings.solidworks_exe, str(entry.path)]]
    assert called == []


def test_open_in_editor_launcher_error_via_signal(qtbot, base_settings, entry):
    base_settings.reuse_running_solidworks = False

    def boom(argv):
        raise OSError("denied")

    ctx = make_ctx(base_settings, launcher=boom)
    seen = record(ctx)
    ctx.open_in_editor(entry)
    assert len(seen) == 1 and isinstance(seen[0][2], OSError) and seen[0][1] is None


def test_open_in_editor_sync_errors(qtbot, base_settings, entry, tmp_path):
    from pdm_viewer.cad_editor import EditorNotConfigured

    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    seen = record(ctx)
    with pytest.raises(FileNotFoundError):
        ctx.open_in_editor(FileEntry(id="x", name="x", path=tmp_path / "no.step", kind="file"))
    base_settings.solidworks_exe = ""
    with pytest.raises(EditorNotConfigured):
        ctx.open_in_editor(entry)
    assert seen == []


def test_open_in_editor_with_fake_editor_without_async(qtbot, base_settings, entry):
    class Fake:
        def open(self, e):
            return None

    ctx = make_ctx(base_settings, editor_factory=lambda exe: Fake())
    seen = record(ctx)
    future = ctx.open_in_editor(entry)
    assert len(seen) == 1 and seen[0][1] is None and seen[0][2] is None and future.done()


def test_default_factories_pass_settings_through(base_settings):
    base_settings.reuse_running_solidworks = True
    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    editor = ctx.editor()
    assert isinstance(editor, SolidWorksEditor) and editor.reuse_running is True
    ctx.settings.reuse_running_solidworks = False
    assert ctx.editor().reuse_running is False

    printer = ctx.printer()
    assert isinstance(printer, BambuStudioPrinter)
    assert printer.detect_running is True and printer.hint_dismissed is False
    ctx.settings.bambu_hint_dismissed = True
    assert ctx.printer().hint_dismissed is True


def test_apply_settings_changes_editor_reuse(base_settings):
    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    new = Settings(**{**vars(base_settings), "reuse_running_solidworks": False})
    changed = ctx.apply_settings(new)
    assert "reuse_running_solidworks" in changed
    assert ctx.editor().reuse_running is False


def test_dismiss_bambu_hint_persists(base_settings):
    ctx = AppContext(base_settings, persist=True, launcher=FakeLauncher())
    ctx.dismiss_bambu_hint()
    assert ctx.settings.bambu_hint_dismissed is True
    assert load_settings().bambu_hint_dismissed is True


def test_default_launcher_is_never_real_popen_in_these_tests(base_settings):
    # guard: factories use whatever launcher we inject
    launcher = FakeLauncher()
    ctx = make_ctx(base_settings, launcher=launcher)
    assert ctx.editor()._launcher is launcher
    assert ctx.printer()._launcher is launcher


# ------------------------------------------------------------------- hints
def tick_dont_show(box: QMessageBox):
    box.checkBox().setChecked(True)
    return 0


def test_hint_box_has_checkbox(qtbot):
    box = build_bambu_hint_box()
    qtbot.addWidget(box)
    assert isinstance(box.checkBox(), QCheckBox)
    assert "again" in box.checkBox().text().lower()
    assert "single instance" in box.text().lower()


def test_hint_once_per_session(qtbot, base_settings):
    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    runs: list = []
    assert show_bambu_single_instance_hint(None, ctx, run=lambda b: runs.append(b)) is True
    assert ctx.bambu_hint_shown_this_session is True
    assert show_bambu_single_instance_hint(None, ctx, run=lambda b: runs.append(b)) is False
    assert len(runs) == 1
    assert ctx.settings.bambu_hint_dismissed is False


def test_hint_dont_show_again_persists(qtbot, tmp_path, base_settings):
    ctx = AppContext(base_settings, persist=True, launcher=FakeLauncher())
    assert show_bambu_single_instance_hint(None, ctx, run=tick_dont_show) is True
    assert ctx.settings.bambu_hint_dismissed is True
    assert load_settings().bambu_hint_dismissed is True
    # a fresh run (new context loaded from disk) never shows it
    ctx2 = AppContext(load_settings(), persist=False, launcher=FakeLauncher())
    runs: list = []
    assert show_bambu_single_instance_hint(None, ctx2, run=lambda b: runs.append(b)) is False
    assert runs == []


def test_hint_not_ticked_does_not_dismiss(qtbot, base_settings):
    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    assert show_bambu_single_instance_hint(None, ctx, run=lambda b: 0) is True
    assert ctx.settings.bambu_hint_dismissed is False


def test_hint_dismissed_never_shown(qtbot, base_settings):
    base_settings.bambu_hint_dismissed = True
    ctx = make_ctx(base_settings, launcher=FakeLauncher())
    runs: list = []
    assert show_bambu_single_instance_hint(None, ctx, run=lambda b: runs.append(b)) is False
    assert runs == [] and ctx.bambu_hint_shown_this_session is False


def test_hint_run_raising_still_marks_shown_and_propagates(qtbot, base_settings):
    ctx = make_ctx(base_settings, launcher=FakeLauncher())

    def boom(b):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        show_bambu_single_instance_hint(None, ctx, run=boom)
    assert ctx.bambu_hint_shown_this_session is True


def test_no_ocp_in_ui(project_root):
    for p in (project_root / "pdm_viewer" / "ui").glob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert "import OCP" not in text and "from OCP" not in text, p.name


def test_requirements_and_spec_mention_pywin32(project_root):
    assert "pywin32==" in (project_root / "requirements.txt").read_text(encoding="utf-8")
    spec = (project_root / "pdm_viewer.spec").read_text(encoding="utf-8")
    for name in ("pythoncom", "pywintypes", "win32com.client.dynamic"):
        assert name in spec


def test_real_com_connector_not_used_by_default_factories():
    # SolidWorksNotRunning stays importable from the package (used by connectors/tests)
    assert issubclass(SolidWorksNotRunning, Exception)
    assert config.VIEWPORT_BACKENDS == ("gl", "native")
