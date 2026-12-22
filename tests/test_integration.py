"""Phase 4-6 wiring: repository, part linking, Edit / Print, settings, cache (offscreen)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

from pdm_viewer import config
from pdm_viewer.cad_editor import SolidWorksEditor
from pdm_viewer.config import Settings
from pdm_viewer.printing import BambuStudioPrinter
from pdm_viewer.ui.app_context import AppContext, human_size
from pdm_viewer.ui.main_window import MainWindow


class Launches:
    def __init__(self) -> None:
        self.edit: list[list[str]] = []
        self.print: list[list[str]] = []


@pytest.fixture
def exes(tmp_path: Path) -> tuple[Path, Path]:
    sw = tmp_path / "bin" / "SLDWORKS.exe"
    bambu = tmp_path / "bin" / "bambu-studio.exe"
    sw.parent.mkdir()
    sw.write_bytes(b"")
    bambu.write_bytes(b"")
    return sw, bambu


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "cfg" / "settings.json"
    monkeypatch.setenv(config.CONFIG_ENV_VAR, str(path))
    return path


def _make(qtbot, tmp_path, root: Path, exes, launches: Launches, **overrides) -> MainWindow:
    sw, bambu = exes
    settings = Settings(
        repository_root=str(root),
        solidworks_exe=str(sw),
        bambu_studio_exe=str(bambu),
        cache_dir=str(tmp_path / "cache"),
        theme="dark",
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    context = AppContext(
        settings,
        editor_factory=lambda exe: SolidWorksEditor(exe, launcher=launches.edit.append),
        printer_factory=lambda exe: BambuStudioPrinter(exe, launcher=launches.print.append),
    )
    window = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture
def launches() -> Launches:
    return Launches()


@pytest.fixture
def window(qtbot, tmp_path, fixtures_dir, exes, launches, config_file) -> MainWindow:
    return _make(qtbot, tmp_path, fixtures_dir, exes, launches)


def _load(qtbot, window: MainWindow, path: Path):
    with qtbot.waitSignal(window.model_loaded, timeout=30000) as blocker:
        window.open_file(path)
    return blocker.args[0]


def test_docks_and_browser(window, fixtures_dir):
    assert window.files_dock.windowTitle() == "Files"
    assert window.tabifiedDockWidgets(window.files_dock) == []  # Section joins it only while a section is on
    assert window.file_browser.repository().root == fixtures_dir.resolve()
    model = window.file_browser.model
    assert [model.item(r).text() for r in range(model.rowCount())] == ["parts", "asm_demo", "box"]
    assert window.file_browser.message() == ""
    assert "tests" in window.repo_label.text()


def test_missing_root_shows_hint(qtbot, tmp_path, exes, launches, config_file):
    window = _make(qtbot, tmp_path, tmp_path / "does-not-exist", exes, launches)
    assert window.context.repository is None
    assert window.file_browser.repository() is None
    assert "not found" in window.file_browser.message()
    assert window.file_browser.hint_button.isVisible()


def test_part_activated_links_to_part_file(qtbot, window, fixtures_dir):
    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    window.viewport.select(["0/2"])
    assert window.status_label.text() == "Selected: GB4-PRT-0002-2 (GB4-PRT-0002) → parts\\GB4-PRT-0002.step"
    with qtbot.waitSignal(window.model_loaded, timeout=30000) as blocker:
        window.tree_panel.part_activated.emit("0/2")
    assert window.file_browser.current_entry().id == "parts/GB4-PRT-0002.step"
    model = blocker.args[0]
    assert model.part_count == 1
    assert model.root.name == "GB4-PRT-0002"
    assert window.current_path.name == "GB4-PRT-0002.step"


def test_open_part_action_uses_selection(qtbot, window, fixtures_dir):
    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    window.viewport.select(["0/3/0"])
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_part_action.trigger()
    assert window.current_path.name == "GB4-PRT-0003.step"


def test_part_without_file(qtbot, tmp_path, fixtures_dir, exes, launches, config_file, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(MainWindow, "_show_info", lambda self, title, text: shown.append(text))
    root = tmp_path / "repo"
    shutil.copytree(fixtures_dir, root)
    (root / "parts" / "GB4-PRT-0001.step").unlink()
    window = _make(qtbot, tmp_path, root, exes, launches)
    _load(qtbot, window, root / "asm_demo.step")
    window.tree_panel.part_activated.emit("0/0")
    assert "No STEP file named GB4-PRT-0001" in window.status_label.text()
    assert shown and str(root) in shown[0]
    assert not window.is_loading()


def test_edit_and_print_browser_selection(window, exes, launches, fixtures_dir):
    assert window.file_browser.select_entry("box.step")  # (a part-number file would go to the add-in on Edit)
    window.edit_action.trigger()
    target = str((fixtures_dir / "box.step").resolve())
    assert launches.edit == [[str(exes[0]), target]]
    window.print_action.trigger()
    assert launches.print == [[str(exes[1]), target]]
    assert "Bambu Studio" in window.status_label.text()


def test_edit_target_falls_back_to_part_and_open_file(qtbot, window, launches, fixtures_dir):
    _load(qtbot, window, fixtures_dir / "box.step")
    window.edit_action.trigger()  # nothing selected anywhere: the open file
    assert launches.edit[-1][1] == str((fixtures_dir / "box.step").resolve())
    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    window.viewport.select(["0/1"])  # selected part wins over nothing in the browser
    window.print_action.trigger()
    assert launches.print[-1][1] == str((fixtures_dir / "parts" / "GB4-PRT-0002.step").resolve())


def test_edit_not_configured_offers_settings(qtbot, tmp_path, fixtures_dir, exes, launches, config_file, monkeypatch):
    window = _make(qtbot, tmp_path, fixtures_dir, exes, launches, solidworks_exe="")
    asked: list[str] = []
    opened: list[bool] = []
    monkeypatch.setattr(MainWindow, "_ask_open_settings", lambda self, msg: asked.append(msg) or True)
    monkeypatch.setattr(MainWindow, "open_settings", lambda self: opened.append(True))
    window.file_browser.select_entry("box.step")
    window.edit_action.trigger()
    assert launches.edit == []
    assert asked and "Settings" in asked[0]
    assert opened == [True]


def test_launch_error_shows_critical(qtbot, tmp_path, fixtures_dir, exes, config_file, monkeypatch):
    def boom(argv):
        raise OSError("access denied")

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: shown.append(a[2]))
    sw, bambu = exes
    context = AppContext(
        Settings(repository_root=str(fixtures_dir), solidworks_exe=str(sw), bambu_studio_exe=str(bambu),
                 cache_dir=str(tmp_path / "cache")),
        editor_factory=lambda exe: SolidWorksEditor(exe, launcher=boom),
    )
    window = MainWindow(settings=QSettings(str(tmp_path / "qt.ini"), QSettings.Format.IniFormat), context=context)
    qtbot.addWidget(window)
    window.file_browser.select_entry("box.step")
    window.edit_target()
    assert shown and "access denied" in shown[0]
    assert window.status_label.text().startswith("Error:")


def test_set_repository_root(window, tmp_path, config_file, fixtures_dir):
    new_root = tmp_path / "other"
    (new_root / "sub").mkdir(parents=True)
    shutil.copy(fixtures_dir / "box.step", new_root / "only.step")
    window.context.set_repository_root(new_root)
    model = window.file_browser.model
    assert [model.item(r).text() for r in range(model.rowCount())] == ["sub", "only"]
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert saved["repository_root"] == str(new_root)
    assert saved["recent_repository_roots"][0] == str(new_root)
    assert window.repository_menu.actions()[-1].text() == str(new_root)


def test_browser_root_changed_signal(window, tmp_path, config_file):
    new_root = tmp_path / "picked"
    new_root.mkdir()
    window.file_browser.root_changed.emit(str(new_root))
    assert window.context.repository.root == new_root.resolve()
    assert json.loads(config_file.read_text(encoding="utf-8"))["repository_root"] == str(new_root)


def test_apply_settings_theme_and_root(window, tmp_path, config_file):
    import dataclasses

    from pdm_viewer.ui import theme

    new_root = tmp_path / "r2"
    new_root.mkdir()
    changed = window.apply_settings(dataclasses.replace(window.context.settings, theme="light",
                                                        repository_root=str(new_root)))
    assert changed == {"theme", "repository_root"}
    assert theme.current_theme() == "light"
    assert window.context.repository.root == new_root.resolve()
    assert json.loads(config_file.read_text(encoding="utf-8"))["theme"] == "light"
    window.apply_theme("dark")
    assert theme.current_theme() == "dark"


def test_cache_cached_status_and_clear(qtbot, window, fixtures_dir, tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache" / "tessellation"
    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    assert "(cached)" not in window.status_label.text()
    assert window.context.cache_size() > 0 and any(cache_dir.iterdir())
    model = _load(qtbot, window, fixtures_dir / "asm_demo.step")
    assert model.from_cache
    assert window.status_label.text().endswith("(cached)")
    assert "triangle" not in window.status_label.text()

    window._update_cache_action_text()
    assert human_size(window.context.cache_size()) in window.clear_cache_action.text()
    monkeypatch.setattr(MainWindow, "_confirm", lambda self, title, text: True)
    window.clear_cache_action.trigger()
    assert window.context.cache_size() == 0
    assert not [p for p in cache_dir.rglob("*") if p.is_file()]
    assert "cleared" in window.status_label.text()


def test_reset_layout_and_state_persist(qtbot, window, tmp_path):
    window.files_dock.hide()
    window.reset_layout()
    assert window.files_dock.isVisible()
    window.save_window_state()
    assert window.settings.value("window/state") is not None


def test_human_size():
    assert human_size(512) == "512 bytes"
    assert human_size(1536) == "1.5 KB"
    assert human_size(3 * 1024 ** 2) == "3.0 MB"


def test_enter_on_tree_opens_part(qtbot, window, fixtures_dir):
    from PySide6.QtCore import Qt

    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    tree = window.tree_panel.tree
    tree.setCurrentIndex(window.tree_panel.index_for("0/1"))
    tree.setFocus()
    qtbot.waitUntil(tree.hasFocus, timeout=2000)
    with qtbot.waitSignal(window.tree_panel.part_activated, timeout=2000) as blocker:
        qtbot.keyClick(tree, Qt.Key.Key_Return)
    assert blocker.args == ["0/1"]
    qtbot.waitUntil(lambda: window.current_path is not None and window.current_path.name == "GB4-PRT-0002.step",
                    timeout=30000)


def _click(qtbot, view, index):
    from PySide6.QtCore import Qt

    view.scrollTo(index)
    qtbot.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(index).center())


def test_reclick_makes_selection_the_target_again(qtbot, window, launches, fixtures_dir):
    """D1: re-clicking the already-current Files row / tree row must retarget Edit / Print."""
    _load(qtbot, window, fixtures_dir / "asm_demo.step")
    browser, tree = window.file_browser, window.tree_panel
    assert browser.select_entry("box.step")
    box_index = browser.tree.currentIndex()
    _click(qtbot, tree.tree, tree.index_for("0/3/0"))
    assert window.viewport.selected() == ["0/3/0"]
    window.print_action.trigger()
    assert launches.print[-1][1].endswith("GB4-PRT-0003.step")

    _click(qtbot, browser.tree, box_index)  # already current: no currentChanged
    assert browser.current_entry().id == "box.step"
    window.print_action.trigger()
    assert launches.print[-1][1] == str((fixtures_dir / "box.step").resolve())

    _click(qtbot, tree.tree, tree.index_for("0/3/0"))  # already selected: no selectionChanged
    window.print_action.trigger()
    assert launches.print[-1][1].endswith("GB4-PRT-0003.step")

    # A click on the part in the 3D view (part_clicked) also retargets.
    _click(qtbot, browser.tree, box_index)
    window.viewport.part_clicked.emit("0/3/0")
    window.print_action.trigger()  # (Print: Edit on a part-number file goes to the add-in)
    assert launches.print[-1][1].endswith("GB4-PRT-0003.step")


def test_programmatic_section_updates_panel_and_action(qtbot, window, fixtures_dir):
    """D2a: viewport.set_section in code is mirrored in the panel and the Section action."""
    from pdm_viewer.viewer.section import SectionState

    _load(qtbot, window, fixtures_dir / "parts" / "GB4-PRT-0002.step")
    emitted: list = []
    window.viewport.section_changed.connect(emitted.append)
    state = SectionState(axis="Z", position=20.0, enabled=True)
    window.viewport.set_section(state)
    assert emitted == [state]  # no feedback loop re-applied the panel's state
    assert window.viewport.section() == state
    panel = window.section_panel.state()
    assert (panel.axis, panel.enabled, panel.flipped, panel.capping) == ("Z", True, False, True)
    assert panel.position == pytest.approx(20.0)
    assert window.section_panel.axis_buttons["Z"].isChecked()
    assert window.section_action.isChecked()

    window.viewport.set_section(SectionState(axis="Y", position=0.0, flipped=True, enabled=False))
    assert not window.section_action.isChecked()
    assert not window.section_panel.enable_check.isChecked()
    assert window.section_panel.flip_button.isChecked()
    window.viewport.set_section(None)
    assert window.viewport.section() is None and not window.section_action.isChecked()

    # UI path still drives the viewport.
    window.section_action.trigger()
    assert window.viewport.section().enabled and window.viewport.section().axis == "Y"
    window.section_panel.axis_buttons["Z"].click()
    window.section_panel.spin.setValue(20.0)
    assert window.viewport.section() == SectionState(axis="Z", position=20.0, flipped=True, enabled=True)


def test_section_set_during_load_is_honoured(qtbot, window, fixtures_dir):
    """D2b: a set_section made after open_file started (load still running) survives the new-load reset."""
    from pdm_viewer.viewer.section import SectionState

    _load(qtbot, window, fixtures_dir / "box.step")
    window.section_action.trigger()  # a section from the previous model is still reset
    state = SectionState(axis="Z", position=20.0, enabled=True)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "parts" / "GB4-PRT-0002.step")
        assert window.is_loading()
        window.viewport.set_section(state)
    assert window.viewport.section() == state
    assert window.section_panel.state() == state
    assert window.section_action.isChecked()
    # The next load without a new set_section resets it.
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "box.step")
    assert window.viewport.section() is None and not window.section_action.isChecked()
