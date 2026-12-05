"""只读的实时点位收藏与独立观察窗。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QHeaderView, QLabel, QPushButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from ..core.codec import format_value
from ..core.models import PointDef
from ..core.tags import TagValue
from .dialogs.point_dialog import QUALITY_TEXT


def _reading(point: PointDef, tag: TagValue) -> str:
    if tag.value is None and not tag.timestamp:
        return "等待数据"
    if tag.is_wave:
        samples = tag.value
        preview = ", ".join(
            format_value(v, point.decimals, point.display_base) for v in samples[:3]
        )
        if len(samples) > 3:
            preview += ", …"
        value = f"[{preview}]"
    else:
        value = format_value(tag.value, point.decimals, point.display_base)
    if point.unit and tag.value is not None:
        value += f" {point.unit}"
    if not tag.good:
        value += f"（{QUALITY_TEXT.get(tag.quality, tag.quality)}）"
    return value


class WatchFavorites(QWidget):
    removeRequested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: dict[str, tuple[QTreeWidgetItem, PointDef]] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self.empty = QLabel("在运行监视中右键点位，选择「加入观察收藏栏」。")
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["设备", "点位", "当前值"])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(QHeaderView.Interactive)
        self.tree.setColumnWidth(0, 78)
        self.tree.setColumnWidth(1, 78)
        self.tree.setStyleSheet("QTreeWidget::item { padding: 3px 0; }")
        layout.addWidget(self.tree)
        self.remove_button = QPushButton("移除选中点位")
        self.remove_button.setEnabled(False)
        self.remove_button.clicked.connect(self._remove_selected)
        self.tree.itemSelectionChanged.connect(
            lambda: self.remove_button.setEnabled(bool(self.tree.selectedItems()))
        )
        layout.addWidget(self.remove_button)

    def set_project(self, project, tag_of):
        self._rows.clear()
        self.tree.clear()
        for pid in project.watch_favorites:
            found = project.find_point(pid)
            if found is None:
                continue
            device, point = found
            row = QTreeWidgetItem(self.tree, [device.name, point.title, ""])
            row.setData(0, Qt.UserRole, pid)
            row.setToolTip(0, pid)
            row.setToolTip(1, pid)
            self._rows[pid] = row, point
            self.update_value(pid, tag_of(pid))
        self.empty.setVisible(not self._rows)

    def update_value(self, pid, tag):
        row, point = self._rows[pid]
        value = _reading(point, tag)
        if row.text(2) != value:
            row.setText(2, value)
        row.setToolTip(2, tag.error or value)

    def _remove_selected(self):
        selected = self.tree.selectedItems()
        if selected:
            self.removeRequested.emit(selected[0].data(0, Qt.UserRole))


class PointWatchWindow(QDialog):
    def __init__(self, pid, parent):
        super().__init__(parent, Qt.Tool | Qt.WindowCloseButtonHint)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(f"悬浮观察 · {pid}")
        layout = QVBoxLayout(self)
        self.caption = QLabel()
        self.caption.setTextFormat(Qt.PlainText)
        layout.addWidget(self.caption)
        self.value = QLabel()
        self.value.setTextFormat(Qt.PlainText)
        self.value.setWordWrap(True)
        font = self.value.font()
        font.setPointSize(max(16, font.pointSize() + 5))
        font.setBold(True)
        self.value.setFont(font)
        layout.addWidget(self.value)
        self.resize(260, 110)

    def bind(self, device, point):
        self.point = point
        self.caption.setText(f"{device.name} · {point.title}")

    def update_value(self, tag):
        self.value.setText(_reading(self.point, tag))
        self.value.setToolTip(tag.error)
