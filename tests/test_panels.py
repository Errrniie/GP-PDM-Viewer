"""Collapsible side panels (plan v2 item 1): toggles, memory, shortcuts, persistence, icons."""

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QByteArray, QSettings, Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDockWidget

from pdm_viewer.ui import main_window as mw
from pdm_viewer.ui import panel_toggles as pt
from pdm_viewer.ui.main_window import STATE_VERSION, MainWindow

LEFT, RIGHT = pt.LEFT, pt.RIGHT


# ---------------------------------------------------------------- helpers
def _settings(tmp_path, name: str = "qt.ini") -> QSettings:
    return QSettings(str(tmp_path / name), QSettings.Format.IniFormat)


def _window(qtbot, tmp_path, settings: QSettings | None = None, section: bool = False) -> MainWindow:
    """``section=True``: the Section tab is there too, behind Files (it only exists while a section is on)."""
    window = MainWindow(settings=settings or _settings(tmp_path))
    qtbot.addWidget(window)
    window.resize(1400, 860)  # roomy: restoring wide docks must not be squeezed by the viewport minimum
    window.show()
    qtbot.waitExposed(window)
    if section:
        window.panel_toggles.set_available(window.section_dock, True)
        window.files_dock.raise_()
    QApplication.processEvents()
    return window


def _near(actual: int, expected: int, tol: int = 6) -> bool:
    return abs(actual - expected) <= tol


def _all_open(window: MainWindow) -> bool:
    """Both sides open, without the Section tab (no section is on)."""
    both = all(d.isVisibleTo(window) for d in (window.tree_dock, window.files_dock))
    return both and not window.section_dock.isVisibleTo(window)


# ---------------------------------------------------------------- basics
def test_constants_and_state_version():
    assert STATE_VERSION == 3
    assert mw.STATE_VERSION == 3
    assert pt.LEFT_SHORTCUT == "Ctrl+B"
    assert pt.RIGHT_SHORTCUT == "Ctrl+Alt+B"
    assert set(pt.ICON_NAMES) == {LEFT, RIGHT}
    assert pt.ICON_NAMES[LEFT] == ("panel-left-on", "panel-left-off")
    assert pt.ICON_NAMES[RIGHT] == ("panel-right-on", "panel-right-off")


def test_starts_open_and_actions_checked(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    assert window.is_panel_open("left") and window.is_panel_open("right")
    assert window.toggle_left_panel.isCheckable() and window.toggle_right_panel.isCheckable()
    assert window.toggle_left_panel.isChecked() and window.toggle_right_panel.isChecked()
    assert window.toggle_left_panel is window.panel_toggles.left_action
    assert window.toggle_right_panel is window.panel_toggles.right_action
    assert window.panel_toggles.action(LEFT) is window.toggle_left_panel
    assert window.panel_toggles.action(RIGHT) is window.toggle_right_panel
    assert window.toggle_left_panel.objectName() != window.toggle_right_panel.objectName()
    assert window.toggle_left_panel.shortcut().toString() == "Ctrl+B"
    assert window.toggle_right_panel.shortcut().toString() == "Ctrl+Alt+B"
    assert window.panel_toggles.memory(LEFT) is None and window.panel_toggles.memory(RIGHT) is None


def test_action_rejects_other_areas(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    with pytest.raises(ValueError):
        window.panel_toggles.action(Qt.DockWidgetArea.TopDockWidgetArea)
    with pytest.raises(ValueError):
        window.set_panel_open("middle", True)
    with pytest.raises(ValueError):
        window.is_panel_open("top")


def test_docks_per_side(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    toggles = window.panel_toggles
    assert toggles.docks(LEFT) == [window.tree_dock]
    assert set(toggles.docks(RIGHT)) == {window.files_dock, window.section_dock}
    assert set(toggles.open_docks(RIGHT)) == {window.files_dock, window.section_dock}
    toggles.set_available(window.section_dock, False)
    assert toggles.docks(RIGHT) == toggles.open_docks(RIGHT) == [window.files_dock]


# ---------------------------------------------------------------- toggling
def test_left_toggle_hides_only_left(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.toggle_left_panel.trigger()
    assert not window.tree_dock.isVisibleTo(window)
    assert window.files_dock.isVisibleTo(window) and window.section_dock.isVisibleTo(window)
    assert not window.toggle_left_panel.isChecked()
    assert window.toggle_right_panel.isChecked()
    assert not window.is_panel_open("left") and window.is_panel_open("right")
    window.toggle_left_panel.trigger()
    assert window.tree_dock.isVisibleTo(window)
    assert window.toggle_left_panel.isChecked()


def test_right_toggle_hides_both_right_docks_only(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.toggle_right_panel.trigger()
    assert not window.files_dock.isVisibleTo(window)
    assert not window.section_dock.isVisibleTo(window)
    assert window.tree_dock.isVisibleTo(window)
    assert not window.toggle_right_panel.isChecked() and window.toggle_left_panel.isChecked()
    window.toggle_right_panel.trigger()
    assert window.files_dock.isVisibleTo(window) and window.section_dock.isVisibleTo(window)
    assert window.toggle_right_panel.isChecked()


def test_viewport_gets_wider_when_a_side_collapses(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    before = window.viewport.width()
    window.set_panel_open("right", False)
    qtbot.waitUntil(lambda: window.viewport.width() > before + 100, timeout=5000)
    wide = window.viewport.width()
    window.set_panel_open("left", False)
    qtbot.waitUntil(lambda: window.viewport.width() > wide + 100, timeout=5000)
    window.set_panel_open("left", True)
    window.set_panel_open("right", True)
    qtbot.waitUntil(lambda: _near(window.viewport.width(), before, 12), timeout=5000)


def test_both_sides_collapsed_and_restored(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.set_panel_open("left", False)
    window.set_panel_open("right", False)
    assert not any(d.isVisibleTo(window) for d in (window.tree_dock, window.files_dock, window.section_dock))
    window.set_panel_open("right", True)
    window.set_panel_open("left", True)
    assert _all_open(window)


def test_set_open_is_idempotent(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.set_panel_open("left", True)  # already open
    assert window.is_panel_open("left")
    window.set_panel_open("left", False)
    window.set_panel_open("left", False)  # already collapsed: must not lose the memory
    assert window.panel_toggles.memory(LEFT) is not None
    window.set_panel_open("left", True)
    window.set_panel_open("left", True)
    assert window.tree_dock.isVisibleTo(window)
    assert window.tree_dock.width() > 100


def test_toggle_method_flips(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.panel_toggles.toggle(RIGHT)
    assert not window.is_panel_open("right")
    window.panel_toggles.toggle(RIGHT)
    assert window.is_panel_open("right")


def test_side_toggled_signal(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    seen: list[tuple] = []
    window.panel_toggles.side_toggled.connect(lambda area, is_open: seen.append((area, is_open)))
    window.set_panel_open("left", False)
    window.set_panel_open("left", True)
    assert seen == [(LEFT, False), (LEFT, True)]


# ---------------------------------------------------------------- memory: widths and raised tab
def test_widths_restored_after_collapse(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    left0, right0 = window.tree_dock.width(), window.files_dock.width()
    window.set_panel_open("left", False)
    window.set_panel_open("right", False)
    mem_l, mem_r = window.panel_toggles.memory(LEFT), window.panel_toggles.memory(RIGHT)
    assert mem_l is not None and mem_r is not None
    assert _near(mem_l.widths["assembly_dock"], left0)
    assert _near(mem_r.widths["files_dock"], right0)
    window.set_panel_open("left", True)
    window.set_panel_open("right", True)
    qtbot.waitUntil(lambda: _near(window.tree_dock.width(), left0), timeout=5000)
    qtbot.waitUntil(lambda: _near(window.files_dock.width(), right0), timeout=5000)
    assert window.panel_toggles.memory(LEFT) is None and window.panel_toggles.memory(RIGHT) is None


def test_widths_restored_after_user_resize(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.resizeDocks([window.tree_dock, window.files_dock], [420, 340], Qt.Orientation.Horizontal)
    qtbot.waitUntil(lambda: _near(window.tree_dock.width(), 420, 10), timeout=5000)
    qtbot.waitUntil(lambda: _near(window.files_dock.width(), 340, 10), timeout=5000)
    left_w, right_w = window.tree_dock.width(), window.files_dock.width()
    window.set_panel_open("left", False)
    window.set_panel_open("right", False)
    assert _near(window.panel_toggles.memory(LEFT).widths["assembly_dock"], left_w)
    assert _near(window.panel_toggles.memory(RIGHT).widths["files_dock"], right_w)
    window.set_panel_open("left", True)
    window.set_panel_open("right", True)
    qtbot.waitUntil(lambda: _near(window.tree_dock.width(), left_w, 10), timeout=5000)
    qtbot.waitUntil(lambda: _near(window.files_dock.width(), right_w, 10), timeout=5000)


@pytest.mark.parametrize("raised_name", ["section", "files"])
def test_raised_tab_restored(qtbot, tmp_path, raised_name):
    window = _window(qtbot, tmp_path, section=True)
    dock = window.section_dock if raised_name == "section" else window.files_dock
    other = window.files_dock if raised_name == "section" else window.section_dock
    dock.raise_()
    qtbot.waitUntil(lambda: not dock.visibleRegion().isEmpty() and other.visibleRegion().isEmpty(), timeout=5000)
    window.set_panel_open("right", False)
    mem = window.panel_toggles.memory(RIGHT)
    assert mem is not None and mem.raised == [dock.objectName()]
    # the other tab is raised while collapsed? it is hidden anyway; restore must bring ``dock`` back on top
    window.set_panel_open("right", True)
    qtbot.waitUntil(lambda: not dock.visibleRegion().isEmpty(), timeout=5000)
    assert other.visibleRegion().isEmpty()


def test_collapse_restore_twice_keeps_raised_tab(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.section_dock.raise_()
    qtbot.waitUntil(lambda: not window.section_dock.visibleRegion().isEmpty(), timeout=5000)
    for _ in range(2):
        window.set_panel_open("right", False)
        window.set_panel_open("right", True)
        qtbot.waitUntil(lambda: not window.section_dock.visibleRegion().isEmpty(), timeout=5000)
        assert window.files_dock.visibleRegion().isEmpty()


# ---------------------------------------------------------------- shortcuts
def test_ctrl_b_shortcut_toggles_left(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.activateWindow()
    window.viewport.setFocus()
    QTest.keyClick(window.viewport, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: not window.is_panel_open("left"), timeout=3000)
    assert window.is_panel_open("right")
    QTest.keyClick(window.viewport, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: window.is_panel_open("left"), timeout=3000)


def test_ctrl_alt_b_shortcut_toggles_right(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.activateWindow()
    window.viewport.setFocus()
    mods = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
    QTest.keyClick(window.viewport, Qt.Key.Key_B, mods)
    qtbot.waitUntil(lambda: not window.is_panel_open("right"), timeout=3000)
    assert window.is_panel_open("left")
    QTest.keyClick(window.viewport, Qt.Key.Key_B, mods)
    qtbot.waitUntil(lambda: window.is_panel_open("right"), timeout=3000)


def test_shortcuts_unique_across_window_actions(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    actions: dict[int, QAction] = {}
    for act in [*window.actions(), *window.findChildren(QAction), *window.toolbar.actions()]:
        actions[id(act)] = act
    for menu_action in window.menuBar().actions():
        menu = menu_action.menu()
        if menu is not None:
            for act in menu.actions():
                actions[id(act)] = act
    seen: dict[str, list[str]] = {}
    for act in actions.values():
        for seq in act.shortcuts():
            key = seq.toString()
            if key:
                seen.setdefault(key, []).append(act.text() or act.objectName())
    dupes = {k: v for k, v in seen.items() if len(v) > 1}
    assert not dupes, f"duplicate shortcuts: {dupes}"
    assert seen["Ctrl+B"] == [window.toggle_left_panel.text()]
    assert seen["Ctrl+Alt+B"] == [window.toggle_right_panel.text()]


def test_shortcut_works_with_menu_and_toolbar_hidden(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.menuBar().hide()
    window.toolbar.hide()
    window.activateWindow()
    window.viewport.setFocus()
    QTest.keyClick(window.viewport, Qt.Key.Key_B, Qt.KeyboardModifier.ControlModifier)
    qtbot.waitUntil(lambda: not window.is_panel_open("left"), timeout=3000)


# ---------------------------------------------------------------- action <-> dock sync
def test_close_buttons_sync_left_action(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.tree_dock.close()  # the dock's own close button
    assert not window.toggle_left_panel.isChecked()
    assert not window.is_panel_open("left")
    # side action then re-shows everything on that side (no memory)
    assert window.panel_toggles.memory(LEFT) is None
    window.toggle_left_panel.trigger()
    assert window.tree_dock.isVisibleTo(window)
    assert window.toggle_left_panel.isChecked()


def test_closing_one_right_dock_keeps_side_open(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.section_dock.close()
    assert window.toggle_right_panel.isChecked()
    assert window.is_panel_open("right")
    window.files_dock.close()
    assert not window.toggle_right_panel.isChecked()
    window.toggle_right_panel.trigger()  # nothing remembered: everything on the side comes back
    assert window.files_dock.isVisibleTo(window) and window.section_dock.isVisibleTo(window)


def test_view_menu_dock_toggles_sync_action(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.tree_dock.toggleViewAction().trigger()
    assert not window.toggle_left_panel.isChecked()
    window.tree_dock.toggleViewAction().trigger()
    assert window.toggle_left_panel.isChecked()
    window.files_dock.toggleViewAction().trigger()
    assert window.toggle_right_panel.isChecked()  # Section still open
    window.section_dock.toggleViewAction().trigger()
    assert not window.toggle_right_panel.isChecked()
    window.section_dock.toggleViewAction().trigger()
    assert window.toggle_right_panel.isChecked()


def test_reopening_one_dock_after_collapse_drops_memory(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.set_panel_open("right", False)
    assert window.panel_toggles.memory(RIGHT) is not None
    window.section_dock.toggleViewAction().trigger()  # user opens just Section from the View menu
    assert window.toggle_right_panel.isChecked()
    assert window.panel_toggles.memory(RIGHT) is None
    assert window.section_dock.isVisibleTo(window)
    assert not window.files_dock.isVisibleTo(window)
    window.toggle_right_panel.trigger()  # collapse
    assert not window.section_dock.isVisibleTo(window)
    window.toggle_right_panel.trigger()  # restore
    assert window.section_dock.isVisibleTo(window)


def test_menu_action_triggers_collapse(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    view_actions = window.view_menu.actions()
    assert window.toggle_left_panel in view_actions
    assert window.toggle_right_panel in view_actions
    window.toggle_right_panel.trigger()
    assert not window.is_panel_open("right")


def test_view_menu_contains_both_actions_and_dock_toggles(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    actions = window.view_menu.actions()
    assert actions.count(window.toggle_left_panel) == 1
    assert actions.count(window.toggle_right_panel) == 1
    for dock in (window.tree_dock, window.files_dock, window.section_dock):
        assert dock.toggleViewAction() in actions
    texts = [a.text().replace("&", "") for a in actions]
    assert "Toggle Left Panel" in texts and "Toggle Right Panel" in texts


def test_toolbar_has_toggles_at_right_end(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    actions = window.toolbar.actions()
    assert window.toggle_left_panel in actions and window.toggle_right_panel in actions
    assert actions.index(window.toggle_left_panel) > actions.index(window.settings_action)
    assert actions[-2:] == [window.toggle_left_panel, window.toggle_right_panel]
    left_btn = window.toolbar.widgetForAction(window.toggle_left_panel)
    settings_btn = window.toolbar.widgetForAction(window.settings_action)
    assert left_btn.geometry().x() > settings_btn.geometry().x()


# ---------------------------------------------------------------- icons
def test_icons_switch_on_off(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    icons = window.toolbar._icons
    assert icons[window.toggle_left_panel] == "panel-left-on"
    assert icons[window.toggle_right_panel] == "panel-right-on"
    window.set_panel_open("left", False)
    assert icons[window.toggle_left_panel] == "panel-left-off"
    assert icons[window.toggle_right_panel] == "panel-right-on"
    window.set_panel_open("right", False)
    assert icons[window.toggle_right_panel] == "panel-right-off"
    window.set_panel_open("left", True)
    window.set_panel_open("right", True)
    assert icons[window.toggle_left_panel] == "panel-left-on"
    assert icons[window.toggle_right_panel] == "panel-right-on"


def test_icons_follow_dock_close_buttons(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.tree_dock.close()
    assert window.toolbar._icons[window.toggle_left_panel] == "panel-left-off"
    window.tree_dock.show()
    assert window.toolbar._icons[window.toggle_left_panel] == "panel-left-on"


def test_on_and_off_icons_differ_in_pixels_both_themes(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    for theme_name in ("dark", "light"):
        window.apply_theme(theme_name)
        window.set_panel_open("left", True)
        on = window.toggle_left_panel.icon().pixmap(32, 32).toImage()
        window.set_panel_open("left", False)
        off = window.toggle_left_panel.icon().pixmap(32, 32).toImage()
        assert not on.isNull() and not off.isNull()
        assert on != off, f"on/off icons identical in {theme_name} theme"
        window.set_panel_open("left", True)
    window.apply_theme("dark")


def test_icon_files_exist():
    from pdm_viewer.ui import theme

    for names in pt.ICON_NAMES.values():
        for name in names:
            assert not theme.icon(name).isNull(), name


def test_theme_switch_keeps_icon_state(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.set_panel_open("right", False)
    window.apply_theme("light")
    assert window.toolbar._icons[window.toggle_right_panel] == "panel-right-off"
    assert not window.toggle_right_panel.icon().isNull()
    window.apply_theme("dark")
    assert window.toolbar._icons[window.toggle_right_panel] == "panel-right-off"


# ---------------------------------------------------------------- docks moved / floating
def test_dock_moved_to_other_area_then_toggled(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.addDockWidget(LEFT, window.section_dock)  # Section moves to the left
    QApplication.processEvents()
    toggles = window.panel_toggles
    assert window.section_dock in toggles.docks(LEFT)
    assert window.section_dock not in toggles.docks(RIGHT)
    assert window.section_dock.isVisibleTo(window)
    window.set_panel_open("left", False)
    assert not window.tree_dock.isVisibleTo(window)
    assert not window.section_dock.isVisibleTo(window)
    assert window.files_dock.isVisibleTo(window)
    assert window.is_panel_open("right")
    window.set_panel_open("left", True)
    assert window.tree_dock.isVisibleTo(window) and window.section_dock.isVisibleTo(window)
    window.set_panel_open("right", False)
    assert not window.files_dock.isVisibleTo(window)
    assert window.section_dock.isVisibleTo(window)  # still on the left


def test_dock_moved_while_collapsed(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.set_panel_open("right", False)
    # Files is moved to the left while the right side is collapsed.
    window.addDockWidget(LEFT, window.files_dock)
    QApplication.processEvents()
    window.set_panel_open("right", True)  # must not crash; shows what is still on the right
    assert window.section_dock.isVisibleTo(window)
    assert window.is_panel_open("right") == window.section_dock.isVisibleTo(window)


def test_floating_dock_is_ignored(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.files_dock.setFloating(True)
    QApplication.processEvents()
    assert window.files_dock not in window.panel_toggles.docks(RIGHT)
    window.set_panel_open("right", False)
    assert not window.section_dock.isVisibleTo(window)
    assert window.files_dock.isFloating()
    assert window.files_dock.isVisible()  # a floating window stays put
    window.set_panel_open("right", True)
    assert window.section_dock.isVisibleTo(window)
    window.files_dock.setFloating(False)


def test_all_right_docks_floating_means_side_closed(qtbot, tmp_path):
    window = _window(qtbot, tmp_path, section=True)
    window.files_dock.setFloating(True)
    window.section_dock.setFloating(True)
    QApplication.processEvents()
    assert not window.is_panel_open("right")
    assert not window.toggle_right_panel.isChecked()
    window.files_dock.setFloating(False)
    window.section_dock.setFloating(False)
    QApplication.processEvents()
    assert window.toggle_right_panel.isChecked()


def test_enabling_section_with_right_collapsed_reopens_right(qtbot, tmp_path, fixtures_dir):
    window = _window(qtbot, tmp_path)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "asm_demo.step")  # Section View is disabled without a model
    window.set_panel_open("right", False)
    assert not window.section_action.isChecked()
    window.section_action.trigger()  # the S shortcut / toolbar button
    assert window.section_action.isChecked()
    qtbot.waitUntil(lambda: window.is_panel_open("right"), timeout=3000)
    assert window.toggle_right_panel.isChecked()
    assert window.section_dock.isVisibleTo(window)
    qtbot.waitUntil(lambda: not window.section_dock.visibleRegion().isEmpty(), timeout=3000)


# ---------------------------------------------------------------- reset layout
def test_reset_layout_opens_both_sides(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.set_panel_open("left", False)
    window.set_panel_open("right", False)
    window.reset_layout()
    assert _all_open(window)
    assert window.toggle_left_panel.isChecked() and window.toggle_right_panel.isChecked()
    assert window.panel_toggles.memory(LEFT) is None and window.panel_toggles.memory(RIGHT) is None
    qtbot.waitUntil(lambda: _near(window.tree_dock.width(), mw.TREE_DOCK_WIDTH, 15), timeout=5000)
    qtbot.waitUntil(lambda: _near(window.files_dock.width(), mw.RIGHT_DOCK_WIDTH, 15), timeout=5000)


def test_reset_layout_action_restores_after_chaos(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    window.files_dock.setFloating(True)
    window.tree_dock.close()
    window.reset_layout_action.trigger()
    assert not window.files_dock.isFloating()
    assert _all_open(window)
    assert window.panel_toggles.docks(RIGHT) and window.panel_toggles.docks(LEFT) == [window.tree_dock]
    # toggles still work afterwards
    window.set_panel_open("left", False)
    assert not window.tree_dock.isVisibleTo(window)


# ---------------------------------------------------------------- persistence
def test_old_version_2_state_is_discarded(qtbot, tmp_path):
    donor = MainWindow(settings=_settings(tmp_path, "donor.ini"))
    qtbot.addWidget(donor)
    donor.show()
    donor.tree_dock.hide()
    old_state = donor.saveState(2)
    settings = _settings(tmp_path)
    settings.setValue("window/state", old_state)
    settings.setValue("window/panels", "not json at all")
    settings.sync()
    assert STATE_VERSION != 2
    window = _window(qtbot, tmp_path, _settings(tmp_path))
    assert _all_open(window)  # the old state (tree hidden) was ignored
    assert window.toggle_left_panel.isChecked() and window.toggle_right_panel.isChecked()
    assert window.panel_toggles.memory(LEFT) is None


def test_corrupt_saved_state_is_ignored(qtbot, tmp_path):
    settings = _settings(tmp_path)
    settings.setValue("window/state", QByteArray(b"garbage-not-a-state"))
    settings.setValue("window/panels", json.dumps({"left": "oops", "right": {"widths": [1, 2]}}))
    settings.sync()
    window = _window(qtbot, tmp_path, _settings(tmp_path))
    assert _all_open(window)
    assert window.panel_toggles.memory(LEFT) is None and window.panel_toggles.memory(RIGHT) is None


def test_round_trip_collapsed_right_stays_collapsed(qtbot, tmp_path):
    window1 = _window(qtbot, tmp_path, section=True)
    window1.resizeDocks([window1.tree_dock], [350], Qt.Orientation.Horizontal)
    qtbot.waitUntil(lambda: _near(window1.tree_dock.width(), 350, 10), timeout=5000)
    window1.section_dock.raise_()
    qtbot.waitUntil(lambda: not window1.section_dock.visibleRegion().isEmpty(), timeout=5000)
    right_w = window1.section_dock.width()
    window1.set_panel_open("right", False)
    window1.close()
    saved = _settings(tmp_path)
    assert saved.value("window/panels")

    window2 = _window(qtbot, tmp_path, _settings(tmp_path))
    assert not window2.is_panel_open("right")
    assert window2.is_panel_open("left")
    assert not window2.toggle_right_panel.isChecked()
    assert window2.toggle_left_panel.isChecked()
    mem = window2.panel_toggles.memory(RIGHT)
    assert mem is not None
    assert set(mem.widths) == {"files_dock", "section_dock"}
    assert _near(mem.widths["section_dock"], right_w)
    assert mem.raised == ["section_dock"]
    assert window2.panel_toggles.memory(LEFT) is None
    window2.set_panel_open("right", True)
    assert _all_open(window2)  # Section was in front, but the new session has no section on
    qtbot.waitUntil(lambda: _near(window2.files_dock.width(), right_w, 12), timeout=5000)
    assert _near(window2.tree_dock.width(), 350, 15)


def test_round_trip_both_collapsed(qtbot, tmp_path):
    window1 = _window(qtbot, tmp_path)
    left_w = window1.tree_dock.width()
    window1.set_panel_open("left", False)
    window1.set_panel_open("right", False)
    window1.close()
    window2 = _window(qtbot, tmp_path, _settings(tmp_path))
    assert not window2.is_panel_open("left") and not window2.is_panel_open("right")
    assert not window2.toggle_left_panel.isChecked() and not window2.toggle_right_panel.isChecked()
    assert _near(window2.panel_toggles.memory(LEFT).widths["assembly_dock"], left_w)
    window2.set_panel_open("left", True)
    window2.set_panel_open("right", True)
    assert _all_open(window2)


def test_round_trip_open_layout_has_no_memory(qtbot, tmp_path):
    window1 = _window(qtbot, tmp_path)
    window1.close()
    data = json.loads(_settings(tmp_path).value("window/panels"))
    assert data == {}
    window2 = _window(qtbot, tmp_path, _settings(tmp_path))
    assert _all_open(window2)


def test_save_and_load_memory_api(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    toggles = window.panel_toggles
    window.set_panel_open("left", False)
    text = toggles.save_memory()
    data = json.loads(text)
    assert set(data) == {"left"}
    assert data["left"]["widths"]["assembly_dock"] > 0
    toggles.clear_memory()
    assert toggles.memory(LEFT) is None
    toggles.load_memory(text)  # left is still collapsed: adopted
    assert toggles.memory(LEFT).widths == data["left"]["widths"]
    # open side: entry ignored
    toggles.load_memory(json.dumps({"right": {"widths": {"files_dock": 200}, "raised": []}}))
    assert toggles.memory(RIGHT) is None
    # junk
    for junk in (None, "", "{", "[]", "123", json.dumps({"left": {"widths": {"x": -1}}}), 5):
        toggles.load_memory(junk)
    assert toggles.memory(LEFT).widths == data["left"]["widths"]


# ---------------------------------------------------------------- splitter double-click
def test_separator_side_at_finds_splitters(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    toggles = window.panel_toggles
    central = window.centralWidget().geometry()
    y = central.center().y()
    from PySide6.QtCore import QPoint

    left_edge = window.tree_dock.geometry().right()
    right_edge = window.files_dock.geometry().left()
    gap_left = (left_edge + central.left()) // 2
    gap_right = (central.right() + right_edge) // 2
    if central.left() - left_edge > 1:
        assert toggles.separator_side_at(QPoint(gap_left, y)) == LEFT
    if right_edge - central.right() > 1:
        assert toggles.separator_side_at(QPoint(gap_right, y)) == RIGHT
    assert toggles.separator_side_at(QPoint(central.center().x(), y)) is None
    assert toggles.separator_side_at(QPoint(window.tree_dock.geometry().center().x(), y)) is None


def test_splitter_double_click_collapses_side(qtbot, tmp_path):
    from PySide6.QtCore import QEvent, QPoint, QPointF
    from PySide6.QtGui import QMouseEvent

    window = _window(qtbot, tmp_path)
    toggles = window.panel_toggles
    central = window.centralWidget().geometry()
    y = central.center().y()
    gap = None
    for x in range(window.tree_dock.geometry().right(), central.left() + 1):
        if toggles.separator_side_at(QPoint(x, y)) == LEFT:
            gap = x
            break
    if gap is None:
        pytest.skip("no splitter gap found in this platform's dock layout")
    pos = QPointF(gap, y)
    event = QMouseEvent(
        QEvent.Type.MouseButtonDblClick, pos, window.mapToGlobal(pos),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(window, event)
    assert not window.is_panel_open("left")
    assert window.is_panel_open("right")
    window.set_panel_open("left", True)
    assert window.tree_dock.isVisibleTo(window)


# ---------------------------------------------------------------- robustness
def test_rapid_toggling_is_stable(qtbot, tmp_path):
    window = _window(qtbot, tmp_path)
    left0, right0 = window.tree_dock.width(), window.files_dock.width()
    for _ in range(25):
        window.toggle_left_panel.trigger()
        window.toggle_right_panel.trigger()
    # 25 toggles each: odd count -> collapsed
    assert not window.is_panel_open("left") and not window.is_panel_open("right")
    window.toggle_left_panel.trigger()
    window.toggle_right_panel.trigger()
    assert _all_open(window)
    qtbot.waitUntil(lambda: _near(window.tree_dock.width(), left0, 10), timeout=5000)
    qtbot.waitUntil(lambda: _near(window.files_dock.width(), right0, 10), timeout=5000)


def test_toggle_during_and_after_model_load(qtbot, tmp_path, fixtures_dir):
    window = _window(qtbot, tmp_path)
    window.set_panel_open("left", False)
    with qtbot.waitSignal(window.model_loaded, timeout=30000):
        window.open_file(fixtures_dir / "asm_demo.step")
    assert not window.is_panel_open("left")
    assert window.tree_panel is not None
    window.set_panel_open("left", True)
    assert window.tree_dock.isVisibleTo(window)


def test_window_without_show_does_not_crash(qtbot, tmp_path):
    window = MainWindow(settings=_settings(tmp_path))
    qtbot.addWidget(window)  # never shown
    window.set_panel_open("left", False)
    window.set_panel_open("left", True)
    assert window.toggle_left_panel.isChecked()
