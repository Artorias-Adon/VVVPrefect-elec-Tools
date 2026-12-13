"""设备详情页。

从主页示意图点一个节点（比如那块 Modbus RTU 的整流 DSP），
跳到这里看它的"主要信息"：挂在哪个通道、链路与连接参数、从站号、采集周期、
通信状态（在线/故障、成功失败次数、最近耗时），以及该设备全部点位的实时值。
可写点位可以直接下发。
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QGroupBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.codec import format_value
from ...core.models import DeviceDef, Project, point_id
from ...core.tags import RECENT_WINDOW
from .. import theme

COLUMNS = ["点号", "显示名称", "寄存器区", "地址", "类型", "当前值", "单位", "质量", "更新时间", ""]


def connection_text(channel) -> str:
    """把通道的连接参数拼成人能读的一行。"""
    if channel is None:
        return "（通道不存在）"
    if channel.driver != "modbus":
        return f"{channel.driver} / {channel.link}"
    options = channel.options or {}
    if channel.link == "rtu":
        return (
            f"Modbus RTU　串口 {options.get('port', '-')}，"
            f"{options.get('baudrate', '-')}，{options.get('bytesize', 8)}"
            f"{options.get('parity', 'N')}{options.get('stopbits', 1)}"
        )
    if channel.link == "rtu_over_tcp":
        return f"RTU over TCP　{options.get('host', '-')}:{options.get('port', '-')}"
    return f"Modbus TCP　{options.get('host', '-')}:{options.get('port', '-')}"


class DeviceDetailPage(QWidget):
    """单台设备详情。"""

    backRequested = Signal()
    writeRequested = Signal(str, object)
    #: 双击点位行 / 点「参数」按钮，请求打开点位参数对话框
    editRequested = Signal(str)
    #: 在点位行上右键，``(点号, 全局坐标)``
    contextRequested = Signal(str, object)
    #: 请求调出这台设备的控制台小窗口
    controlRequested = Signal(str)
    alarmRequested = Signal(str)
    scopeRequested = Signal(str)
    workbenchPointsRequested = Signal()

    def __init__(self, project: Project, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project = project
        self.device_name = ""
        self._row_of: dict[str, int] = {}
        self._pid_of: dict[int, str] = {}
        #: 各设备最近一次的通信状态（切到某台设备时先把它显示出来，不用等下一轮轮询）
        self._statuses: dict[str, object] = {}
        #: "采集在不在跑"由主窗口注入（页面不该自己拿着引擎）
        self._engine_running = lambda: False

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # ------------------------------------------ 标题栏
        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.back_button = QPushButton("← 返回示意图")
        self.back_button.clicked.connect(self.backRequested.emit)
        bar.addWidget(self.back_button)

        self.title = QLabel("设备详情")
        self.title.setStyleSheet(f"color: {theme.TEXT}; font-size: 16px; font-weight: 600;")
        bar.addWidget(self.title)

        self.control_button = QPushButton("调出控制台")
        self.control_button.setObjectName("primary")
        self.control_button.setToolTip(
            "打开这台设备的按键控制小窗口（非模态，可一边看数据一边按）\n"
            "按键来自参数表里该设备的「命令」列与「位定义」列"
        )
        self.control_button.clicked.connect(
            lambda: self.controlRequested.emit(self.device_name)
        )
        bar.addWidget(self.control_button)

        self.state_label = QLabel("")
        self.state_label.setStyleSheet(f"color: {theme.TEXT_DIM}; font-size: 12px;")
        bar.addWidget(self.state_label)
        bar.addStretch(1)
        root.addLayout(bar)

        # ------------------------------------------ 信息区
        info_row = QHBoxLayout()
        info_row.setSpacing(10)

        self.info_box = QGroupBox("基本信息")
        info_layout = QVBoxLayout(self.info_box)
        self.info_label = QLabel("")
        self.info_label.setTextFormat(Qt.RichText)
        self.info_label.setStyleSheet(f"color: {theme.TEXT}; line-height: 160%;")
        info_layout.addWidget(self.info_label)
        info_layout.addStretch(1)
        info_row.addWidget(self.info_box, 3)

        self.status_box = QGroupBox("通信状态")
        status_layout = QVBoxLayout(self.status_box)
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.RichText)
        self.status_label.setStyleSheet(f"color: {theme.TEXT}; line-height: 160%;")
        status_layout.addWidget(self.status_label)
        status_layout.addStretch(1)
        info_row.addWidget(self.status_box, 2)

        root.addLayout(info_row)

        self.workbench = QGroupBox("关键实时值")
        bench_layout = QVBoxLayout(self.workbench)
        tools = QHBoxLayout()
        alarm = QPushButton("报警记录")
        alarm.clicked.connect(lambda: self.alarmRequested.emit(self.device_name))
        customize = QPushButton("配置关键点位…")
        customize.clicked.connect(lambda: self.workbenchPointsRequested.emit())
        tools.addWidget(alarm)
        tools.addWidget(customize)
        tools.addStretch()
        bench_layout.addLayout(tools)
        self.key_values = QGridLayout()
        self.key_labels = {}
        bench_layout.addLayout(self.key_values)
        self.recent_alarms = QLabel()
        self.recent_alarms.setTextFormat(Qt.PlainText)
        self.recent_alarms.setWordWrap(True)
        bench_layout.addWidget(self.recent_alarms)
        self.workbench.hide()
        root.addWidget(self.workbench)

        # ------------------------------------------ 点位表
        points_box = QGroupBox("点位实时值")
        points_layout = QVBoxLayout(points_box)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        for column, width in enumerate((150, 150, 90, 80, 90, 130, 70, 70, 150, 80)):
            self.table.setColumnWidth(column, width)
        # 双击行 = 打开点位参数对话框；右键 = 单发 / 持续发送 / 添加到示波器
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        points_layout.addWidget(self.table)
        root.addWidget(points_box, 1)

    # -------------------------------------------------- 点位交互

    def _on_cell_double_clicked(self, row: int, _column: int) -> None:
        pid = self._pid_of.get(row)
        if pid:
            self.editRequested.emit(pid)

    def _on_context_menu(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        pid = self._pid_of.get(row)
        if pid:
            self.table.selectRow(row)
            self.contextRequested.emit(pid, self.table.viewport().mapToGlobal(pos))

    # -------------------------------------------------- 切换设备

    def set_project(self, project: Project) -> None:
        if project is not self.project:
            self._statuses.clear()
        self.project = project
        if self.device_name:
            self.show_device(self.device_name)

    def show_workbench(self, device: DeviceDef, points: list[str], tags, alarms) -> None:
        self.show_device(device.name)
        self.workbench.show()
        while self.key_values.count():
            item = self.key_values.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.key_labels.clear()
        points = [pid for pid in points if self.project.find_point(pid)]
        if not points:
            points = [point_id(device.name, point.name) for point in device.points if not point.is_array][:8]
        for i, pid in enumerate(points[:12]):
            _, point = self.project.find_point(pid)
            cell = QGroupBox(point.title)
            row = QHBoxLayout(cell)
            value = QLabel("—")
            self.key_labels[pid] = value, point
            row.addWidget(value, 1)
            scope = QPushButton("看曲线")
            scope.clicked.connect(lambda _checked=False, key=pid: self.scopeRequested.emit(key))
            row.addWidget(scope)
            self.key_values.addWidget(cell, i // 3, i % 3)
        self.update_workbench_alarms(alarms)
        self.on_tags(tags)

    def update_workbench_alarms(self, rows) -> None:
        if not self.workbench.isHidden():
            ordered = sorted(rows, key=lambda row: (bool(row["acked"]), -row.get("ts", 0)))[:3]
            text = "  ｜  ".join(row["message"] for row in ordered) if ordered else "暂无报警"
            self.recent_alarms.setText(f"最近报警　{text}")

    def bind_engine_running(self, getter) -> None:
        """注入"采集在不在跑"的查询函数（主窗口接的是当前引擎）。"""
        self._engine_running = getter or (lambda: False)
        self.refresh_status_hint()

    def refresh_status_hint(self) -> None:
        """还没收到过状态时，按工程配置与采集状态重算提示文字。

        采集启动/停止后调一次，用户不用等下一条状态就能看到真实原因。
        """
        if not self.device_name:
            return
        self._update_status(self._statuses.get(self.device_name))

    def show_device(self, name: str) -> None:
        self.workbench.hide()
        self.device_name = name
        device = self.project.device(name)
        if device is None:
            self.title.setText("设备不存在")
            self.info_label.setText(f"工程里找不到设备「{name}」。")
            self.status_label.setText("")
            self.table.setRowCount(0)
            return

        channel = self.project.channel(device.channel)
        self.title.setText(device.name)
        self.info_label.setText(
            "<table cellspacing='4'>"
            f"<tr><td>协议驱动</td><td><b>{channel.driver if channel else '-'}</b></td></tr>"
            f"<tr><td>所属通道</td><td><b>{device.channel or '-'}</b></td></tr>"
            f"<tr><td>链路 / 连接</td><td><b>{connection_text(channel)}</b></td></tr>"
            f"<tr><td>从站号</td><td><b>{device.unit_id}</b></td></tr>"
            f"<tr><td>采集周期</td><td><b>{device.poll_interval_ms} ms</b></td></tr>"
            f"<tr><td>超时 / 重试</td><td><b>{device.timeout_ms} ms / {device.retries} 次</b></td></tr>"
            f"<tr><td>启用</td><td><b>{'是' if device.enabled else '否'}</b></td></tr>"
            f"<tr><td>点位数量</td><td><b>{len(device.points)}</b>（其中波形 {sum(1 for p in device.points if p.is_array)} 个）</td></tr>"
            f"<tr><td>备注</td><td>{device.description or '-'}</td></tr>"
            "</table>"
        )
        self._fill_points(device)
        # 有缓存就先用上一次的状态，别让「通信状态」空着等下一轮轮询
        self._update_status(self._statuses.get(device.name))

    def _fill_points(self, device: DeviceDef) -> None:
        self.table.setRowCount(0)
        self._row_of.clear()
        self._pid_of.clear()
        for point in device.points:
            row = self.table.rowCount()
            self.table.insertRow(row)
            pid = point_id(device.name, point.name)
            self._row_of[pid] = row
            self._pid_of[row] = pid
            cells = [
                point.name,
                point.title,
                point.register,
                str(point.address),
                point.data_type if not point.is_array else f"{point.data_type}×{point.count}",
                "--",
                point.unit,
                "坏",
                "--",
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column in (2, 3, 4, 7):
                    item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, column, item)
            button = QPushButton("参数")
            button.setFixedWidth(64)
            button.setToolTip("打开点位参数对话框：单发 / 持续发送 / 看位状态")
            button.clicked.connect(
                lambda _checked=False, i=pid: self.editRequested.emit(i)
            )
            self.table.setCellWidget(row, len(COLUMNS) - 1, button)
            self.table.setItem(row, 7, QTableWidgetItem("坏"))

    # -------------------------------------------------- 实时刷新

    def on_tags(self, values: dict) -> None:
        for pid, (display, point) in self.key_labels.items():
            sample = values.get(pid)
            if sample is not None:
                value = format_value(sample.value, point.decimals) if sample.good else "—"
                display.setText(f"{value} {point.unit}".strip())
        if not values:
            return
        device = self.project.device(self.device_name)
        if device is None:
            return
        for point in device.points:
            pid = point_id(device.name, point.name)
            tag = values.get(pid)
            row = self._row_of.get(pid)
            if tag is None or row is None:
                continue
            if tag.value is None:
                text = "--"
            elif point.is_array and isinstance(tag.value, (list, tuple)):
                waves = list(tag.value)
                if waves:
                    text = f"{len(waves)} 点，峰峰 {max(waves) - min(waves):.2f}"
                else:
                    text = "空"
            else:
                text = format_value(tag.value, point.decimals, point.display_base)

            item = self.table.item(row, 5)
            if item is not None:
                item.setText(text)
                item.setForeground(
                    QColor(theme.TEXT if tag.quality == "good" else theme.QUALITY_BAD)
                )

            quality_item = self.table.item(row, 7)
            if quality_item is not None:
                quality_item.setText(
                    {"good": "好", "bad": "坏", "stale": "陈旧", "uncertain": "可疑"}.get(
                        tag.quality, tag.quality
                    )
                )
                quality_item.setForeground(
                    QColor(theme.ACCENT if tag.quality == "good" else theme.QUALITY_BAD)
                )

            time_item = self.table.item(row, 8)
            if time_item is not None:
                time_item.setText(
                    time.strftime("%H:%M:%S", time.localtime(tag.timestamp))
                    if tag.timestamp
                    else "--"
                )

    def on_device_state(self, status) -> None:
        self._statuses[getattr(status, "name", "")] = status
        if status.name == self.device_name:
            self._update_status(status)

    def _idle_hint(self) -> tuple[str, str, str]:
        """没有状态时该说什么：把"采集没启动"和"根本不会启动"分开。

        通道/设备被禁用时引擎连采集线程都不会建，界面若还写「尚未启动采集」，
        用户会一直点开始却不知道为什么没反应。
        """
        device = self.project.device(self.device_name)
        if device is None:
            return ("尚未启动采集，暂无通信状态。", "", theme.TEXT_DIM)
        channel = self.project.channel(device.channel)
        if not device.enabled:
            return (
                f"设备「{device.name}」已禁用，采集不会运行。"
                "在「设备与点位」里勾选设备的「启用」后重新启动采集。",
                "设备已禁用",
                theme.QUALITY_STALE,
            )
        if channel is None:
            return (
                f"设备所属通道「{device.channel}」不存在（可能已改名或删除），采集不会运行。",
                "通道不存在",
                theme.QUALITY_BAD,
            )
        if not channel.enabled:
            return (
                f"通道「{channel.name}」已禁用，采集不会运行。"
                "在「设备与点位」里勾选通道的「启用」后重新启动采集。",
                "通道已禁用",
                theme.QUALITY_STALE,
            )
        if self._engine_running():
            return ("采集中，等待第一轮数据…", "等待数据", theme.TEXT_DIM)
        return ("尚未启动采集，暂无通信状态。", "", theme.TEXT_DIM)

    def _update_status(self, status) -> None:
        if status is None:
            text, state, colour = self._idle_hint()
            self.status_label.setText(f"<span style='color:{colour}'>{text}</span>")
            self.state_label.setText(f"　● {state}" if state else "")
            self.state_label.setStyleSheet(f"color: {colour}; font-size: 12px;")
            return
        color = theme.ACCENT if status.connected else theme.QUALITY_BAD
        self.state_label.setText(f"　● {status.state}")
        self.state_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        # 状态对象可能来自别处的轻量实现（探针/测试），缺字段就当没数据
        requests = getattr(status, "request_count", 0)
        timeouts = getattr(status, "timeout_count", 0)
        loss_text = getattr(status, "loss_text", lambda: "--")()
        recent_text = getattr(status, "recent_loss_text", lambda: "--")()
        loss_colour = _loss_colour(getattr(status, "loss_rate", None))
        recent_colour = _loss_colour(getattr(status, "recent_loss_rate", None))
        detail = (
            "<table cellspacing='4'>"
            f"<tr><td>状态</td><td><b style='color:{color}'>{status.state}</b></td></tr>"
            f"<tr><td>请求 / 成功 / 失败</td><td><b>{requests}</b> / "
            f"{status.ok_count} / {status.error_count}</td></tr>"
            f"<tr><td>无响应（丢包）</td><td><b>{timeouts}</b> 次</td></tr>"
            f"<tr><td>通信恢复</td><td>{getattr(status, 'recovery_count', 0)} 次</td></tr>"
            f"<tr><td>丢包率（累计）</td>"
            f"<td><b style='color:{loss_colour}'>{loss_text}</b></td></tr>"
            f"<tr><td>丢包率（最近 {RECENT_WINDOW} 次）</td>"
            f"<td><b style='color:{recent_colour}'>{recent_text}</b></td></tr>"
            f"<tr><td>最近耗时</td><td><b>{status.last_duration_ms:.0f} ms</b></td></tr>"
            f"<tr><td>最近成功</td><td>{_fmt_time(status.last_ok_ts)}</td></tr>"
            f"<tr><td>最近失败</td><td>{_fmt_time(status.last_error_ts)}</td></tr>"
            f"<tr><td>最近错误</td><td>{status.error or '-'}</td></tr>"
            "</table>"
        )
        self.status_label.setText(detail)


#: 丢包率的颜色分级：<1% 正常、<5% 注意、再高就是问题
LOSS_WARN = 0.01
LOSS_BAD = 0.05


def _loss_colour(rate: float | None) -> str:
    if rate is None:
        return theme.TEXT_DIM
    if rate < LOSS_WARN:
        return theme.QUALITY_GOOD
    if rate < LOSS_BAD:
        return theme.QUALITY_STALE
    return theme.QUALITY_BAD



def _fmt_time(ts: float) -> str:
    if not ts:
        return "--"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
