"""编辑点位的曲线样式，确认后由示波器页写回工程。"""

from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout,
    QHBoxLayout, QLabel, QVBoxLayout, QWidget,
)

from ...core.models import PointDef, SCOPE_LINE_STYLES, SCOPE_MAX_LINE_WIDTH
from .. import theme
from ..scope_canvas import curve_pen, curve_swatch
from .appearance_editor import ColorButton


class CurveStyleDialog(QDialog):
    _recent_colors: list[str] = []

    def __init__(self, name: str, point: PointDef, theme_color: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"曲线样式 · {name}")
        self._theme_color = theme_color
        has_color = bool(point.scope_color) and QColor(point.scope_color).isValid()
        self._custom_color = point.scope_color if has_color else theme_color

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        colors = QHBoxLayout()
        self.color_button = ColorButton("曲线颜色", self._custom_color)
        self.follow_theme = QCheckBox("跟随主题配色")
        self.follow_theme.setChecked(not has_color)
        colors.addWidget(self.color_button)
        colors.addWidget(self.follow_theme)
        form.addRow("颜色", colors)
        self.palette = QComboBox()
        self.palette.addItem("从色板选择…", "")
        for color in dict.fromkeys(self._recent_colors + [theme.series_color(i) for i in range(12)]):
            self.palette.addItem(color, color)
        self.palette.activated.connect(self._choose_palette_color)
        form.addRow("最近使用／主题色板", self.palette)

        self.width_box = QDoubleSpinBox()
        self.width_box.setRange(0, SCOPE_MAX_LINE_WIDTH)
        self.width_box.setDecimals(1)
        self.width_box.setSingleStep(0.5)
        self.width_box.setSuffix(" px")
        self.width_box.setSpecialValueText("默认")
        self.width_box.setValue(point.scope_line_width)
        form.addRow("线宽", self.width_box)
        self.style_combo = QComboBox()
        for key, label in SCOPE_LINE_STYLES.items():
            self.style_combo.addItem(label, key)
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(point.scope_line_style)))
        form.addRow("线型", self.style_combo)
        self.preview = QLabel()
        form.addRow("预览", self.preview)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel | QDialogButtonBox.RestoreDefaults)
        buttons.button(QDialogButtonBox.Ok).setText("确定")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.button(QDialogButtonBox.RestoreDefaults).setText("恢复默认")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.RestoreDefaults).clicked.connect(self._reset)
        layout.addWidget(buttons)
        self.color_button.colorChanged.connect(self._choose_color)
        self.follow_theme.toggled.connect(self._update_preview)
        self.width_box.valueChanged.connect(self._update_preview)
        self.style_combo.currentIndexChanged.connect(self._update_preview)
        self._update_preview()

    def _choose_color(self, color: str) -> None:
        self._custom_color = color
        self.follow_theme.setChecked(False)
        self._update_preview()

    def _choose_palette_color(self, index: int) -> None:
        color = self.palette.itemData(index)
        if color:
            self._choose_color(color)

    def accept(self) -> None:
        color, _, _ = self.values()
        if color:
            self._recent_colors[:] = [color, *(item for item in self._recent_colors if item != color)][:8]
        super().accept()

    def _reset(self) -> None:
        self.follow_theme.setChecked(True)
        self.width_box.setValue(0)
        self.style_combo.setCurrentIndex(0)

    def values(self) -> tuple[str, float, str]:
        color = "" if self.follow_theme.isChecked() else self._custom_color
        return color, self.width_box.value(), self.style_combo.currentData()

    def _update_preview(self) -> None:
        color, width, style = self.values()
        visible_color = color or self._theme_color
        self.color_button.set_colour(visible_color)
        self.preview.setPixmap(curve_swatch(curve_pen(visible_color, width or 1.6, style), 176, 26))
