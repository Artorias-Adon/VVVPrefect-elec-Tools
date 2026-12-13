"""示波器页面。

左侧管通道，右侧是画布，底部是录波历史（从数据库回看之前录下的波形）。

两种数据来源，按点位类型自动切换：
* **数组/块点位** -> 录波模式：画整段波形，带触发电平（波形才稳得住），时基由点数和采样间隔决定；
* **标量点位** -> 趋势模式：按"秒/格"滚动，用来看有效值、温度这类低频量。
"""

from __future__ import annotations

import math
import os
import time
from typing import Callable

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core import analysis, sheetio
from ...core.models import Project, ScopeChannelView, ScopeView, point_id
from .. import theme
from ..dialogs.curve_style import CurveStyleDialog
from ..scope_canvas import DIV_X, ScopeCanvas, ScopeChannel, curve_swatch, scope_palette_indices
from ..widgets import ElidedLabel
from .external_scope import ExternalScopePane

TIMEBASES = [("1 秒/格", 1.0), ("2 秒/格", 2.0), ("5 秒/格", 5.0),
             ("10 秒/格", 10.0), ("30 秒/格", 30.0), ("2 分/格", 120.0), ("5 分/格", 300.0)]
#: 下拉里只写短名，括号里的说明放 tooltip —— 下拉越宽，整页最小宽度跟着涨
#: 趋势模式默认选中的档位下标（2 秒/格）
TREND_DEFAULT_INDEX = 1
#: 录波模式的时基档位：横向一格铺开几个采样点（1 点/格最短，一个点一格）
ARRAY_POINTS_PER_DIV = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000)
ROLLING_WINDOWS = (2, 5, 10)
ROLLING_TIP = "按接收时间显示最近收到的录波。采样间隔保留，帧间缺测留空。"

TRIGGER_MODES = [("自动", "auto"), ("正常", "normal"), ("单次", "single")]
TRIGGER_MODE_TIPS = {
    "auto": "自动：不触发也一直画（默认）",
    "normal": "正常：等触发条件满足才画",
    "single": "单次：抓到一次就停住，适合截一次波形",
}
TRIGGER_EDGES = [("上升沿", "rising"), ("下降沿", "falling")]


class ScopePage(QWidget):
    """示波器 / 趋势分析。"""

    curveStyleChanged = Signal(str)
    viewChanged = Signal()

    def __init__(self, project: Project, storage=None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project = project
        self.storage = storage
        self._channels: dict[str, ScopeChannel] = {}
        self._frozen = False  # 单次触发后冻结显示
        #: 通道列表是否列出工程里的全部点位（否则只列标了"示波器=是"的）
        self._show_all = False
        self._list_fallback = False
        self._preferences = None
        self._restoring_view = False
        self.output_path: Callable[[str, str], str] | None = None
        #: 用户正在看历史录波时暂停自动刷新，免得列表在眼皮底下跳
        self._history_paused = False
        #: 时基下拉是按哪套档位填的（模式/点数/采样间隔），变了才重建
        self._timebase_signature = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        source_row = QHBoxLayout()
        source_row.addWidget(QLabel("数据源"))
        self.source_combo = QComboBox()
        self.source_combo.setObjectName("scopeDataSource")
        self.source_combo.setAccessibleName("示波器数据源")
        self.source_combo.addItem("工程点位", "project")
        self.source_combo.addItem("外接示波器", "external")
        source_row.addWidget(self.source_combo)
        source_row.addStretch(1)
        layout.addLayout(source_row)
        sources = QStackedWidget()
        layout.addWidget(sources, 1)
        points = QWidget()
        sources.addWidget(points)
        self.external_scope = ExternalScopePane()
        sources.addWidget(self.external_scope)
        self.source_combo.currentIndexChanged.connect(sources.setCurrentIndex)
        self.source_combo.currentIndexChanged.connect(self._auto_reload_history)

        root = QVBoxLayout(points)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        splitter = QSplitter(Qt.Horizontal)
        root.addWidget(splitter, 1)

        # ---------------------------------------------- 左：通道列表
        left = QGroupBox("通道")
        left_layout = QVBoxLayout(left)
        self.show_all_box = QCheckBox("显示全部点位")
        self.show_all_box.setToolTip(
            "勾上后列出工程里所有点位（含只读遥测）；\n"
            "不勾则只列参数表里标了「示波器=是」的点位"
        )
        self.show_all_box.toggled.connect(self._on_show_all_toggled)
        left_layout.addWidget(self.show_all_box)

        self.channel_list = QListWidget()
        self.channel_list.setDragDropMode(QAbstractItemView.InternalMove)
        self.channel_list.model().rowsMoved.connect(self._reorder_channels)
        self.channel_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.channel_list.customContextMenuRequested.connect(self._channel_menu)
        self.channel_group = QComboBox()
        self.channel_group.setMaximumWidth(200)
        self.channel_group.currentIndexChanged.connect(self._filter_channel_group)
        left_layout.addWidget(self.channel_group)
        self.channel_list.setIconSize(QSize(36, 16))
        self.channel_list.itemChanged.connect(self._on_channel_toggled)
        left_layout.addWidget(self.channel_list, 1)
        self.curve_style_button = QPushButton("曲线样式…")
        self.curve_style_button.setToolTip("为当前通道选择颜色、线宽和线型，保存工程后沿用")
        self.curve_style_button.clicked.connect(self._edit_curve_style)
        self.channel_list.currentItemChanged.connect(
            lambda current, _previous: self.curve_style_button.setEnabled(current is not None)
        )
        left_layout.addWidget(self.curve_style_button)

        # 两行两列：通道列表只有 180px 宽，一行塞四个按钮会被压成一个字
        grid = QGridLayout()
        grid.setSpacing(4)
        for index, (text, slot) in enumerate(
            (
                ("全选", lambda: self._set_all(True)),
                ("全不选", lambda: self._set_all(False)),
                ("仅波形", lambda: self._select_kind("array")),
                ("仅标量", lambda: self._select_kind("scalar")),
            )
        ):
            button = QPushButton(text)
            button.clicked.connect(slot)
            grid.addWidget(button, index // 2, index % 2)
        left_layout.addLayout(grid)
        splitter.addWidget(left)

        # ---------------------------------------------- 右：画布 + 控制
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)
        right_layout.addWidget(self._build_controls())
        right_layout.addWidget(self._build_hint_row())

        self.canvas = ScopeCanvas()
        self.canvas.timebaseChanged.connect(self._on_timebase_changed)
        self.canvas.channelMoved.connect(lambda *_: self.viewChanged.emit())
        self.canvas.shortcut_callback = self._scope_shortcut
        right_layout.insertWidget(1, self._build_view_controls())
        right_layout.addWidget(self.canvas, 1)
        splitter.addWidget(right)
        # 左边列表允许被压窄（不然通道名一长，整页最小宽度就跟着涨）
        left.setMinimumWidth(180)
        splitter.setSizes([250, 950])

        # ---------------------------------------------- 下：录波历史
        root.addWidget(self._build_history())

        self.set_project(project)

        # 录波会持续产生，页面可见时定时刷新历史列表，
        # 否则用户会看到"没有录波数据"却不知道要点刷新
        self._history_timer = QTimer(self)
        self._history_timer.timeout.connect(self._auto_reload_history)
        self._history_timer.start(5000)

    def _auto_reload_history(self) -> None:
        if self.isVisible() and self.source_combo.currentData() == "project" and not self._history_paused:
            self.reload_history()

    def showEvent(self, event) -> None:  # noqa: item2
        """切换到本页时立即刷一次录波历史，保证看到的是最新数据。"""
        super().showEvent(event)
        self._auto_reload_history()

    def select_source(self, source: str) -> None:
        index = self.source_combo.findData(source)
        if index >= 0:
            self.source_combo.setCurrentIndex(index)

    # -------------------------------------------------- 控制栏

    def _build_controls(self) -> QWidget:
        """控制栏排成两行。

        控件多（时基 / Y 轴 / 触发方式 / 触发沿 / 触发电平 / 触发源 / 光标 / 清空），
        挤在一行时最小宽度会到 1200 像素左右 —— 加上左侧列表与右侧画布，
        整页最小宽度就把窗口顶到 1400 以上，小屏上窗口会超出屏幕。排两行就下来了。
        """
        bar = QWidget()
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        row1.addWidget(QLabel("时基"))
        self.timebase_combo = QComboBox()
        # 首帧到达后会从秒/格切换为“全长（… 点）”，不能沿用首次显示时的窄宽度。
        self.timebase_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.timebase_combo.setAccessibleName("时基")
        self.timebase_combo.setToolTip("全长显示单帧；多帧按接收时间展示近期录波。")
        for label, seconds in TIMEBASES:
            self.timebase_combo.addItem(label, seconds)
        self.timebase_combo.setCurrentIndex(1)
        self.timebase_combo.currentIndexChanged.connect(self._apply_timebase)
        row1.addWidget(self.timebase_combo)

        row1.addSpacing(8)
        row1.addWidget(QLabel("Y 轴"))
        self.auto_y = QCheckBox("自动量程")
        self.auto_y.setChecked(True)
        self.auto_y.toggled.connect(self._apply_y_range)
        row1.addWidget(self.auto_y)
        self.y_min = self._make_spin(-1e6, 1e6, 0.0)
        self.y_max = self._make_spin(-1e6, 1e6, 100.0)
        self.y_min.valueChanged.connect(self._apply_y_range)
        self.y_max.valueChanged.connect(self._apply_y_range)
        row1.addWidget(self.y_min)
        row1.addWidget(self.y_max)

        row1.addSpacing(8)
        self.cursors = QCheckBox("光标")
        self.cursors.setChecked(True)
        self.cursors.toggled.connect(self._apply_cursors)
        row1.addWidget(self.cursors)

        clear_button = QPushButton("清空曲线")
        clear_button.clicked.connect(self._clear)
        row1.addWidget(clear_button)

        reset_button = QPushButton("归位")
        reset_button.setToolTip(
            "把时基、平移、Y 轴、触发、光标一次恢复默认（调乱了很省事）"
        )
        reset_button.clicked.connect(self._reset_view)
        row1.addWidget(reset_button)
        row1.addStretch(1)
        outer.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel("触发"))
        self.trigger_mode = QComboBox()
        for label, value in TRIGGER_MODES:
            self.trigger_mode.addItem(label, value)
            self.trigger_mode.setItemData(
                self.trigger_mode.count() - 1,
                TRIGGER_MODE_TIPS.get(value, ""),
                Qt.ToolTipRole,
            )
        row2.addWidget(self.trigger_mode)
        self.trigger_edge = QComboBox()
        for label, value in TRIGGER_EDGES:
            self.trigger_edge.addItem(label, value)
        row2.addWidget(self.trigger_edge)
        self.trigger_level = self._make_spin(-1e6, 1e6, 0.0)
        row2.addWidget(self.trigger_level)
        self.trigger_source = QComboBox()
        self.trigger_source.setMinimumWidth(120)
        row2.addWidget(self.trigger_source)
        for widget in (self.trigger_mode, self.trigger_edge, self.trigger_source):
            widget.currentIndexChanged.connect(self._apply_trigger)
        self.trigger_level.valueChanged.connect(self._apply_trigger)
        row2.addStretch(1)
        outer.addLayout(row2)
        return bar

    def _build_hint_row(self) -> QWidget:
        """提示单独占一行并允许折行。

        这行字挺长（"没有波形点位：按瞬时值画趋势（每个采集周期一个点，约 200 ms/点）…"），
        放在控制栏那一行会把窗口最小宽度顶到两千多像素 —— 小屏上窗口直接超出屏幕。
        """
        self.hint = ElidedLabel("", wrap=True)
        self.hint.setStyleSheet(f"color: {theme.TEXT_DIM}; font-size: 11px;")
        return self.hint

    @staticmethod
    def _make_spin(low: float, high: float, value: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(2)
        spin.setValue(value)
        spin.setFixedWidth(96)
        spin.setKeyboardTracking(False)
        return spin

    # -------------------------------------------------- 录波历史

    def _build_history(self) -> QWidget:
        box = QGroupBox("录波历史（双击载入到画布）")
        layout = QVBoxLayout(box)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(6)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self._manual_refresh)
        row.addWidget(refresh)
        load = QPushButton("载入选中")
        load.clicked.connect(self._load_selected_history)
        row.addWidget(load)
        export = QPushButton("导出选中录波…")
        export.clicked.connect(self._export_selected_history)
        row.addWidget(export)
        self.history_hint = ElidedLabel("没有录波数据：请给数组点位勾上「录波」并启动采集")
        self.history_hint.setStyleSheet(f"color: {theme.TEXT_DIM};")
        self.history_hint.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.history_hint, 1)
        layout.addLayout(row)

        self.history_table = QTableWidget(0, 5)
        self.history_table.setHorizontalHeaderLabels(["时间", "点号", "点数", "采样间隔", "记录 ID"])
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setColumnWidth(0, 160)
        self.history_table.setColumnWidth(1, 240)
        self.history_table.setColumnWidth(2, 80)
        self.history_table.setColumnWidth(3, 100)
        self.history_table.setColumnWidth(4, 90)
        self.history_table.doubleClicked.connect(self._load_selected_history)
        self.history_table.setMaximumHeight(150)
        layout.addWidget(self.history_table)
        return box

    # -------------------------------------------------- 工程与通道

    def _build_view_controls(self):
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        self.view_mode = QComboBox()
        for label, mode in (("共用 Y 轴", "shared"), ("偏移叠加", "offset"), ("自动分轨", "lane")):
            self.view_mode.addItem(label, mode)
        self.view_mode.currentIndexChanged.connect(self._apply_view_mode)
        row.addWidget(self.view_mode)
        self.legend = QCheckBox("通道图例")
        self.legend.setChecked(True)
        self.legend.setToolTip("隐藏图例可查看左上角的波形，光标位置和时基保持不变。")
        self.legend.toggled.connect(self._apply_legend)
        row.addWidget(self.legend)
        actions = QPushButton("视图操作")
        menu = QMenu(actions)
        for label, command in (
            ("全部自动量程", self._auto_scale_channels), ("恢复默认视图", self._restore_default_view),
            ("检查曲线重叠…", self._check_overlap),
            ("暂停／继续（空格）", self._toggle_pause), ("设置预触发比例…", self._set_pretrigger),
            ("测量面板…", self._measurements), ("导出画面…", self._export_picture),
            ("复制画面", lambda: QGuiApplication.clipboard().setPixmap(self.canvas.grab())),
        ):
            menu.addAction(label, command)
        actions.setMenu(menu)
        row.addWidget(actions)
        row.addStretch()
        return bar

    def _apply_view_mode(self):
        self.canvas.view_mode = self.project.scope_view.mode = self.view_mode.currentData()
        self._timebase_signature = None
        self._rebuild_timebase_items()
        self.canvas.update()
        self.viewChanged.emit()

    def _auto_scale_channels(self):
        self.auto_y.setChecked(True)
        for channel in self._channels.values():
            channel.view.y_scale = 1.0
        self.canvas.update()
        self.viewChanged.emit()

    def _restore_default_view(self):
        current = self.project.scope_view
        self._reset_view()
        self.project.scope_view = ScopeView(palette=current.palette, digital=current.digital)
        self.set_project(self.project)
        self.viewChanged.emit()

    def _set_pretrigger(self):
        percentage, ok = QInputDialog.getInt(self, "预触发", "触发点前占显示时窗的百分比",
                                              round(self.canvas.trigger_position * 100), 0, 90)
        if ok:
            self.canvas.trigger_position = self.project.scope_view.trigger_position = percentage / 100
            self.canvas.update()
            self.viewChanged.emit()

    def _toggle_pause(self):
        self._frozen = not self._frozen
        self.hint.setText("示波器已暂停" if self._frozen else "示波器已继续")

    def _scope_shortcut(self, key):
        command = {Qt.Key_Space: self._toggle_pause, Qt.Key_F: self._auto_scale_channels,
                   Qt.Key_Home: self._reset_view}.get(key)
        if command:
            command()
        return command is not None

    def _reorder_channels(self, *_):
        order = [self.channel_list.item(i).data(Qt.UserRole) for i in range(self.channel_list.count())]
        self._channels = {pid: self._channels[pid] for pid in order if pid in self._channels}
        self.project.scope_view.order = list(self._channels)
        self.canvas.set_channels(list(self._channels.values()))
        self._refresh_trigger_sources()
        self.viewChanged.emit()

    def _bind_view(self, channel):
        channel.view = self.project.scope_view.channels.setdefault(channel.pid, ScopeChannelView())
        if channel.view.visible is not None:
            channel.visible = channel.view.visible
        return channel

    def _filter_channel_group(self):
        chosen = self.channel_group.currentData()
        for row in range(self.channel_list.count()):
            item = self.channel_list.item(row)
            device, group = item.data(Qt.UserRole + 1)
            item.setHidden(chosen not in (None, (device,), (device, group)))

    def _rebuild_channel_groups(self):
        previous = self.channel_group.currentData()
        keys = {self.channel_list.item(row).data(Qt.UserRole + 1) for row in range(self.channel_list.count())}
        with QSignalBlocker(self.channel_group):
            self.channel_group.clear()
            self.channel_group.addItem("全部设备与分组", None)
            for device in sorted({device for device, _ in keys}):
                self.channel_group.addItem(device, (device,))
                for group in sorted(g for d, g in keys if d == device):
                    self.channel_group.addItem(f"{device} · {group}", (device, group))
            self.channel_group.setCurrentIndex(max(0, self.channel_group.findData(previous)))
        self._filter_channel_group()

    def _check_overlap(self):
        pairs = self.canvas.overlapping_channels()
        if not pairs:
            self.hint.setText("当前可见通道未检测到明显重叠")
            return
        first, second = pairs[0]
        answer = QMessageBox.question(self, "曲线重叠", f"{first} 与 {second} 的轨迹明显重叠。切换到分轨显示？")
        if answer == QMessageBox.Yes:
            self.view_mode.setCurrentIndex(self.view_mode.findData("lane"))

    def _channel_menu(self, pos):
        item = self.channel_list.itemAt(pos)
        if item is None:
            return
        self.channel_list.setCurrentItem(item)
        channel = self._channels[item.data(Qt.UserRole)]
        menu = QMenu(self)
        for title, command in (
            ("曲线样式…", self._edit_curve_style),
            ("偏移、倍率与别名…", lambda: self._channel_parameters(channel)),
            ("锁定" if not channel.view.locked else "解除锁定", lambda: self._lock_channel(channel)),
            ("隐藏" if channel.visible else "显示", lambda: item.setCheckState(Qt.Unchecked if channel.visible else Qt.Checked)),
            ("上移", lambda: self._move_channel(item, self.channel_list.row(item) - 1)),
            ("下移", lambda: self._move_channel(item, self.channel_list.row(item) + 1)),
            ("置顶", lambda: self._move_channel(item, 0)),
            ("复位本通道", lambda: self._reset_channel(channel)),
        ):
            menu.addAction(title, command)
        if channel.point is not None:
            menu.addAction("换成未占用颜色", lambda: self._unused_color(channel))
            if channel.point.data_type in ("uint16", "uint32"):
                menu.addAction("添加状态字位…", lambda: self._add_digital(channel))
            menu.addAction("按同组套用色盲友好配色", lambda: self._apply_group_palette(channel))
        elif channel.digital_bit is not None:
            menu.addAction("移除此数字通道", lambda: self._remove_digital(channel))
        menu.exec(self.channel_list.viewport().mapToGlobal(pos))

    def _move_channel(self, item, target):
        target = max(0, min(target, self.channel_list.count() - 1))
        with QSignalBlocker(self.channel_list):
            self.channel_list.takeItem(self.channel_list.row(item))
            self.channel_list.insertItem(target, item)
            self.channel_list.setCurrentItem(item)
        self._reorder_channels()

    def _channel_parameters(self, channel):
        dialog = QDialog(self)
        dialog.setWindowTitle(channel.name)
        form = QFormLayout(dialog)
        alias = QLineEdit(channel.view.alias)
        offset = self._make_spin(-100, 100, channel.view.y_offset * 100)
        scale = self._make_spin(0.01, 100, channel.view.y_scale)
        shift = self._make_spin(-3600000, 3600000, channel.view.time_offset_s * 1000)
        shift.setDecimals(3)
        for label, widget in (("别名", alias), ("垂直偏移 (%)", offset),
                              ("纵轴放大倍率", scale), ("时间偏移 (ms)", shift)):
            form.addRow(label, widget)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.Accepted:
            channel.view.alias = alias.text().strip()
            channel.view.y_offset = offset.value() / 100
            channel.view.y_scale = scale.value()
            channel.view.time_offset_s = shift.value() / 1000
            self.channel_list.currentItem().setText(channel.view.alias or channel.name)
            self.canvas.update()
            self.viewChanged.emit()

    def _lock_channel(self, channel):
        channel.view.locked = not channel.view.locked
        self.viewChanged.emit()

    def _reset_channel(self, channel):
        old = channel.view
        self.project.scope_view.channels[channel.pid] = channel.view = ScopeChannelView(
            visible=old.visible, alias=old.alias,
        )
        self.canvas.update()
        self.viewChanged.emit()

    def _unused_color(self, channel):
        used = {line.color.lower() for line in self.canvas.visible_channels() if line is not channel}
        choices = [theme.series_color(i) for i in range(32)]
        color = next((color for color in choices if color.lower() not in used), None)
        if color:
            channel.point.scope_color = color
            self.refresh_appearance()
            self.curveStyleChanged.emit(channel.pid)
        else:
            self.hint.setText("主题配色已用完，可在曲线样式中选择自定义颜色")

    def _apply_group_palette(self, channel):
        palette = ("#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442")
        styles = ("solid", "dash", "dot", "dashdot")
        found = self.project.find_point(channel.pid)
        if not found:
            return
        device, selected = found
        points = [point for point in device.points if point.group == selected.group]
        for index, point in enumerate(points):
            point.scope_color = palette[index % len(palette)]
            point.scope_line_style = styles[index % len(styles)]
            self.curveStyleChanged.emit(point_id(device.name, point.name))
        self.refresh_appearance()

    def _add_digital(self, channel):
        names = dict(channel.point.bit_labels())
        width = 32 if channel.point.data_type == "uint32" else 16
        choices = [f"bit{bit} {names.get(bit, '')}".strip() for bit in range(width)]
        text, ok = QInputDialog.getItem(self, "添加数字通道", "状态字位", choices, 0, False)
        if ok:
            bits = self.project.scope_view.digital.setdefault(channel.pid, [])
            bit = choices.index(text)
            if bit not in bits:
                bits.append(bit)
            self.view_mode.setCurrentIndex(self.view_mode.findData("lane"))
            self._build_channels()
            self.viewChanged.emit()

    def _remove_digital(self, channel):
        view = self.project.scope_view
        bits = view.digital.get(channel.parent_pid, [])
        if channel.digital_bit in bits:
            bits.remove(channel.digital_bit)
        view.channels.pop(channel.pid, None)
        self._channels.pop(channel.pid, None)
        self._build_channels()
        self.viewChanged.emit()

    def _export_picture(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出示波器画面", "示波器.png", "PNG (*.png);;SVG (*.svg)")
        if not path:
            return
        if path.lower().endswith(".svg"):
            from PySide6.QtSvg import QSvgGenerator
            generator = QSvgGenerator()
            generator.setFileName(path)
            generator.setSize(self.canvas.size())
            generator.setViewBox(self.canvas.rect())
            painter = QPainter(generator)
            if painter.isActive():
                self.canvas.render(painter, self.canvas.rect().topLeft())
                painter.end()
            else:
                QMessageBox.warning(self, "导出失败", "无法创建 SVG 文件")
        elif not self.canvas.grab().save(path, "PNG"):
            QMessageBox.warning(self, "导出失败", "无法写入 PNG 文件")

    def _measurements(self):
        lines = []
        references = {}
        for channel in self.canvas.visible_channels():
            values = channel.values if channel.is_array else [v for _, v in channel.samples]
            if not values:
                continue
            lo, hi = min(values), max(values)
            mean = math.fsum(values) / len(values)
            rms = math.sqrt(math.fsum(v * v for v in values) / len(values))
            measures = (f"{channel.view.alias or channel.name}\t{self.canvas.cursor_readings(channel)}"
                        f"\tRMS {rms:.4g}\t平均 {mean:.4g}\t最小 {lo:.4g}\t最大 {hi:.4g}\t峰峰 {hi-lo:.4g}")
            if channel.is_array and channel.sample_interval_us > 0 and len(values) >= 8 and hi > lo:
                interval = channel.sample_interval_us
                phase = analysis.phase_track(values, interval / 1e6)
                if phase.ok:
                    measures += f"\t频率 {phase.freq_hz:.5g} Hz"
                    try:
                        harmonics = analysis.harmonic_analysis(values, interval, phase.freq_hz)
                        measures += f"\tTHD {harmonics.thd_percent:.3g}%"
                    except ValueError:
                        pass
                    if interval in references:
                        reference, previous = references[interval]
                        delta = analysis.phase_differences([previous, values], interval / 1e6)[-1]
                        measures += f"\t相对 {reference} {delta:.2f}°（按采样序号）"
                    else:
                        references[interval] = channel.view.alias or channel.name, values
            lines.append(measures)
        dialog = QDialog(self)
        dialog.setWindowTitle("通道测量（可选中复制）")
        dialog.resize(850, 360)
        body = QVBoxLayout(dialog)
        edit = QPlainTextEdit("\n".join(lines) or "可见通道暂无采样")
        edit.setReadOnly(True)
        body.addWidget(edit)
        dialog.exec()

    def set_project(self, project: Project) -> None:
        # 通道选择属于工程上下文，切换工程不能把旧工程同名/同点号的通道带过来。
        self._channels.clear()
        self._timebase_signature = None
        self.canvas.set_channels([])
        self.canvas.clear_data()
        self._frozen = False
        self.project = project
        self._palette_indices = scope_palette_indices(project)
        self._restoring_view = True
        view = project.scope_view
        self.canvas.view_mode = view.mode
        self.canvas.trigger_position = view.trigger_position
        with QSignalBlocker(self.view_mode), QSignalBlocker(self.auto_y), QSignalBlocker(self.y_min), QSignalBlocker(self.y_max):
            self.view_mode.setCurrentIndex(max(0, self.view_mode.findData(view.mode)))
            self.auto_y.setChecked(view.y_min is None or view.y_max is None)
            if view.y_min is not None and view.y_max is not None:
                self.y_min.setValue(view.y_min)
                self.y_max.setValue(view.y_max)
        with QSignalBlocker(self.timebase_combo):
            self.timebase_combo.setCurrentIndex(-1)
        self._build_channels()
        self._restoring_view = False
        self.reload_history()

    def set_storage(self, storage) -> None:
        self.storage = storage
        self.reload_history()

    def refresh_appearance(self) -> None:
        self.hint.setStyleSheet(f"color: {theme.TEXT_DIM}; font-size: 11px;")
        self.history_hint.setStyleSheet(f"color: {theme.TEXT_DIM};")
        self.canvas.refresh_styles()
        self.external_scope.canvas.refresh_styles()
        with QSignalBlocker(self.channel_list):
            for row in range(self.channel_list.count()):
                item = self.channel_list.item(row)
                channel = self._channels[item.data(Qt.UserRole)]
                item.setIcon(QIcon(curve_swatch(channel.pen())))

    def set_preferences(self, settings) -> None:
        """套用软件设置里的示波器默认项（时基、是否列出全部点位）。"""
        self._preferences = settings
        was_restoring = self._restoring_view
        self._restoring_view = True
        index = self._find_timebase(self.project.scope_view.timebase or float(settings.scope_timebase_s))
        if index >= 0:
            self.timebase_combo.setCurrentIndex(index)
        self._show_all = bool(settings.scope_show_all_points)
        self.show_all_box.blockSignals(True)
        self.show_all_box.setChecked(self._show_all)
        self.show_all_box.blockSignals(False)
        self._build_channels()
        self._restoring_view = was_restoring

    def _on_show_all_toggled(self, checked: bool) -> None:
        self._show_all = checked
        self._build_channels()

    def _edit_curve_style(self) -> None:
        item = self.channel_list.currentItem()
        if item is None:
            return
        channel = self._channels[item.data(Qt.UserRole)]
        point = channel.point
        if point is None:
            return
        dialog = CurveStyleDialog(channel.name, point, theme.series_color(channel.palette_index), self)
        if dialog.exec() != CurveStyleDialog.Accepted:
            return
        style = dialog.values()
        if style == (point.scope_color, point.scope_line_width, point.scope_line_style):
            return
        point.scope_color, point.scope_line_width, point.scope_line_style = style
        channel.refresh_style()
        with QSignalBlocker(self.channel_list):
            item.setIcon(QIcon(curve_swatch(channel.pen())))
        self.canvas.update()
        self.curveStyleChanged.emit(channel.pid)
        if any(other is not channel and self._similar_colors(other.color, channel.color)
               for other in self.canvas.visible_channels()):
            self.hint.setText("可见通道颜色相同或接近，可右键选择「换成未占用颜色」")

    @staticmethod
    def _similar_colors(first, second):
        a, b = QColor(first), QColor(second)
        return sum((x-y) ** 2 for x, y in zip(a.getRgb()[:3], b.getRgb()[:3])) <= 35 ** 2

    def _make_item(self, device, point, channel: ScopeChannel) -> QListWidgetItem:
        item = QListWidgetItem(channel.view.alias or channel.name)
        item.setData(Qt.UserRole, channel.pid)
        item.setData(Qt.UserRole + 1, (device.name, point.group))
        item.setFlags((item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsDragEnabled) & ~Qt.ItemIsDropEnabled)
        item.setCheckState(Qt.Checked if channel.visible else Qt.Unchecked)
        item.setIcon(QIcon(curve_swatch(channel.pen())))
        if point.is_array:
            item.setToolTip(
                f"{point.count} 点数组点位，采样间隔 {point.sample_interval_us or '未知'}us"
            )
        else:
            item.setToolTip(
                f"{point.register} #{point.address}　{point.data_type}"
                + ("　可写" if point.writable else "　只读")
            )
        return item

    def _entries_for_list(self) -> tuple[list[tuple], bool]:
        """返回 ``(可选点位列表, 是否用了"全列出来"的兜底)``。

        「显示全部点位」打开时列全部；否则只列标了「示波器=是」的。
        **一个都没标时兜底列全部** —— 现场最常见的设备只有一批有效值/计算量，
        没有波形缓冲区，这时列表空着会让人以为示波器坏了。
        """
        if self._show_all:
            return [(d, p) for d, p in self.project.iter_points() if d.enabled], False
        marked = self.project.scope_points()
        if marked:
            return marked, False
        return [(d, p) for d, p in self.project.iter_points() if d.enabled], True

    def _poll_text(self) -> str:
        """当前采集节奏（一个采集周期一个点，所以这个数直接决定趋势密度）。"""
        intervals = [
            device.poll_interval_ms
            for device in self.project.devices
            if device.enabled and device.poll_interval_ms
        ]
        if not intervals:
            return ""
        return f"约 {min(intervals)} ms/点"

    def _display_hint(self) -> str:
        """说清楚现在是"波形"还是"瞬时值"，以及为什么这么显示。"""
        channels = self._channels.values()
        visible = sum(channel.visible for channel in channels)
        arrays = sum(channel.is_array for channel in channels)
        scope = "全部点位" if (self._show_all or self._list_fallback) else "已标记点位"
        parts = [f"{scope} {len(channels)} 个可选，已选 {visible} 个"]
        if arrays:
            parts.append(f"含 {arrays} 个波形点位：选波形点位画整段波形")
        else:
            parts.append(
                "工程里没有波形点位：按瞬时值画趋势（每个采集周期一个点"
                + (f"，{self._poll_text()}" if self._poll_text() else "")
                + "）"
            )
            # 趋势模式下"每格几个点"直接决定曲线好不好看，太稀就得提醒一句
            cheap = self._trend_points_per_division()
            if cheap and cheap < 4:
                parts.append(
                    f"注意：每格只有约 {cheap:.0f} 个点，曲线会很稀 —— "
                    "把设备的轮询周期调小，或把时基调大"
                )
        if self._list_fallback:
            parts.append("没有点位标「示波器」，先按全部点位列出")
        return "　｜　".join(parts)

    def _trend_points_per_division(self) -> float:
        """趋势模式下每格大约几个采样点（0 = 算不出来）。"""
        intervals = [
            device.poll_interval_ms
            for device in self.project.devices
            if device.enabled and device.poll_interval_ms
        ]
        if not intervals:
            return 0.0
        try:
            per_div = self._timebase_seconds(self.timebase_combo.currentData())
        except (TypeError, ValueError):
            return 0.0
        return per_div / (max(1, min(intervals)) / 1000.0)

    def _build_channels(self) -> None:
        """重建通道列表。

        重建时尽量保留用户已经勾选的通道，免得切一下开关就把选好的曲线清空。
        """
        keep = {pid for pid, ch in self._channels.items() if ch.visible}
        current = self.channel_list.currentItem()
        selected_pid = current.data(Qt.UserRole) if current else None

        self.channel_list.blockSignals(True)
        self.channel_list.clear()
        for pid in [pid for pid in self._channels if pid not in keep]:
            self._channels.pop(pid, None)

        entries, self._list_fallback = self._entries_for_list()
        self._palette_indices = scope_palette_indices(self.project)
        view = self.project.scope_view
        declared = {point_id(device.name, point.name) for device, point in entries}
        bound = keep | {pid for pid, setting in view.channels.items() if setting.visible}
        entries.extend(found for pid in sorted(bound - declared) if (found := self.project.find_point(pid)))
        channels = []
        for device, point in entries:
            pid = point_id(device.name, point.name)
            channel = self._channels.get(pid) or ScopeChannel.from_point(device, point, self._palette_indices[pid])
            channel.digital = point.data_type == "bool"
            channels.append((device, point, self._bind_view(channel)))
        for pid, bits in view.digital.items():
            found = self.project.find_point(pid)
            if not found:
                continue
            device, point = found
            labels = dict(point.bit_labels())
            for bit in bits:
                digital_id = f"{pid}#bit{bit}"
                channel = self._channels.get(digital_id) or ScopeChannel(
                    digital_id, f"{point.title} · bit{bit} {labels.get(bit, '')}".strip(),
                    color=theme.series_color(self._palette_indices[pid] + bit + 1),
                    kind="scalar", decimals=0, digital_bit=bit, parent_pid=pid, digital=True,
                )
                channels.append((device, point, self._bind_view(channel)))
        order = {pid: index for index, pid in enumerate(view.order)}
        channels.sort(key=lambda item: order.get(item[2].pid, len(order)))
        self._channels = {}
        for device, point, channel in channels:
            pid = channel.pid
            self._channels[pid] = channel
            item = self._make_item(device, point, channel)
            self.channel_list.addItem(item)
            if pid == selected_pid:
                self.channel_list.setCurrentItem(item)

        if self.channel_list.currentRow() < 0 and self.channel_list.count():
            self.channel_list.setCurrentRow(0)
        self.channel_list.blockSignals(False)
        self._rebuild_channel_groups()
        self.curve_style_button.setEnabled(self.channel_list.currentRow() >= 0)
        self.canvas.set_channels(list(self._channels.values()))
        self._rebuild_timebase_items()
        self._refresh_trigger_sources()
        self._apply_trigger()
        self._apply_y_range()
        if self._preferences is not None or self.project.scope_view.timebase is not None:
            default = self._preferences.scope_timebase_s if self._preferences else None
            index = self._find_timebase(self.project.scope_view.timebase or default)
            if index >= 0:
                self.timebase_combo.setCurrentIndex(index)
        self._apply_timebase()
        self.hint.setText(self._display_hint())

    def add_point(self, pid: str) -> bool:
        """把任意点位加进示波器并显示。

        不限于工程里标了「示波器=是」的点位 —— 现场临时想看某个量是常事。
        返回是否成功（工程里没有这个点位则失败）。
        """
        self.select_source("project")
        channel = self._channels.get(pid)
        if channel is None:
            found = self.project.find_point(pid)
            if found is None:
                return False
            device, point = found
            index = self._palette_indices.setdefault(pid, len(self._palette_indices))
            channel = self._bind_view(ScopeChannel.from_point(device, point, index))
            channel.digital = point.data_type == "bool"
            self._channels[pid] = channel
            self.channel_list.blockSignals(True)
            self.channel_list.addItem(self._make_item(device, point, channel))
            self.channel_list.blockSignals(False)
            self._rebuild_channel_groups()
            self.canvas.set_channels(list(self._channels.values()))
        channel.visible = channel.view.visible = True
        self.viewChanged.emit()
        self._sync_channel_checks()
        for row in range(self.channel_list.count()):
            if self.channel_list.item(row).data(Qt.UserRole) == pid:
                self.channel_list.setCurrentRow(row)
                break
        self._rebuild_timebase_items()
        self._refresh_trigger_sources()
        self.canvas.update()
        self.hint.setText(f"已添加 {channel.name} 到示波器")
        return True

    def _on_channel_toggled(self, item: QListWidgetItem) -> None:
        pid = item.data(Qt.UserRole)
        channel = self._channels.get(pid)
        if channel is None:
            return
        self._set_visible(channel, item.checkState() == Qt.Checked)
        self._selection_changed()

    def _set_all(self, visible: bool) -> None:
        self._select_channels(lambda _: visible)

    def _select_kind(self, kind: str) -> None:
        self._select_channels(lambda channel: channel.kind == kind)

    def _select_channels(self, selected: Callable[[ScopeChannel], bool]) -> None:
        # 批量勾选只重建一次时基和触发源，避免逐项清空再填充整个下拉框。
        changed = False
        with QSignalBlocker(self.channel_list):
            for index in range(self.channel_list.count()):
                item = self.channel_list.item(index)
                channel = self._channels[item.data(Qt.UserRole)]
                visible = selected(channel)
                if visible != channel.visible:
                    self._set_visible(channel, visible)
                    item.setCheckState(Qt.Checked if visible else Qt.Unchecked)
                    changed = True
        if changed:
            self._selection_changed()

    @staticmethod
    def _set_visible(channel: ScopeChannel, visible: bool) -> None:
        channel.visible = channel.view.visible = visible
        if not visible:
            channel.clear_frames()

    def _selection_changed(self) -> None:
        self._rebuild_timebase_items()
        self._refresh_trigger_sources()
        if not self._frozen:  # 暂停和单次触发期间保留恢复采集的提示。
            self.hint.setText(self._display_hint())
        self.canvas.update()
        self.viewChanged.emit()

    def _refresh_trigger_sources(self) -> None:
        current = self.trigger_source.currentData()
        self.trigger_source.blockSignals(True)
        self.trigger_source.clear()
        for channel in self.canvas.visible_channels():
            self.trigger_source.addItem(channel.name, channel.pid)
        index = self.trigger_source.findData(current)
        if index >= 0:
            self.trigger_source.setCurrentIndex(index)
        self.trigger_source.blockSignals(False)

    # -------------------------------------------------- 时基（按模式切档位）

    def _mode_for_timebase(self) -> str:
        """时基下拉按哪种模式填：有可见波形点位就"每格几个点"，否则"秒/格"。

        和画布 `mode` 判定保持一致（画布也是只看首个可见通道），免得下拉
        跟画布画的不是一回事。
        """
        if not self.canvas.visible_channels():
            return "scalar"
        return self.canvas.mode

    def _array_interval_us(self) -> int:
        """当前可见波形点位的采样间隔（us），取不到返回 0。"""
        for channel in self.canvas.visible_channels():
            if channel.is_array and channel.sample_interval_us:
                return int(channel.sample_interval_us)
        return 0

    def _array_timebase_items(self) -> list[tuple[str, float | str]]:
        """录波模式的档位：一格几个采样点。

        整段数组已经采好了，说"秒/格"没意义 —— 有意义的是横向一格能摊开几个点。
        1 点/格就是最短：一个采样点占满一格，跳变沿 / 响应时间才量得准。
        """
        count = self.canvas.array_sample_count()
        full = self.canvas.array_full_timebase()
        interval = self._array_interval_us() / 1e6
        rolling_items = [(f"多帧 {seconds} s", str(seconds)) for seconds in ROLLING_WINDOWS] if interval else []
        if not count:
            # 采集前也可以选多帧；单帧的点数在第一帧到达后才确定。
            return [*TIMEBASES, *rolling_items]
        items: list[tuple[str, float | str]] = [(f"全长（{count} 点）", full)]
        if not interval:
            return items
        for points in ARRAY_POINTS_PER_DIV:
            seconds = points * interval
            # 比"全长"还长的档位没意义（画布会直接整段铺满，跟全长重复）
            if points < count and (not full or seconds < full):
                items.append((f"{points} 点/格", seconds))
        items.extend(rolling_items)
        return items

    @staticmethod
    def _timebase_seconds(value: float | str | None) -> float:
        return float(value) / DIV_X if isinstance(value, str) else float(value or 1.0)

    def _apply_timebase(self) -> None:
        value = self.timebase_combo.currentData()
        rolling = isinstance(value, str)
        if rolling != self.canvas.rolling:
            self.canvas.set_rolling(rolling)
            self._frozen = False
            for control in (self.trigger_mode, self.trigger_edge, self.trigger_level, self.trigger_source):
                control.setEnabled(not rolling)
            if rolling:
                self.hint.setText("多帧从所选时基开始积累录波。帧间缺测留空，触发用于单帧。")
            elif self.hint.text().startswith("多帧从"):
                self.hint.setText("单帧录波")
        self.canvas.set_timebase(self._timebase_seconds(value))
        if not self._restoring_view and self.sender() is self.timebase_combo:
            self.project.scope_view.timebase = value
            self.viewChanged.emit()

    def _find_timebase(self, value: float | str | None) -> int:
        # Qt 的 findData 会把数值 2 和字符串 "2" 视为相同。
        return next((index for index in range(self.timebase_combo.count())
                     if self.timebase_combo.itemData(index) == value), -1)

    def _timebase_labels(self) -> list[str]:
        """当前下拉里的档位名（测试和提示都用得上）。"""
        return [
            self.timebase_combo.itemText(index)
            for index in range(self.timebase_combo.count())
        ]

    def _rebuild_timebase_items(self) -> None:
        """按当前模式重建时基下拉（点数/采样间隔没变就不动，免得把缩放重置掉）。"""
        mode = self._mode_for_timebase()
        signature = (mode, self.canvas.array_sample_count(), self._array_interval_us())
        if signature == self._timebase_signature:
            return
        self._timebase_signature = signature
        previous = self.timebase_combo.currentData()
        items = self._array_timebase_items() if mode == "array" else TIMEBASES

        self.timebase_combo.blockSignals(True)
        self.timebase_combo.clear()
        for label, seconds in items:
            self.timebase_combo.addItem(label, seconds)
            if isinstance(seconds, str):
                self.timebase_combo.setItemData(self.timebase_combo.count() - 1, ROLLING_TIP, Qt.ToolTipRole)
        index = self._find_timebase(self.project.scope_view.timebase)
        if index < 0:
            index = self._find_timebase(previous)
        if index < 0:
            index = 0 if mode == "array" else TREND_DEFAULT_INDEX
        self.timebase_combo.setCurrentIndex(min(index, self.timebase_combo.count() - 1))
        self.timebase_combo.blockSignals(False)
        self._apply_timebase()
        self.canvas.clamp_pan()

    def _nearest_timebase_index(self, seconds: float) -> int:
        """下拉里跟给定"秒/格"最接近的一档（滚轮缩放后对齐用）。"""
        best_index, best_delta = -1, None
        for index in range(self.timebase_combo.count()):
            data = self.timebase_combo.itemData(index)
            if data is None or isinstance(data, str):
                continue
            delta = abs(self._timebase_seconds(data) - seconds)
            if best_delta is None or delta < best_delta:
                best_index, best_delta = index, delta
        return best_index

    def _on_timebase_changed(self, seconds: float) -> None:
        """画布滚轮缩放后把下拉对齐到最接近的档位。

        不对齐的话下拉显示"2 秒/格"而画布早就是别的值了，读数会骗人。
        这里故意不屏蔽信号：下拉变更会再回写一次画布，一轮就收敛。
        """
        current = self.timebase_combo.currentIndex()
        if self.canvas.rolling:
            preset = self._timebase_seconds(self.timebase_combo.currentData())
            if seconds != preset:
                first = self.timebase_combo.count() - len(ROLLING_WINDOWS)
                index = max(first, min(self.timebase_combo.count() - 1,
                                       current + (1 if seconds > preset else -1)))
                if index == current:
                    self.canvas.set_timebase(preset)
                else:
                    self.timebase_combo.setCurrentIndex(index)
            return
        index = self._nearest_timebase_index(seconds)
        if index >= 0 and index != current:
            self.timebase_combo.setCurrentIndex(index)

    def _reset_view(self) -> None:
        """归位：时基 / 平移 / Y 轴 / 触发 / 光标一次恢复默认。

        时基一格格调乱以后很难改回去，看波形又常常要先看个全景。
        """
        self._timebase_signature = None
        self.auto_y.setChecked(True)
        self.cursors.setChecked(True)
        self.legend.setChecked(True)
        self.trigger_mode.setCurrentIndex(0)
        self.trigger_edge.setCurrentIndex(0)
        self.trigger_level.setValue(0.0)
        if self.trigger_source.count():
            self.trigger_source.setCurrentIndex(0)
        self.canvas.clear_pan()
        for channel in self._channels.values():
            channel.view.y_offset = 0.0
        self._rebuild_timebase_items()
        self.timebase_combo.setCurrentIndex(
            0 if self._mode_for_timebase() == "array" else TREND_DEFAULT_INDEX
        )
        self.canvas.set_cursors(0.25, 0.75)
        self._apply_timebase()
        self._frozen = False
        self.canvas.update()
        self.hint.setText("视图已归位（时基 / 平移 / Y 轴 / 触发 / 光标）")
        self.viewChanged.emit()


    # -------------------------------------------------- 参数应用

    def _apply_y_range(self) -> None:
        if self.auto_y.isChecked():
            self.canvas.set_y_range(None, None)
        else:
            self.canvas.set_y_range(self.y_min.value(), self.y_max.value())
        if not self._restoring_view and self.sender() in (self.auto_y, self.y_min, self.y_max):
            self.project.scope_view.y_min = self.canvas.y_min
            self.project.scope_view.y_max = self.canvas.y_max
            self.viewChanged.emit()

    def _apply_trigger(self) -> None:
        self.canvas.set_trigger(
            self.trigger_mode.currentData(),
            self.trigger_edge.currentData(),
            self.trigger_level.value(),
            self.trigger_source.currentData() or "",
        )
        self._frozen = False

    def _apply_cursors(self) -> None:
        self.canvas.show_cursors = self.cursors.isChecked()
        self.canvas.update()

    def _apply_legend(self, visible: bool) -> None:
        self.canvas.show_legend = visible
        self.canvas.update()

    def _clear(self) -> None:
        self.canvas.clear_data()
        self._frozen = False

    # -------------------------------------------------- 数据

    def on_tags(self, values: dict) -> None:
        if not values or self._frozen:
            return
        mode = self.trigger_mode.currentData()
        source = self.canvas.channel(self.trigger_source.currentData() or "")
        trigger_enabled = mode in ("normal", "single") and not self.canvas.rolling and source is not None
        crossed = False
        if trigger_enabled and source.is_array:
            tag = values.get(source.pid)
            frame = tag.value if tag is not None and tag.good else None
            crossed = isinstance(frame, (list, tuple)) and bool(
                self.canvas._trigger_index(frame, self.canvas.trigger_level, self.canvas.trigger_edge)
            )
            if not crossed:
                return
        changed = False
        for pid, channel in self._channels.items():
            tag = values.get(channel.parent_pid or pid)
            if tag is None or tag.value is None:
                continue
            if channel.is_array and isinstance(tag.value, (list, tuple)):
                self.canvas.set_waveform(
                    pid, [float(v) for v in tag.value], channel.sample_interval_us,
                    tag.timestamp if tag.good else 0,
                )
                changed = True
            elif not channel.is_array and not isinstance(tag.value, (list, tuple)):
                try:
                    value = tag.value
                    if channel.digital_bit is not None:
                        raw = getattr(tag, "raw_value", None)
                        if raw is None:
                            continue
                        value = (int(raw) >> channel.digital_bit) & 1
                    sample = float(value)
                    if not math.isfinite(sample):
                        continue
                    if trigger_enabled and channel is source and channel.last_value is not None:
                        threshold = 0.5 if channel.digital else self.canvas.trigger_level
                        crossed = bool(self.canvas._trigger_index(
                            [channel.last_value, sample], threshold, self.canvas.trigger_edge,
                        ))
                    self.canvas.append_scalar(pid, tag.timestamp or time.time(), sample)
                    changed = True
                except (TypeError, ValueError):
                    continue
        if changed:
            self._rebuild_timebase_items()
        if changed and crossed and mode == "single":
            # 单次触发：抓到一段就停住，便于细看
            self._frozen = True
            self.hint.setText("单次触发已捕获，点「清空曲线」或改触发设置继续")

    # -------------------------------------------------- 录波历史

    def _manual_refresh(self) -> None:
        """手动刷新：恢复自动刷新并立即拉一次。"""
        self._history_paused = False
        self.reload_history()

    def reload_history(self) -> None:
        self.history_table.setRowCount(0)
        if self.storage is None:
            return
        try:
            rows = self.storage.query_waveform_index(None, limit=200)
        except Exception as exc:
            self.history_hint.setText(f"读取录波失败：{exc}")
            return
        for row in rows:
            position = self.history_table.rowCount()
            self.history_table.insertRow(position)
            interval = f"{row['dt_us']} us" if row.get("dt_us") else "未知"
            cells = [
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["ts"] or 0)),
                row["pid"],
                str(row["n"]),
                interval,
                str(row["id"]),
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column in (2, 3, 4):
                    item.setTextAlignment(Qt.AlignCenter)
                self.history_table.setItem(position, column, item)
        self.history_hint.setText(
            f"共 {len(rows)} 段录波"
            if rows
            else (
                "没有录波数据：当前工程没有波形点位（录波只对数组/块点位有效）"
                if not any(point.is_array for _d, point in self.project.iter_points())
                else "没有录波数据：请给数组点位勾上「录波」并启动采集"
            )
        )

    def _selected_history_id(self) -> int | None:
        row = self.history_table.currentRow()
        if row < 0:
            return None
        item = self.history_table.item(row, 4)
        return int(item.text()) if item else None

    def _load_selected_history(self) -> None:
        record = self._selected_history_id()
        if record is None:
            QMessageBox.information(self, "提示", "请先在录波历史里选一段")
            return
        if self.storage is None:
            return
        # 正在回看历史时暂停自动刷新，免得列表在眼皮底下跳
        self._history_paused = True
        pid_item = self.history_table.item(self.history_table.currentRow(), 1)
        pid = pid_item.text() if pid_item else ""
        values = self.storage.query_waveform(record)
        if not values:
            QMessageBox.warning(self, "提示", "这段录波数据为空")
            return

        channel = self._channels.get(pid)
        if channel is None:
            # 该点位不在当前通道列表里（比如工程换了），临时建一个只读通道
            index = self._palette_indices.setdefault(pid, len(self._palette_indices))
            found = self.project.find_point(pid)
            if found:
                channel = ScopeChannel.from_point(*found, index)
                channel.kind = "array"
            else:
                channel = ScopeChannel(pid=pid, name=pid, kind="array", palette_index=index)
                channel.refresh_style()
            self._channels[pid] = channel
            self.canvas.set_channels(list(self._channels.values()))
        channel.visible = True
        interval_item = self.history_table.item(self.history_table.currentRow(), 3)
        interval_text = interval_item.text().split()[0] if interval_item else ""
        if self.canvas.rolling:
            self.timebase_combo.setCurrentIndex(0)
        interval = int(interval_text) if interval_text.isdigit() else 0
        self.canvas.set_waveform(pid, values, channel.sample_interval_us or interval)
        self._rebuild_timebase_items()
        self.hint.setText(f"已载入录波 #{record}（{len(values)} 点）")
        self._sync_channel_checks()

    def _sync_channel_checks(self) -> None:
        self.channel_list.blockSignals(True)
        for index in range(self.channel_list.count()):
            item = self.channel_list.item(index)
            channel = self._channels.get(item.data(Qt.UserRole))
            item.setCheckState(Qt.Checked if channel and channel.visible else Qt.Unchecked)
        self.channel_list.blockSignals(False)

    def focus_point(self, pid: str) -> None:
        """把某个点位设为可见（从仪表盘波形卡片或示意图跳过来时用）。"""
        self.select_source("project")
        channel = self._channels.get(pid)
        if channel is None:
            self.hint.setText(f"示波器里没有点位 {pid}（可在参数表里把它标记为 示波器=是）")
            return
        channel.visible = channel.view.visible = True
        self.viewChanged.emit()
        self._sync_channel_checks()
        index = self.channel_list.currentRow()
        for row in range(self.channel_list.count()):
            if self.channel_list.item(row).data(Qt.UserRole) == pid:
                index = row
                break
        if index >= 0:
            self.channel_list.setCurrentRow(index)
        self.canvas.update()
        self.hint.setText(f"已定位到 {channel.name}")

    def _export_selected_history(self) -> None:
        record = self._selected_history_id()
        if record is None or self.storage is None:
            QMessageBox.information(self, "提示", "请先在录波历史里选一段")
            return
        row = self.history_table.currentRow()
        pid = self.history_table.item(row, 1).text()
        values = self.storage.query_waveform(record)
        if not values:
            return
        filename = f"waveform_{record}.csv"
        path = (
            self.output_path("waveforms", filename)
            if self.output_path is not None
            else os.path.join("reports", "waveforms", filename)
        )
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "导出这段录波", path, sheetio.write_filter()
        )
        if not chosen:
            return
        path = sheetio.ensure_suffix(chosen, _filter)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        dt_us = 0
        try:
            dt_us = int(self.history_table.item(row, 3).text().split()[0])
        except (ValueError, IndexError):
            dt_us = 0
        rows: list[list] = [["序号", "时间(ms)" if dt_us else "序号", "数值"]]
        for index, value in enumerate(values):
            rows.append(
                [index, f"{index * dt_us / 1000.0:.4f}" if dt_us else index, value]
            )
        sheetio.write_rows(path, rows, sheet_title="录波")
        QMessageBox.information(self, "导出完成", f"已导出 {len(values)} 点：\n{path}")
