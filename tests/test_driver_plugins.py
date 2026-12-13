"""隔离的驱动安装、工程往返与合成帧回归。"""

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton

from icomm.core import project_store
from icomm.core.drivers import base, create_driver, driver_class
from icomm.core.drivers.plugin_api import DriverError
from icomm.core.drivers.plugins import PLUGIN_DIRECTORY, install_driver_plugin
from icomm.core.engine import AcquisitionEngine
from icomm.core.models import ChannelDef, DeviceDef, PointDef, Project
from icomm.ui.dialogs.settings_dialog import SettingsDialog
from icomm.ui.main_window import MainWindow


FIXTURE = Path(__file__).parent / "fixtures" / "synthetic_serial_frame.py"


def synthetic_project(port):
    """一条 TCP 回环仿真通道和一条外部驱动通道。"""
    return Project(
        name="VVPhmi 外部驱动合成回归",
        channels=[
            ChannelDef(name="Builtin", options={"host": "127.0.0.1", "port": port}),
            ChannelDef(
                name="Synthetic", driver="serial_frame", link="rtu",
                options={
                    "read_fault": "clean", "write_fault": "clean",
                    "future_options": {"list": [None, False, 3.25, "值"]},
                    "timeout_ms": 250,
                },
                options_by_link={"legacy": {"token": ["保留", 2]}},
            ),
        ],
        devices=[
            DeviceDef(
                name="ModbusSim", channel="Builtin", unit_id=1, poll_interval_ms=100,
                points=[PointDef(name="Value")],
            ),
            DeviceDef(
                name="FrameSim", channel="Synthetic", unit_id=1, poll_interval_ms=100,
                points=[
                    PointDef(name="ReadOnly", register="synthetic", path="demo/in"),
                    PointDef(name="Writable", register="synthetic", address=1, path="demo/out", writable=True),
                ],
            ),
        ],
    )


class DriverPluginsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.installed = self.root / "app" / PLUGIN_DIRECTORY
        registry = patch.object(base, "_REGISTRY", dict(base._REGISTRY))
        registry.start()
        self.addCleanup(registry.stop)
        modules_before = set(sys.modules)
        self.addCleanup(self._clear_modules, modules_before)

    @staticmethod
    def _clear_modules(modules_before):
        for name in set(sys.modules) - modules_before:
            if name.startswith("_vvphmi_driver_"):
                sys.modules.pop(name, None)

    def _modified_fixture(self, name, edit):
        path = self.root / name
        path.write_text(edit(FIXTURE.read_text(encoding="utf-8")), encoding="utf-8")
        return path

    def test_registration_is_atomic_and_preserves_existing_classes(self):
        channel = ChannelDef.from_dict({"name": "empty", "driver": "serial_frame", "options": {}})
        self.assertEqual(channel.options, {})
        builtin = driver_class("modbus")
        conflict = self._modified_fixture(
            "conflict.py",
            lambda source: source + """
class Conflict(SyntheticFrameDriver):
    driver_name = "modbus"
DRIVERS = (SyntheticFrameDriver, Conflict)
""",
        )
        with self.assertRaisesRegex(DriverError, "modbus.*重复"):
            install_driver_plugin(conflict, self.installed)
        self.assertIs(driver_class("modbus"), builtin)
        self.assertIsNone(driver_class("serial_frame"))
        self.assertFalse(self.installed.exists())
        corrupt = self._modified_fixture("broken.py", lambda source: source + "\nraise RuntimeError('broken')\n")
        mismatch = self._modified_fixture(
            "api.py", lambda source: source.replace("VVPHMI_DRIVER_API = 1", "VVPHMI_DRIVER_API = 2")
        )
        bad_schema = self._modified_fixture(
            "schema.py", lambda source: source.replace("return [\n", "raise ValueError('bad schema')\n        return [\n", 1)
        )
        decorator = self._modified_fixture(
            "decorator.py", lambda source: source.replace(
                "class SyntheticFrameDriver", "from icomm.core.drivers import register_driver\n\n@register_driver\nclass SyntheticFrameDriver", 1
            )
        )
        for path, error in [(corrupt, "broken"), (mismatch, "接口版本"),
                            (bad_schema, "bad schema"), (decorator, "DRIVERS")]:
            with self.subTest(path=path.name), self.assertRaisesRegex(DriverError, error):
                install_driver_plugin(path, self.installed)
            self.assertIsNone(driver_class("serial_frame"))
        self.assertFalse(self.installed.exists())
        blocked = self.root / "could-not-create-dir"
        blocked.write_text("file", encoding="utf-8")
        with self.assertRaises(DriverError):
            install_driver_plugin(FIXTURE, blocked / "drivers")
        self.assertIsNone(driver_class("serial_frame"))
        self.assertEqual(install_driver_plugin(FIXTURE, self.installed), ("serial_frame",))
        installed_file, = self.installed.glob("*.py")
        self.assertEqual(installed_file.read_bytes(), FIXTURE.read_bytes())
        original = driver_class("serial_frame")
        with self.assertRaisesRegex(DriverError, "此驱动文件已启用"):
            install_driver_plugin(installed_file, self.installed)
        with self.assertRaisesRegex(ValueError, "modbus.*重复"):
            base.register_driver(builtin)
        self.assertIs(driver_class("modbus"), builtin)
        self.assertIs(driver_class("serial_frame"), original)

    def test_synthetic_read_write_and_faults_are_local(self):
        project = synthetic_project(5020)
        channel = project.channel("Synthetic")
        with self.assertRaisesRegex(DriverError, "serial_frame"):
            create_driver(channel)
        install_driver_plugin(FIXTURE, self.installed)
        # 内置通道的实读由下面的菜单测试覆盖。
        project.channel("Builtin").enabled = False
        engine = AcquisitionEngine(project)
        self.addCleanup(engine.stop)
        engine.start()
        self._wait_for(lambda: engine.tags.get("FrameSim.ReadOnly").good)
        self.assertEqual(engine.tags.get("FrameSim.ReadOnly").value, 123)
        self.assertEqual(engine.write("FrameSim.Writable", 89.0), (True, ""))
        self._wait_for(lambda: engine.tags.get("FrameSim.Writable").raw_value == 89)
        self.assertIn("超出范围", engine.write("FrameSim.Writable", 89.5)[1])
        self.assertIn("不可写", engine.write("FrameSim.ReadOnly", 20)[1])
        for fault, error in [("checksum", "校验失败"), ("partial", "半帧"), ("timeout", "超时")]:
            with self.subTest(fault=fault):
                channel.options.update(read_fault=fault, write_fault=fault)
                self._wait_for(lambda: error in engine.tags.get("FrameSim.Writable").error)
                peer = engine.tags.get("FrameSim.ReadOnly")
                self.assertFalse(peer.good)
                self.assertIsNone(peer.value)
                ok, detail = engine.write("FrameSim.Writable", 99)
                self.assertFalse(ok)
                self.assertIn(error, detail)
                channel.options.update(read_fault="clean", write_fault="clean")
                self._wait_for(lambda: engine.tags.get("FrameSim.Writable").good)
                self.assertEqual(engine.tags.get("FrameSim.Writable").value, 89)
                self.assertEqual(engine.tags.get("FrameSim.ReadOnly").value, 123)

    def _wait_for(self, predicate):
        app = QApplication.instance()
        until = time.monotonic() + 5
        while not predicate():
            if app is not None:
                app.processEvents()
            if time.monotonic() > until:
                self.fail("未等到预期的采集状态")
            time.sleep(0.01)

    def test_empty_driver_errors_do_not_confirm_writes(self):
        project = synthetic_project(5020)
        project.channel("Builtin").enabled = False
        install_driver_plugin(FIXTURE, self.installed)
        cls = driver_class("serial_frame")
        engine = AcquisitionEngine(project)
        pid = "FrameSim.Writable"
        errors = []
        engine.on_log = lambda channel, level, message: errors.append(message) if level == "error" else None
        with patch.object(cls, "write_point", side_effect=DriverError()) as write:
            engine.start()
            try:
                self._wait_for(lambda: engine.tags.get(pid).good)
                self.assertEqual(engine.write(pid, 41), (False, "DriverError"))
                self.assertEqual(engine.tags.get(pid).value, 7)
                self.assertTrue(any("DriverError" in message for message in errors))

                write.side_effect = TimeoutError("  ")
                self.assertEqual(engine.set_periodic(pid, 42), (True, ""))
                task, = engine.periodic_tasks()
                self._wait_for(lambda: any("持续发送" in message for message in errors))
                self.assertGreaterEqual(task.failed, 1)
                self.assertEqual(task.sent, 0)
                self.assertEqual(task.last_error, "TimeoutError")
                self.assertIn("TimeoutError", errors[-1])
                self.assertEqual(engine.tags.get(pid).value, 7)
            finally:
                engine.stop()

    def test_expired_queued_write_never_reaches_driver(self):
        project = synthetic_project(5020)
        project.channel("Builtin").enabled = False
        install_driver_plugin(FIXTURE, self.installed)
        cls = driver_class("serial_frame")
        original_read = cls.read_points
        read_started = threading.Event()
        release_read = threading.Event()
        original_write = cls.write_point
        written = []

        def slow_read(driver, device, points):
            read_started.set()
            release_read.wait(3)
            return original_read(driver, device, points)

        def track_write(driver, device, point, value):
            written.append(value)
            return original_write(driver, device, point, value)

        with patch.object(cls, "read_points", slow_read), patch.object(cls, "write_point", track_write):
            engine = AcquisitionEngine(project)
            engine.start()
            try:
                self.assertTrue(read_started.wait(3))
                ok, message = engine.write("FrameSim.Writable", 53, timeout=0.02)
                self.assertFalse(ok)
                self.assertIn("未交给驱动", message)
                release_read.set()
                self.assertEqual(engine.write("FrameSim.Writable", 54), (True, ""))
                self.assertEqual(written, [54])
            finally:
                release_read.set()
                engine.stop()

    def test_in_flight_write_timeout_reports_unconfirmed_outcome(self):
        project = synthetic_project(5020)
        project.channel("Builtin").enabled = False
        install_driver_plugin(FIXTURE, self.installed)
        cls = driver_class("serial_frame")
        original_write = cls.write_point
        release_write = threading.Event()
        engine = AcquisitionEngine(project)

        def slow_write(driver, device, point, value):
            release_write.wait(3)
            return original_write(driver, device, point, value)

        with patch.object(cls, "write_point", slow_write):
            engine.start()
            try:
                self._wait_for(lambda: engine.tags.get("FrameSim.Writable").good)
                ok, message = engine.write("FrameSim.Writable", 55, timeout=0.5)
                self.assertFalse(ok)
                self.assertIn("设备结果未确认", message)
                release_write.set()
                self._wait_for(lambda: engine.tags.get("FrameSim.Writable").value == 55)
            finally:
                release_write.set()
                engine.stop()

    def test_main_menu_open_settings_save_and_explicit_enable(self):
        app = QApplication.instance() or QApplication([])
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        project = synthetic_project(port)
        paths = project_store.create_project_dir(str(self.root / "synthetic"), project)
        channel = project.channel("Synthetic")
        # 放在工程目录与已安装目录的同名文件都应保持静默，只有菜单授权的文件可运行。
        not_executed = "from pathlib import Path\nPath(__file__).with_suffix('.ran').touch()\n"
        decoy = Path(paths.root) / "serial_frame.py"
        decoy.write_text(not_executed, encoding="utf-8")
        self.installed.mkdir(parents=True)
        installed_decoy = self.installed / "decoy.py"
        installed_decoy.write_text(not_executed, encoding="utf-8")
        channel.options["script"] = str(decoy)
        project_store.save_project(project, paths, export_csv=False)
        window = MainWindow(project, paths, workdir=str(self.root), base_dir=str(self.installed.parent))
        window.settings.confirm_on_exit = False
        self.addCleanup(window.close)
        window.show()
        app.processEvents()

        def settings_action(label):
            menu = next(a.menu() for a in window.menuBar().actions() if a.text().startswith("设置"))
            return next(a for a in menu.actions() if a.text() == label)

        def open_again():
            with patch.object(QFileDialog, "getOpenFileName", return_value=(paths.project_file, "")):
                window.action_open.trigger()
            app.processEvents()

        def roundtrip():
            errors = []

            def edit():
                dialog = app.activeModalWidget()
                try:
                    self.assertIsInstance(dialog, SettingsDialog)
                    dialog.channel_editor.list.setCurrentRow(1)
                    # 保持自定义通道被选中，改另一个页签的无关设置。
                    dialog.tabs.setCurrentIndex(2)
                    dialog.table_rows_box.setValue(432)
                    next(button for button in dialog.findChildren(QPushButton) if button.text() == "确定").click()
                except BaseException as exc:
                    if dialog is not None:
                        dialog.reject()
                    errors.append(exc)

            QTimer.singleShot(0, edit)
            settings_action("通信…").trigger()
            self.assertEqual(errors, [])
            self.assertEqual(window.settings.table_rows_limit, 432)
            page = window.devices_page
            page.tree.setCurrentItem(page.tree.topLevelItem(1))
            self.assertEqual(page._editors["driver"][0].currentData(), "serial_frame")
            page._editors["description"][0].setText("仅改备注")
            window.action_save.trigger()
            open_again()
            reopened = window.project.channel("Synthetic")
            self.assertEqual(reopened.driver, "serial_frame")
            self.assertEqual(reopened.link, "rtu")
            self.assertEqual(reopened.options, channel.options)
            self.assertEqual(reopened.options_by_link["legacy"], channel.options_by_link["legacy"])
            self.assertEqual(window.project.device("FrameSim").point("ReadOnly").path, "demo/in")

        open_again()
        window.action_sim.setChecked(True)
        window.action_start.trigger()
        self._wait_for(lambda: window.engine.tags.get("ModbusSim.Value").good)
        self.assertIn("serial_frame", window.engine.tags.get("FrameSim.ReadOnly").error)
        self.assertFalse(decoy.with_suffix(".ran").exists())
        self.assertFalse(installed_decoy.with_suffix(".ran").exists())
        window.action_stop.trigger()
        roundtrip()
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(FIXTURE), "")):
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                settings_action("安装并启用外部驱动…").trigger()
            self.assertIsNone(driver_class("serial_frame"))
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                with patch.object(QMessageBox, "information") as confirmation:
                    settings_action("安装并启用外部驱动…").trigger()
                    confirmation.assert_called_once()
        roundtrip()
        window.action_start.trigger()
        self._wait_for(lambda: window.engine.tags.get("FrameSim.ReadOnly").good)
        self._wait_for(lambda: window.engine.tags.get("ModbusSim.Value").good)
        self.assertEqual(window.engine.tags.get("FrameSim.ReadOnly").value, 123)
