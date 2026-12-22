"""Section panel (right dock): enable, axis, position slider/spin box, flip, capping."""

from __future__ import annotations


from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QPushButton,
    QRadioButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from pdm_viewer.viewer.section import AXES, Bounds, SectionState, axis_range

SLIDER_STEPS = 1000


class SectionPanel(QWidget):
    """Edits a :class:`SectionState`. Disabled until ``set_bounds`` gets real bounds.

    ``state_changed(SectionState)`` is emitted on every user change (and on
    ``set_section_enabled``); ``set_bounds`` resets the panel without emitting.
    """

    state_changed = Signal(object)  # SectionState

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("section_panel")
        self._bounds: Bounds | None = None
        self._updating = False

        self.enable_check = QCheckBox("Enable section", self)
        self.axis_buttons: dict[str, QRadioButton] = {}
        self.axis_group = QButtonGroup(self)
        axis_row = QHBoxLayout()
        for i, axis in enumerate(AXES):
            button = QRadioButton(axis, self)
            self.axis_buttons[axis] = button
            self.axis_group.addButton(button, i)
            axis_row.addWidget(button)
        axis_row.addStretch(1)
        self.axis_buttons["X"].setChecked(True)

        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setRange(0, SLIDER_STEPS)
        self.slider.setValue(SLIDER_STEPS // 2)
        self.spin = QDoubleSpinBox(self)
        self.spin.setDecimals(2)
        self.spin.setSuffix(" mm")
        self.spin.setKeyboardTracking(False)

        self.flip_button = QPushButton("Flip", self)
        self.flip_button.setCheckable(True)
        self.flip_button.setToolTip("Keep the other side of the plane")
        self.capping_check = QCheckBox("Cap cut faces", self)
        self.capping_check.setChecked(True)
        self.reset_button = QPushButton("Reset", self)
        self.reset_button.setToolTip("Move the plane to the middle of the model")

        form = QFormLayout()
        form.addRow("Axis", axis_row)
        form.addRow("Position", self.slider)
        form.addRow("", self.spin)
        buttons = QHBoxLayout()
        buttons.addWidget(self.flip_button)
        buttons.addWidget(self.reset_button)
        buttons.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(self.enable_check)
        layout.addLayout(form)
        layout.addWidget(self.capping_check)
        layout.addLayout(buttons)
        layout.addStretch(1)

        self.enable_check.toggled.connect(self._emit)
        self.axis_group.idToggled.connect(self._on_axis_toggled)
        self.slider.valueChanged.connect(self._on_slider)
        self.spin.valueChanged.connect(self._on_spin)
        self.flip_button.toggled.connect(self._emit)
        self.capping_check.toggled.connect(self._emit)
        self.reset_button.clicked.connect(self.reset)

        self._update_range()
        self.setEnabled(False)

    # ------------------------------------------------------------------ state
    def axis(self) -> str:
        for axis, button in self.axis_buttons.items():
            if button.isChecked():
                return axis
        return "X"

    def range(self) -> tuple[float, float]:
        """(min, max) model coordinate along the current axis."""
        return axis_range(self._bounds, self.axis())

    def state(self) -> SectionState:
        return SectionState(
            axis=self.axis(),
            position=float(self.spin.value()),
            flipped=self.flip_button.isChecked(),
            enabled=self.enable_check.isChecked(),
            capping=self.capping_check.isChecked(),
        )

    def set_bounds(self, bounds: Bounds | None) -> None:
        """New model bounds (``None`` disables the panel). Resets to a disabled mid-X plane."""
        self._bounds = bounds
        self._updating = True
        try:
            self.enable_check.setChecked(False)
            self.flip_button.setChecked(False)
            self.capping_check.setChecked(True)
            self.axis_buttons["X"].setChecked(True)
            self.slider.setValue(SLIDER_STEPS // 2)
            self._update_range()
        finally:
            self._updating = False
        self.setEnabled(bounds is not None)

    def set_state(self, state: SectionState | None) -> None:
        """Show ``state`` (e.g. one set on the viewport in code) without emitting.

        ``None`` only unticks Enable; the other controls keep their values.
        Positions outside the model bounds are clamped by the spin box.
        """
        self._updating = True
        try:
            if state is None:
                self.enable_check.setChecked(False)
                return
            self.axis_buttons[state.axis].setChecked(True)
            self._update_range()
            self.spin.setValue(float(state.position))
            self.slider.setValue(self._slider_for(self.spin.value()))
            self.flip_button.setChecked(bool(state.flipped))
            self.capping_check.setChecked(bool(state.capping))
            self.enable_check.setChecked(bool(state.enabled))
        finally:
            self._updating = False

    def set_section_enabled(self, enabled: bool) -> None:
        """Turn the section on/off (emits state_changed if it changed)."""
        self.enable_check.setChecked(bool(enabled))

    def reset(self) -> None:
        """Plane back to the middle of the model along the current axis."""
        self.slider.setValue(SLIDER_STEPS // 2)
        self._emit()

    # -------------------------------------------------------------- mapping
    def _value_for(self, slider_value: int) -> float:
        lo, hi = self.range()
        return lo + (hi - lo) * slider_value / SLIDER_STEPS

    def _slider_for(self, value: float) -> int:
        lo, hi = self.range()
        if hi <= lo:
            return SLIDER_STEPS // 2
        return int(round((value - lo) / (hi - lo) * SLIDER_STEPS))

    def _update_range(self) -> None:
        """Re-map the spin box onto the current axis, keeping the slider fraction."""
        lo, hi = self.range()
        old = self._updating
        self._updating = True
        try:
            span = hi - lo
            self.spin.setRange(lo, hi)
            self.spin.setSingleStep(max(span / 100.0, 0.01))
            self.spin.setValue(self._value_for(self.slider.value()))
        finally:
            self._updating = old

    # ------------------------------------------------------------- handlers
    def _on_axis_toggled(self, _id: int, checked: bool) -> None:
        if not checked:
            return
        self._update_range()
        self._emit()

    def _on_slider(self, value: int) -> None:
        if self._updating:
            return
        self._updating = True
        try:
            self.spin.setValue(self._value_for(value))
        finally:
            self._updating = False
        self._emit()

    def _on_spin(self, value: float) -> None:
        if self._updating:
            return
        self._updating = True
        try:
            self.slider.setValue(self._slider_for(value))
        finally:
            self._updating = False
        self._emit()

    def _emit(self, *_args) -> None:
        if self._updating:
            return
        self.state_changed.emit(self.state())


__all__ = ["SectionPanel", "SectionState"]
