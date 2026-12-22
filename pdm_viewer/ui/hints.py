"""One-time hints shown by the main window (plan v2 item 5).

``show_bambu_single_instance_hint`` explains how to make Print reuse an open
Bambu Studio window. It appears at most once per run (tracked on the
``AppContext``) and never again after the user ticks "Don't show again"
(``Settings.bambu_hint_dismissed``, saved immediately).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtWidgets import QCheckBox, QMessageBox, QWidget

from pdm_viewer.printing.bambu_studio import SINGLE_INSTANCE_HINT

BAMBU_HINT_TITLE = "Bambu Studio opened a second window"
DONT_SHOW_AGAIN = "Don't show again"


def build_bambu_hint_box(parent: QWidget | None = None) -> QMessageBox:
    """The hint as an information box with a "Don't show again" check box (``box.checkBox()``)."""
    box = QMessageBox(QMessageBox.Icon.Information, BAMBU_HINT_TITLE, SINGLE_INSTANCE_HINT, parent=parent)
    box.addButton(QMessageBox.StandardButton.Ok)
    box.setCheckBox(QCheckBox(DONT_SHOW_AGAIN, box))
    return box


def show_bambu_single_instance_hint(
    parent: QWidget | None,
    context: Any,
    *,
    run: Callable[[QMessageBox], Any] | None = None,
) -> bool:
    """Show the Bambu single-instance hint unless dismissed or already shown this run.

    ``context`` is the ``AppContext`` (uses ``settings.bambu_hint_dismissed``,
    ``bambu_hint_shown_this_session`` and ``dismiss_bambu_hint()``). ``run``
    executes the box (default ``QMessageBox.exec``; tests pass a fake that ticks
    the check box). Returns True when the box was shown.
    """
    if getattr(context.settings, "bambu_hint_dismissed", False):
        return False
    if getattr(context, "bambu_hint_shown_this_session", False):
        return False
    context.bambu_hint_shown_this_session = True
    box = build_bambu_hint_box(parent)
    try:
        (run or QMessageBox.exec)(box)
        if box.checkBox() is not None and box.checkBox().isChecked():
            context.dismiss_bambu_hint()
    finally:
        box.deleteLater()
    return True
