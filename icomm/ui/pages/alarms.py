"""报警记录的当前状态、历史查询及操作。"""

from __future__ import annotations

import getpass
import time
from collections import Counter

from PySide6.QtCore import QDateTime, QItemSelectionModel, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateTimeEdit, QFileDialog, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox, QPushButton, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ...core import sheetio
from ...core.models import ALARM_LEVELS, ALARM_TYPES
from .. import theme


COLUMNS = ["触发时间", "设备", "点号", "级别", "描述", "触发值", "状态", "恢复时间", "持续 (s)",
           "通道", "从站号", "类型", "原始值", "阈值", "恢复值", "确认人", "确认时间", "备注", "来源", "首次失败"]
_PAGE_SIZE = 200


def _time_text(stamp):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp)) if stamp is not None else ""


class MultiFilter(QPushButton):
    changed = Signal()

    def __init__(self, title):
        super().__init__(title)
        self.title = title
        self.setMenu(QMenu(self))

    def set_options(self, values):
        selected = set(self.values())
        self.menu().clear()
        for value, title in values:
            action = self.menu().addAction(title)
            action.setData(value)
            action.setCheckable(True)
            action.setChecked(value in selected)
            action.toggled.connect(self._update)
        self._update()

    def _update(self):
        size = len(self.values())
        self.setText(f"{self.title} ({size})" if size else self.title)
        self.changed.emit()

    def values(self):
        return [action.data() for action in self.menu().actions() if action.isChecked()]

    def select(self, value):
        for action in self.menu().actions():
            action.setChecked(action.data() == value)


class AlarmPage(QWidget):
    configureRequested = Signal()
    navigateRequested = Signal(str, object)
    acknowledgeRequested = Signal(object, str, str)
    resetRequested = Signal(str)
    shelvesChanged = Signal()
    testClearRequested = Signal()
    countChanged = Signal(int, int)

    def __init__(self, storage=None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.storage = storage
        self._events = {}
        self._rows = []
        self._page = 0
        self._last = None
        self._shelves = []
        self._hidden_view = False

        root = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.devices = MultiFilter("设备")
        self.levels = MultiFilter("级别")
        self.types = MultiFilter("类型")
        self.levels.set_options([(key, key) for key in ALARM_LEVELS])
        self.types.set_options(ALARM_TYPES.items())
        for control in (self.devices, self.levels, self.types):
            control.changed.connect(self._filters_changed)
            filters.addWidget(control)
        self.state = MultiFilter("状态")
        self.state.set_options((("unacked", "未确认"), ("acked", "已确认"), ("active", "未复位"),
                                ("cleared", "已复位"), ("ready", "待复位"), ("shelved", "已屏蔽")))
        self.state.changed.connect(self._filters_changed)
        self.source = QComboBox()
        for label, value in (("全部来源", None), ("采集", "runtime"), ("测试", "test")):
            self.source.addItem(label, value)
        self.source.currentIndexChanged.connect(self._filters_changed)
        self.query = QLineEdit()
        self.query.setPlaceholderText("设备、点号或描述")
        self.query.returnPressed.connect(self._filters_changed)
        for control in (self.state, self.source, self.query):
            filters.addWidget(control)
        root.addLayout(filters)

        dates = QHBoxLayout()
        self.period = QComboBox()
        self.period.addItems(["全部时间", "今天", "最近 1 小时", "自定义"])
        self.date_start = QDateTimeEdit(QDateTime.currentDateTime().addDays(-1))
        self.date_end = QDateTimeEdit(QDateTime.currentDateTime())
        for editor in (self.date_start, self.date_end):
            editor.setCalendarPopup(True)
            editor.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
            editor.setEnabled(False)
            editor.dateTimeChanged.connect(self._filters_changed)
        self.period.currentIndexChanged.connect(self._period_changed)
        for control in (self.period, self.date_start, self.date_end):
            dates.addWidget(control)
        self.auto_refresh = QCheckBox("自动刷新")
        self.auto_refresh.setChecked(True)
        dates.addWidget(self.auto_refresh)
        dates.addStretch(1)
        root.addLayout(dates)

        self.tabs = QTabWidget()
        self.current_table = self._table()
        self.history_table = self._table()
        self.stats_table = QTableWidget(0, 4)
        self.stats_table.setHorizontalHeaderLabels(["设备", "级别", "类型", "记录数"])
        self.stats_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tabs.addTab(self.current_table, "当前报警")
        self.tabs.addTab(self.history_table, "历史报警")
        self.tabs.addTab(self.stats_table, "统计")
        self.tabs.setCurrentIndex(1)
        self.tabs.currentChanged.connect(self._filters_changed)
        self.table = self.history_table
        root.addWidget(self.tabs, 1)

        actions = QHBoxLayout()
        for title, callback in (
            ("去配置报警", self.configureRequested.emit), ("确认所选", self._acknowledge),
            ("确认全部筛选结果", lambda: self._acknowledge(True)),
            ("复位所选", self._reset), ("屏蔽…", self._shelve), ("查看屏蔽…", self._view_shelves),
            ("导出…", self._export), ("清理测试记录", self._clear_tests), ("清空视图", self._clear_view),
        ):
            button = QPushButton(title)
            button.clicked.connect(lambda _checked=False, slot=callback: slot())
            actions.addWidget(button)
        actions.addStretch()
        root.addLayout(actions)

        pages = QHBoxLayout()
        self.previous = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.previous.clicked.connect(lambda: self._step_page(-1))
        self.next.clicked.connect(lambda: self._step_page(1))
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self._filters_changed)
        self.counter = QLabel("还没有报警，去配置规则")
        for widget in (self.previous, self.next, refresh, self.counter):
            pages.addWidget(widget)
        pages.addStretch(1)
        root.addLayout(pages)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def _table(self):
        table = QTableWidget(0, len(COLUMNS))
        table.setHorizontalHeaderLabels(COLUMNS)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.verticalHeader().hide()
        table.setColumnWidth(0, 145)
        table.setColumnWidth(4, 265)
        table.itemDoubleClicked.connect(self._details)
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(lambda pos: self._context(table, pos))
        return table

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()

    def set_devices(self, names):
        self.devices.set_options([(name, name) for name in names])

    def set_storage(self, storage):
        self.storage = storage
        self._events.clear()
        self._filters_changed()
        self._emit_count()

    def focus_device(self, name):
        self.devices.select(name)
        self.tabs.setCurrentIndex(0)
        self._filters_changed()

    def on_alarm(self, event):
        rule_id = getattr(event, "rule_id", "")
        source = getattr(event, "source", "runtime")
        key = event.pid, rule_id, source
        if event.active:
            self._events[key] = {
                "time": event.time_text, "ts": getattr(event, "timestamp", time.time()), "device": event.device,
                "tag": event.tag, "level": event.level, "message": event.message, "value": event.value,
                "state": "未复位", "pid": event.pid, "active": True, "acked": getattr(event, "acked", False),
                "source": source, "rule_id": rule_id, "event_id": getattr(event, "event_id", ""),
            }
        else:
            self._events.pop(key, None)
        self._emit_count()
        if self.isVisible() and self.auto_refresh.isChecked():
            self.reload()

    def active_alarms(self, devices: list[str] | None = None) -> list[dict]:
        rows = {}
        if self.storage is not None and not self.storage.stopped:
            for row in self.storage.query_alarms(
                limit=-1, only_active=True, devices=devices or (), source="runtime", lifecycle_only=True,
            ):
                row.update(time=_time_text(row["ts"]), state="待复位" if row["ready"] else "未复位")
                rows[(row["pid"], row["rule_id"], "runtime")] = row
        for key, event in self._events.items():
            if event["source"] == "runtime" and (not devices or event["device"] in devices):
                rows.setdefault(key, event)
        return list(rows.values())

    def _emit_count(self):
        active = self.active_alarms()
        self.countChanged.emit(len(active), sum(not row["acked"] for row in active))

    def _period_changed(self):
        custom = self.period.currentIndex() == 3
        self.date_start.setEnabled(custom)
        self.date_end.setEnabled(custom)
        self._filters_changed()

    def _filters_changed(self, *_args):
        self._page = 0
        self._hidden_view = False
        self.reload()

    def _step_page(self, step):
        self._page = max(0, self._page + step)
        self.reload()

    def _tick(self):
        if self.auto_refresh.isChecked() and self.window().isVisible():
            self._emit_count()
            if self.isVisible():
                self.reload()

    def _query_args(self):
        index = self.period.currentIndex()
        start, end = None, None
        if index == 1:
            now = QDateTime.currentDateTime()
            start = now.date().startOfDay().toSecsSinceEpoch()
        elif index == 2:
            start = time.time() - 3600
        elif index == 3:
            start = self.date_start.dateTime().toSecsSinceEpoch()
            end = self.date_end.dateTime().toSecsSinceEpoch()
        return dict(devices=self.devices.values(), levels=self.levels.values(), types=self.types.values(),
                    source=self.source.currentData(), search=self.query.text().strip(),
                    start_ts=start, end_ts=end, states=self.state.values(),
                    only_active=self.tabs.currentIndex() == 0,
                    lifecycle_only=self.tabs.currentIndex() == 0)

    def _is_shelved(self, row):
        keys = {(f"device:{row['device']}", ""), (f"point:{row['pid']}", ""),
                (f"rule:{row['pid']}", row["rule_id"])}
        return any((item["target"], item["rule_id"]) in keys for item in self._shelves)

    def _query(self, limit, offset=0):
        if self.storage is None or self.storage.stopped:
            return list(self._events.values())
        self._shelves = self.storage.alarm_shelves()
        args = self._query_args()
        if "shelved" in args["states"]:
            states = set(args.pop("states"))
            rows = self.storage.query_alarms(limit=-1, **args)
            rows = [row for row in rows if self._is_shelved(row)
                    or ("acked" if row["acked"] else "unacked") in states
                    or ("active" if row["active"] else "cleared") in states
                    or (row["ready"] and "ready" in states)]
            return rows[offset:offset + limit] if limit >= 0 else rows[offset:]
        return self.storage.query_alarms(limit=limit, offset=offset, **args)

    def _cells(self, row):
        active = row.get("active")
        flags = ["已确认" if row.get("acked") else "未确认"]
        flags.append("待复位" if row.get("ready") else "未复位" if active else "已复位")
        if self._is_shelved(row):
            flags.append("已屏蔽")
        duration = "进行中" if row.get("clear_ts") is None and active else ""
        if row.get("clear_ts") is not None:
            duration = f"{max(0, row['clear_ts'] - row['ts']):.1f}"
        return [
            _time_text(row.get("ts")), row.get("device"), row.get("tag"), row.get("level"),
            row.get("message"), row.get("value"), "／".join(flags), _time_text(row.get("clear_ts")), duration,
            row.get("channel"), row.get("unit_id"), ALARM_TYPES.get(row.get("type"), ""),
            row.get("raw_value"), row.get("threshold"), row.get("clear_value"), row.get("acked_by"),
            _time_text(row.get("acked_at")), row.get("note"), "测试" if row.get("source") == "test" else "采集",
            _time_text(row.get("first_failure_ts")),
        ]

    def reload(self, *_args):
        if not hasattr(self, "tabs") or self._hidden_view:
            return
        index = self.tabs.currentIndex()
        rows = self._query(-1 if index == 2 else _PAGE_SIZE + 1, _PAGE_SIZE * self._page)
        snapshot = index, self._page, rows, self._shelves
        if snapshot == self._last:
            return
        self._last = snapshot
        self._rows = rows[:_PAGE_SIZE]
        self.previous.setEnabled(index != 2 and self._page > 0)
        self.next.setEnabled(index != 2 and len(rows) > _PAGE_SIZE)
        if index == 2:
            totals = Counter((row["device"], row["level"], row.get("type", "analog")) for row in rows)
            self.stats_table.setRowCount(len(totals))
            for i, ((device, level, kind), count) in enumerate(sorted(totals.items())):
                for j, value in enumerate((device, level, ALARM_TYPES.get(kind, kind), str(count))):
                    self.stats_table.setItem(i, j, QTableWidgetItem(value))
        else:
            self.table = self.current_table if index == 0 else self.history_table
            selection = {row.get("id") for row in self._selected()}
            self.table.setUpdatesEnabled(False)
            self.table.clearContents()
            self.table.setRowCount(len(self._rows))
            for i, row in enumerate(self._rows):
                for j, value in enumerate(self._cells(row)):
                    item = QTableWidgetItem("" if value is None else str(value))
                    if j == 0:
                        item.setData(Qt.UserRole, row)
                    if j == 3 or (j == 6 and not row.get("acked")):
                        item.setForeground(QColor(theme.ALARM_LEVELS.get(row["level"], theme.TEXT_DIM)))
                    self.table.setItem(i, j, item)
                if row.get("id") in selection:
                    self.table.selectionModel().select(
                        self.table.model().index(i, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows,
                    )
            self.table.setUpdatesEnabled(True)
        self.counter.setText(f"第 {self._page + 1} 页" if rows else "还没有匹配的报警，去配置规则")

    def _selected(self):
        return [self.table.item(index.row(), 0).data(Qt.UserRole)
                for index in self.table.selectionModel().selectedRows() if self.table.item(index.row(), 0)]

    def _acknowledge(self, all_matching=False):
        if self.storage is None:
            return
        rows = self._query(-1) if all_matching else self._selected()
        ids = [row["id"] for row in rows if "id" in row and not row.get("acked")]
        self._acknowledge_ids(ids)

    def confirm_event(self, event_id):
        if self.storage is not None and event_id:
            row = self.storage.alarm_by_event_id(event_id)
            if row is not None and not row["acked"]:
                self._acknowledge_ids([row["id"]])

    def _acknowledge_ids(self, ids):
        if not ids:
            return
        text, ok = QInputDialog.getText(self, f"确认 {len(ids)} 条报警", "备注（确认人使用当前系统用户名）")
        if ok:
            self.acknowledgeRequested.emit(ids, getpass.getuser(), text)
            self._emit_count()
            self.reload()

    def _reset(self):
        for row in self._selected():
            if row.get("ready"):
                self.resetRequested.emit(row["event_id"])

    def _shelve(self):
        rows = self._selected()
        if not rows or self.storage is None:
            return
        label, ok = QInputDialog.getItem(self, "屏蔽报警", "作用范围", ("所选规则", "所选点位", "所选设备"), 0, False)
        if not ok:
            return
        minutes, ok = QInputDialog.getInt(self, "屏蔽报警", "屏蔽分钟数（0 为手动解除）", 30, 0, 10080)
        if not ok:
            return
        reason, ok = QInputDialog.getText(self, "屏蔽报警", "屏蔽原因（必填）")
        if not ok or not reason.strip():
            return
        until = time.time() + 60 * minutes if minutes else None
        for row in rows:
            if label == "所选设备" or (label == "所选点位" and not row["tag"]):
                target, rule = "device:" + row["device"], ""
            elif label == "所选点位":
                target, rule = "point:" + row["pid"], ""
            else:
                target, rule = "rule:" + row["pid"], row["rule_id"]
            self.storage.shelve_alarm(target, rule, until, reason.strip())
        self.shelvesChanged.emit()
        self.reload()

    def _view_shelves(self):
        if self.storage is None:
            return
        shelves = self.storage.alarm_shelves()
        if not shelves:
            QMessageBox.information(self, "当前屏蔽", "暂无生效的屏蔽")
            return
        labels = [f"{row['target']}　{row['rule_id']}　{_time_text(row['until_ts']) or '手动解除'}　{row['reason']}"
                  for row in shelves]
        selected, ok = QInputDialog.getItem(self, "当前屏蔽", "选择要解除的屏蔽", labels, 0, False)
        if ok:
            row = shelves[labels.index(selected)]
            self.storage.unshelve_alarm(row["target"], row["rule_id"])
            self.shelvesChanged.emit()
            self.reload()

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出报警", "报警记录.csv", "CSV (*.csv);;Excel (*.xlsx)")
        if path:
            try:
                rows = [self._cells(row) for row in self._query(-1)]
                sheetio.write_rows(path, [COLUMNS, *rows], sheet_title="报警")
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, "导出失败", str(exc))

    def _clear_tests(self):
        if self.storage is None:
            return
        if QMessageBox.question(self, "清理测试记录", "删除所有模拟报警记录？") == QMessageBox.Yes:
            self.testClearRequested.emit()
            self._events = {key: row for key, row in self._events.items() if key[2] != "test"}
            self.reload()

    def _clear_view(self):
        if QMessageBox.question(self, "清空视图", "暂时清空显示，历史记录保留。继续？") == QMessageBox.Yes:
            self._hidden_view = True
            self.table.setRowCount(0)
            self._last = None

    def _details(self, item):
        row = self.table.item(item.row(), 0).data(Qt.UserRole)
        box = QMessageBox(self)
        box.setWindowTitle("报警详情")
        box.setText(row["message"])
        text = [f"{name}　{value}" for name, value in zip(COLUMNS, self._cells(row)) if value is not None and value != ""]
        box.setDetailedText("\n".join(text))
        trend = box.addButton("查看对应趋势", QMessageBox.ActionRole) if row["tag"] else None
        box.addButton(QMessageBox.Close)
        box.exec()
        if trend is not None and box.clickedButton() == trend:
            self.navigateRequested.emit("trend", row)

    def _context(self, table, pos):
        item = table.itemAt(pos)
        if item is None:
            return
        row = table.item(item.row(), 0).data(Qt.UserRole)
        menu = QMenu(self)
        for key, title in (("trend", "跳到趋势"), ("point", "打开点位"), ("device", "设备详情")):
            if key == "device" or row["tag"]:
                menu.addAction(title, lambda k=key: self.navigateRequested.emit(k, row))
        menu.exec(table.viewport().mapToGlobal(pos))
