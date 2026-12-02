"""客户报警、工程视图与单设备工作台的端到端回归。"""

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from icomm.core import csv_table, project_store
from icomm.core.alarms import AlarmEngine
from icomm.core.drivers.base import PointResult
from icomm.core.engine import AcquisitionEngine
from icomm.core.models import AlarmDef, AlarmRule, DeviceDef, PointDef, Project, ScopeChannelView
from icomm.core.project import single_device_project
from icomm.core.tags import TagValue
from icomm.storage.db import Storage
from icomm.ui.dialogs.alarm_rules import AlarmRulesDialog
from icomm.ui.pages.alarms import AlarmPage
from icomm.ui.pages.scope import ScopePage


class AlarmWorkflowsTest(unittest.TestCase):
    def test_independent_bits_and_code_ranges_use_raw_register(self):
        point = PointDef(
            name="status", data_type="uint16", scale=0.5, offset=100,
            bits="2:过流,5:过温", codes="4:欠压",
            alarm_rules=[
                AlarmRule(id="overload", type="bit", bit=2, enabled=True),
                AlarmRule(id="heat", type="bit", bit=5, enabled=True),
                AlarmRule(id="code", type="code", code_ranges=[[4, 7]], enabled=True),
            ],
        )
        engine = AlarmEngine()
        device = DeviceDef("demo", points=[point])
        overload, code = engine.evaluate_point(device, point, 102, 4)
        self.assertIn("过流", overload.message)
        self.assertEqual(code.message, "欠压")
        events = engine.evaluate_point(device, point, 118, 36)
        self.assertEqual({(event.rule_id, event.active) for event in events}, {("heat", True), ("code", False)})
        self.assertEqual(engine.evaluate_point(device, point, 118, 36), [])
        self.assertEqual(engine.evaluate_point(device, point, 116, 32)[0].rule_id, "overload")

    def test_delayed_boolean_rule_latches_until_reset(self):
        point = PointDef(name="run", data_type="bool", alarm_rules=[
            AlarmRule(id="stop", type="bool", enabled=True, active_value=0,
                      on_delay_s=2.0, off_delay_s=1.0, latching=True),
        ])
        engine = AlarmEngine()
        device = DeviceDef("demo", points=[point])
        with patch("icomm.core.alarms.time.monotonic", side_effect=[1, 2, 4, 6, 7]):
            self.assertFalse(engine.evaluate_point(device, point, False))
            self.assertFalse(engine.evaluate_point(device, point, True))
            self.assertFalse(engine.evaluate_point(device, point, False))
            raised, = engine.evaluate_point(device, point, False)
            self.assertFalse(engine.evaluate_point(device, point, True))
        with patch("icomm.core.alarms.time.monotonic", return_value=8):
            ready, = engine.evaluate_point(device, point, True)
        self.assertTrue(ready.active)
        self.assertEqual(ready.transition, "ready")
        self.assertEqual(raised.event_id, ready.event_id)
        self.assertFalse(engine.reset(raised.event_id).active)

    def test_latching_can_require_reset_without_requiring_ack(self):
        point = PointDef("run", data_type="bool", alarm_rules=[
            AlarmRule(type="bool", enabled=True, latching=True, ack_required=False),
        ])
        device = DeviceDef("demo", points=[point])
        engine = AlarmEngine()
        raised, = engine.evaluate_point(device, point, True)
        self.assertTrue(raised.acked)
        ready, = engine.evaluate_point(device, point, False)
        self.assertEqual(ready.transition, "ready")
        self.assertFalse(engine.reset(raised.event_id).active)

    def test_migration_keeps_old_rows_and_recovers_active_alarm_on_restart(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "alarms.db")
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE alarms (id INTEGER PRIMARY KEY, ts REAL, pid TEXT, device TEXT, "
                               "tag TEXT, level TEXT, message TEXT, value TEXT, active INTEGER, acked INTEGER)")
            connection.execute("INSERT INTO alarms VALUES (1, 1, 'old.x', 'old', 'x', 'warning', '旧报警', '8', 0, 0)")
            connection.commit()
            connection.close()
            storage = Storage(str(path))
            storage.start()
            point = PointDef("temperature", alarm=AlarmDef(enabled=True, hi=90, message="{point}: {value:.0f}"))
            device = DeviceDef("demo", channel="bus", unit_id=5, points=[point])
            project = Project(devices=[device])
            engine = AcquisitionEngine(project, storage=storage)
            engine.apply_results(device, {point.name: PointResult(point.name, 95, raw_value=190)}, 1.0)
            storage.stop()
            old, = storage.query_alarms(devices=("old",))
            self.assertEqual(old["message"], "旧报警")
            rows = storage.query_alarms(only_active=True, devices=("demo",), types=("analog",))
            self.assertEqual(len(rows), 1)
            raised = rows[0]
            self.assertEqual(raised["raw_value"], "190")
            self.assertEqual(raised["message"], "temperature: 95")
            storage.acknowledge_alarms([raised["id"]], "operator", "checked")
            storage.start()
            restarted = AcquisitionEngine(project, storage=storage)
            restarted.restore_alarms()
            restarted.apply_results(device, {point.name: PointResult(point.name, 95)}, 1.0)
            restarted.apply_results(device, {point.name: PointResult(point.name, 85)}, 1.0)
            storage.stop()
            cleared, = storage.query_alarms(devices=("demo",), acknowledged=1)
            self.assertEqual(cleared["event_id"], raised["event_id"])
            self.assertEqual(cleared["acked_by"], "operator")
            self.assertEqual(cleared["note"], "checked")
            self.assertFalse(cleared["active"])
            self.assertEqual(cleared["clear_value"], "85.0")
            self.assertGreaterEqual(cleared["clear_ts"], cleared["ts"])

    def test_communication_failure_counts_and_shelve_expiry(self):
        device = DeviceDef("demo", channel="bus", unit_id=5)
        engine = AlarmEngine()
        for _ in range(2):
            self.assertIsNone(engine.communication(device, "超时"))
        raised = engine.communication(device, "超时")
        self.assertEqual((raised.type, raised.channel, raised.unit_id), ("comm", "bus", 5))
        self.assertEqual(engine.communication(device, None).event_id, raised.event_id)
        engine.set_shelves([{"target": "device:demo", "rule_id": "", "until_ts": 10}])
        with patch("icomm.core.alarms.time.time", return_value=9):
            for _ in range(3):
                self.assertIsNone(engine.communication(device, "超时"))
        with patch("icomm.core.alarms.time.time", return_value=11):
            self.assertEqual(engine.communication(device, "超时").type, "comm")

    def test_csv_and_excel_keep_alarm_and_multiple_bit_rules(self):
        project = single_device_project()
        device = project.devices[0]
        point = device.points[0]
        point.alarm = AlarmDef(enabled=True, hi=50, on_delay_s=2.0, message="{point} 超限")
        point.alarm_rules = [AlarmRule(type="bit", bit=2, enabled=True), AlarmRule(type="bit", bit=5, enabled=True)]
        device.comm_alarm_failures = 5
        with tempfile.TemporaryDirectory() as root:
            for suffix in (".csv", ".xlsx"):
                path = str(Path(root, f"rules{suffix}"))
                csv_table.export_table(project, path)
                loaded = Project()
                report = csv_table.import_csv(loaded, path)
                self.assertTrue(report.ok, report.detail())
                target = loaded.devices[0]
                self.assertEqual(target.comm_alarm_failures, 5)
                self.assertEqual(target.points[0].alarm.to_dict(), point.alarm.to_dict())
                self.assertEqual([r.to_dict() for r in target.points[0].alarm_rules],
                                 [r.to_dict() for r in point.alarm_rules])


class CustomerUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_alarm_dialog_and_event_page_can_use_a_temporary_project(self):
        project = single_device_project()
        device, point = project.iter_points()[0]
        point.alarm.hi = 80
        point.alarm.enabled = True
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root, "db.sqlite"))
            storage = Storage(path)
            storage.start()
            try:
                engine = AcquisitionEngine(project, storage=storage)
                rules = AlarmRulesDialog(project, lambda: None, engine.test_alarm_value,
                                         pid=f"{device.name}.{point.name}")
                self.assertIs(rules.selected_target()[1], point)
                self.assertGreaterEqual(rules.rules.count(), 1)
                engine.test_alarm_value(device, point, 90)
                deadline = time.monotonic() + 2
                while not storage.query_alarms(source="test") and time.monotonic() < deadline:
                    time.sleep(0.02)
                page = AlarmPage(storage)
                page.set_devices([device.name])
                page.reload()
                self.assertEqual(page.history_table.rowCount(), 1)
                self.assertEqual(page.history_table.item(0, 18).text(), "测试")
                rules.close()
                page.set_storage(None)
                page.close()
            finally:
                storage.stop()

    def test_lane_view_and_palette_round_trip(self):
        project = single_device_project()
        device, point = project.iter_points()[0]
        point.name, point.unit, point.scope = "voltage", "V", True
        device.points += [PointDef("current", unit="A", scope=True), PointDef("temp", unit="℃", scope=True)]
        ids = project.all_point_ids()
        project.scope_view.mode = "lane"
        project.scope_view.order = [ids[1], ids[0], ids[2]]
        project.scope_view.channels[ids[1]] = ScopeChannelView(y_offset=-0.1, y_scale=1.2, locked=True)
        page = ScopePage(project)
        channel = page.canvas.channel(ids[1])
        rgba = channel.color
        values = {pid: TagValue(pid, value, "good", time.time())
                  for pid, value in zip(ids, (540, 12, 45))}
        page.on_tags(values)
        page.on_tags(values)
        page.canvas.resize(980, 420)
        page.canvas.grab()
        bands = page.canvas._geometry
        self.assertEqual(len(bands), 3)
        self.assertLess(bands[ids[1]][0].top(), bands[ids[0]][0].top())
        with tempfile.TemporaryDirectory() as root:
            paths = project_store.create_project_dir(root, project)
            restored, _ = project_store.open_project(paths.project_file, workdir=root)
        restored.devices[0].points.pop(0)
        page.set_project(restored)
        new_channel = page.canvas.channel(ids[1])
        self.assertEqual(new_channel.color, rgba)
        self.assertEqual(new_channel.view.y_offset, -0.1)
        self.assertTrue(new_channel.view.locked)
        self.assertEqual(page.canvas.view_mode, "lane")
        page.close()
