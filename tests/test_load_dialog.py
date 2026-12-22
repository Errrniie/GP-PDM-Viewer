"""Loading pop-up (plan v2 item 6): LoadDialog unit tests and MainWindow integration."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QObject, QSettings, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

import pdm_viewer.ui.load_worker as load_worker_module
from pdm_viewer.model.loader import load_step as real_load_step
from pdm_viewer.ui import load_dialog as ld
from pdm_viewer.ui import theme
from pdm_viewer.ui.load_dialog import LoadDialog, format_elapsed, is_busy_value
from pdm_viewer.ui.main_window import MainWindow

PLAN = [
    (1, "Reading file"),
    (5, "Reading STEP file"),
    (30, "Transferring geometry"),
    (50, "Building assembly tree"),
    (70, "Meshing part 1 of 2"),
    (100, "Done"),
]


# ------------------------------------------------------------------ helpers
class ShowSpy(QObject):
    """Counts the real Show / Hide events a widget receives."""

    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.shows = 0
        self.hides = 0
        widget.installEventFilter(self)

    def eventFilter(self, obj, event):  # noqa: N802
        if event.type() == QEvent.Type.Show:
            self.shows += 1
        elif event.type() == QEvent.Type.Hide:
            self.hides += 1
        return False


class Stepper:
    """A fake ``load_step`` that reports each plan step and then waits until the test releases it."""

    def __init__(self, result=None, error: Exception | None = None, plan=PLAN) -> None:
        self.plan = list(plan)
        self.result = result
        self.error = error
        self.sem = threading.Semaphore(0)
        self.reached: list[int] = []
        self.aborted = False
        self.cache_seen = "unset"

    def __call__(self, path, progress=None, cache=None, **kwargs):
        self.cache_seen = cache
        for value, text in self.plan:
            if progress is not None:
                progress(value, text)
            self.reached.append(value)
            self.sem.acquire(timeout=20)
            if self.aborted:
                break
        if self.error is not None:
            raise self.error
        return self.result

    def release(self, count: int = 1) -> None:
        for _ in range(count):
            self.sem.release()

    def finish(self) -> None:
        self.release(len(self.plan))

    def abort(self) -> None:
        self.aborted = True
        self.sem.release(len(self.plan) + 5)


class Env:
    def __init__(self, window: MainWindow, loaders: dict[str, Stepper], boxes: list[str], model) -> None:
        self.window = window
        self.loaders = loaders
        self.boxes = boxes
        self.model = model
        self.spy = ShowSpy(window.load_dialog)

    @property
    def dialog(self) -> LoadDialog:
        return self.window.load_dialog

    def add(self, name: str, *, error: Exception | None = None, plan=PLAN) -> Stepper:
        stepper = Stepper(result=None if error else self.model, error=error, plan=plan)
        self.loaders[name] = stepper
        return stepper

    def open(self, name: str) -> Path:
        path = Path(self.window.settings.fileName()).parent / name
        path.write_text("ISO-10303-21;", encoding="utf-8")
        self.window.open_file(path)
        return path


@pytest.fixture(scope="module")
def box_model():
    return real_load_step(Path(__file__).parent / "fixtures" / "box.step")


@pytest.fixture
def env(qtbot, tmp_path, monkeypatch, box_model):
    loaders: dict[str, Stepper] = {}
    boxes: list[str] = []

    def fake_load_step(path, progress=None, cache=None, **kwargs):
        return loaders[Path(path).name](path, progress, cache, **kwargs)

    monkeypatch.setattr(load_worker_module, "load_step", fake_load_step)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args, **kwargs: boxes.append(str(args[2])))
    settings = QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings=settings)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    window.load_dialog.show_delay_ms = 40
    window.load_dialog.failure_ms = 150
    environment = Env(window, loaders, boxes, box_model)
    yield environment
    for stepper in loaders.values():  # never leave a worker blocked: closing waits for it
        stepper.abort()
    if shiboken6.isValid(window):
        window.show_error_dialogs = False  # a late 'failed' signal must never open a real modal box
        window.wait_for_workers(20000)
    for _ in range(5):  # deliver queued worker signals while QMessageBox.critical is still patched
        QApplication.processEvents()
        QTest.qWait(20)
    if shiboken6.isValid(window):
        window.close()
        window.wait_for_workers(20000)


def _visible(env: Env, qtbot) -> None:
    qtbot.waitUntil(env.dialog.isVisible, timeout=5000)


def _await_value(env: Env, qtbot, value: int) -> None:
    qtbot.waitUntil(lambda: env.dialog.value == value, timeout=5000)


# ------------------------------------------------------------------ pure helpers
def test_constants():
    assert ld.SHOW_DELAY_MS == 250
    assert ld.FAILURE_DISPLAY_MS == 2000
    assert ld.BUSY_FROM == 5
    assert ld.BUSY_UNTIL == 50


@pytest.mark.parametrize(
    ("value", "busy"),
    [(-1, False), (0, False), (1, False), (4, False), (5, True), (6, True), (30, True), (49, True),
     (50, False), (51, False), (97, False), (100, False)],
)
def test_is_busy_value(value, busy):
    assert is_busy_value(value) is busy


@pytest.mark.parametrize(
    ("msecs", "text"),
    [(0, "0.0 s"), (-5, "0.0 s"), (400, "0.4 s"), (1500, "1.5 s"), (9000, "9.0 s"), (10000, "10 s"),
     (12345, "12 s"), (59999, "59 s"), (60000, "1:00"), (65000, "1:05"), (125000, "2:05"),
     (3600000, "60:00")],
)
def test_format_elapsed(msecs, text):
    assert format_elapsed(msecs) == text


# ------------------------------------------------------------------ LoadDialog on its own
@pytest.fixture
def anchor(qtbot):
    widget = QWidget()
    widget.resize(600, 400)
    qtbot.addWidget(widget)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def _dialog(qtbot, anchor, delay=30, failure=120) -> LoadDialog:
    dialog = LoadDialog(anchor, anchor=anchor, show_delay_ms=delay, failure_ms=failure)
    qtbot.addWidget(dialog)
    return dialog


def test_dialog_defaults(qtbot, anchor):
    dialog = LoadDialog(anchor, anchor=anchor)
    qtbot.addWidget(dialog)
    assert dialog.show_delay_ms == ld.SHOW_DELAY_MS
    assert dialog.failure_ms == ld.FAILURE_DISPLAY_MS
    assert not dialog.isVisible() and not dialog.is_active and not dialog.failed
    assert not dialog.isModal()


def test_dialog_not_shown_until_delay(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, delay=300)
    started = time.monotonic()
    dialog.start("a.step")
    assert dialog.is_active and dialog.show_timer.isActive()
    assert not dialog.isVisible()
    assert dialog.title_label.text() == "Loading a.step"
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    assert time.monotonic() - started >= 0.25
    assert dialog.tick_timer.isActive()


def test_dialog_finish_before_delay_never_appears(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, delay=100)
    spy = ShowSpy(dialog)
    dialog.start("a.step")
    dialog.finish()
    assert not dialog.show_timer.isActive() and not dialog.is_active
    qtbot.wait(250)
    assert spy.shows == 0 and not dialog.isVisible()


def test_dialog_progress_ignored_when_inactive(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.set_progress(60, "late")
    assert dialog.value == 0 and dialog.step_text == ""
    dialog.start("a.step")
    dialog.set_progress(60, "meshing")
    assert dialog.value == 60 and dialog.step_text == "meshing"
    dialog.finish()
    dialog.set_progress(90, "stale")
    assert dialog.value == 60


def test_dialog_values_and_busy(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    for value, busy in [(1, False), (5, True), (30, True), (49, True), (50, False), (70, False), (100, False)]:
        dialog.set_progress(value, f"step {value}")
        assert dialog.is_busy is busy
        assert dialog.percent_label.text() == f"{value} %"
        assert dialog.step_label.text() == f"step {value}"
        if busy:
            assert dialog.progress_bar.minimum() == 0 and dialog.progress_bar.maximum() == 0
        else:
            assert dialog.progress_bar.maximum() == 100 and dialog.progress_bar.value() == value


def test_dialog_values_clamped(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    dialog.set_progress(250, "x")
    assert dialog.progress_bar.value() == 100 and dialog.percent_label.text() == "100 %"
    dialog.set_progress(-4, "x")
    assert dialog.progress_bar.value() == 0 and dialog.percent_label.text() == "0 %"


def test_dialog_start_resets_everything(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    dialog.set_progress(40, "busy")
    dialog.user_hide()
    assert dialog.hidden_by_user
    dialog.start("b.step")
    assert dialog.value == 0 and dialog.step_text == "" and not dialog.hidden_by_user and not dialog.failed
    assert dialog.file_name == "b.step" and dialog.title_label.text() == "Loading b.step"
    assert dialog.percent_label.text() == "0 %" and not dialog.is_busy
    assert dialog.is_active


def test_dialog_start_while_visible_keeps_showing(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    spy = ShowSpy(dialog)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.set_progress(70, "meshing")
    dialog.start("b.step")
    assert dialog.isVisible() and spy.hides == 0
    assert dialog.value == 0 and dialog.title_label.text() == "Loading b.step"
    assert not dialog.show_timer.isActive()


def test_dialog_user_hide_and_esc_and_close(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    requested: list[bool] = []
    dialog.hide_requested.connect(lambda: requested.append(True))
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.hide_button.click()
    assert not dialog.isVisible() and dialog.hidden_by_user and dialog.is_active and requested == [True]
    dialog.set_progress(60, "still tracked")
    assert dialog.value == 60
    # Esc
    dialog.start("b.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    QApplication.sendEvent(
        dialog, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    )
    assert not dialog.isVisible() and dialog.hidden_by_user and dialog.is_active
    # window close button / Alt+F4 behaves like Hide
    dialog.start("c.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.close()
    assert not dialog.isVisible() and dialog.hidden_by_user and dialog.is_active
    # QDialog.reject (Esc mapping) too
    dialog.start("d.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.reject()
    assert not dialog.isVisible() and dialog.hidden_by_user


def test_dialog_hidden_does_not_reappear_on_progress(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, delay=30)
    spy = ShowSpy(dialog)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.user_hide()
    for value in (30, 50, 70, 100):
        dialog.set_progress(value, "x")
        qtbot.wait(20)
    assert spy.shows == 1 and not dialog.isVisible()


def test_dialog_hide_before_delay_cancels_show(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, delay=100)
    spy = ShowSpy(dialog)
    dialog.start("a.step")
    dialog.user_hide()
    qtbot.wait(250)
    assert spy.shows == 0 and dialog.hidden_by_user


def test_dialog_fail_not_visible_returns_false(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, delay=500)
    dialog.start("a.step")
    assert dialog.fail("boom") is False
    assert not dialog.isVisible() and not dialog.failed and not dialog.is_active
    assert not dialog.show_timer.isActive()


def test_dialog_fail_hidden_by_user_returns_false(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.user_hide()
    assert dialog.fail("boom") is False and not dialog.isVisible()


def test_dialog_fail_visible_shows_error_then_closes(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, failure=150)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.set_progress(30, "x")
    assert dialog.fail("Could not read a.step") is True
    assert dialog.failed and dialog.isVisible() and not dialog.is_active
    assert dialog.close_timer.isActive() and not dialog.tick_timer.isActive()
    assert dialog.error_label.isVisible() and dialog.error_label.text() == "Could not read a.step"
    assert not dialog.progress_bar.isVisible() and not dialog.percent_label.isVisible()
    assert not dialog.step_label.isVisible()
    assert "Could not load a.step" in dialog.title_label.text()
    assert dialog.hide_button.text() == "Close"
    qtbot.waitUntil(lambda: not dialog.isVisible(), timeout=3000)
    # next load starts clean
    dialog.start("b.step")
    assert not dialog.failed and not dialog.error_label.isVisible() and dialog.hide_button.text() == "Hide"
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    assert dialog.progress_bar.isVisible() and dialog.percent_label.isVisible()
    assert not dialog.error_label.isVisible()


def test_dialog_start_cancels_pending_failure_close(qtbot, anchor):
    dialog = _dialog(qtbot, anchor, failure=400)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.fail("boom")
    dialog.start("b.step")  # a new load right after a failure
    assert not dialog.close_timer.isActive()
    qtbot.wait(600)
    assert dialog.isVisible()  # the old failure timer must not close the new load's dialog
    dialog.finish()


def test_dialog_cancel_and_finish(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    dialog.finish()
    assert not dialog.isVisible() and not dialog.is_active and not dialog.tick_timer.isActive()
    dialog.start("b.step")
    dialog.cancel()
    assert not dialog.is_active and not dialog.show_timer.isActive()
    qtbot.wait(100)
    assert not dialog.isVisible()


def test_dialog_elapsed_text_ticks(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    first = dialog.elapsed_label.text()
    assert first.startswith("Elapsed ")
    qtbot.waitUntil(lambda: dialog.elapsed_label.text() != first, timeout=3000)
    assert dialog.elapsed_ms() > 0
    dialog.finish()


def test_dialog_is_centred_over_anchor(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    dialog.start("a.step")
    qtbot.waitUntil(dialog.isVisible, timeout=5000)
    anchor_centre = anchor.mapToGlobal(anchor.rect().center())
    dialog_centre = dialog.geometry().center()
    assert abs(anchor_centre.x() - dialog_centre.x()) <= 3
    assert abs(anchor_centre.y() - dialog_centre.y()) <= 3
    assert dialog.width() == ld.DIALOG_WIDTH


def test_dialog_flags_not_modal_no_focus(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    assert dialog.windowModality() == Qt.WindowModality.NonModal
    assert dialog.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert dialog.windowFlags() & Qt.WindowType.Tool
    assert dialog.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)


def test_dialog_style_follows_theme(qtbot, anchor):
    dialog = _dialog(qtbot, anchor)
    app = QApplication.instance()
    theme.apply_theme(app, "dark")
    dialog.refresh_style()
    dark_css = dialog.styleSheet()
    theme.apply_theme(app, "light")
    dialog.refresh_style()
    light_css = dialog.styleSheet()
    assert dark_css != light_css
    assert theme.colors("light").panel in light_css and theme.colors("dark").panel in dark_css
    assert ld.ERROR_COLORS["light"] in light_css and ld.ERROR_COLORS["dark"] in dark_css
    theme.apply_theme(app, "dark")


# ------------------------------------------------------------------ MainWindow integration
def test_enabled_flags(qtbot, env):
    w = env.window
    assert w.show_load_dialog is True and w.show_error_dialogs is True and w.load_dialog_enabled()
    w.show_load_dialog = False
    assert not w.load_dialog_enabled()
    w.show_load_dialog = True
    w.show_error_dialogs = False
    assert not w.load_dialog_enabled()
    assert w.load_dialog.anchor is w.viewport


def test_fast_load_never_shows_dialog(qtbot, env):
    env.dialog.show_delay_ms = 3000
    env.add("fast.step", plan=[(1, "a"), (100, "done")]).release(2)
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        env.open("fast.step")
    assert env.spy.shows == 0 and not env.dialog.isVisible()
    assert not env.dialog.show_timer.isActive() and not env.dialog.is_active
    qtbot.wait(100)
    assert env.spy.shows == 0
    assert env.boxes == []


def test_real_cached_load_never_shows_dialog_at_default_delay(qtbot, env, fixtures_dir, monkeypatch):
    monkeypatch.setattr(load_worker_module, "load_step", real_load_step)
    env.dialog.show_delay_ms = ld.SHOW_DELAY_MS
    with qtbot.waitSignal(env.window.model_loaded, timeout=30000):
        env.window.open_file(fixtures_dir / "box.step")  # warms the cache (may or may not show)
    env.spy.shows = 0
    started = time.monotonic()
    with qtbot.waitSignal(env.window.model_loaded, timeout=30000):
        env.window.open_file(fixtures_dir / "box.step")
    if time.monotonic() - started < 0.2:  # only meaningful when the machine was not stalled
        assert env.spy.shows == 0
    assert not env.dialog.isVisible()


def test_slow_load_shows_after_delay_and_follows_progress(qtbot, env):
    env.dialog.show_delay_ms = 300
    stepper = env.add("slow.step")
    started = time.monotonic()
    env.open("slow.step")
    assert env.dialog.is_active and env.dialog.file_name == "slow.step"
    assert not env.dialog.isVisible()  # not yet: the delay has not passed
    _visible(env, qtbot)
    assert time.monotonic() - started >= 0.25
    assert env.dialog.title_label.text() == "Loading slow.step"
    _await_value(env, qtbot, 1)
    assert env.dialog.percent_label.text() == "1 %" and not env.dialog.is_busy
    assert env.dialog.step_label.text() == "Reading file"
    assert env.window.status_label.text() == "Reading file"
    expectations = {
        5: ("Reading STEP file", True),
        30: ("Transferring geometry", True),
        50: ("Building assembly tree", False),
        70: ("Meshing part 1 of 2", False),
        100: ("Done", False),
    }
    for value, (text, busy) in expectations.items():
        stepper.release()
        _await_value(env, qtbot, value)
        assert env.dialog.step_label.text() == text
        assert env.dialog.percent_label.text() == f"{value} %"
        assert env.dialog.is_busy is busy
        if busy:
            assert env.dialog.progress_bar.maximum() == 0
        else:
            assert env.dialog.progress_bar.maximum() == 100 and env.dialog.progress_bar.value() == value
        assert env.window.progress_bar.value() == value  # status-bar bar keeps working too
    assert env.dialog.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.release()
    assert not env.dialog.isVisible()
    assert not env.dialog.is_active and not env.dialog.tick_timer.isActive()
    assert env.boxes == []
    assert env.window.current_model is env.model


def test_dialog_is_centred_over_viewport(qtbot, env):
    env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    vp = env.window.viewport
    centre = vp.mapToGlobal(vp.rect().center())
    got = env.dialog.geometry().center()
    assert abs(centre.x() - got.x()) <= 3 and abs(centre.y() - got.y()) <= 3


def test_hide_keeps_load_running_and_completes(qtbot, env):
    stepper = env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    _await_value(env, qtbot, 1)
    env.dialog.hide_button.click()
    assert not env.dialog.isVisible() and env.dialog.hidden_by_user
    assert env.window.is_loading()
    for value in (5, 30, 50, 70, 100):
        stepper.release()
        _await_value(env, qtbot, value)  # a hidden dialog still tracks the load
    assert env.spy.shows == 1 and not env.dialog.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.release()
    assert env.window.current_model is env.model
    assert env.spy.shows == 1  # stayed hidden for that whole load
    assert not env.window.is_loading()


def test_hidden_dialog_reappears_on_next_load(qtbot, env):
    first = env.add("one.step")
    env.open("one.step")
    _visible(env, qtbot)
    env.dialog.hide_button.click()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        first.finish()
    assert env.spy.shows == 1
    second = env.add("two.step")
    env.open("two.step")
    assert not env.dialog.hidden_by_user
    qtbot.waitUntil(lambda: env.spy.shows == 2, timeout=5000)
    assert env.dialog.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        second.finish()
    assert not env.dialog.isVisible()


def test_esc_on_dialog_hides_but_load_continues(qtbot, env):
    stepper = env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    # The pop-up never takes focus and the main window owns an Esc shortcut (clear selection) that
    # swallows a posted Esc, so call the dialog's own key handler directly.
    env.dialog.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    qtbot.waitUntil(lambda: not env.dialog.isVisible(), timeout=2000)
    assert env.dialog.hidden_by_user
    assert env.window.is_loading()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()


def test_failure_while_visible_shows_error_in_dialog_then_closes(qtbot, env):
    stepper = env.add("bad.step", error=ValueError("Cannot read bad.step: nonsense"))
    env.open("bad.step")
    _visible(env, qtbot)
    stepper.release()
    _await_value(env, qtbot, 5)
    with qtbot.waitSignal(env.window.load_failed, timeout=20000) as blocker:
        stepper.finish()
    assert blocker.args == ["Cannot read bad.step: nonsense"]
    assert env.boxes == []  # no critical box: the dialog carries the error
    assert env.dialog.failed and env.dialog.isVisible()
    assert env.dialog.error_label.text() == "Cannot read bad.step: nonsense"
    assert "Error" in env.window.status_label.text()
    assert env.window.current_model is None and not env.window.is_loading()
    qtbot.waitUntil(lambda: not env.dialog.isVisible(), timeout=5000)
    assert env.boxes == []


def test_failure_before_dialog_appears_uses_critical_box(qtbot, env):
    env.dialog.show_delay_ms = 5000
    stepper = env.add("bad.step", error=ValueError("Cannot read bad.step: nonsense"))
    env.open("bad.step")
    with qtbot.waitSignal(env.window.load_failed, timeout=20000):
        stepper.finish()
    assert env.boxes == ["Cannot read bad.step: nonsense"]
    assert env.spy.shows == 0 and not env.dialog.isVisible() and not env.dialog.show_timer.isActive()


def test_failure_after_user_hid_dialog_uses_critical_box(qtbot, env):
    stepper = env.add("bad.step", error=ValueError("Cannot read bad.step: nonsense"))
    env.open("bad.step")
    _visible(env, qtbot)
    env.dialog.hide_button.click()
    with qtbot.waitSignal(env.window.load_failed, timeout=20000):
        stepper.finish()
    assert env.boxes == ["Cannot read bad.step: nonsense"]
    assert env.spy.shows == 1 and not env.dialog.isVisible()


def test_unexpected_exception_is_reported(qtbot, env):
    env.dialog.show_delay_ms = 5000
    stepper = env.add("odd.step", error=RuntimeError("kernel exploded"))
    env.open("odd.step")
    with qtbot.waitSignal(env.window.load_failed, timeout=20000) as blocker:
        stepper.finish()
    assert "RuntimeError" in blocker.args[0] and "kernel exploded" in blocker.args[0]
    assert len(env.boxes) == 1


def test_real_bad_file_fast_failure_uses_box(qtbot, env, tmp_path, monkeypatch):
    monkeypatch.setattr(load_worker_module, "load_step", real_load_step)
    env.dialog.show_delay_ms = 5000
    bad = tmp_path / "broken.step"
    bad.write_text("garbage", encoding="utf-8")
    with qtbot.waitSignal(env.window.load_failed, timeout=30000):
        env.window.open_file(bad)
    assert len(env.boxes) == 1 and "broken.step" in env.boxes[0]
    assert env.spy.shows == 0


def test_dialog_usable_again_after_failure(qtbot, env):
    bad = env.add("bad.step", error=ValueError("nope"))
    env.open("bad.step")
    _visible(env, qtbot)
    with qtbot.waitSignal(env.window.load_failed, timeout=20000):
        bad.finish()
    good = env.add("good.step")
    env.open("good.step")  # immediately, while the error may still be on screen
    qtbot.wait(400)  # longer than failure_ms: the old close timer must not hide the new load
    assert env.dialog.isVisible() and not env.dialog.failed
    assert env.dialog.title_label.text() == "Loading good.step"
    assert env.dialog.progress_bar.isVisible() and not env.dialog.error_label.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        good.finish()
    assert not env.dialog.isVisible()


def test_superseded_load_cannot_drive_or_close_newer_dialog(qtbot, env):
    a = env.add("a.step")
    b = env.add("b.step")
    env.open("a.step")
    _visible(env, qtbot)
    _await_value(env, qtbot, 1)
    a.release()
    _await_value(env, qtbot, 5)
    env.open("b.step")  # supersedes A while A is still running
    assert env.dialog.isVisible() and env.dialog.file_name == "b.step" and env.dialog.value == 0
    qtbot.waitUntil(lambda: b.reached[:1] == [1], timeout=5000)
    _await_value(env, qtbot, 1)
    # A races ahead and finishes completely: the dialog must not follow it or close.
    a.finish()
    qtbot.waitUntil(lambda: a.reached[-1] == 100 and not env.window._old_workers[0].is_running()
                    if env.window._old_workers else True, timeout=20000)
    qtbot.wait(150)
    assert env.dialog.file_name == "b.step"
    assert env.dialog.value == 1, "stale load moved the new dialog"
    assert env.dialog.isVisible() and env.dialog.is_active
    assert env.window.current_model is None  # A's result was discarded
    b.release(3)
    _await_value(env, qtbot, 50)
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        b.finish()
    assert not env.dialog.isVisible()
    assert env.window.current_path == env.model.source


def test_superseded_failure_cannot_close_newer_dialog_or_show_box(qtbot, env):
    a = env.add("a.step", error=ValueError("A exploded"))
    b = env.add("b.step")
    env.open("a.step")
    _visible(env, qtbot)
    _await_value(env, qtbot, 1)
    env.open("b.step")
    qtbot.waitUntil(lambda: b.reached[:1] == [1], timeout=5000)
    a.finish()  # A now fails in the background
    qtbot.wait(300)
    assert env.boxes == []
    assert env.dialog.isVisible() and not env.dialog.failed and env.dialog.file_name == "b.step"
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        b.finish()


def test_open_again_before_dialog_appeared(qtbot, env):
    env.dialog.show_delay_ms = 200
    a = env.add("a.step")
    b = env.add("b.step")
    env.open("a.step")
    env.open("b.step")  # still within the delay
    assert env.dialog.file_name == "b.step"
    _visible(env, qtbot)
    assert env.spy.shows == 1
    a.finish()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        b.finish()
    assert not env.dialog.isVisible()


def test_show_error_dialogs_false_never_shows(qtbot, env):
    env.window.show_error_dialogs = False
    stepper = env.add("slow.step")
    env.open("slow.step")
    assert not env.dialog.is_active and not env.dialog.show_timer.isActive()
    qtbot.wait(300)  # longer than the (shortened) show delay
    assert env.spy.shows == 0 and not env.dialog.isVisible()
    stepper.release(3)
    qtbot.wait(100)
    assert not env.dialog.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()
    assert env.spy.shows == 0


def test_show_load_dialog_false_never_shows(qtbot, env):
    env.window.show_load_dialog = False
    stepper = env.add("slow.step")
    env.open("slow.step")
    qtbot.wait(300)
    assert env.spy.shows == 0 and not env.dialog.isVisible()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()
    assert env.spy.shows == 0


def test_disabling_mid_session_cancels_pending_dialog(qtbot, env):
    env.dialog.show_delay_ms = 400
    first = env.add("a.step")
    env.open("a.step")
    env.window.show_load_dialog = False
    second = env.add("b.step")
    env.open("b.step")  # disabled now: cancels the pending dialog of A
    qtbot.wait(600)
    assert env.spy.shows == 0
    first.finish()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        second.finish()


def test_theme_switch_while_visible(qtbot, env):
    stepper = env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    dark_css = env.dialog.styleSheet()
    env.window.apply_theme("light")
    assert env.dialog.isVisible()
    light_css = env.dialog.styleSheet()
    assert light_css != dark_css and theme.colors("light").panel in light_css
    stepper.release()
    _await_value(env, qtbot, 5)
    assert env.dialog.is_busy and env.dialog.isVisible()
    env.window.apply_theme("dark")
    assert env.dialog.isVisible() and theme.colors("dark").panel in env.dialog.styleSheet()
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()
    assert not env.dialog.isVisible()
    env.window.apply_theme("dark")


def test_theme_switch_after_failure_and_idle(qtbot, env):
    env.window.apply_theme("light")
    env.window.apply_theme("dark")
    stepper = env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()


def test_close_window_with_dialog_visible(qtbot, env):
    stepper = env.add("slow.step")
    env.open("slow.step")
    _visible(env, qtbot)
    stepper.abort()
    env.window.close()
    assert not env.dialog.isVisible()


def test_worker_receives_context_cache(qtbot, env):
    stepper = env.add("slow.step")
    env.open("slow.step")
    qtbot.waitUntil(lambda: stepper.cache_seen != "unset", timeout=5000)
    assert stepper.cache_seen is env.window.context.cache
    with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
        stepper.finish()


def test_folder_rejected_does_not_start_dialog(qtbot, env, tmp_path):
    folder = tmp_path / "somefolder"
    folder.mkdir()
    with qtbot.waitSignal(env.window.load_failed, timeout=5000):
        env.window.open_file(folder)
    assert not env.dialog.is_active and not env.dialog.show_timer.isActive()
    assert len(env.boxes) == 1
    qtbot.wait(100)
    assert env.spy.shows == 0


def test_sequential_loads_each_get_a_dialog(qtbot, env):
    for index in range(3):
        stepper = env.add(f"s{index}.step")
        env.open(f"s{index}.step")
        qtbot.waitUntil(lambda i=index: env.spy.shows == i + 1, timeout=5000)
        with qtbot.waitSignal(env.window.model_loaded, timeout=20000):
            stepper.finish()
        assert not env.dialog.isVisible()
