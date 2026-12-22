"""Main window: loading on the worker thread, status bar, title, errors."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QMessageBox

from pdm_viewer.ui.main_window import MainWindow
from pdm_viewer.viewer.section import SectionState


def _window(qtbot, tmp_path) -> MainWindow:
    settings = QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings=settings)
    qtbot.addWidget(window)
    window.show()
    return window


def test_window_builds(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    assert window.viewport is not None
    assert window.current_model is None
    assert window.windowTitle() == "PDM Viewer"
    titles = [a.text() for a in window.toolbar.actions() if a.text()]
    for expected in ("Fit All", "Front", "Top", "Right", "Isometric", "Perspective"):
        assert expected in titles
    assert window.toolbar.perspective_action.isCheckable()


def test_open_assembly(qtbot, tmp_path, fixtures_dir):
    window = _window(qtbot, tmp_path)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "asm_demo.step")
    qtbot.waitUntil(lambda: "4 parts" in window.status_label.text(), timeout=30000)
    assert "asm_demo.step" in window.windowTitle()
    assert window.current_model is not None
    assert window.current_model.part_count == 4
    assert window.viewport.model is window.current_model
    assert not window.progress_bar.isVisible()
    assert window.recent_files()[0].endswith("asm_demo.step")


def test_open_bad_file(qtbot, tmp_path, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args, **kwargs: shown.append(args[2]))
    bad = tmp_path / "broken.step"
    bad.write_text("garbage", encoding="utf-8")
    window = _window(qtbot, tmp_path)
    with qtbot.waitSignal(window.load_failed, timeout=30000):
        window.open_file(bad)
    assert "Error" in window.status_label.text()
    assert "broken.step" in window.status_label.text()
    assert shown and "broken.step" in shown[0]
    assert window.current_model is None


def _loaded(qtbot, tmp_path, fixtures_dir) -> MainWindow:
    window = _window(qtbot, tmp_path)
    window.open_file(fixtures_dir / "asm_demo.step")
    qtbot.waitUntil(lambda: window.current_model is not None, timeout=30000)
    return window


def test_open_single_part_singular_status(qtbot, tmp_path, fixtures_dir):
    window = _window(qtbot, tmp_path)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "box.step")
    assert window.status_label.text() == "box.step — 1 part"
    assert "1 parts" not in window.status_label.text()


def test_open_folder_rejected(qtbot, tmp_path, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args, **kwargs: shown.append(args[2]))
    folder = tmp_path / "assemblies"
    folder.mkdir()
    window = _window(qtbot, tmp_path)
    with qtbot.waitSignal(window.load_failed, timeout=5000):
        window.open_file(folder)
    assert "assemblies is a folder, not a STEP file" in window.status_label.text()
    assert not window.is_loading()
    assert window.recent_files() == []


def test_docks_and_tree(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    assert window.tree_dock.windowTitle() == "Assembly"
    assert window.section_dock.windowTitle() == "Section"
    assert window.tree_panel.node_ids() == ["0", "0/0", "0/1", "0/2", "0/3", "0/3/0"]
    assert window.section_panel.isEnabled()
    assert window.section_panel.range() == pytest.approx(
        (window.current_model.bounds[0][0], window.current_model.bounds[1][0])
    )


def test_tree_selection_updates_viewport_and_status(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    tree = window.tree_panel
    sm = tree.tree.selectionModel()
    sm.select(tree.index_for("0/2"), sm.SelectionFlag.ClearAndSelect | sm.SelectionFlag.Rows)
    assert window.viewport.selected() == ["0/2"]
    # The default repository (tests/fixtures) resolves the part to its own STEP file (R2).
    assert window.status_label.text() == "Selected: GB4-PRT-0002-2 (GB4-PRT-0002) → parts\\GB4-PRT-0002.step"
    sm.select(tree.index_for("0"), sm.SelectionFlag.ClearAndSelect | sm.SelectionFlag.Rows)
    assert window.viewport.selected() == ["0/0", "0/1", "0/2", "0/3/0"]
    assert window.status_label.text() == "4 parts selected"
    assert tree.selected_node_ids() == ["0"]  # no feedback loop rewrote the tree selection
    # Viewport -> tree.
    window.viewport.select(["0/3/0"])
    assert tree.selected_node_ids() == ["0/3/0"]
    window.clear_selection_action.trigger()
    assert window.viewport.selected() == []
    assert tree.selected_node_ids() == []
    assert "4 parts" in window.status_label.text()


def test_hide_show_isolate_actions(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    window.viewport.select(["0/1"])
    window.hide_selected_action.trigger()
    assert window.viewport.hidden() == {"0/1"}
    assert window.tree_panel.item_for("0/1").checkState() == Qt.CheckState.Unchecked
    window.show_all_action.trigger()
    assert window.viewport.hidden() == set()
    window.viewport.select(["0/3/0"])
    window.isolate_action.trigger()
    assert window.viewport.hidden() == {"0/0", "0/1", "0/2"}
    # Tree checkbox -> viewport.
    window.tree_panel.item_for("0/3").setCheckState(Qt.CheckState.Unchecked)
    assert window.viewport.hidden() == {"0/0", "0/1", "0/2", "0/3/0"}
    window.show_all_action.trigger()
    assert window.tree_panel.item_for("0").checkState() == Qt.CheckState.Checked


def test_section_action_toggles(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    assert window.viewport.section() is None
    window.section_action.trigger()
    state = window.viewport.section()
    assert state is not None and state.enabled
    assert window.section_panel.enable_check.isChecked()
    window.section_action.trigger()
    assert window.viewport.section().enabled is False
    # Panel checkbox keeps the action in sync.
    window.section_panel.enable_check.setChecked(True)
    assert window.section_action.isChecked()


def _section_tab_shown(window) -> bool:
    return window.section_dock.isVisibleTo(window)


def test_section_tab_only_while_section_is_on(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    menu_entry = window.section_dock.toggleViewAction()
    assert not _section_tab_shown(window) and not menu_entry.isVisible()

    window.section_action.trigger()
    assert _section_tab_shown(window) and menu_entry.isVisible()
    assert window.tabifiedDockWidgets(window.files_dock) == [window.section_dock]
    window.section_action.trigger()
    assert not _section_tab_shown(window) and not menu_entry.isVisible()
    assert window.files_dock.isVisibleTo(window)

    # The panel's own checkbox and a section set in code behave the same.
    window.section_action.trigger()
    window.section_panel.enable_check.setChecked(False)
    assert not _section_tab_shown(window)
    window.viewport.set_section(SectionState(axis="Z", position=20.0))
    assert _section_tab_shown(window)
    window.viewport.set_section(None)
    assert not _section_tab_shown(window)


def test_moving_the_section_plane_does_not_reopen_a_closed_tab(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    window.section_action.trigger()
    window.section_dock.close()
    window.viewport.set_section(SectionState(axis="Z", position=20.0))
    assert not _section_tab_shown(window)
    assert window.section_action.isChecked()  # closing the tab keeps the cut
    window.section_dock.toggleViewAction().trigger()
    assert _section_tab_shown(window)


def test_right_panel_toggle_and_reset_layout_follow_the_section(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    window.section_action.trigger()
    window.set_panel_open("right", False)
    window.section_action.trigger()  # off while the side is collapsed
    window.set_panel_open("right", True)
    assert window.files_dock.isVisibleTo(window) and not _section_tab_shown(window)
    window.reset_layout()
    assert not _section_tab_shown(window)
    window.section_action.trigger()
    window.reset_layout()
    assert _section_tab_shown(window)


def test_saved_layout_with_section_tab_starts_without_it(qtbot, tmp_path, fixtures_dir):
    """Layouts saved while a section was on, or by versions that always showed the tab."""
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    window.section_action.trigger()
    window.close()
    again = _loaded(qtbot, tmp_path, fixtures_dir)
    assert not _section_tab_shown(again) and again.files_dock.isVisibleTo(again)
    again.section_action.trigger()
    assert _section_tab_shown(again)
    assert again.tabifiedDockWidgets(again.files_dock) == [again.section_dock]


def test_new_model_resets_state(qtbot, tmp_path, fixtures_dir):
    window = _loaded(qtbot, tmp_path, fixtures_dir)
    window.viewport.hide(["0/0"])
    window.section_action.trigger()
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "box.step")
    assert window.viewport.hidden() == set()
    assert window.viewport.section() is None
    assert not window.section_action.isChecked()
    assert not _section_tab_shown(window)
    assert window.tree_panel.node_ids() == ["0"]


# ------------------------------------------------------------------ Phase 8: folder mode unchanged
def test_folder_mode_keeps_files_panel_and_hides_connection_label(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    assert window.files_dock.windowTitle() == "Files"
    assert window.files_dock.widget() is window.file_browser
    assert window.browser is window.file_browser
    assert not window.connection_label.isVisible()
    assert window.context.connection is None


def test_vault_download_label_and_no_recent_entry(qtbot, tmp_path, fixtures_dir):
    from pathlib import Path

    from pdm_viewer.config import Settings
    from pdm_viewer.model.entry import FileEntry, VaultInfo
    from pdm_viewer.ui.app_context import AppContext
    from tests.test_vault_browser import FakeRepo

    repo = FakeRepo()
    context = AppContext(
        Settings(cache_dir=str(tmp_path / "cache"), repository_source="server", server_url="http://fake:1"),
        persist=False,
        api_repository_factory=lambda url, vault, proposed: repo,
    )
    window = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(window)
    window.show()
    older = FileEntry(
        "GB4-ASM-0001@1", "GB4-ASM-0001  top  \u00b7 0001", None, "file",
        vault=VaultInfo("GB4-ASM-0001", kind="assembly", description="top", version=1, latest_version=3, details_loaded=True),
    )
    repo.fetch = lambda file_id: Path(fixtures_dir / "asm_demo.step")
    window.open_entry(older)
    assert "Downloading GB4-ASM-0001  top" in window.status_label.text()
    qtbot.waitUntil(lambda: window.current_model is not None, timeout=30000)
    assert window.windowTitle() == "PDM Viewer — GB4-ASM-0001  top  \u00b7 0001 (older version)"
    assert "GB4-ASM-0001  top  \u00b7 0001 (older version)" in window.status_label.text()
    assert "children shown at their current versions" in window.status_label.text()
    assert window.recent_files() == []  # vault downloads are not recorded
    assert window.action_target() is window.current_vault_entry


def test_cli_server_and_repo_are_session_only(tmp_path):
    from pdm_viewer.config import Settings
    from pdm_viewer.main import _parse_args
    from pdm_viewer.ui.app_context import AppContext

    args = _parse_args(["--server", "http://tail:9000"])
    assert args.server == "http://tail:9000" and args.repo is None
    with pytest.raises(SystemExit):
        _parse_args(["--server", "http://x:1", "--repo", "C:/r"])
    ctx = AppContext(Settings(cache_dir=str(tmp_path / "c")), persist=False, server_url_override=args.server)
    assert ctx.is_server and ctx.server_url == "http://tail:9000"
    assert ctx.settings.repository_source == "folder"  # not saved into the settings
    ctx2 = AppContext(
        Settings(cache_dir=str(tmp_path / "c"), repository_source="server"),
        persist=False,
        repository_root_override=str(tmp_path),
    )
    assert not ctx2.is_server and ctx2.repository_root == str(tmp_path)


# ------------------------------------------------------------------ vault downloads never block
def _vault_window(qtbot, tmp_path, repo):
    from pdm_viewer.config import Settings
    from pdm_viewer.ui.app_context import AppContext

    context = AppContext(
        Settings(cache_dir=str(tmp_path / "cache"), repository_source="server", server_url="http://fake:1"),
        persist=False,
        api_repository_factory=lambda url, vault, proposed: repo,
    )
    window = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(window)
    window.show()
    return window


def _vault_entry(pn="GB4-MEC-0001"):
    from pdm_viewer.model.entry import FileEntry, VaultInfo

    return FileEntry(pn, f"{pn}_part", None, "file", vault=VaultInfo(pn, details_loaded=True, latest_version=1))


def test_closing_during_a_slow_vault_download_is_quick(qtbot, tmp_path, fixtures_dir):
    import threading
    import time

    from tests.test_vault_browser import FakeRepo

    repo = FakeRepo()
    release = threading.Event()
    repo.fetch = lambda file_id: (release.wait(30), fixtures_dir / "box.step")[1]
    window = _vault_window(qtbot, tmp_path, repo)
    window.open_entry(_vault_entry())
    assert "Downloading GB4-MEC-0001_part" in window.status_label.text()
    assert not window.is_loading()  # the download is not a load thread
    started = time.monotonic()
    window.close()
    assert time.monotonic() - started < 2.0
    release.set()  # the late result is ignored by the closed window
    qtbot.wait(300)
    assert window.current_model is None


def test_superseded_vault_download_does_not_replace_the_newer_model(qtbot, tmp_path, fixtures_dir):
    import threading

    from tests.test_vault_browser import FakeRepo

    repo = FakeRepo()
    release = threading.Event()
    repo.fetch = lambda file_id: (release.wait(30), fixtures_dir / "asm_demo.step")[1]
    window = _vault_window(qtbot, tmp_path, repo)
    window.open_entry(_vault_entry())
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "box.step")  # opened while the download runs
    release.set()
    qtbot.wait(1000)  # the download finishes now; its result must be dropped
    assert window.current_model.part_count == 1 and window.current_vault_entry is None
    assert not window.is_loading()
    # A newer vault open also wins over an older one.
    gate = threading.Event()
    repo.fetch = lambda file_id: (gate.wait(30), fixtures_dir / "asm_demo.step")[1]
    window.open_entry(_vault_entry("GB4-MEC-0001"))
    repo.fetch = lambda file_id: fixtures_dir / "box.step"
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_entry(_vault_entry("GB4-MEC-0002"))
    gate.set()
    qtbot.wait(1000)
    assert window.current_vault_entry.vault.part_number == "GB4-MEC-0002" and window.current_model.part_count == 1


def test_vault_download_error_is_reported(qtbot, tmp_path, monkeypatch):
    from pdm_viewer.repository.vault_api import Unreachable
    from tests.test_vault_browser import FakeRepo

    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: 0)
    repo = FakeRepo()

    def boom(file_id):
        raise Unreachable()

    repo.fetch = boom
    window = _vault_window(qtbot, tmp_path, repo)
    with qtbot.waitSignal(window.load_failed, timeout=5000):
        window.open_entry(_vault_entry())
    assert window.status_label.text() == "Error: Server unreachable"
