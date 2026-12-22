"""SettingsDialog loads, edits and returns Settings without saving."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdm_viewer import config
from pdm_viewer.config import Settings
from pdm_viewer.ui.settings_dialog import SettingsDialog


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    path = tmp_path / "SLDWORKS.exe"
    path.write_bytes(b"")
    return path


@pytest.fixture
def settings(tmp_path: Path, exe: Path) -> Settings:
    return Settings(
        repository_root=str(tmp_path),
        solidworks_exe=str(exe),
        bambu_studio_exe=str(tmp_path / "missing" / "bambu-studio.exe"),
        cache_dir=str(tmp_path / "cache"),
        theme="light",
    )


@pytest.fixture
def dialog(qtbot, settings, tmp_path, monkeypatch) -> SettingsDialog:
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(tmp_path / "settings.json"))
    dlg = SettingsDialog(settings)
    qtbot.addWidget(dlg)
    return dlg


def test_loads_values(dialog, settings):
    assert dialog.repository_root.text() == settings.repository_root
    assert dialog.solidworks_exe.text() == settings.solidworks_exe
    assert dialog.bambu_studio_exe.text() == settings.bambu_studio_exe
    assert dialog.cache_dir.text() == settings.cache_dir
    assert dialog.theme.currentText() == "light"
    assert dialog.settings() == settings


def test_edit_and_accept_returns_edited_copy(dialog, settings, tmp_path):
    dialog.cache_dir.edit.setText(str(tmp_path / "other-cache"))
    dialog.theme.setCurrentText("dark")
    dialog.accept()
    edited = dialog.settings()
    assert edited.cache_dir == str(tmp_path / "other-cache")
    assert edited.theme == "dark"
    assert edited.repository_root == settings.repository_root
    assert settings.theme == "light"  # original untouched
    assert not (tmp_path / "settings.json").exists()  # dialog never saves


def test_bad_exe_shows_hint(dialog, exe):
    assert dialog.solidworks_exe.hint.isHidden()
    assert not dialog.bambu_studio_exe.hint.isHidden()
    assert dialog.bambu_studio_exe.hint.text()
    dialog.solidworks_exe.edit.setText(str(exe) + ".nope")
    assert not dialog.solidworks_exe.hint.isHidden()
    dialog.solidworks_exe.edit.setText(str(exe))
    assert dialog.solidworks_exe.hint.isHidden()


def test_detect_buttons(dialog, monkeypatch, exe):
    monkeypatch.setattr(config, "detect_bambu_studio", lambda: str(exe))
    dialog.bambu_studio_exe.detect_button.click()
    assert dialog.bambu_studio_exe.text() == str(exe)
    assert dialog.bambu_studio_exe.hint.isHidden()

    monkeypatch.setattr(config, "detect_solidworks", lambda: "")
    dialog.solidworks_exe.edit.setText("")
    dialog.solidworks_exe.detect_button.click()
    assert "not found" in dialog.solidworks_exe.hint.text()
    assert not dialog.solidworks_exe.hint.isHidden()


# ------------------------------------------------------------------ Phase 8: vault server fields
def test_vault_fields_load_and_round_trip(dialog, settings):
    assert dialog.source() == "folder"
    assert dialog.server_url.text() == settings.server_url
    assert dialog.use_proposed.text() == "Use proposed endpoints (not agreed)"
    dialog.repository_source.setCurrentIndex(dialog.repository_source.findData("server"))
    dialog.server_url.setText("http://tail:9000")
    dialog.use_proposed.setChecked(True)
    edited = dialog.settings()
    assert (edited.repository_source, edited.server_url, edited.use_proposed_endpoints) == (
        "server", "http://tail:9000", True)
    assert settings.repository_source == "folder"  # original untouched


def test_bad_url_blocks_ok_only_for_the_server_source(dialog):
    from PySide6.QtWidgets import QDialogButtonBox

    ok = dialog.buttons.button(QDialogButtonBox.StandardButton.Ok)
    dialog.server_url.setText("not a url")
    assert not dialog.server_hint.isHidden() and not dialog.test_button.isEnabled()
    assert ok.isEnabled()  # folder source: the URL does not matter
    dialog.repository_source.setCurrentIndex(dialog.repository_source.findData("server"))
    assert not ok.isEnabled()
    dialog.server_url.setText("http://127.0.0.1:8000")
    assert ok.isEnabled() and dialog.server_hint.isHidden()


def test_test_button_runs_off_the_gui_thread(qtbot, settings):
    import threading

    from pdm_viewer.ui.app_context import ConnectionState

    seen: dict = {}
    gate = threading.Event()

    def tester(url, proposed):
        seen["thread"] = threading.current_thread()
        seen["args"] = (url, proposed)
        gate.wait(5)
        return ConnectionState(True, name="Dev User", role="engineer", is_admin=True)

    dlg = SettingsDialog(settings, connection_tester=tester)
    qtbot.addWidget(dlg)
    dlg.server_url.setText("http://tail:9000/")
    dlg.use_proposed.setChecked(True)
    dlg.test_button.click()  # returns at once although the tester is blocked
    assert dlg.test_result.text() == "Testing…" and not dlg.test_button.isEnabled()
    gate.set()
    qtbot.waitUntil(lambda: dlg.test_result.text().startswith("Vault:"), timeout=5000)
    assert dlg.test_result.text() == "Vault: Dev User · engineer · admin"
    assert seen["thread"] is not threading.main_thread()
    assert seen["args"] == ("http://tail:9000", True)
    assert dlg.test_button.isEnabled()


def test_test_button_shows_the_error_text(qtbot, settings):
    from pdm_viewer.ui.app_context import ConnectionState

    dlg = SettingsDialog(settings, connection_tester=lambda u, p: ConnectionState(False, error="Server unreachable"))
    qtbot.addWidget(dlg)
    dlg.test_button.click()
    qtbot.waitUntil(lambda: dlg.test_result.text() == "Server unreachable", timeout=5000)


def test_dialog_has_no_fixed_pixel_sizes(dialog):
    assert dialog.layout() is not None
    for widget in (dialog.server_url, dialog.test_button, dialog.repository_source, dialog.test_result):
        assert widget.minimumWidth() == 0 and widget.maximumWidth() == 16777215
