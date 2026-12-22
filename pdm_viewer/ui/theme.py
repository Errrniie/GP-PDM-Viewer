"""Application themes (dark / light) and the themed icon helper (plan R8).

``apply_theme(app, name)`` sets the Fusion style, a palette and a stylesheet.
``icon(name)`` loads ``ui/icons/<name>.svg`` and recolours it for the active
theme (the SVGs are single-colour line art, see ``icon_set.py``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from pdm_viewer.ui.icon_set import ICON_DIR, ICON_NAMES, svg_text

log = logging.getLogger(__name__)

THEMES: tuple[str, ...] = ("dark", "light")
DEFAULT_THEME = "dark"
ACCENT = "#ff9a1a"
"""Matches the viewport's amber selection colour (``SELECTION_COLOR`` = 1.0, 0.6, 0.1)."""
_ICON_SIZES = (16, 20, 24, 32, 48)


@dataclass(frozen=True)
class Palette:
    window: str
    panel: str
    base: str
    alt_base: str
    border: str
    hover: str
    text: str
    dim_text: str
    icon: str
    icon_disabled: str
    accent: str = ACCENT
    accent_text: str = "#1a1a1a"


PALETTES: dict[str, Palette] = {
    "dark": Palette(
        window="#1e2024",
        panel="#26292e",
        base="#181a1d",
        alt_base="#1c1f23",
        border="#0f1012",
        hover="#353941",
        text="#dde1e6",
        dim_text="#8b929c",
        icon="#d6dae0",
        icon_disabled="#5c626b",
    ),
    "light": Palette(
        window="#eceef1",
        panel="#f6f7f9",
        base="#ffffff",
        alt_base="#f4f5f7",
        border="#c9cdd3",
        hover="#dfe3e8",
        text="#1f2328",
        dim_text="#6a717b",
        icon="#3a3f45",
        icon_disabled="#a9aeb5",
    ),
}

_current_theme = DEFAULT_THEME
_icon_cache: dict[tuple[str, str], QIcon] = {}


def normalize_theme(name: str | None) -> str:
    """``name`` if it is a known theme, else the default (dark)."""
    name = (name or "").strip().lower()
    return name if name in PALETTES else DEFAULT_THEME


def current_theme() -> str:
    return _current_theme


def colors(name: str | None = None) -> Palette:
    return PALETTES[normalize_theme(name or _current_theme)]


def build_palette(name: str) -> QPalette:
    c = colors(name)
    pal = QPalette()
    role, group = QPalette.ColorRole, QPalette.ColorGroup
    pal.setColor(role.Window, QColor(c.window))
    pal.setColor(role.WindowText, QColor(c.text))
    pal.setColor(role.Base, QColor(c.base))
    pal.setColor(role.AlternateBase, QColor(c.alt_base))
    pal.setColor(role.ToolTipBase, QColor(c.panel))
    pal.setColor(role.ToolTipText, QColor(c.text))
    pal.setColor(role.PlaceholderText, QColor(c.dim_text))
    pal.setColor(role.Text, QColor(c.text))
    pal.setColor(role.Button, QColor(c.panel))
    pal.setColor(role.ButtonText, QColor(c.text))
    pal.setColor(role.BrightText, QColor("#ff5050"))
    pal.setColor(role.Link, QColor(c.accent))
    pal.setColor(role.Highlight, QColor(c.accent))
    pal.setColor(role.HighlightedText, QColor(c.accent_text))
    pal.setColor(role.Light, QColor(c.hover))
    pal.setColor(role.Midlight, QColor(c.hover))
    pal.setColor(role.Mid, QColor(c.border))
    pal.setColor(role.Dark, QColor(c.border))
    pal.setColor(role.Shadow, QColor("#000000"))
    for r in (role.WindowText, role.Text, role.ButtonText):
        pal.setColor(group.Disabled, r, QColor(c.icon_disabled))
    pal.setColor(group.Disabled, role.Highlight, QColor(c.hover))
    return pal


def stylesheet(name: str) -> str:
    c = colors(name)
    sel_bg = "rgba(255, 154, 26, 0.30)" if normalize_theme(name) == "dark" else "rgba(255, 154, 26, 0.35)"
    return f"""
QMainWindow, QDialog {{ background: {c.window}; }}
QMainWindow::separator {{ background: {c.border}; width: 3px; height: 3px; }}
QMainWindow::separator:hover {{ background: {c.accent}; }}
QToolTip {{ color: {c.text}; background: {c.panel}; border: 1px solid {c.border}; padding: 4px; }}

QMenuBar {{ background: {c.panel}; border-bottom: 1px solid {c.border}; padding: 1px 4px; }}
QMenuBar::item {{ padding: 4px 10px; border-radius: 4px; background: transparent; }}
QMenuBar::item:selected {{ background: {c.hover}; }}
QMenu {{ background: {c.panel}; border: 1px solid {c.border}; padding: 4px; }}
QMenu::item {{ padding: 5px 26px 5px 26px; border-radius: 4px; }}
QMenu::item:selected {{ background: {sel_bg}; color: {c.text}; }}
QMenu::item:disabled {{ color: {c.icon_disabled}; }}
QMenu::separator {{ height: 1px; background: {c.border}; margin: 4px 8px; }}
QMenu::icon {{ padding-left: 6px; }}

QToolBar {{ background: {c.panel}; border: none; border-bottom: 1px solid {c.border}; padding: 3px 6px; spacing: 2px; }}
QToolBar::separator {{ background: {c.border}; width: 1px; margin: 4px 6px; }}
QToolButton {{ border: 1px solid transparent; border-radius: 5px; padding: 4px; color: {c.text}; }}
QToolButton:hover {{ background: {c.hover}; }}
QToolButton:pressed {{ background: {c.border}; }}
QToolButton:checked {{ background: {sel_bg}; border: 1px solid {c.accent}; }}
QToolButton:disabled {{ color: {c.icon_disabled}; }}

QDockWidget {{ color: {c.text}; titlebar-close-icon: none; }}
QDockWidget::title {{ background: {c.panel}; padding: 6px 8px; border-bottom: 1px solid {c.border}; text-align: left; }}
QTabBar::tab {{ background: {c.window}; color: {c.dim_text}; padding: 5px 14px; border: 1px solid {c.border};
               border-bottom: none; border-top-left-radius: 4px; border-top-right-radius: 4px; margin-right: 2px; }}
QTabBar::tab:selected {{ background: {c.panel}; color: {c.text}; border-top: 2px solid {c.accent}; }}
QTabBar::tab:hover:!selected {{ background: {c.hover}; }}

QTreeView {{ background: {c.base}; alternate-background-color: {c.alt_base}; border: 1px solid {c.border};
            border-radius: 4px; outline: 0; }}
QTreeView::item {{ padding: 2px 0px; }}
QTreeView::item:hover {{ background: {c.hover}; }}
QTreeView::item:selected {{ background: {sel_bg}; color: {c.text}; }}
QHeaderView::section {{ background: {c.panel}; color: {c.dim_text}; border: none; border-right: 1px solid {c.border};
                       border-bottom: 1px solid {c.border}; padding: 4px 6px; }}

QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox {{ background: {c.base}; border: 1px solid {c.border}; border-radius: 4px;
                                                padding: 3px 6px; selection-background-color: {c.accent};
                                                selection-color: {c.accent_text}; }}
QLineEdit:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border: 1px solid {c.accent}; }}
QPushButton {{ background: {c.panel}; border: 1px solid {c.border}; border-radius: 4px; padding: 5px 12px; }}
QPushButton:hover {{ background: {c.hover}; }}
QPushButton:checked {{ background: {sel_bg}; border: 1px solid {c.accent}; }}
QPushButton:default {{ border: 1px solid {c.accent}; }}
QPushButton:disabled {{ color: {c.icon_disabled}; }}
QCheckBox, QRadioButton, QLabel {{ background: transparent; }}

QStatusBar {{ background: {c.panel}; border-top: 1px solid {c.border}; color: {c.text}; }}
QStatusBar::item {{ border: none; }}
QStatusBar QLabel#repo_label {{ color: {c.dim_text}; padding: 0px 8px; }}
QProgressBar {{ background: {c.base}; border: 1px solid {c.border}; border-radius: 4px; text-align: center;
               color: {c.text}; max-height: 14px; }}
QProgressBar::chunk {{ background: {c.accent}; border-radius: 3px; }}

QSlider::groove:horizontal {{ height: 4px; background: {c.border}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {c.accent}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {c.text}; width: 14px; margin: -6px 0; border-radius: 7px; }}

QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar::handle {{ background: {c.hover}; border-radius: 4px; min-height: 24px; min-width: 24px; }}
QScrollBar::handle:hover {{ background: {c.dim_text}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QLabel#file_browser_hint {{ color: {c.dim_text}; padding: 12px; }}
QLabel#file_browser_root {{ color: {c.dim_text}; }}
"""


def apply_theme(app: QApplication, name: str | None) -> str:
    """Apply theme ``name`` (dark / light; unknown names fall back to dark). Returns the name used."""
    global _current_theme
    name = normalize_theme(name)
    app.setStyle("Fusion")
    app.setPalette(build_palette(name))
    app.setStyleSheet(stylesheet(name))
    _current_theme = name
    return name


def _svg_bytes(name: str) -> bytes:
    path = ICON_DIR / f"{name}.svg"
    try:
        return path.read_bytes()
    except OSError:
        log.debug("Icon file %s missing; using the built-in SVG", path)
        return svg_text(name).encode("utf-8")


def _render(renderer: QSvgRenderer, size: int, color: str) -> QPixmap:
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(image.rect(), QColor(color))
    painter.end()
    return QPixmap.fromImage(image)


def icon(name: str, theme: str | None = None) -> QIcon:
    """Themed icon ``name`` (one of ``ICON_NAMES``); a null QIcon for unknown names."""
    theme = normalize_theme(theme or _current_theme)
    key = (name, theme)
    cached = _icon_cache.get(key)
    if cached is not None:
        return cached
    if name not in ICON_NAMES:
        log.warning("Unknown icon %r", name)
        return QIcon()
    renderer = QSvgRenderer(QByteArray(_svg_bytes(name)))
    if not renderer.isValid():
        log.warning("Invalid SVG for icon %r", name)
        return QIcon()
    c = colors(theme)
    result = QIcon()
    for size in _ICON_SIZES:
        result.addPixmap(_render(renderer, size, c.icon), QIcon.Mode.Normal, QIcon.State.Off)
        result.addPixmap(_render(renderer, size, c.icon_disabled), QIcon.Mode.Disabled, QIcon.State.Off)
    _icon_cache[key] = result
    return result
