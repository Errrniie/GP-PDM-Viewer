"""Themes and the generated icon set."""

from __future__ import annotations

from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from pdm_viewer.ui import icon_set, theme


def test_apply_theme_sets_palette(qapp):
    try:
        assert theme.apply_theme(qapp, "dark") == "dark"
        assert qapp.palette().color(QPalette.ColorRole.Window).name() == theme.PALETTES["dark"].window
        assert qapp.palette().color(QPalette.ColorRole.Highlight).name() == theme.ACCENT
        assert "QToolBar" in qapp.styleSheet()
        assert theme.apply_theme(qapp, "light") == "light"
        assert qapp.palette().color(QPalette.ColorRole.Window).name() == theme.PALETTES["light"].window
        assert theme.current_theme() == "light"
        assert theme.apply_theme(qapp, "bogus") == "dark"
    finally:
        theme.apply_theme(qapp, "dark")


def test_every_icon_loads(qapp):
    assert isinstance(QApplication.instance(), QApplication)
    for name in icon_set.ICON_NAMES:
        for t in theme.THEMES:
            ic = theme.icon(name, t)
            assert not ic.isNull(), name
            assert not ic.pixmap(24, 24).isNull(), name
    assert theme.icon("no-such-icon").isNull()


def test_icons_are_recoloured_per_theme(qapp):
    dark = theme.icon("part", "dark").pixmap(24, 24).toImage()
    light = theme.icon("part", "light").pixmap(24, 24).toImage()
    def ink(img):
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if c.alpha() == 255:
                    return c.name()
        return None
    assert ink(dark) == theme.PALETTES["dark"].icon
    assert ink(light) == theme.PALETTES["light"].icon


def test_icon_files_present_and_current():
    required = {
        "open", "fit", "front", "top", "right", "iso", "perspective", "section", "hide", "show",
        "isolate", "edit", "print", "settings", "folder", "part", "assembly",
    }
    assert required <= set(icon_set.ICON_NAMES)
    for name in icon_set.ICON_NAMES:
        path = icon_set.ICON_DIR / f"{name}.svg"
        assert path.is_file(), path
        assert path.read_text(encoding="utf-8") == icon_set.svg_text(name), f"regenerate {path.name}"
