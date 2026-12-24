"""Settings dialog (plan phase 5).

Edits a copy of :class:`pdm_viewer.config.Settings`. ``exec()`` never saves;
the caller reads ``settings()`` after an accepted dialog and calls
``save_settings``.
"""

from __future__ import annotations

import dataclasses
import logging
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer import config
from pdm_viewer.config import Settings
from pdm_viewer.repository import ApiRepository
from pdm_viewer.ui.app_context import ConnectionState, log_connection, probe_connection

THEMES: tuple[str, ...] = ("dark", "light")
VIEWPORT_BACKEND_LABELS: tuple[tuple[str, str], ...] = (
    ("gl", "GPU-composited (default)"),
    ("native", "Native window (fallback)"),
)
"""(``Settings.viewport_backend`` value, combo text) in combo order."""
SOURCE_LABELS: tuple[tuple[str, str], ...] = (
    ("folder", "Local folder"),
    ("server", "Vault server"),
)
"""(``Settings.repository_source`` value, combo text) in combo order."""
_HINT_STYLE = "color: #d9534f;"

ConnectionTester = Callable[[str, bool], ConnectionState]
"""``(server_url, use_proposed)`` -> the connection state (runs on a worker thread)."""

log = logging.getLogger(__name__)


def default_connection_tester(url: str, use_proposed: bool) -> ConnectionState:
    """Health + me against ``url`` with a throw-away repository (nothing is cached or written)."""
    scratch = Path(tempfile.gettempdir()) / "pdm-viewer-test"
    log.info("Settings: testing %s", url)
    state = probe_connection(ApiRepository(url, scratch, use_proposed=use_proposed))
    log_connection(url, state)
    return state


class _ExeField(QWidget):
    """Line edit + Browse + Detect, with a red hint when the path is not a file."""

    def __init__(self, label: str, exe_filter: str, detect: Callable[[], str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._label = label
        self._filter = exe_filter
        self._detect = detect
        self.edit = QLineEdit()
        self.browse_button = QPushButton("Browse…")
        self.detect_button = QPushButton("Detect")
        self.hint = QLabel()
        self.hint.setStyleSheet(_HINT_STYLE)
        self.hint.setWordWrap(True)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(self.browse_button)
        row.addWidget(self.detect_button)
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.addLayout(row)
        col.addWidget(self.hint)

        self.browse_button.clicked.connect(self._browse)
        self.detect_button.clicked.connect(self._run_detect)
        self.edit.textChanged.connect(self._update_hint)
        self._update_hint()

    def text(self) -> str:
        return self.edit.text().strip()

    def set_text(self, text: str) -> None:
        self.edit.setText(text)
        self._update_hint()

    def _update_hint(self, *_args: object, detect_failed: bool = False) -> None:
        text = self.text()
        if detect_failed and not text:
            msg = f"{self._label} was not found automatically. Browse to the executable."
        elif not text:
            msg = f"{self._label} path not set."
        elif not Path(text).is_file():
            msg = "File does not exist."
        else:
            msg = ""
        self.hint.setText(msg)
        self.hint.setHidden(not msg)

    def _browse(self) -> None:
        start = str(Path(self.text()).parent) if self.text() else ""
        path, _ = QFileDialog.getOpenFileName(self, f"Locate {self._label}", start, self._filter)
        if path:
            self.set_text(str(Path(path)))

    def _run_detect(self) -> None:
        found = self._detect()
        if found:
            self.set_text(found)
        else:
            self._update_hint(detect_failed=True)


class _FolderField(QWidget):
    """Line edit + Browse for a directory."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._title = title
        self.edit = QLineEdit()
        self.browse_button = QPushButton("Browse…")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.edit, 1)
        row.addWidget(self.browse_button)
        self.browse_button.clicked.connect(self._browse)

    def text(self) -> str:
        return self.edit.text().strip()

    def set_text(self, text: str) -> None:
        self.edit.setText(text)

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, self._title, self.text())
        if folder:
            self.set_text(str(Path(folder)))


class SettingsDialog(QDialog):
    """Edit the file source, repository root, server, executables, launcher options, cache folder, theme and renderer."""

    _test_done = Signal(int, object)  # (test serial, ConnectionState); from the worker thread

    def __init__(
        self,
        settings: Settings,
        parent: QWidget | None = None,
        connection_tester: ConnectionTester | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        self._original = settings
        self._tester: ConnectionTester = connection_tester or default_connection_tester
        self._test_serial = 0

        self.repository_source = QComboBox()
        for value, label in SOURCE_LABELS:
            self.repository_source.addItem(label, value)
        self.server_url = QLineEdit()
        self.server_url.setPlaceholderText(config.DEFAULT_SERVER_URL)
        self.server_hint = QLabel()
        self.server_hint.setStyleSheet(_HINT_STYLE)
        self.server_hint.setWordWrap(True)
        self.use_proposed = QCheckBox("Use proposed endpoints (not agreed)")
        self.use_proposed.setToolTip(
            "Try the proposed v2 server routes (no 50-part cap); falls back to the agreed ones on error."
        )
        self.test_button = QPushButton("Test")
        self.test_button.setToolTip("Check the server and show who you are connected as")
        self.test_result = QLabel()
        self.test_result.setWordWrap(True)
        self.test_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.test_result.hide()
        server_box = QWidget()
        server_col = QVBoxLayout(server_box)
        server_col.setContentsMargins(0, 0, 0, 0)
        server_row = QHBoxLayout()
        server_row.setContentsMargins(0, 0, 0, 0)
        server_row.addWidget(self.server_url, 1)
        server_row.addWidget(self.test_button)
        server_col.addLayout(server_row)
        server_col.addWidget(self.server_hint)
        server_col.addWidget(self.test_result)

        self.repository_root = _FolderField("Choose repository folder")
        # Look up the detect helpers on the module at call time so tests can monkeypatch them.
        self.solidworks_exe = _ExeField(
            "SolidWorks", "SolidWorks (SLDWORKS.exe);;Programs (*.exe);;All files (*)", lambda: config.detect_solidworks()
        )
        self.bambu_studio_exe = _ExeField(
            "Bambu Studio",
            "Bambu Studio (bambu-studio.exe);;Programs (*.exe);;All files (*)",
            lambda: config.detect_bambu_studio(),
        )
        self.reuse_running_solidworks = QCheckBox("Reuse running SolidWorks")
        self.reuse_running_solidworks.setToolTip(
            "Edit opens the file in the SolidWorks window that is already open.\n"
            "Off: every Edit starts SolidWorks with the file."
        )
        self.bambu_hint = QCheckBox("Show the Bambu Studio 'single instance' tip")
        self.bambu_hint.setToolTip(
            "When Bambu Studio is already open and its 'single instance' preference is off,\n"
            "Print explains how to make it reuse the open window."
        )
        self.cache_dir = _FolderField("Choose cache folder")
        self.theme = QComboBox()
        self.theme.addItems(list(THEMES))
        self.viewport_backend = QComboBox()
        for value, label in VIEWPORT_BACKEND_LABELS:
            self.viewport_backend.addItem(label, value)
        self.viewport_backend.setToolTip(
            "GPU-composited: smooth panel resizing (default).\n"
            "Native window: the v0.1 renderer, for machines where the default misbehaves."
        )
        self.viewport_note = QLabel("Takes effect after restart.")
        viewport_box = QWidget()
        viewport_row = QHBoxLayout(viewport_box)
        viewport_row.setContentsMargins(0, 0, 0, 0)
        viewport_row.addWidget(self.viewport_backend, 1)
        viewport_row.addWidget(self.viewport_note)

        form = QFormLayout()
        form.addRow("Files come from:", self.repository_source)
        form.addRow("Repository folder:", self.repository_root)
        form.addRow("Server URL:", server_box)
        form.addRow("", self.use_proposed)
        form.addRow("SolidWorks executable:", self.solidworks_exe)
        form.addRow("", self.reuse_running_solidworks)
        form.addRow("Bambu Studio executable:", self.bambu_studio_exe)
        form.addRow("", self.bambu_hint)
        form.addRow("Cache folder:", self.cache_dir)
        form.addRow("Theme:", self.theme)
        form.addRow("3D viewport renderer:", viewport_box)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        self.repository_source.currentIndexChanged.connect(self._update_server_state)
        self.server_url.textChanged.connect(self._update_server_state)
        self.test_button.clicked.connect(self.run_test)
        self._test_done.connect(self._show_test)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addStretch(1)
        layout.addWidget(self.buttons)

        self._load(settings)

    def _load(self, settings: Settings) -> None:
        self.repository_source.setCurrentIndex(
            max(self.repository_source.findData(config.normalize_repository_source(settings.repository_source)), 0)
        )
        self.server_url.setText(settings.server_url)
        self.use_proposed.setChecked(bool(settings.use_proposed_endpoints))
        self._update_server_state()
        self.repository_root.set_text(settings.repository_root)
        self.solidworks_exe.set_text(settings.solidworks_exe)
        self.bambu_studio_exe.set_text(settings.bambu_studio_exe)
        self.cache_dir.set_text(settings.cache_dir)
        if self.theme.findText(settings.theme) < 0:
            self.theme.addItem(settings.theme)
        self.theme.setCurrentText(settings.theme)
        self.reuse_running_solidworks.setChecked(bool(settings.reuse_running_solidworks))
        self.bambu_hint.setChecked(not settings.bambu_hint_dismissed)
        index = self.viewport_backend.findData(config.normalize_viewport_backend(settings.viewport_backend))
        self.viewport_backend.setCurrentIndex(max(index, 0))

    def source(self) -> str:
        return self.repository_source.currentData() or config.DEFAULT_REPOSITORY_SOURCE

    def server_url_problem(self) -> str:
        """Why the server URL cannot be used ("" when it is fine)."""
        return config.validate_server_url(self.server_url.text())

    def _update_server_state(self, *_args: object) -> None:
        """The URL hint shows for a bad URL; OK is blocked only when the vault server is the source."""
        problem = self.server_url_problem()
        self.server_hint.setText(problem)
        self.server_hint.setHidden(not problem)
        self.test_button.setEnabled(not problem)
        ok = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok is not None:
            ok.setEnabled(not (self.source() == "server" and problem))

    def run_test(self) -> None:
        """Test the connection off the GUI thread; the result line appears when it arrives."""
        if self.server_url_problem():
            return
        self._test_serial += 1
        serial = self._test_serial
        url = self.server_url.text().strip().rstrip("/")
        proposed = self.use_proposed.isChecked()
        self.test_button.setEnabled(False)
        self.test_result.setStyleSheet("")
        self.test_result.setText("Testing…")
        self.test_result.show()

        def work() -> None:
            try:
                state = self._tester(url, proposed)
            except Exception as exc:  # noqa: BLE001 - shown as the result
                state = ConnectionState(False, error=str(getattr(exc, "message", None) or exc))
            try:
                self._test_done.emit(serial, state)
            except RuntimeError:  # the dialog was deleted while the test ran
                pass

        threading.Thread(target=work, name="pdm-settings-test", daemon=True).start()

    @Slot(int, object)
    def _show_test(self, serial: int, state: object) -> None:
        if serial != self._test_serial or not isinstance(state, ConnectionState):
            return
        self._update_server_state()
        self.test_result.setStyleSheet("" if state.connected else _HINT_STYLE)
        self.test_result.setText(state.text)
        self.test_result.show()

    def settings(self) -> Settings:
        """A copy of the original Settings with the dialog's current values (not saved)."""
        return dataclasses.replace(
            self._original,
            repository_root=self.repository_root.text(),
            solidworks_exe=self.solidworks_exe.text(),
            bambu_studio_exe=self.bambu_studio_exe.text(),
            cache_dir=self.cache_dir.text(),
            theme=self.theme.currentText(),
            reuse_running_solidworks=self.reuse_running_solidworks.isChecked(),
            bambu_hint_dismissed=not self.bambu_hint.isChecked(),
            viewport_backend=self.viewport_backend.currentData() or config.DEFAULT_VIEWPORT_BACKEND,
            repository_source=self.source(),
            server_url=self.server_url.text().strip(),
            use_proposed_endpoints=self.use_proposed.isChecked(),
        )
