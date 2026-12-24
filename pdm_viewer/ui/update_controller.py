"""The update question, download and hand-over, and the Help menu around them (docs/UPDATES.md).

:class:`UpdateFlow` is the part that needs no main window, so the session agent's daily check can use it
(:func:`check_without_viewer`). :class:`UpdateController` adds the Help menu and the status bar button.
The work itself is in :mod:`pdm_viewer.update`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog, QPushButton, QWidget

from pdm_viewer import __version__, logfile
from pdm_viewer.update import addin, client

log = logging.getLogger(__name__)

TITLE = "PDM Viewer update"
START_DELAY_MS = 3000
RECHECK_MS = 24 * 60 * 60 * 1000
SOLIDWORKS_POLL_MS = 1000

RunInBackground = Callable[[Callable, Callable], None]


class UpdateFlow(QObject):
    """Ask, download, wait for SolidWorks when the add-in changes, then start the updater.

    ``handed_over`` means the caller must close the app now. ``ended`` means nothing will be installed.
    """

    handed_over = Signal()
    ended = Signal()
    _progress = Signal(int, int)  # downloaded, total; emitted from the worker thread

    def __init__(self, parent: QObject | None, run: RunInBackground, open_viewer: bool = True) -> None:
        super().__init__(parent)
        self.widget = parent if isinstance(parent, QWidget) else None
        self.busy = False
        self._run = run
        self._open_viewer = open_viewer
        self._cancel = threading.Event()
        self._dialog: QProgressDialog | None = None
        self._progress.connect(self._show_progress)

    def ask(self, update: client.Update) -> None:
        """The Update Now / Later question."""
        box = QMessageBox(QMessageBox.Icon.Information, TITLE, "", parent=self.widget)
        box.setTextFormat(Qt.TextFormat.PlainText)  # the notes come from the network
        box.setText(f"PDM Viewer {update.version} is available. You have {__version__}.")
        closes = "PDM Viewer closes and opens again." if self._open_viewer else "It is installed in a moment."
        box.setInformativeText((f"{update.notes}\n\n" if update.notes else "") + closes)
        now = box.addButton("Update Now", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is now:
            self.install(update)
        else:
            self.ended.emit()

    def install(self, update: client.Update) -> None:
        installed = client.app_dir()
        if self.busy:
            return
        if client.other_windows_running(installed):
            self._fail("Close the other PDM Viewer windows first, then try again.")
            return
        self.busy = True
        cancel = self._cancel = threading.Event()
        dialog = self._dialog = QProgressDialog("Preparing the update…", "Cancel", 0, 0, self.widget)
        dialog.setWindowTitle(TITLE)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(cancel.set)
        dialog.show()

        def work() -> tuple[Path, bool]:
            stage = client.prepare(update, installed, self._report, cancel.is_set)
            return stage, client.solidworks_must_close(stage, installed)

        def done(result, error) -> None:
            if not shiboken6.isValid(self):
                return
            if error is not None:
                self._close_dialog()
                if isinstance(error, client.UpdateCancelled):
                    self._end()
                else:
                    log.warning("Update failed: %s", error)
                    self._fail(str(error) or type(error).__name__)
                return
            stage, wait = result
            if wait:
                self._wait_for_solidworks(stage, installed)
            else:
                self._hand_over(stage, installed)

        self._run(work, done)

    # ------------------------------------------------------------- SolidWorks
    def _wait_for_solidworks(self, stage: Path, installed: Path) -> None:
        """Ask for SolidWorks to be closed and go on by itself once it is. It is never closed from here."""
        dialog = self._dialog
        dialog.setRange(0, 0)
        dialog.setLabelText(
            "This update also changes the SolidWorks add-in.\n\n"
            "Save your work and close SolidWorks. The update then continues by itself."
        )
        timer = QTimer(dialog)
        timer.setInterval(SOLIDWORKS_POLL_MS)

        def poll() -> None:
            if self._cancel.is_set():
                timer.stop()
                self._close_dialog()
                self._end()
            elif not client.solidworks_must_close(stage, installed):
                timer.stop()
                self._hand_over(stage, installed)

        timer.timeout.connect(poll)
        timer.start()

    def _hand_over(self, stage: Path, installed: Path) -> None:
        cancelled = self._cancel.is_set()
        self._close_dialog()
        if cancelled:
            self._end()
            return
        try:
            client.start_apply(stage, installed, self._open_viewer)
        except client.UpdateError as exc:
            self._fail(str(exc))
            return
        self.busy = False
        self.handed_over.emit()

    # ---------------------------------------------------------------- helpers
    def _close_dialog(self) -> None:
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.canceled.disconnect()  # close() would count as Cancel
            dialog.close()
            dialog.deleteLater()

    def _end(self) -> None:
        self.busy = False
        self.ended.emit()

    def _fail(self, text: str) -> None:
        self.busy = False
        if getattr(self.widget, "show_error_dialogs", True):
            QMessageBox.warning(self.widget, TITLE, text)
        self.ended.emit()

    def _report(self, done: int, total: int) -> None:  # worker thread
        try:
            self._progress.emit(done, total)
        except RuntimeError:  # the window is gone
            self._cancel.set()

    @Slot(int, int)
    def _show_progress(self, done: int, total: int) -> None:
        if self._dialog is None:
            return
        mb = 1024 * 1024
        self._dialog.setRange(0, 1000)
        self._dialog.setValue(int(1000 * done / total) if total else 1000)
        self._dialog.setLabelText(f"Downloading the update… {done / mb:.1f} of {total / mb:.1f} MB")


class UpdateController(QObject):
    """Owned by the main window. ``available`` is the newer release once one was found."""

    def __init__(self, window) -> None:
        super().__init__(window)
        self.window = window
        self.available: client.Update | None = None
        self._checking = False
        self.flow = UpdateFlow(window, window.context.run_in_background)
        self.flow.handed_over.connect(self._close_app)

        self.check_action = QAction("Check for &Updates…", window)
        self.check_action.triggered.connect(lambda: self.check(manual=True))
        self.auto_action = QAction("Check for Updates at &Start", window)
        self.auto_action.setCheckable(True)
        self.auto_action.setChecked(window.context.settings.check_updates)
        self.auto_action.toggled.connect(self._set_auto)
        self.setup_action = QAction("Set Up SolidWorks &Add-in…", window)
        self.setup_action.triggered.connect(lambda: self._addin(addin.set_up))
        self.remove_action = QAction("&Remove SolidWorks Add-in…", window)
        self.remove_action.triggered.connect(lambda: self._addin(addin.remove))
        self.log_action = QAction("Open &Log", window)
        self.log_action.triggered.connect(self._open_log)
        self.version_action = QAction(f"Version {__version__}", window)
        self.version_action.setEnabled(False)
        self.menu = window.menuBar().addMenu("&Help")
        self.menu.addAction(self.check_action)
        self.menu.addAction(self.auto_action)
        self.menu.addSeparator()
        self.menu.addAction(self.setup_action)
        self.menu.addAction(self.remove_action)
        self.menu.addSeparator()
        self.menu.addAction(self.log_action)
        self.menu.addAction(self.version_action)
        shipped = addin.is_shipped(client.app_dir()) and not client.unavailable_reason()
        self.setup_action.setVisible(shipped)
        self.remove_action.setVisible(shipped)

        self.button = QPushButton()
        self.button.setObjectName("update_button")
        self.button.setFlat(True)
        self.button.clicked.connect(self.ask)
        self.button.hide()
        window.statusBar().addPermanentWidget(self.button)

    # ------------------------------------------------------------------ check
    def start(self, ask: bool = True) -> None:
        """At app start: remove old downloads, then look for a new version (packaged app only)."""
        if client.unavailable_reason():
            return
        QTimer.singleShot(START_DELAY_MS, self, lambda: self._start_now(ask))
        again = QTimer(self)  # a window left open for days: only the button, no question out of nowhere
        again.setInterval(RECHECK_MS)
        again.timeout.connect(lambda: self.window.context.settings.check_updates and self.check(ask=False))
        again.start()

    def _start_now(self, ask: bool) -> None:
        self.window.context.run_in_background(
            lambda: client.clean_up(client.app_dir()),
            lambda _result, error: error and log.warning("Removing old updates: %s", error),
        )
        if self.window.context.settings.check_updates:
            self.check(ask=ask)

    def check(self, manual: bool = False, ask: bool = True) -> None:
        """Look for a new version. ``manual``: also report "up to date" and errors."""
        reason = client.unavailable_reason()
        if reason:
            if manual:
                self._message(reason)
            return
        if self._checking or self.flow.busy:
            return
        self._checking = True

        def done(update, error) -> None:
            self._checking = False
            if self._gone():
                return
            if error is not None:
                log.warning("Update check: %s", error)
                if manual:
                    self._message(str(error), warning=True)
                return
            self.available = update
            self.button.setVisible(update is not None)
            if update is not None:
                self.button.setText(f"Update to {update.version}")
                if ask or manual:
                    self.ask()
            elif manual:
                self._message(f"You have the newest version ({__version__}).")

        self.window.context.run_in_background(client.check, done)

    def ask(self) -> None:
        """Offer the found update."""
        if self.available is not None and not self.flow.busy and self.window.show_error_dialogs:
            self.flow.ask(self.available)

    def _close_app(self) -> None:
        self.window.close()
        QApplication.quit()

    # ----------------------------------------------------------------- add-in
    def _addin(self, action: Callable[[Path, Callable[[str], bool]], str]) -> None:
        """Help > Set Up / Remove SolidWorks Add-in."""
        try:
            text = action(client.app_dir(), self._confirm)
        except addin.AddinSetupError as exc:
            self._message(str(exc), warning=True)
            return
        if text:
            self._message(text)

    def _confirm(self, text: str) -> bool:
        answer = QMessageBox.question(self.window, "SolidWorks add-in", text)
        return answer == QMessageBox.StandardButton.Yes

    # ---------------------------------------------------------------- helpers
    def _open_log(self) -> None:
        """Help > Open Log: the file to send when something does not work."""
        path = logfile.log_path()
        if not path.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self._message(f"The log could not be opened:\n{path}", warning=True)

    def _gone(self) -> bool:
        return not shiboken6.isValid(self) or self.window._closing

    def _set_auto(self, on: bool) -> None:
        self.window.context.settings.check_updates = on
        self.window.context.save()

    def _message(self, text: str, warning: bool = False) -> None:
        if not self.window.show_error_dialogs:
            return
        (QMessageBox.warning if warning else QMessageBox.information)(self.window, "PDM Viewer", text)


# --------------------------------------------------------------- without a window
class _Worker(QObject):
    """``run_in_background`` for :func:`check_without_viewer`, which has no AppContext."""

    _done = Signal(object, object, object)

    def __init__(self) -> None:
        super().__init__()
        self._done.connect(self._deliver)  # a real slot: runs on this object's thread, the GUI thread

    @Slot(object, object, object)
    def _deliver(self, on_done: Callable, result: object, error: object) -> None:
        on_done(result, error)

    def run(self, fn: Callable, on_done: Callable) -> None:
        def work() -> None:
            result = error = None
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001 - delivered to the callback
                error = exc
            self._done.emit(on_done, result, error)

        threading.Thread(target=work, name="pdm-update", daemon=True).start()


def check_without_viewer() -> int:
    """``PDMViewer.exe --check-updates`` (the session agent, once a day). Shows nothing unless there is an update."""
    from pdm_viewer.config import load_settings
    from pdm_viewer.ui import theme

    settings = load_settings()
    if client.unavailable_reason() or not settings.check_updates or client.other_windows_running(client.app_dir()):
        return 0  # an open viewer checks by itself
    try:
        update = client.check()
    except client.UpdateError as exc:
        log.info("Update check: %s", exc)
        return 0
    if update is None:
        return 0
    app = QApplication.instance() or QApplication(["PDMViewer"])
    app.setApplicationName("PDM Viewer")
    app.setQuitOnLastWindowClosed(False)
    theme.apply_theme(app, settings.theme)
    worker = _Worker()
    flow = UpdateFlow(None, worker.run, open_viewer=False)
    flow.handed_over.connect(app.quit)
    flow.ended.connect(app.quit)
    QTimer.singleShot(0, flow, lambda: flow.ask(update))
    return app.exec()
