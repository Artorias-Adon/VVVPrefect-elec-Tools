"""只读的实时点位收藏与独立观察窗。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QFrame, QGroupBox, QLabel, QPushButton, QScrollArea,
    QVBoxLayout, QWidget,
)

from ..core.codec import format_value
from ..core.models import PointDef, Project
from ..core.tags import TagValue
from .dialogs.point_dialog import QUALITY_TEXT
from .widgets import PointWidget, make_point_widget, point_device_heading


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
        self._cards: dict[str, PointWidget] = {}
        self._selected: str | None = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        self.empty = QLabel("在运行监视中右键点位，选择「加入观察收藏栏」。")
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        layout.addWidget(self.scroll, 1)
        self.remove_button = QPushButton("移除选中点位")
        self.remove_button.setEnabled(False)
        self.remove_button.clicked.connect(self._remove_selected)
        layout.addWidget(self.remove_button)

    def set_project(self, project: Project, tag_of: Callable[[str], TagValue]) -> None:
        self._select(None)
        self._cards.clear()
        groups: dict[str, dict[str, list[tuple[str, PointDef]]]] = {}
        for pid in project.watch_favorites:
            found = project.find_point(pid)
            if found is not None:
                device, point = found
                device_groups = groups.setdefault(device.name, {})
                device_groups.setdefault(point.group or "默认", []).append((pid, point))

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        for device, device_groups in groups.items():
            layout.addWidget(point_device_heading(device, container))
            for name, entries in device_groups.items():
                group = QGroupBox(name)
                cards = QVBoxLayout(group)
                cards.setContentsMargins(6, 12, 6, 6)
                cards.setSpacing(6)
                for pid, point in entries:
                    card = make_point_widget(pid, point, palette_index=project.scope_view.palette.get(pid),
                                             read_only=True)
                    card.setAccessibleName(f"{device} · {point.title}")
                    card.setFocusPolicy(Qt.StrongFocus)
                    card.installEventFilter(self)
                    self._cards[pid] = card
                    wrapper = QFrame()
                    wrapper.setObjectName("watchCardSelection")
                    card_layout = QVBoxLayout(wrapper)
                    card_layout.setContentsMargins(2, 2, 2, 2)
                    card_layout.addWidget(card)
                    cards.addWidget(wrapper)
                    self.update_value(pid, tag_of(pid))
                layout.addWidget(group)
        layout.addStretch(1)
        self.scroll.setWidget(container)
        self.empty.setVisible(not self._cards)

    def update_value(self, pid: str, tag: TagValue) -> None:
        card = self._cards.get(pid)
        if card is not None and (tag.timestamp or tag.value is not None or tag.error):
            card.set_value(tag.value, tag.quality, tag.error)

    def eventFilter(self, watched, event) -> bool:
        if isinstance(watched, PointWidget) and self._cards.get(watched.pid) is watched and (
            event.type() == QEvent.FocusIn
            or (event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton)
        ):
            self._select(watched.pid)
        return super().eventFilter(watched, event)

    def _select(self, pid: str | None) -> None:
        if pid == self._selected:
            return
        for key in (self._selected, pid):
            card = self._cards.get(key)
            if card is not None:
                wrapper = card.parentWidget()
                wrapper.setProperty("selected", key == pid)
                wrapper.style().unpolish(wrapper)
                wrapper.style().polish(wrapper)
                wrapper.update()
        self._selected = pid
        self.remove_button.setEnabled(pid is not None)

    def _remove_selected(self) -> None:
        if self._selected is not None:
            self.removeRequested.emit(self._selected)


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
