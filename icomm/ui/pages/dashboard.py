"""运行监视画面。

「变量配置即出画面」：仪表盘按设备和功能分组，由工程里点位的 display 字段生成，
不需要单独设计画面文件。
    display = none   不出现在画面
    display = card   数值卡片（可写点位自带写入框）
    display = gauge  弧形仪表
    display = lamp   布尔指示灯
"""

from __future__ import annotations

import json
import math
from copy import deepcopy

from PySide6.QtCore import QEvent, QMimeData, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QDrag, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core.models import PointDef, point_id
from .. import theme
from ..scope_canvas import scope_palette_indices
from ..widgets import StatusBadge, ValueCard, WaveCard, make_point_widget, point_device_heading

#: 每个分组内的列数（独占一行时）
COLUMNS = 4
#: 一行最多并排放几个分组
MAX_GROUPS_PER_ROW = 2
#: 拖动分组时携带的数据类型（内容是设备分组键）
GROUP_MIME = "application/x-vvphmi-group"


def _group_key(device_name: str, group_name: str) -> str:
    """给同名组分别保存布局，沿用旧设置的字符串格式。"""
    return "device-group:" + json.dumps([device_name, group_name], ensure_ascii=False)


class _GroupBoard(QWidget):
    """分组容器：接住"把分组拖进来"的拖动，落点是左/右/上/下四种。"""

    def __init__(self, page: "DashboardPage") -> None:
        super().__init__()
        self.page = page
        self.setAcceptDrops(True)
        self._highlight: QGroupBox | None = None
        self._zone = ""

    # -------------------------------------------------- 落点

    def group_box_at(self, pos: QPoint) -> QGroupBox | None:
        widget = self.childAt(pos)
        while widget is not None and widget is not self:
            if isinstance(widget, QGroupBox):
                return widget
            widget = widget.parentWidget()
        return None

    @staticmethod
    def zone_for(box: QGroupBox, pos: QPoint) -> str:
        """鼠标在目标分组的哪一侧：left / right / above / below。"""
        local = box.mapFromParent(pos) if box.parentWidget() is not None else pos
        if local.x() < box.width() * 0.3:
            return "left"
        if local.x() > box.width() * 0.7:
            return "right"
        return "above" if local.y() < box.height() * 0.5 else "below"

    @staticmethod
    def _group_name(mime: QMimeData | None) -> str:
        if mime is None or not mime.hasFormat(GROUP_MIME):
            return ""
        try:
            return bytes(mime.data(GROUP_MIME)).decode("utf-8").strip()
        except (UnicodeDecodeError, ValueError):
            return ""

    def _set_highlight(self, box: QGroupBox | None, zone: str) -> None:
        if self._highlight is box and self._zone == zone:
            return
        self._clear_highlight()
        self._highlight, self._zone = box, zone
        if box is None:
            return
        # 用描边提示落点：左右是压边，上下是上/下边框
        edges = {
            "left": f"border-left: 3px solid {theme.ACCENT};",
            "right": f"border-right: 3px solid {theme.ACCENT};",
            "above": f"border-top: 3px solid {theme.ACCENT};",
            "below": f"border-bottom: 3px solid {theme.ACCENT};",
        }
        box.setStyleSheet(
            f"QGroupBox {{ {edges.get(zone, '')} background: {theme.BG_PANEL}; }}"
        )

    def _clear_highlight(self) -> None:
        if self._highlight is not None:
            try:
                self._highlight.setStyleSheet("")
            except RuntimeError:
                pass
        self._highlight, self._zone = None, ""

    # -------------------------------------------------- 拖动事件

    def dragEnterEvent(self, event) -> None:  # noqa: item2
        if self._group_name(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: item2
        name = self._group_name(event.mimeData())
        if not name:
            super().dragMoveEvent(event)
            return
        pos = event.position().toPoint()
        target = self.group_box_at(pos)
        if target is None or not self.page._can_move_group(name, self.page._group_name_of(target)):
            self._clear_highlight()
            event.ignore()
            return
        self._set_highlight(target, self.zone_for(target, pos))
        event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: item2
        self._clear_highlight()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: item2
        name = self._group_name(event.mimeData())
        pos = event.position().toPoint()
        target = self.group_box_at(pos)
        zone = self.zone_for(target, pos) if target is not None else ""
        self._clear_highlight()
        if target is None:
            event.ignore()
            return
        if self.page.move_group(name, self.page._group_name_of(target), zone):
            event.acceptProposedAction()
        else:
            event.ignore()


class _GroupDragFilter(QObject):
    """按住分组标题 / 边框就能把整组拖走（拖到别的分组左/右/上/下）。"""

    def __init__(self, page: "DashboardPage", box: QGroupBox) -> None:
        super().__init__(box)
        self.page = page
        self.box = box
        self._press: QPoint | None = None

    @staticmethod
    def is_handle(box: QGroupBox, pos: QPoint, margin: int = 10, title: int = 26) -> bool:
        return (
            pos.x() <= margin
            or pos.y() <= title
            or pos.x() >= box.width() - margin
            or pos.y() >= box.height() - margin
        )

    def eventFilter(self, obj, event) -> bool:  # noqa: item2
        kind = event.type()
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            self._press = pos if self.is_handle(self.box, pos) else None
            return False
        if kind == QEvent.MouseMove and self._press is not None:
            if not (event.buttons() & Qt.LeftButton):
                self._press = None
                return False
            if (event.position().toPoint() - self._press).manhattanLength() < 8:
                return False
            self._press = None
            drag = QDrag(self.box)
            mime = QMimeData()
            mime.setData(GROUP_MIME, self.page._group_name_of(self.box).encode("utf-8"))
            drag.setMimeData(mime)
            drag.setPixmap(self.box.grab().scaledToWidth(max(120, self.box.width() // 3)))
            drag.exec(Qt.MoveAction)
            return True
        if kind == QEvent.MouseButtonRelease:
            self._press = None
        return False


class DashboardPage(QWidget):
    """按设备和功能分组排布的运行监视。"""

    writeRequested = Signal(str, object)
    #: 双击波形卡片 -> 希望到示波器里看这段波形
    waveActivated = Signal(str)
    #: 双击点位控件 -> 打开点位参数对话框
    editRequested = Signal(str)
    #: 在点位控件上右键 -> 弹出操作菜单
    contextRequested = Signal(str, object)
    #: 中键拖动调整顺序（设备分组键, 新的点号顺序）
    orderChanged = Signal(str, list)
    #: 分组整体位置变了（新的「行 -> 设备分组键」列表，一行最多并排两个）
    groupLayoutChanged = Signal(list)

    def __init__(self, project, order: dict | None = None,
                 group_rows: list | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project = project
        self._items: dict[str, QWidget] = {}
        self._badges: dict[str, StatusBadge] = {}
        self._search_text: dict[str, str] = {}
        self._matches: set[str] | None = None
        self._last_values: dict[str, tuple] = {}
        self._sources: dict[str, tuple] = {}
        self._device_sources: dict[str, tuple] = {}
        self._last_status: dict[str, tuple] = {}
        self._always_refresh: set[str] = set()
        self._columns = COLUMNS
        #: 设备分组键 -> 点号顺序（软件设置也兼容只含分组名的旧键）
        self._order: dict[str, list[str]] = order if order is not None else {}
        self._saved_group_rows: list[list[str]] = [
            [str(name) for name in row] for row in (group_rows or []) if row
        ]
        self._group_rows: list[list[str]] = []
        #: 每个分组当前的显示顺序（拖动时直接改这个再重排）
        self._group_entries: dict[str, list[str]] = {}
        self._shown_entries: dict[str, list[str]] = {}
        self._groups: dict[str, QGroupBox] = {}
        self._group_devices: dict[str, str] = {}
        self._device_headings: dict[str, QLabel] = {}
        self._selected_device: str | None = None
        #: 每个分组内部用几列（独占一行 4 列，并排时减半）
        self._group_columns: dict[str, int] = {}
        self._drag_pid: str | None = None
        #: 中键拖动：在卡片上装事件过滤器（卡片自己会吃掉按下事件）
        self._drag_filter = _CardDragFilter(self)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # 顶部设备状态条
        self.status_bar_widget = QWidget()
        self.status_bar_widget.setObjectName("dashboardStatus")
        self.status_bar_widget.setStyleSheet(
            f"#dashboardStatus {{ background: {theme.BG_PANEL}; border-bottom: 1px solid {theme.BORDER}; }}"
        )
        toolbar = QHBoxLayout(self.status_bar_widget)
        toolbar.setContentsMargins(12, 5, 12, 5)
        toolbar.setSpacing(12)
        strip = QScrollArea()
        strip.setWidgetResizable(True)
        strip.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        strip.setFrameShape(QScrollArea.NoFrame)
        strip.setFixedHeight(max(24, theme.appearance().font_size + 8)
                             + strip.horizontalScrollBar().sizeHint().height())
        strip.setStyleSheet("QScrollArea, QWidget { background: transparent; }")
        badges = QWidget()
        self.status_layout = QHBoxLayout(badges)
        self.status_layout.setContentsMargins(0, 0, 0, 0)
        self.status_layout.setSpacing(18)
        strip.setWidget(badges)
        toolbar.addWidget(strip, 1)
        self.result_count = QLabel()
        self.result_count.setStyleSheet(f"background: transparent; color: {theme.TEXT_DIM};")
        toolbar.addWidget(self.result_count)
        self.search_box = QLineEdit()
        self.search_box.setAccessibleName("搜索监视点位")
        self.search_box.setPlaceholderText("搜索点位、分组或地址")
        self.search_box.setToolTip("Ctrl+F 搜索设备、分组、点号、名称、地址、单位或描述，空格分隔多个条件。Esc 清空。")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.setMinimumWidth(theme.appearance().font_size * 13 + 36)
        self.search_box.textChanged.connect(self._filter_changed)
        toolbar.addWidget(self.search_box)
        find = QShortcut(QKeySequence.Find, self)
        # 点击侧栏后焦点仍在主窗导航。Qt 只在本页可见且所在窗口活动时分派快捷键。
        find.setContext(Qt.WindowShortcut)
        find.activated.connect(self._focus_search)
        clear = QShortcut(QKeySequence(Qt.Key_Escape), self.search_box)
        clear.setContext(Qt.WidgetShortcut)
        clear.activated.connect(self.search_box.clear)
        outer.addWidget(self.status_bar_widget)

        # 滚动区
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.container = _GroupBoard(self)
        self.container.setObjectName("dashboardBoard")
        self.container_layout = QGridLayout(self.container)
        self.container_layout.setContentsMargins(14, 12, 14, 12)
        self.container_layout.setHorizontalSpacing(12)
        self.container_layout.setVerticalSpacing(12)
        self.container_layout.setColumnStretch(0, 1)
        self.container_layout.setColumnStretch(1, 1)
        self._stretch_row = 0
        self.scroll.setWidget(self.container)
        self.scroll.viewport().installEventFilter(self)
        outer.addWidget(self.scroll, 1)
        self._empty = QLabel()
        self._empty.setWordWrap(True)
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setStyleSheet(f"color: {theme.TEXT_DIM};")
        self._empty.hide()
        outer.addWidget(self._empty, 1)

        self.rebuild(project)

    # -------------------------------------------------- 构建

    def rebuild(self, project) -> None:
        # 展示参数改动会重建卡片。只有同一工程且采集源、解码和换算都没变，才沿用上次读数。
        previous = self._last_values if project is self.project else {}
        statuses = self._last_status if project is self.project else {}
        old_sources, old_devices = self._sources, self._device_sources
        self._sources, self._device_sources = {}, {}
        self._last_values, self._last_status = {}, {}
        if project is not self.project:
            self._selected_device = None
            self.search_box.blockSignals(True)
            self.search_box.clear()
            self.search_box.blockSignals(False)
        self.project = project
        self._palette_indices = scope_palette_indices(project)
        self._items.clear()
        self._search_text.clear()
        self._always_refresh.clear()
        self._matches = None
        self._badges.clear()
        self._group_rows.clear()
        self._group_entries.clear()
        self._shown_entries.clear()
        self._groups.clear()
        self._group_devices.clear()
        self._device_headings.clear()
        self._group_columns.clear()
        self._drag_pid = None

        self.container._clear_highlight()
        while self.container_layout.count():
            item = self.container_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self.container_layout.setRowStretch(self._stretch_row, 0)
        while self.status_layout.count():
            item = self.status_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

        channels = {
            ch.name: (ch.driver, ch.link, ch.enabled, deepcopy(ch.options)) for ch in project.channels
        }
        for device in project.devices:
            badge = StatusBadge(device.name)
            self._badges[device.name] = badge
            source = (device.channel, channels.get(device.channel), device.protocol,
                      device.unit_id, device.enabled)
            self._device_sources[device.name] = source
            if device.name in statuses and old_devices.get(device.name) == source:
                self._last_status[device.name] = statuses[device.name]
                badge.set_status(*statuses[device.name])
            self.status_layout.addWidget(badge)
        self.status_layout.addStretch(1)

        groups: dict[str, dict[str, list[tuple[str, PointDef]]]] = {}
        for device, point in project.display_points():
            device_groups = groups.setdefault(device.name, {})
            pid = point_id(device.name, point.name)
            device_groups.setdefault(point.group or "默认", []).append((pid, point))
            self._sources[pid] = (
                self._device_sources[device.name], point.register, point.address, point.path,
                point.data_type, point.word_order, point.scale, point.offset, point.kind, point.count,
            )

        if len(groups) < 2 or self._selected_device not in groups:
            self._selected_device = None
        self.search_box.setEnabled(bool(groups))
        for device, device_groups in groups.items():
            if len(groups) > 1:
                self._device_headings[device] = point_device_heading(device, self.container)
            keys = {name: _group_key(device, name) for name in device_groups}
            for name, entries in device_groups.items():
                key = keys[name]
                self._group_devices[key] = device
                self._build_group(key, name, entries)
            self._group_rows.extend(self._normalize_group_rows(keys))
        for pid, state in previous.items():
            if pid in self._items and old_sources[pid] == self._sources[pid]:
                _, value, _, quality, error = state
                self._items[pid].set_value(value, quality, error)
                self._last_values[pid] = state
        self._filter_changed()
        self._show_device_badges()

    def _focus_search(self) -> None:
        self.search_box.setFocus()
        self.search_box.selectAll()

    def _filter_changed(self) -> None:
        words = self.search_box.text().casefold().split()
        self._matches = {
            pid for pid, text in self._search_text.items() if all(word in text for word in words)
        } if words else None
        self._apply_group_rows()
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Resize and obj is self.scroll.viewport():
            # 以视口为准，避免内容的最小宽度阻碍缩列。只在跨过列宽阈值时重排。
            card_width = max(250, theme.appearance().font_size * 16)
            columns = max(1, min(COLUMNS, (event.size().width() - 72) // card_width))
            if columns != self._columns:
                self._columns = columns
                self._apply_group_rows()
        return super().eventFilter(obj, event)

    @property
    def device_sources(self) -> tuple[str, ...]:
        """Devices with points configured for display, in project order."""
        return tuple(dict.fromkeys(self._group_devices.values()))

    @property
    def selected_device(self) -> str | None:
        return self._selected_device

    def select_device(self, device: str | None) -> None:
        sources = self.device_sources
        selected = device if len(sources) > 1 and device in sources else None
        if selected == self._selected_device:
            return
        self._selected_device = selected
        self._apply_group_rows()
        self._show_device_badges()
        self.scroll.verticalScrollBar().setValue(0)
        self.scroll.horizontalScrollBar().setValue(0)

    def _show_device_badges(self) -> None:
        for device, badge in self._badges.items():
            badge.setVisible(self._selected_device in (None, device))

    def _build_group(self, key: str, name: str, entries: list[tuple[str, PointDef]]) -> None:
        box = QGroupBox(name, self.container)
        box.setToolTip(
            "按住标题或边框，将本组拖到同一设备内其他分组的左、右、上或下方。"
        )
        grid = QGridLayout(box)
        grid.setContentsMargins(6, 8, 6, 6)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)

        order = self._sorted_entries(key, name, [pid for pid, _point in entries])
        self._group_entries[key] = order
        self._shown_entries[key] = order.copy()
        self._groups[key] = box
        widgets: dict[str, QWidget] = {}
        for pid, point in entries:
            widget = self._make_widget(pid, point)
            self._items[pid] = widget
            self._search_text[pid] = (
                f"{pid} {name} {point.title} {point.register} #{point.address} {point.path} "
                f"{point.unit} {point.description}"
            ).casefold()
            if isinstance(widget, WaveCard) or (
                isinstance(widget, ValueCard) and widget.write_slider is not None
            ):
                self._always_refresh.add(pid)
            widgets[pid] = widget
            # 中键拖动要在卡片自己处理鼠标事件之前拦下来
            widget.installEventFilter(self._drag_filter)

        self._fill_grid(grid, [widgets[pid] for pid in order], COLUMNS)
        for column in range(COLUMNS):
            grid.setColumnStretch(column, 1)
        self._group_columns[key] = COLUMNS
        # 按住标题/边框把整组拖走
        box.installEventFilter(_GroupDragFilter(self, box))

    # -------------------------------------------------- 分组位置（拖整组）

    def _group_name_of(self, box: QGroupBox) -> str:
        for name, candidate in self._groups.items():
            if candidate is box:
                return name
        return ""

    def group_rows(self) -> list[list[str]]:
        """当前分组怎么摆（一行一个列表，最多两个并排）。"""
        return [list(row) for row in self._group_rows]

    def group_label(self, key: str) -> str:
        """用于状态栏日志的设备名与分组名。"""
        return f"{self._group_devices[key]} / {self._groups[key].title()}"

    def _normalize_group_rows(self, keys: dict[str, str]) -> list[list[str]]:
        """将旧的组名行投影到当前设备，优先还原设备自己的摆法。"""
        saved_keys = {key for row in self._saved_group_rows for key in row}
        lookup = {name: key for name, key in keys.items() if key not in saved_keys}
        lookup.update({key: key for key in keys.values()})
        rows: list[list[str]] = []
        seen: set[str] = set()
        for row in self._saved_group_rows:
            kept = []
            for name in row:
                key = lookup.get(name)
                if key is None or key in seen:
                    continue
                seen.add(key)
                kept.append(key)
                if len(kept) == MAX_GROUPS_PER_ROW:
                    break
            if kept:
                rows.append(kept)
        rows.extend([key] for key in keys.values() if key not in seen)
        return rows

    def _apply_group_rows(self) -> None:
        """按 ``_group_rows`` 重新摆分组：独占一行占两列，并排各占一列。"""
        self.container._clear_highlight()
        visible = set()
        devices = set()
        total = count = 0
        for key, widget in self._groups.items():
            self.container_layout.removeWidget(widget)
            device = self._group_devices[key]
            if self._selected_device in (None, device):
                entries = self._group_entries[key]
                total += len(entries)
                hits = len(entries) if self._matches is None else sum(
                    pid in self._matches for pid in entries
                )
                if hits:
                    visible.add(key)
                    devices.add(device)
                    count += hits
            widget.setVisible(key in visible)
        for device, widget in self._device_headings.items():
            self.container_layout.removeWidget(widget)
            widget.setVisible(device in devices)
        self.container_layout.setRowStretch(self._stretch_row, 0)
        self.result_count.setText(f"{count} / {total} 个点位" if self._matches is not None else f"{total} 个点位")
        self._empty.setText(
            "没有匹配的点位，请更换关键词或清空搜索。" if self._items else
            "当前工程没有可显示的点位。请到「设备与点位」启用设备并配置点位显示。"
        )
        self._empty.setVisible(not count)
        self.scroll.setVisible(bool(count))

        device = None
        row_index = 0
        for row in self._group_rows:
            row = [key for key in row if key in visible]
            if not row:
                continue
            row_device = self._group_devices[row[0]]
            if row_device != device:
                device = row_device
                heading = self._device_headings.get(device)
                if heading is not None:
                    self.container_layout.addWidget(heading, row_index, 0, 1, MAX_GROUPS_PER_ROW)
                    row_index += 1
            per_row = min(len(row), self._columns)
            span = MAX_GROUPS_PER_ROW // per_row
            columns = self._columns // per_row
            for index, key in enumerate(row):
                box = self._groups[key]
                self.container_layout.addWidget(
                    box, row_index + index // per_row, index % per_row * span, 1, span
                )
                self._set_group_columns(key, columns)
            row_index += (len(row) + per_row - 1) // per_row
        # 底部留白，别让最后一行被拉满整屏
        self._stretch_row = row_index
        self.container_layout.setRowStretch(row_index, 1)

    def _set_group_columns(self, name: str, columns: int) -> None:
        pids = self._group_entries[name]
        visible = [pid for pid in pids if self._matches is None or pid in self._matches]
        if self._group_columns.get(name) == columns and self._shown_entries.get(name) == visible:
            return
        self._shown_entries[name] = visible
        self._group_columns[name] = columns
        grid = self._groups[name].layout()
        for pid in pids:
            self._items[pid].setVisible(self._matches is None or pid in self._matches)
        self._fill_grid(grid, [self._items[pid] for pid in visible], columns)
        for column in range(COLUMNS):
            grid.setColumnStretch(column, 1 if column < columns else 0)

    def _can_move_group(self, name: str, target: str) -> bool:
        return (
            name != target
            and name in self._group_devices
            and self._group_devices[name] == self._group_devices.get(target)
        )

    def move_group(self, name: str, target: str, zone: str) -> bool:
        """把整个分组挪到 ``target`` 的某一侧。

        ``zone``：``left`` / ``right`` 并排（一行最多两个），``above`` / ``below`` 单独占一行。
        返回位置是否真的变了。
        """
        if not self._can_move_group(name, target):
            return False

        rows = [[item for item in row if item != name] for row in self._group_rows]
        rows = [row for row in rows if row]
        index = next((i for i, row in enumerate(rows) if target in row), None)
        if index is None:
            return False

        if zone in ("left", "right"):
            row = rows[index]
            row.insert(0 if zone == "left" else len(row), name)
            if len(row) > MAX_GROUPS_PER_ROW:
                # 满了就把被挤出来的那个挪到下一行，别丢
                overflow = row.pop(MAX_GROUPS_PER_ROW)
                rows.insert(index + 1, [overflow])
        else:
            rows.insert(index if zone == "above" else index + 1, [name])

        if rows == self._group_rows:
            return False
        self._group_rows = rows
        # 保留暂时隐藏或属于其他工程的分组位置，日后再次显示时仍可还原。
        inactive_rows = [
            [key for key in row if key not in self._groups]
            for row in self._saved_group_rows
        ]
        self._saved_group_rows = self.group_rows() + [row for row in inactive_rows if row]
        self._apply_group_rows()
        self.groupLayoutChanged.emit([list(row) for row in self._saved_group_rows])
        return True

    # -------------------------------------------------- 顺序（中键拖动）

    def _sorted_entries(self, key: str, name: str, pids: list[str]) -> list[str]:
        """按用户拖出来的顺序排点号；没记过的排在后面（保持工程里的原顺序）。"""
        wanted = self._order.get(key, self._order.get(name)) or []
        visible = set(pids)
        head = dict.fromkeys(pid for pid in wanted if pid in visible)
        return list(head) + [pid for pid in pids if pid not in head]

    @staticmethod
    def _fill_grid(grid: QGridLayout, widgets: list[QWidget], columns: int = COLUMNS) -> None:
        """把控件按顺序重新摆进网格（重新 addWidget 就会挪位置）。"""
        columns = max(1, columns)
        for index, widget in enumerate(widgets):
            grid.addWidget(widget, index // columns, index % columns)

    def group_order(self, name: str) -> list[str]:
        """某个分组当前的显示顺序（点号列表）。"""
        return list(self._group_entries.get(name, []))

    def group_of(self, pid: str) -> str:
        for name, pids in self._group_entries.items():
            if pid in pids:
                return name
        return ""

    def move_pid(self, pid: str, target_pid: str) -> bool:
        """把 pid 挪到 target_pid 的位置（只在同一分组内生效）。

        ``pid`` 是拖起来的那块，``target_pid`` 是松手时鼠标下面那块；
        返回顺序是否真的变了。
        """
        if not pid or not target_pid or pid == target_pid:
            return False
        group = self.group_of(pid)
        if not group or group != self.group_of(target_pid):
            return False
        order = self._group_entries[group]
        if pid not in order or target_pid not in order:
            return False
        # 先记住落点的下标再抽走自己：这样"拖到哪一格就占哪一格"，
        # 中间那些块整体串位（在网格上就是被拖的那块顶了目标的位置）
        shown = [p for p in order if self._matches is None or p in self._matches]
        if pid not in shown or target_pid not in shown:
            return False
        target_index = shown.index(target_pid)
        shown.remove(pid)
        shown.insert(target_index, pid)
        reordered = iter(shown)
        order[:] = [next(reordered) if self._matches is None or p in self._matches else p for p in order]
        # 保留同组隐藏点位占用的原位置，将新顺序填入可见点位的位置。
        saved = self._order.get(group, self._order.get(self._groups[group].title())) or []
        device = self._group_devices[group]
        reordered = iter(order)
        saved_order = []
        for saved_pid in dict.fromkeys(saved):
            if saved_pid in order:
                saved_order.append(next(reordered))
            elif saved_pid not in self._items and saved_pid.startswith(f"{device}."):
                saved_order.append(saved_pid)
        self._order[group] = [*saved_order, *reordered]
        self._set_group_columns(group, self._group_columns[group])
        self.orderChanged.emit(group, self._order[group].copy())
        return True

    def reset_order(self) -> None:
        """清掉拖出来的顺序，恢复工程里的默认排列。"""
        self._order.clear()
        self.rebuild(self.project)

    def _pid_at(self, global_pos) -> str:
        """全局坐标下面那一块是哪个点位（拖动时找落点用）。"""
        for pid, widget in self._items.items():
            if widget.isVisible() and widget.rect().contains(widget.mapFromGlobal(global_pos)):
                return pid
        return ""

    def _make_widget(self, pid: str, point) -> QWidget:
        widget = make_point_widget(pid, point, palette_index=self._palette_indices[pid])
        if isinstance(widget, WaveCard):
            widget.doubleClicked.connect(self.waveActivated.emit)
        elif isinstance(widget, ValueCard):
            widget.writeRequested.connect(self.writeRequested.emit)
        # 所有点位控件都支持：双击打开参数对话框、右键弹操作菜单
        # （含「添加到示波器」，所以任意点位都能进示波器，不限于标了示波器=是的）
        widget.editRequested.connect(self.editRequested.emit)
        widget.contextRequested.connect(self.contextRequested.emit)
        return widget

    # -------------------------------------------------- 数据刷新

    def _pid_for_widget(self, widget) -> str:
        for pid, item in self._items.items():
            if item is widget:
                return pid
        return ""

    def on_tags(self, values: dict) -> None:
        # TagTable 会原地更新 TagValue。保存不可变字段而非对象，质量或错误变化也必须重绘。
        # 波形数组可能原地变动；写入滑块在等待设备回读时，即使值不变也要继续同步。
        for pid, tag in values.items():
            widget = self._items.get(pid)
            if widget is None:
                continue
            value, quality, error = tag.value, tag.quality, tag.error
            kind = type(value)
            if kind not in (float, int, bool, str, type(None)):
                self._last_values.pop(pid, None)
                widget.set_value(value, quality, error)
                continue
            sign = math.copysign(1, value) if kind is float and value == 0 else None
            state = (kind, value, sign, quality, error)
            if pid in self._always_refresh or self._last_values.get(pid) != state:
                widget.set_value(value, quality, error)
                self._last_values[pid] = state

    def on_device_state(self, status) -> None:
        badge = self._badges.get(status.name)
        if badge is not None:
            self._last_status[status.name] = (status.connected, status.state, status.error)
            badge.set_status(status.connected, status.state, status.error)

    def fill_from_table(self, tag_table) -> None:
        """启动前用实时表里的缓存值刷新一次。"""
        snapshot = tag_table.snapshot()
        if snapshot:
            self.on_tags(snapshot)


class _CardDragFilter(QObject):
    """把卡片上的中键拖动接到运行监视页上。

    卡片自己会处理鼠标按下（右键菜单），所以用事件过滤器先拦一道；
    中键事件一律吃掉，免得漏给卡片当成别的操作。

    注意：这个类必须放在 ``DashboardPage`` **之后**，否则会把页面的
    后半段方法（on_tags / on_device_state / fill_from_table）吞进自己的类体里。
    """

    def __init__(self, page: "DashboardPage") -> None:
        super().__init__(page)
        self.page = page

    def eventFilter(self, obj, event) -> bool:  # noqa: item2
        kind = event.type()
        if kind == QEvent.MouseButtonPress and event.button() == Qt.MiddleButton:
            pid = self.page._pid_for_widget(obj)
            if pid:
                self.page._drag_pid = pid
                obj.setCursor(Qt.ClosedHandCursor)
                return True
            return False
        if kind == QEvent.MouseMove and self.page._drag_pid is not None:
            if event.buttons() & Qt.MiddleButton:
                target = self.page._pid_at(event.globalPosition().toPoint())
                if target:
                    self.page.move_pid(self.page._drag_pid, target)
                return True
            return False
        if kind == QEvent.MouseButtonRelease and event.button() == Qt.MiddleButton:
            if self.page._drag_pid is not None:
                self.page._drag_pid = None
                obj.setCursor(Qt.ArrowCursor)
                return True
            return False
        return False
