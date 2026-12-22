"""Loading pop-up (plan v2 item 6).

:class:`LoadDialog` is a small non-modal, frameless tool window centred over an
anchor widget (the viewport). It shows the file name, the current step text, a
progress bar with the percentage, the elapsed time and a **Hide** button.

Life cycle, driven by the main window for the *current* load only::

    dialog.start("asm.step")        # arms the show timer, resets everything
    dialog.set_progress(30, "Transferring geometry")
    dialog.finish()                 # load done: closes (or never appears)
    dialog.fail("Could not read …") # True if the error is being shown in the dialog

* The window appears only if the load is still running ``show_delay_ms``
  (default :data:`SHOW_DELAY_MS` = 250 ms) after :meth:`start`, so cached loads
  never flash it.
* While the loader is reading / transferring the STEP file (values in
  ``[BUSY_FROM, BUSY_UNTIL)`` = 5 … 49, which jump 5 → 30 → 50 with nothing in
  between) the bar runs a busy animation; from "Building assembly tree" (50) on it
  is numeric again. The percentage text always shows the last value received.
* **Hide** hides it for the rest of this load; the next :meth:`start` arms it again.
  (The window never takes keyboard focus, so it has no keyboard handling of its own.)
* :meth:`fail` while visible shows the error for ``failure_ms`` (default
  :data:`FAILURE_DISPLAY_MS` = 2 s) and then closes; while not visible it does nothing
  and returns False (the caller reports the error its usual way).
"""

from __future__ import annotations

from PySide6.QtCore import QElapsedTimer, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.ui import theme

SHOW_DELAY_MS = 250
"""A load must still be running this long after it started before the dialog appears."""
FAILURE_DISPLAY_MS = 2000
"""How long a failure stays visible in the dialog before it closes."""
ELAPSED_TICK_MS = 200
BUSY_FROM = 5
BUSY_UNTIL = 50
"""Loader progress values in ``[BUSY_FROM, BUSY_UNTIL)`` show the busy (indeterminate) bar."""
DIALOG_WIDTH = 380

ERROR_COLORS = {"dark": "#ff6b6b", "light": "#c62828"}


def is_busy_value(value: int) -> bool:
    """True for loader values reported while the STEP file is read / transferred."""
    return BUSY_FROM <= value < BUSY_UNTIL


def format_elapsed(msecs: int) -> str:
    """``"0.4 s"``, ``"9.9 s"``, ``"10 s"``, ``"59 s"``, ``"1:05"``.

    Rounded to tenths first, so 9950-9999 ms reads ``"10 s"`` rather than ``"10.0 s"``;
    from 10 s on whole seconds are shown (truncated, like a clock).
    """
    tenths = round(max(0, msecs) / 100)
    if tenths < 100:
        return f"{tenths / 10:.1f} s"
    seconds = max(10, int(msecs) // 1000)  # 9950-9999 ms rounds up to 10.0 s
    if seconds < 60:
        return f"{seconds} s"
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}:{secs:02d}"


class LoadDialog(QDialog):
    """Non-modal loading pop-up; see the module docstring.

    Public widgets (for tests): ``title_label``, ``step_label``, ``progress_bar``,
    ``percent_label``, ``elapsed_label``, ``error_label``, ``hide_button``.
    State: ``file_name``, ``value``, ``step_text``, ``is_active`` (a load is being
    tracked), ``is_busy`` (bar indeterminate), ``hidden_by_user``, ``failed``.
    Timers: ``show_timer``, ``close_timer``, ``tick_timer``.
    """

    hide_requested = Signal()  # the user pressed Hide

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        anchor: QWidget | None = None,
        show_delay_ms: int | None = None,
        failure_ms: int | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("load_dialog")
        self.setWindowTitle("Loading")
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setWindowFlags(
            Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.anchor = anchor
        self.show_delay_ms = SHOW_DELAY_MS if show_delay_ms is None else int(show_delay_ms)
        self.failure_ms = FAILURE_DISPLAY_MS if failure_ms is None else int(failure_ms)

        self.file_name = ""
        self.value = 0
        self.step_text = ""
        self.is_active = False
        self.is_busy = False
        self.hidden_by_user = False
        self.failed = False
        self._elapsed = QElapsedTimer()

        self.show_timer = QTimer(self)
        self.show_timer.setSingleShot(True)
        self.show_timer.timeout.connect(self._on_show_timer)
        self.close_timer = QTimer(self)
        self.close_timer.setSingleShot(True)
        self.close_timer.timeout.connect(self._close_now)
        self.tick_timer = QTimer(self)
        self.tick_timer.setInterval(ELAPSED_TICK_MS)
        self.tick_timer.timeout.connect(self._update_elapsed)

        self._build()
        self.refresh_style()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.card = QFrame(self)
        self.card.setObjectName("load_dialog_card")
        outer.addWidget(self.card)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)

        self.title_label = QLabel("Loading", self.card)
        self.title_label.setObjectName("load_dialog_title")
        self.title_label.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        layout.addWidget(self.title_label)

        self.step_label = QLabel("", self.card)
        self.step_label.setObjectName("load_dialog_step")
        layout.addWidget(self.step_label)

        bar_row = QHBoxLayout()
        bar_row.setSpacing(8)
        self.progress_bar = QProgressBar(self.card)
        self.progress_bar.setObjectName("load_dialog_bar")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.percent_label = QLabel("0 %", self.card)
        self.percent_label.setObjectName("load_dialog_percent")
        self.percent_label.setMinimumWidth(self.percent_label.fontMetrics().horizontalAdvance("100 %") + 4)
        self.percent_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bar_row.addWidget(self.progress_bar, 1)
        bar_row.addWidget(self.percent_label)
        layout.addLayout(bar_row)

        self.error_label = QLabel("", self.card)
        self.error_label.setObjectName("load_dialog_error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        layout.addWidget(self.error_label)

        bottom = QHBoxLayout()
        self.elapsed_label = QLabel("", self.card)
        self.elapsed_label.setObjectName("load_dialog_elapsed")
        self.hide_button = QPushButton("Hide", self.card)
        self.hide_button.setObjectName("load_dialog_hide")
        self.hide_button.setToolTip("Hide this window; loading continues (progress stays in the status bar)")
        self.hide_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide_button.clicked.connect(self.user_hide)
        bottom.addWidget(self.elapsed_label, 1)
        bottom.addWidget(self.hide_button)
        layout.addLayout(bottom)

        self.setFixedWidth(DIALOG_WIDTH)

    def refresh_style(self) -> None:
        """Colours from the active theme (call after the theme changes)."""
        name = theme.current_theme()
        c = theme.colors(name)
        error = ERROR_COLORS.get(name, ERROR_COLORS["dark"])
        self.setStyleSheet(
            f"""
QDialog#load_dialog {{ background: {c.border}; }}
QFrame#load_dialog_card {{ background: {c.panel}; border: 1px solid {c.border}; border-radius: 0px; }}
QLabel#load_dialog_title {{ color: {c.text}; font-weight: 600; font-size: 10.5pt; }}
QLabel#load_dialog_step {{ color: {c.text}; }}
QLabel#load_dialog_percent {{ color: {c.text}; font-weight: 600; }}
QLabel#load_dialog_elapsed {{ color: {c.dim_text}; }}
QLabel#load_dialog_error {{ color: {error}; }}
QProgressBar#load_dialog_bar {{ background: {c.base}; border: 1px solid {c.border}; border-radius: 4px;
                               min-height: 10px; max-height: 10px; }}
QProgressBar#load_dialog_bar::chunk {{ background: {c.accent}; border-radius: 3px; }}
"""
        )

    # -------------------------------------------------------------- life cycle
    def start(self, file_name: str) -> None:
        """A new load began: reset and arm the show timer (cancels any pending close)."""
        self.close_timer.stop()
        self.file_name = str(file_name)
        self.value = 0
        self.step_text = ""
        self.is_active = True
        self.hidden_by_user = False
        self.failed = False
        self.title_label.setText(f"Loading {self.file_name}")
        self.title_label.setToolTip(self.file_name)
        self.step_label.setText("Starting…")
        self.step_label.show()
        self.error_label.hide()
        self.error_label.setText("")
        self.progress_bar.show()
        self.percent_label.show()
        self.hide_button.setText("Hide")
        self._apply_value(0)
        self._elapsed.start()
        self._update_elapsed()
        if self.isVisible():
            # A newer load replaced the one on screen: keep showing, just reset.
            self.tick_timer.start()
        else:
            self.show_timer.start(max(0, self.show_delay_ms))

    def set_progress(self, value: int, text: str) -> None:
        """Progress from the current load (ignored when no load is tracked)."""
        if not self.is_active:
            return
        self.value = int(value)
        self.step_text = str(text)
        self.step_label.setText(self.step_text)
        self._apply_value(self.value)

    def finish(self) -> None:
        """The current load finished: close (or never appear)."""
        self.is_active = False
        self.show_timer.stop()
        self._close_now()

    def fail(self, message: str) -> bool:
        """The current load failed. Visible: show ``message`` for ``failure_ms`` then close,
        return True. Not visible (too early, or hidden by the user): stop, return False."""
        self.is_active = False
        self.show_timer.stop()
        if not self.isVisible():
            self._close_now()
            return False
        self.failed = True
        self.tick_timer.stop()
        self._update_elapsed()
        self.title_label.setText(f"Could not load {self.file_name}")
        self.step_label.hide()
        self.progress_bar.hide()
        self.percent_label.hide()
        self.error_label.setText(str(message))
        self.error_label.show()
        self.hide_button.setText("Close")
        self.adjustSize()
        self._recentre()
        self.close_timer.start(max(0, self.failure_ms))
        return True

    def cancel(self) -> None:
        """Forget the current load without showing anything (e.g. a rejected open)."""
        self.is_active = False
        self.show_timer.stop()
        self._close_now()

    def user_hide(self) -> None:
        """Hide button: the load continues, the dialog stays hidden for it."""
        if self.is_active:
            self.hidden_by_user = True
            self.hide_requested.emit()
        self.show_timer.stop()
        self._close_now()

    # ---------------------------------------------------------------- helpers
    def _apply_value(self, value: int) -> None:
        value = max(0, min(100, int(value)))
        self.is_busy = busy = is_busy_value(value)
        if busy:
            self.progress_bar.setRange(0, 0)  # busy animation
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(value)
        self.percent_label.setText(f"{value} %")

    def _on_show_timer(self) -> None:
        if self.is_active and not self.hidden_by_user:
            self.refresh_style()
            self.adjustSize()
            self._recentre()
            self.show()
            self.tick_timer.start()

    def _close_now(self) -> None:
        self.close_timer.stop()
        self.tick_timer.stop()
        self.hide()

    def _update_elapsed(self) -> None:
        msecs = self._elapsed.elapsed() if self._elapsed.isValid() else 0
        self.elapsed_label.setText(f"Elapsed {format_elapsed(msecs)}")

    def elapsed_ms(self) -> int:
        return int(self._elapsed.elapsed()) if self._elapsed.isValid() else 0

    def _recentre(self) -> None:
        anchor = self.anchor if self.anchor is not None else self.parentWidget()
        if anchor is None:
            return
        centre = anchor.mapToGlobal(anchor.rect().center())
        size = self.sizeHint().expandedTo(self.size())
        self.move(centre - QPoint(size.width() // 2, size.height() // 2))

    # ----------------------------------------------------------------- events
    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        self._recentre()
        super().showEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # Closing the window (Alt+F4 etc.) behaves like Hide; the load is never cancelled.
        if self.is_active and self.isVisible():
            self.hidden_by_user = True
        self.show_timer.stop()
        self.tick_timer.stop()
        self.close_timer.stop()
        super().closeEvent(event)

    def reject(self) -> None:
        # reject() (QDialog API) never cancels the load: it behaves like Hide.
        self.user_hide()
