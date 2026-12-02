"""集中编辑报警规则，允许用仿真值验证规则。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
    QMessageBox, QPushButton, QSpinBox, QSplitter, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ...core import csv_table
from ...core.models import ALARM_LEVELS, ALARM_TYPES, AlarmDef, AlarmRule, parse_bit_labels, point_id

_COMM_FIELDS = ("comm_alarm_enabled", "comm_alarm_failures", "offline_timeout_s", "comm_alarm_level")


class RuleEditor(QDialog):
    def __init__(self, point, rule, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"报警规则 · {point.title}")
        self.point = point
        self.rule = rule
        self.result_rule = None
        form = QFormLayout(self)
        self.kind = QComboBox()
        for key, title in ALARM_TYPES.items():
            if key != "comm":
                self.kind.addItem(title, key)
        self.kind.setCurrentIndex(self.kind.findData(getattr(rule, "type", "analog")))
        self.kind.setEnabled(isinstance(rule, AlarmRule))
        form.addRow("类型", self.kind)
        self.fields = {}
        for key, title in (("level", "级别"), ("extreme_level", "高高／低低限级别")):
            widget = QComboBox()
            widget.addItems(ALARM_LEVELS)
            widget.setCurrentText(getattr(rule, key))
            self.fields[key] = widget
            form.addRow(title, widget)
        for key, title in (("lo_lo", "低低限"), ("lo", "低限"), ("hi", "高限"), ("hi_hi", "高高限"),
                           ("deadband", "报警死区"), ("on_delay_s", "触发延时 (s)"),
                           ("off_delay_s", "复位延时 (s)"), ("message", "报警文本")):
            value = getattr(rule, key)
            widget = QLineEdit("" if value is None else str(value))
            self.fields[key] = widget
            form.addRow(title, widget)
        self.fields["message"].setPlaceholderText("{value} {limit} {unit} {point}")
        self.bit = QComboBox()
        names = dict(parse_bit_labels(point.bits))
        for bit in range(32 if point.data_type == "uint32" else 16):
            self.bit.addItem(f"bit{bit} {names.get(bit, '')}".strip(), bit)
        self.bit.setCurrentIndex(max(0, self.bit.findData(getattr(rule, "bit", None))))
        form.addRow("位号", self.bit)
        self.active_value = QComboBox()
        self.active_value.addItems(["0", "1"])
        self.active_value.setCurrentIndex(getattr(rule, "active_value", 1))
        form.addRow("有效值", self.active_value)
        codes = [str(code) for code in getattr(rule, "codes", ())]
        codes += [f"{low}..{high}" for low, high in getattr(rule, "code_ranges", ())]
        self.codes = QLineEdit(", ".join(codes))
        self.codes.setPlaceholderText("例如 2, 7, 10..20")
        self.codes.setToolTip(point.codes)
        form.addRow("故障码", self.codes)
        self.nonzero = QCheckBox("匹配任意非零故障码")
        self.nonzero.setChecked(getattr(rule, "match_nonzero", False))
        form.addRow(self.nonzero)
        for key, title in (("enabled", "启用"), ("latching", "锁定"), ("ack_required", "需要确认")):
            widget = QCheckBox(title)
            widget.setChecked(getattr(rule, key))
            self.fields[key] = widget
            form.addRow(widget)
        self.kind.currentIndexChanged.connect(self._sync)
        self._sync()
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _sync(self):
        kind = self.kind.currentData()
        for key in ("lo_lo", "lo", "hi", "hi_hi", "deadband", "extreme_level"):
            self.fields[key].setEnabled(kind == "analog")
        self.bit.setEnabled(kind == "bit")
        self.active_value.setEnabled(kind in ("bool", "bit"))
        self.codes.setEnabled(kind == "code")
        self.nonzero.setEnabled(kind == "code")

    def accept(self):
        try:
            values = {}
            for key, widget in self.fields.items():
                if isinstance(widget, QCheckBox):
                    values[key] = widget.isChecked()
                elif isinstance(widget, QComboBox):
                    values[key] = widget.currentText()
                elif key == "message":
                    values[key] = widget.text()
                else:
                    text = widget.text().strip()
                    values[key] = float(text) if text else (None if key in ("lo_lo", "lo", "hi", "hi_hi") else 0.0)
            if isinstance(self.rule, AlarmRule):
                kind = self.kind.currentData()
                codes, ranges = AlarmRule.parse_codes(self.codes.text()) if kind == "code" else ([], [])
                values.update(type=kind, bit=self.bit.currentData(), active_value=self.active_value.currentIndex(),
                              codes=codes, code_ranges=ranges, match_nonzero=self.nonzero.isChecked())
            rule = replace(self.rule, **values)
            rule.validate(self.point)
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "检查报警规则", str(exc))
            return
        self.result_rule = rule
        super().accept()


class AlarmRulesDialog(QDialog):
    def __init__(self, project, changed, test_value, parent=None, pid=""):
        super().__init__(parent)
        self.setWindowTitle("报警规则")
        self.resize(870, 580)
        self.project = project
        self.changed = changed
        self.test_value = test_value
        self.test_timer = QTimer(self)
        self.test_timer.setInterval(100)
        self.test_stop = QTimer(self)
        self.test_stop.setSingleShot(True)
        self.test_stop.timeout.connect(self.test_timer.stop)
        self.finished.connect(self.test_timer.stop)
        root = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索点号、名称或设备")
        self.search.textChanged.connect(self.refresh)
        self.enabled = QCheckBox("仅已启用")
        self.enabled.toggled.connect(self.refresh)
        self.kind = QComboBox()
        self.kind.addItem("全部类型", "")
        for key, label in ALARM_TYPES.items():
            self.kind.addItem(label, key)
        self.kind.currentIndexChanged.connect(self.refresh)
        self.level = QComboBox()
        self.level.addItems(["全部级别", *ALARM_LEVELS])
        self.level.currentIndexChanged.connect(self.refresh)
        for widget in (self.search, self.enabled, self.kind, self.level):
            filters.addWidget(widget)
        root.addLayout(filters)
        splitter = QSplitter(Qt.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["通道／设备／点位", "启用规则"])
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.itemSelectionChanged.connect(self.show_rules)
        splitter.addWidget(self.tree)
        detail = QWidget()
        layout = QVBoxLayout(detail)
        self.target = QLabel()
        layout.addWidget(self.target)
        self.rules = QListWidget()
        self.rules.itemDoubleClicked.connect(self.edit_rule)
        layout.addWidget(self.rules)
        for title, command in (
            ("新增规则…", self.add_rule), ("编辑所选…", self.edit_rule),
            ("删除所选", self.remove_rule), ("通信报警设置…", self.comm_settings),
            ("测试模拟值…", self.inject), ("复制到所选兼容点位", self.copy_rules),
        ):
            button = QPushButton(title)
            button.clicked.connect(command)
            layout.addWidget(button)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter)
        actions = QHBoxLayout()
        for title, command in (
            ("批量启用", lambda: self.bulk(True)), ("批量停用", lambda: self.bulk(False)),
            ("导入…", self.import_rules), ("导出…", self.export_rules), ("套用模板…", self.apply_template),
        ):
            button = QPushButton(title)
            button.clicked.connect(command)
            actions.addWidget(button)
        root.addLayout(actions)
        self.refresh(pid=pid)

    def refresh(self, *_args, pid=None):
        current = self.tree.currentItem()
        pid = pid if pid is not None else current.data(0, Qt.UserRole) if current else None
        self.tree.clear()
        channels = {}
        query = self.search.text().casefold()
        kind = self.kind.currentData()
        level = self.level.currentText() if self.level.currentIndex() else ""
        for device in self.project.devices:
            channel = channels.get(device.channel)
            if channel is None:
                channel = QTreeWidgetItem(self.tree, [device.channel or "未分配"])
                channels[device.channel] = channel
                channel.setData(1, Qt.UserRole, 0)
            item = QTreeWidgetItem(channel, [device.name])
            item.setData(0, Qt.UserRole, (device.name,))
            count = int(device.comm_alarm_enabled)
            for point in device.points:
                rules = [point.alarm, *point.alarm_rules]
                enabled = sum(rule.enabled for rule in rules)
                count += enabled
                if query and query not in f"{device.name} {point.name} {point.title}".casefold():
                    continue
                if (kind or level or self.enabled.isChecked()) and not any(
                    (not kind or getattr(rule, "type", "analog") == kind)
                    and (not level or rule.level == level)
                    and (not self.enabled.isChecked() or rule.enabled) for rule in rules
                ):
                    continue
                key = point_id(device.name, point.name)
                node = QTreeWidgetItem(item, [point.title, str(enabled)])
                node.setData(0, Qt.UserRole, key)
                if key == pid:
                    self.tree.setCurrentItem(node)
            item.setText(1, str(count))
            channel.setData(1, Qt.UserRole, channel.data(1, Qt.UserRole) + count)
            channel.setText(1, str(channel.data(1, Qt.UserRole)))
            if item.data(0, Qt.UserRole) == pid:
                self.tree.setCurrentItem(item)
        self.tree.expandAll()
        self.show_rules()

    def selected_target(self):
        item = self.tree.currentItem()
        key = item.data(0, Qt.UserRole) if item else None
        if isinstance(key, tuple):
            return self.project.device(key[0]), None
        if isinstance(key, str):
            return self.project.find_point(key) or (None, None)
        return None, None

    def selected_points(self):
        points = {}
        for item in self.tree.selectedItems():
            todo = [item]
            while todo:
                current = todo.pop()
                key = current.data(0, Qt.UserRole)
                if isinstance(key, str):
                    found = self.project.find_point(key)
                    if found:
                        points[key] = found
                else:
                    todo.extend(current.child(index) for index in range(current.childCount()))
        return points

    def show_rules(self):
        device, point = self.selected_target()
        self.rules.clear()
        self.target.setText(point.title if point else device.name if device else "请选择设备或点位")
        if point:
            for rule in (point.alarm, *point.alarm_rules):
                kind = ALARM_TYPES.get(getattr(rule, "type", "analog"), "")
                label = rule.message or kind
                status = "启用" if rule.enabled else "停用"
                self.rules.addItem(f"{label}　{kind}　{rule.level}　{status}")
            self.rules.setCurrentRow(0)
        elif device:
            state = "启用" if device.comm_alarm_enabled else "停用"
            self.rules.addItem(f"通信中断　{device.comm_alarm_level}　{state}")

    def _update(self):
        self.changed()
        self.refresh()

    def edit_rule(self):
        device, point = self.selected_target()
        index = self.rules.currentRow()
        if point is None:
            if device:
                self.comm_settings()
            return
        if index < 0:
            return
        rule = point.alarm if index == 0 else point.alarm_rules[index - 1]
        editor = RuleEditor(point, rule, self)
        if editor.exec() == QDialog.Accepted:
            if index == 0:
                point.alarm = editor.result_rule
            else:
                point.alarm_rules[index - 1] = editor.result_rule
            self._update()

    def add_rule(self):
        _, point = self.selected_target()
        if point and not point.is_array:
            kind = "bool" if point.data_type == "bool" else "analog"
            editor = RuleEditor(point, AlarmRule(enabled=True, type=kind), self)
            if editor.exec() == QDialog.Accepted:
                point.alarm_rules.append(editor.result_rule)
                self._update()

    def remove_rule(self):
        _, point = self.selected_target()
        index = self.rules.currentRow()
        if point and index >= 0:
            if index == 0:
                point.alarm = AlarmDef()
            else:
                point.alarm_rules.pop(index - 1)
            self._update()

    def bulk(self, enabled):
        for _, point in self.selected_points().values():
            if point.is_array:
                continue
            if point.alarm.hi is not None or point.alarm.lo is not None or point.alarm.hi_hi is not None or point.alarm.lo_lo is not None:
                point.alarm.enabled = enabled
            for rule in point.alarm_rules:
                rule.enabled = enabled
        self._update()

    def copy_rules(self):
        _, source = self.selected_target()
        if source is None:
            return
        for _, target in self.selected_points().values():
            if target is not source and target.data_type == source.data_type and not target.is_array:
                target.alarm = replace(source.alarm)
                target.alarm_rules = [replace(rule, id=uuid4().hex) for rule in source.alarm_rules]
        self._update()

    def comm_settings(self):
        device, _ = self.selected_target()
        if device is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("通信中断报警设置")
        form = QFormLayout(dialog)
        enabled = QCheckBox("启用通信中断报警")
        enabled.setChecked(device.comm_alarm_enabled)
        count = QSpinBox()
        count.setRange(1, 10000)
        count.setValue(device.comm_alarm_failures)
        timeout = QDoubleSpinBox()
        timeout.setRange(0, 86400)
        timeout.setValue(device.offline_timeout_s)
        level = QComboBox()
        level.addItems(ALARM_LEVELS)
        level.setCurrentText(device.comm_alarm_level)
        form.addRow(enabled)
        form.addRow("连续失败次数", count)
        form.addRow("超时秒数（0 关闭）", timeout)
        form.addRow("级别", level)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.Accepted:
            device.comm_alarm_enabled = enabled.isChecked()
            device.comm_alarm_failures = count.value()
            device.offline_timeout_s = timeout.value()
            device.comm_alarm_level = level.currentText()
            self._update()

    def inject(self):
        device, point = self.selected_target()
        if point is None or point.is_array:
            return
        value, ok = QInputDialog.getDouble(self, "测试报警", "模拟值（开关量填 0/1，位和故障码填原始整数）",
                                           decimals=6, minValue=-1e12, maxValue=1e12)
        if not ok:
            return
        duration, ok = QInputDialog.getInt(self, "测试报警", "持续秒数（0 为单次）", 0, 0, 3600)
        if not ok:
            return
        if point.data_type == "bool":
            value = bool(value)
        self.test_timer.stop()
        self.test_stop.stop()
        try:
            self.test_timer.timeout.disconnect()
        except RuntimeError:
            pass
        self.test_value(device, point, value)
        self.test_timer.timeout.connect(lambda: self.test_value(device, point, value))
        if duration:
            self.test_timer.start()
            self.test_stop.start(duration * 1000 + 100)

    def export_rules(self):
        path, _ = QFileDialog.getSaveFileName(self, "导出报警规则", "报警规则.json",
                                              "报警规则 (*.json);;CSV (*.csv);;Excel (*.xlsx)")
        if not path:
            return
        try:
            if Path(path).suffix.lower() == ".json":
                points = [{
                    "device": device.name, "channel": device.channel, "point": point.name,
                    "alarm": point.alarm.to_dict(),
                    "rules": [rule.to_dict() for rule in point.alarm_rules],
                } for device, point in self.project.iter_points()]
                devices = [{"device": device.name, **{key: getattr(device, key) for key in _COMM_FIELDS}}
                           for device in self.project.devices]
                data = {"points": points, "devices": devices}
                Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                csv_table.export_table(self.project, path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def import_rules(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入报警规则", "", "报警规则 (*.json *.csv *.xlsx)")
        if not path:
            return
        try:
            updates = []
            comm_updates = []
            if Path(path).suffix.lower() == ".json":
                rows = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                if isinstance(rows, dict):
                    for entry in rows.get("devices", []):
                        device = self.project.device(entry["device"])
                        if device:
                            enabled, count, timeout, level = (entry[key] for key in _COMM_FIELDS)
                            if (type(enabled) is not bool or type(count) is not int or count < 1
                                or not isinstance(timeout, (int, float)) or not 0 <= timeout <= 86400
                                or level not in ALARM_LEVELS):
                                raise ValueError(f"{device.name} 的通信报警配置无效")
                            comm_updates.append((device, dict(zip(_COMM_FIELDS, (enabled, count, timeout, level)))))
                    rows = rows.get("points", [])
                for row in rows:
                    found = self.project.find_point(point_id(row["device"], row["point"]))
                    if not found:
                        continue
                    _, point = found
                    alarm = AlarmDef.from_dict(row["alarm"])
                    rules = [AlarmRule.from_dict(rule) for rule in row["rules"]]
                    alarm.validate(point)
                    for rule in rules:
                        rule.validate(point)
                    if len({rule.id for rule in rules}) != len(rules):
                        raise ValueError(f"{point.title} 报警规则编号重复")
                    updates.append((point, alarm, rules))
            else:
                imported = type(self.project)()
                report = csv_table.import_csv(imported, path)
                if report.errors:
                    raise ValueError(report.detail())
                rows, _ = csv_table.read_rows(path)
                if rows and "通信报警启用" in rows[0]:
                    for configured in imported.devices:
                        device = self.project.device(configured.name)
                        if device:
                            comm_updates.append((device, {key: getattr(configured, key) for key in _COMM_FIELDS}))
                for device, row in imported.iter_points():
                    found = self.project.find_point(point_id(device.name, row.name))
                    if found:
                        _, point = found
                        row.alarm.validate(point)
                        for rule in row.alarm_rules:
                            rule.validate(point)
                        updates.append((point, row.alarm, row.alarm_rules))
            for point, alarm, rules in updates:
                point.alarm, point.alarm_rules = alarm, rules
            for device, values in comm_updates:
                for key, value in values.items():
                    setattr(device, key, value)
            self._update()
            QMessageBox.information(self, "报警规则",
                                    f"已更新 {len(updates)} 个点位和 {len(comm_updates)} 台设备的报警配置")
        except (KeyError, TypeError, OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入失败", str(exc))

    def apply_template(self):
        choices = ("直流母线过压／欠压", "输出过流", "模块过温", "输入缺相／短路／风扇故障",
                   "编码器故障", "通信中断")
        choice, ok = QInputDialog.getItem(self, "变频器／变频电源模板", "规则模板", choices, 0, False)
        if not ok:
            return
        if choice == choices[-1]:
            device, _ = self.selected_target()
            if device:
                self.comm_settings()
            return
        count = 0
        for _, point in self.selected_points().values():
            if point.is_array:
                continue
            if choice == choices[3]:
                candidates = [(bit, name) for bit, name in parse_bit_labels(point.bits)
                              if any(word in name for word in ("缺相", "短路", "风扇"))]
                rules = [AlarmRule(type="bit", bit=bit, message=name, level="critical", latching=True)
                         for bit, name in candidates]
            elif choice == choices[4]:
                rules = [AlarmRule(type="code", message=choice, level="critical")]
            else:
                rules = [AlarmRule(type="analog", message=choice, extreme_level="critical")]
            for rule in rules:
                try:
                    rule.validate(point)
                except ValueError:
                    continue
                point.alarm_rules.append(rule)
                count += 1
        self._update()
        QMessageBox.information(self, "变频器／变频电源模板",
                                f"已添加 {count} 条停用规则。核对板卡型号、限值和位号后再启用。")
